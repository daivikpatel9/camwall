// WebRTC playback against gst-webrtc-signalling-server (webrtcsink producers).
// Dependency free, ES2017 only (no ?. / ?? / replaceAll / private fields), so it
// runs on old Android WebViews (Fully Kiosk), Safari/iOS and desktop browsers.
//
// One WebSocket per page. Each camera is one producer whose meta is
// {"camera": "<id>"}; every tile showing that camera shares one session.
//
//   CamPlayer.init(config)                 config from /api/config
//   CamPlayer.attach(video, cameraId, onState)   onState(state, detail):
//        "waiting" | "connecting" | "playing" | "stalled" | "error"
//   CamPlayer.detach(video)
//   CamPlayer.setTiles({camId: {w, h, fit}})     device-pixel size hints
//   CamPlayer.stopAll()                    detach everything, end all sessions
//   CamPlayer.getStats() -> Promise<{camId: {width, height, fps, kbps}}>
//   CamPlayer.connected() -> true once the signalling server welcomed us
//   CamPlayer.updateCameras(list)   refresh /api/config cameras (on_demand flags)
//   CamPlayer.healthStats() -> Promise<[tile report]>  playback numbers per camera for
//        POST /api/health/screen (packets lost, jitter, freezes, decoder, RTT, ...)
//   CamPlayer.peer() -> this page's signalling peer id (also used for size hints), or null
"use strict";
var CamPlayer = (function () {
  const BACKOFF_MIN = 1000, BACKOFF_MAX = 15000;
  const LINGER_MS = 3000;          // keep a session this long after its last tile left
  const START_TIMEOUT = 10000;     // startSession -> sessionStarted
  const FIRST_FRAME_TIMEOUT = 20000;
  const ON_DEMAND_START = 45000;     // Ring streams take 5-15 s (more on battery) to start
  const NO_FRAMES_TIMEOUT = 10000;
  const BAD_PC_TIMEOUT = 5000;
  const HINT_EVERY = 5 * 60 * 1000;
  const LIST_EVERY = 30000;        // app-level keepalive + producer reconciliation
  const TICK = 2000;

  let config = null;
  let ws = null, peerId = null, ready = false;   // ready = welcome + hint + first list done
  let backoff = BACKOFF_MIN, reconnectTimer = null, connectTimer = null;
  let halted = false;              // disconnect(): no reconnecting until init() again
  let listTimer = null, listPending = null, hintTimer = null, hintInterval = null, tickTimer = null;
  let sizes = {};                  // camId -> {w, h, fit}
  const tiles = [];                // {video, cam, onState}
  const camState = {};             // camId -> [state, detail]
  const producers = {};            // camId -> producer peerId
  const producerCam = {};          // producer peerId -> camId
  const sessions = {};             // camId -> session
  const bySid = {};                // sessionId -> session
  const starting = {};             // producer peerId -> session awaiting sessionStarted
  const retry = {};                // camId -> {fails, at}
  const lingerTimers = {};         // camId -> timeout id

  function log() {
    if (window.console) console.log.apply(console, ["[camplayer]"].concat([].slice.call(arguments)));
  }

  // ------------------------------------------------------------ tile state
  function setState(cam, state, detail) {
    const prev = camState[cam];
    if (prev && prev[0] === state && prev[1] === detail) return;
    camState[cam] = [state, detail];
    for (let i = 0; i < tiles.length; i++) {
      if (tiles[i].cam === cam && tiles[i].onState) {
        try { tiles[i].onState(state, detail); } catch (e) { log(e); }
      }
    }
  }

  function wantedCams() {
    const set = {};
    for (let i = 0; i < tiles.length; i++) if (tiles[i].cam) set[tiles[i].cam] = true;
    return set;
  }

  function playVideo(v) {
    try {
      const p = v.play();
      if (p && p.catch) p.catch(function () {});
    } catch (e) { /* ignore */ }
  }

  function bindVideo(v, stream) {
    if (v.srcObject === stream) return;
    try { v.srcObject = stream; } catch (e) {
      try { v.src = stream ? URL.createObjectURL(stream) : ""; } catch (e2) { log(e2); }
    }
    if (stream) playVideo(v);
  }

  // ------------------------------------------------------------ websocket
  function wsUrl() {
    if (config && config.signalling_url) return config.signalling_url;
    const proto = location.protocol === "https:" ? "wss://" : "ws://";
    return proto + location.hostname + ":" + ((config && config.signalling_port) || 8443);
  }

  function send(msg) {
    if (ws && ws.readyState === 1) {
      try { ws.send(JSON.stringify(msg)); return true; } catch (e) { log(e); }
    }
    return false;
  }

  function connect() {
    clearTimeout(reconnectTimer); reconnectTimer = null;
    if (ws) return;
    let sock;
    try { sock = new WebSocket(wsUrl()); } catch (e) { log(e); return scheduleReconnect(); }
    ws = sock;
    connectTimer = setTimeout(function () { if (ws === sock && !peerId) dropSocket("connect timeout"); }, 10000);
    sock.onmessage = function (ev) { if (ws === sock) onMessage(ev.data); };
    sock.onclose = function () { if (ws === sock) dropSocket("closed"); };
    sock.onerror = function () { if (ws === sock) dropSocket("error"); };
  }

  // Forget everything tied to this connection; the server ends its sessions
  // when our peer goes away, and our next peerId will be a different one.
  function dropSocket(why) {
    log("signalling down:", why);
    const sock = ws;
    ws = null; peerId = null; ready = false;
    clearTimeout(connectTimer); clearTimeout(listTimer); clearTimeout(listPending);
    clearTimeout(hintTimer); clearInterval(hintInterval);
    listTimer = listPending = hintTimer = hintInterval = null;
    if (sock) {
      sock.onmessage = sock.onclose = sock.onerror = null;
      try { sock.close(); } catch (e) { /* ignore */ }
    }
    Object.keys(sessions).forEach(function (cam) { teardown(sessions[cam], null, true); });
    Object.keys(starting).forEach(function (k) { delete starting[k]; });
    Object.keys(producers).forEach(function (k) { delete producers[k]; });
    Object.keys(producerCam).forEach(function (k) { delete producerCam[k]; });
    Object.keys(wantedCams()).forEach(function (cam) { setState(cam, "error", "no connection to streamer"); });
    scheduleReconnect();
  }

  function scheduleReconnect() {
    if (reconnectTimer || ws || halted) return;
    const delay = backoff;
    backoff = Math.min(backoff * 2, BACKOFF_MAX);
    reconnectTimer = setTimeout(connect, delay);
  }

  async function onWelcome(id) {
    clearTimeout(connectTimer);
    peerId = id;
    backoff = BACKOFF_MIN;
    send({ type: "setPeerStatus", roles: ["listener"], meta: { name: "camwall" } });
    // Size hints go out before any session so the first frames are already right.
    await sendHint();
    if (peerId !== id) return;  // reconnected meanwhile
    clearInterval(hintInterval);
    hintInterval = setInterval(sendHint, HINT_EVERY);
    requestList();
  }

  function requestList() {
    clearTimeout(listTimer);
    clearTimeout(listPending);
    if (!send({ type: "list" })) return;
    // No reply in 10 s: the connection is half-open. Start over.
    listPending = setTimeout(function () { dropSocket("list timeout"); }, 10000);
    listTimer = setTimeout(requestList, LIST_EVERY);
  }

  function addProducer(pid, meta) {
    const cam = meta && typeof meta === "object" ? meta.camera : null;
    if (!cam) return;
    const old = producers[cam];
    if (old === pid) return;
    if (old) delete producerCam[old];
    producers[cam] = pid;
    producerCam[pid] = cam;
    if (sessions[cam] && sessions[cam].producer !== pid) teardown(sessions[cam], null, true);
    if (retry[cam]) retry[cam].at = 0;   // a fresh producer: no need to wait out the backoff
  }

  function removeProducer(pid) {
    const cam = producerCam[pid];
    delete producerCam[pid];
    if (!cam || producers[cam] !== pid) return;
    delete producers[cam];
    if (sessions[cam]) teardown(sessions[cam], null, true);
    if (wantedCams()[cam]) setState(cam, "waiting", "camera offline");
  }

  function onMessage(data) {
    let m;
    try { m = JSON.parse(data); } catch (e) { return; }
    if (!m || typeof m !== "object") return;
    switch (m.type) {
      case "welcome":
        onWelcome(m.peerId);
        break;
      case "list": {
        clearTimeout(listPending); listPending = null;
        const seen = {};
        const list = m.producers || [];
        for (let i = 0; i < list.length; i++) {
          seen[list[i].id] = true;
          addProducer(list[i].id, list[i].meta);
        }
        Object.keys(producerCam).forEach(function (pid) { if (!seen[pid]) removeProducer(pid); });
        ready = true;
        ensureSessions();
        break;
      }
      case "peerStatusChanged":
        if (m.peerId === peerId) break;
        if (m.roles && m.roles.indexOf("producer") >= 0) addProducer(m.peerId, m.meta);
        else removeProducer(m.peerId);
        if (ready) ensureSessions();
        break;
      case "sessionStarted": {
        const s = starting[m.peerId];
        delete starting[m.peerId];
        if (!s) break;
        clearTimeout(s.startTimer);
        if (s.closed) {
          send({ type: "endSession", sessionId: m.sessionId });
          ensureSessions();
          break;
        }
        s.sid = m.sessionId;
        bySid[s.sid] = s;
        break;
      }
      case "peer": {
        const s = bySid[m.sessionId];
        if (!s) break;
        if (m.sdp) onSdp(s, m.sdp);
        if (m.ice) onRemoteIce(s, m.ice);
        break;
      }
      case "endSession": {
        const s = bySid[m.sessionId];
        if (s) teardown(s, "ended by streamer");
        break;
      }
      case "error":
        log("server error:", m.details);
        break;
      default:
        break;
    }
  }

  // ------------------------------------------------------------ sessions
  function ensureSessions() {
    if (!ready) return;
    const now = Date.now();
    const wanted = wantedCams();
    Object.keys(wanted).forEach(function (cam) {
      if (sessions[cam]) return;
      const pid = producers[cam];
      if (!pid) return setState(cam, "waiting", "camera offline");
      if (starting[pid]) return;  // an older start is still unanswered
      const r = retry[cam];
      if (r && r.at > now) return;
      startSession(cam, pid);
    });
  }

  function startSession(cam, pid) {
    const s = {
      cam: cam, producer: pid, sid: null, pc: null, stream: null, closed: false,
      started: Date.now(), lastProgress: Date.now(), frames: -1, gotFrames: false,
      badSince: 0, remoteSet: false, pendingIce: [], prevStats: null, startTimer: null,
    };
    sessions[cam] = s;
    starting[pid] = s;
    setState(cam, "connecting");
    s.startTimer = setTimeout(function () {
      if (starting[pid] === s) delete starting[pid];
      teardown(s, "no answer from streamer");
    }, START_TIMEOUT);
    send({ type: "startSession", peerId: pid });
  }

  function makePc(s) {
    const pc = new RTCPeerConnection({ iceServers: (config && config.ice_servers) || [], bundlePolicy: "max-bundle" });
    s.pc = pc;
    pc.onicecandidate = function (e) {
      if (!e.candidate || !s.sid || s.closed) return;
      const c = e.candidate;
      if (!c.candidate) return;   // empty string = end of candidates: nothing to send
      // The signalling server needs sdpMLineIndex as a number (it drops the message otherwise).
      send({ type: "peer", sessionId: s.sid,
        ice: { candidate: c.candidate, sdpMLineIndex: c.sdpMLineIndex != null ? c.sdpMLineIndex : 0 } });
    };
    const onStream = function (stream) {
      if (s.closed || !stream) return;
      s.stream = stream;
      for (let i = 0; i < tiles.length; i++) if (tiles[i].cam === s.cam) bindVideo(tiles[i].video, stream);
    };
    if ("ontrack" in pc) {
      pc.ontrack = function (e) {
        if (e.track && e.track.kind !== "video") return;
        let stream = e.streams && e.streams[0];
        if (!stream && e.track) stream = new MediaStream([e.track]);
        onStream(stream);
      };
    } else {
      pc.onaddstream = function (e) { onStream(e.stream); };
    }
    return pc;
  }

  async function onSdp(s, sdp) {
    if (sdp.type !== "offer" || s.closed) return;
    try {
      const pc = s.pc || makePc(s);
      await pc.setRemoteDescription(sdp);
      if (s.closed) return;
      s.remoteSet = true;
      const queued = s.pendingIce;
      s.pendingIce = [];
      for (let i = 0; i < queued.length; i++) await addIce(s, queued[i]);
      const answer = await pc.createAnswer();
      if (s.closed) return;
      await pc.setLocalDescription(answer);
      if (s.closed) return;
      send({ type: "peer", sessionId: s.sid, sdp: { type: "answer", sdp: pc.localDescription.sdp } });
    } catch (e) {
      log("negotiation failed", s.cam, e);
      teardown(s, "negotiation failed");
    }
  }

  async function addIce(s, ice) {
    if (!s.pc || s.closed || !ice.candidate) return;  // empty = end of candidates
    try {
      await s.pc.addIceCandidate(new RTCIceCandidate({
        candidate: ice.candidate,
        sdpMLineIndex: ice.sdpMLineIndex == null ? 0 : ice.sdpMLineIndex,
        sdpMid: ice.sdpMid == null ? undefined : ice.sdpMid,
      }));
    } catch (e) { log("bad candidate", e); }
  }

  function onRemoteIce(s, ice) {
    if (s.remoteSet) addIce(s, ice);
    else s.pendingIce.push(ice);
  }

  // End a session. reason=null: expected (producer gone, detach, socket down),
  // otherwise it failed and gets retried with backoff.
  function teardown(s, reason, quiet) {
    if (s.closed) return;
    s.closed = true;
    clearTimeout(s.startTimer);
    if (sessions[s.cam] === s) delete sessions[s.cam];
    if (s.sid) {
      delete bySid[s.sid];
      if (!quiet || ws) send({ type: "endSession", sessionId: s.sid });
    }
    if (s.pc) {
      const pc = s.pc;
      pc.onicecandidate = pc.ontrack = pc.onaddstream = null;
      try { pc.close(); } catch (e) { /* ignore */ }
      s.pc = null;
    }
    s.stream = null;
    s.pendingIce = [];
    if (reason) {
      const r = retry[s.cam] || (retry[s.cam] = { fails: 0, at: 0 });
      r.at = Date.now() + Math.min(BACKOFF_MIN * Math.pow(2, r.fails), BACKOFF_MAX);
      r.fails++;
      log("session", s.cam, "restarting:", reason);
      if (wantedCams()[s.cam]) setState(s.cam, reason === "no frames" ? "stalled" : "connecting", reason);
    }
  }

  // On-demand cameras (Ring) start slowly; restarting inside the start
  // window would restart Ring's own handshake, so give them longer.
  function onDemand(cam) {
    const list = (config && config.cameras) || [];
    for (let i = 0; i < list.length; i++) if (list[i].id === cam) return !!list[i].on_demand;
    return false;
  }
  function firstFrameLimit(cam) { return onDemand(cam) ? ON_DEMAND_START : FIRST_FRAME_TIMEOUT; }

  // Watchdog, every TICK for every session.
  function tick() {
    const now = Date.now();
    Object.keys(sessions).forEach(function (cam) {
      const s = sessions[cam];
      const pc = s.pc;
      if (!pc) {
        if (now - s.started > firstFrameLimit(cam)) teardown(s, "no offer");
        return;
      }
      const st = pc.connectionState || pc.iceConnectionState;
      if (st === "failed" || st === "disconnected" || st === "closed") {
        if (!s.badSince) s.badSince = now;
        const starting = !s.gotFrames && onDemand(cam) && now - s.started < ON_DEMAND_START;
        if ((now - s.badSince > BAD_PC_TIMEOUT && !starting) || st === "closed") return teardown(s, "connection " + st);
      } else s.badSince = 0;
      framesDecoded(s).then(function (n) {
        if (s.closed) return;
        const t = Date.now();
        if (n > s.frames) {
          if (s.frames >= 0 || n > 0) {
            s.lastProgress = t;
            if (n > 0 && !s.gotFrames) {
              s.gotFrames = true;
              if (retry[s.cam]) retry[s.cam].fails = 0;
            }
          }
          s.frames = n;
        }
        if (s.gotFrames) {
          setState(s.cam, "playing");
          if (t - s.lastProgress > NO_FRAMES_TIMEOUT) teardown(s, "no frames");
        } else if (t - s.started > firstFrameLimit(s.cam)) {
          teardown(s, "no video");
        }
      });
      // A video element may get paused by the browser; nudge it.
      for (let i = 0; i < tiles.length; i++) {
        const v = tiles[i].video;
        if (tiles[i].cam === cam && s.stream && v.paused) playVideo(v);
      }
    });
    ensureSessions();
  }

  // framesDecoded from inbound-rtp video, falling back to the video clock (ms).
  function framesDecoded(s) {
    const fallback = function () {
      let best = -1;
      for (let i = 0; i < tiles.length; i++) {
        if (tiles[i].cam === s.cam && tiles[i].video.srcObject === s.stream && s.stream) {
          best = Math.max(best, Math.floor(tiles[i].video.currentTime * 1000));
        }
      }
      return best;
    };
    if (!s.pc || !s.pc.getStats) return Promise.resolve(fallback());
    return s.pc.getStats().then(function (report) {
      let n = -1;
      report.forEach(function (r) {
        if (r.type === "inbound-rtp" && (r.kind || r.mediaType) === "video" && typeof r.framesDecoded === "number") {
          n = Math.max(n, r.framesDecoded);
        }
      });
      return n >= 0 ? n : fallback();
    }, fallback);
  }

  // ------------------------------------------------------------ hints
  // beacon: the page is going away; use sendBeacon (or a keepalive fetch)
  // so the hint still reaches the server.
  function sendHint(beacon) {
    if (!peerId) return Promise.resolve();
    const body = JSON.stringify({ peer: peerId, tiles: sizes });
    if (beacon === true) {
      try {
        if (navigator.sendBeacon && navigator.sendBeacon("/api/hint", new Blob([body], { type: "application/json" }))) {
          return Promise.resolve();
        }
      } catch (e) { /* fall through */ }
      try {
        fetch("/api/hint", { method: "POST", keepalive: true, headers: { "Content-Type": "application/json" }, body: body })
          .then(function () {}, function () {});
      } catch (e) { /* ignore */ }
      return Promise.resolve();
    }
    const req = fetch("/api/hint", { method: "POST", headers: { "Content-Type": "application/json" }, body: body })
      .then(function () {}, function () {});
    // Never hold sessions back for long because of a slow hint.
    return Promise.race([req, new Promise(function (r) { setTimeout(r, 2500); })]);
  }

  // Hint first, then (re)start sessions, so new tiles start at the right size.
  function tilesChanged() {
    clearTimeout(hintTimer);
    hintTimer = setTimeout(function () {
      hintTimer = null;
      sendHint().then(ensureSessions);
    }, 300);
  }

  // ------------------------------------------------------------ public
  function init(cfg) {
    config = cfg || {};
    halted = false;
    backoff = BACKOFF_MIN;
    if (!tickTimer) tickTimer = setInterval(tick, TICK);
    connect();
  }

  // Stop talking to the signalling server altogether (the editor's demo
  // fallback); init() starts again.
  function disconnect() {
    halted = true;
    clearTimeout(reconnectTimer); reconnectTimer = null;
    clearInterval(tickTimer); tickTimer = null;
    if (ws) dropSocket("stopped");
  }

  function attach(video, cam, onState) {
    video.muted = true;
    video.autoplay = true;
    video.playsInline = true;
    video.setAttribute("muted", "");
    video.setAttribute("playsinline", "");
    video.setAttribute("webkit-playsinline", "");
    video.controls = false;
    let t = null;
    for (let i = 0; i < tiles.length; i++) if (tiles[i].video === video) t = tiles[i];
    if (t && t.cam !== cam) { detach(video); t = null; }
    if (!t) {
      t = { video: video, cam: cam, onState: onState };
      tiles.push(t);
    } else t.onState = onState;
    clearTimeout(lingerTimers[cam]);
    delete lingerTimers[cam];
    const s = sessions[cam];
    if (s && s.stream) bindVideo(video, s.stream);
    const st = camState[cam];
    if (onState) {
      try {
        if (!ws || !peerId) onState("connecting", "connecting to streamer");
        else if (st) onState(st[0], st[1]);
        else onState("connecting");
      } catch (e) { log(e); }
    }
    tilesChanged();
  }

  function detach(video) {
    for (let i = tiles.length - 1; i >= 0; i--) {
      if (tiles[i].video !== video) continue;
      const cam = tiles[i].cam;
      tiles.splice(i, 1);
      bindVideo(video, null);
      if (!wantedCams()[cam]) {
        clearTimeout(lingerTimers[cam]);
        lingerTimers[cam] = setTimeout(function () {
          delete lingerTimers[cam];
          if (wantedCams()[cam]) return;
          if (sessions[cam]) teardown(sessions[cam], null);
          delete camState[cam];
          delete retry[cam];
        }, LINGER_MS);
      }
    }
    tilesChanged();
  }

  function setTiles(map) {
    sizes = map || {};
    tilesChanged();
  }

  // Detach everything and end all sessions; sends an EMPTY hint so the
  // streamer can stop encoders (and on-demand cameras). beacon: page unload.
  function stopAll(beacon) {
    while (tiles.length) {
      const v = tiles[0].video;
      tiles.shift();
      bindVideo(v, null);
    }
    Object.keys(lingerTimers).forEach(function (cam) { clearTimeout(lingerTimers[cam]); delete lingerTimers[cam]; });
    Object.keys(sessions).forEach(function (cam) { teardown(sessions[cam], null); });
    Object.keys(camState).forEach(function (k) { delete camState[k]; });
    Object.keys(retry).forEach(function (k) { delete retry[k]; });
    sizes = {};
    clearTimeout(hintTimer); hintTimer = null;
    sendHint(beacon === true);
  }

  function getStats() {
    const out = {};
    const jobs = Object.keys(sessions).map(function (cam) {
      const s = sessions[cam];
      if (!s.pc || !s.pc.getStats) return null;
      return s.pc.getStats().then(function (report) {
        let r = null;
        report.forEach(function (x) {
          if (x.type === "inbound-rtp" && (x.kind || x.mediaType) === "video") r = x;
        });
        if (!r) return;
        const now = r.timestamp || Date.now();
        const prev = s.prevStats;
        s.prevStats = { t: now, bytes: r.bytesReceived || 0, frames: r.framesDecoded || 0 };
        const dt = prev ? (now - prev.t) / 1000 : 0;
        let width = r.frameWidth || 0, height = r.frameHeight || 0;
        if (!width) {
          for (let i = 0; i < tiles.length; i++) {
            if (tiles[i].cam === cam && tiles[i].video.videoWidth) {
              width = tiles[i].video.videoWidth; height = tiles[i].video.videoHeight;
            }
          }
        }
        out[cam] = {
          width: width,
          height: height,
          fps: r.framesPerSecond != null ? Math.round(r.framesPerSecond)
            : dt > 0 ? Math.round((s.prevStats.frames - prev.frames) / dt) : 0,
          kbps: dt > 0 ? Math.round((s.prevStats.bytes - prev.bytes) * 8 / dt / 1000) : 0,
        };
      }, function () {});
    });
    return Promise.all(jobs).then(function () { return out; });
  }

  function connected() { return !!peerId; }
  function peer() { return peerId; }

  // ------------------------------------------------------------ health report
  function num(v) { return typeof v === "number" && isFinite(v) ? v : null; }
  function rnd(v, d) {
    if (v == null) return null;
    const f = Math.pow(10, d || 0);
    return Math.round(v * f) / f;
  }

  // One getStats() per session; deltas against the previous health call
  // (kept apart from getStats()'s own overlay numbers). Never rejects.
  function healthStats() {
    const out = [];
    const jobs = Object.keys(sessions).map(function (cam) {
      const s = sessions[cam];
      if (!s || s.closed || !s.pc || !s.pc.getStats) return null;
      let p;
      try { p = s.pc.getStats(); } catch (e) { return null; }
      if (!p || !p.then) return null;
      return p.then(function (report) {
        const byId = {};
        let r = null, pair = null, transportPair = null;
        report.forEach(function (x) {
          byId[x.id] = x;
          if (x.type === "inbound-rtp" && (x.kind || x.mediaType) === "video") r = x;
          else if (x.type === "candidate-pair" && x.state === "succeeded" && (x.nominated || x.selected)) pair = pair || x;
          else if (x.type === "transport" && x.selectedCandidatePairId) transportPair = x.selectedCandidatePairId;
        });
        if (transportPair && byId[transportPair]) pair = byId[transportPair];
        if (!r) return;
        const now = num(r.timestamp) || Date.now();
        const prev = s.prevHealth;
        const cur = { t: now, bytes: num(r.bytesReceived), lost: num(r.packetsLost), recv: num(r.packetsReceived),
          frames: num(r.framesDecoded) };
        s.prevHealth = cur;
        const dt = prev ? (now - prev.t) / 1000 : 0;
        const delta = function (k) {
          return prev && dt > 0 && cur[k] != null && prev[k] != null ? Math.max(0, cur[k] - prev[k]) : null;
        };
        const dLost = delta("lost"), dRecv = delta("recv"), dBytes = delta("bytes"), dFrames = delta("frames");
        let w = num(r.frameWidth), h = num(r.frameHeight);
        if (!w) {
          for (let i = 0; i < tiles.length; i++) {
            if (tiles[i].cam === cam && tiles[i].video.videoWidth) { w = tiles[i].video.videoWidth; h = tiles[i].video.videoHeight; }
          }
        }
        const jbd = num(r.jitterBufferDelay), jbn = num(r.jitterBufferEmittedCount);
        const local = pair && byId[pair.localCandidateId];
        const rtt = pair ? num(pair.currentRoundTripTime) : null;
        out.push({
          cam: cam, w: w || null, h: h || null,
          fps: num(r.framesPerSecond) != null ? rnd(r.framesPerSecond, 1) : dFrames != null ? rnd(dFrames / dt, 1) : null,
          kbps: dBytes != null ? Math.round(dBytes * 8 / dt / 1000) : null,
          lost: cur.lost,
          lost_pct: dLost != null && dRecv != null && dLost + dRecv > 0 ? rnd(100 * dLost / (dLost + dRecv), 2)
            : (dLost === 0 ? 0 : null),
          jitter_ms: num(r.jitter) != null ? rnd(r.jitter * 1000, 1) : null,
          jb_delay_ms: jbd != null && jbn ? rnd(jbd / jbn * 1000, 1) : null,
          dropped: num(r.framesDropped), decoded: cur.frames,
          freezes: num(r.freezeCount), freeze_s: num(r.totalFreezesDuration) != null ? rnd(r.totalFreezesDuration, 1) : null,
          nack: num(r.nackCount), pli: num(r.pliCount),
          decoder: typeof r.decoderImplementation === "string" ? r.decoderImplementation.slice(0, 60) : null,
          rtt_ms: rtt != null ? Math.round(rtt * 1000) : null,
          cand: local && typeof local.candidateType === "string" ? local.candidateType : null,
        });
      }, function () {});
    });
    return Promise.all(jobs).then(function () { return out; }, function () { return out; });
  }

  // Fresh camera list (e.g. a discovered Ring camera became on-demand).
  function updateCameras(list) {
    if (!config) config = {};
    if (Array.isArray(list)) config.cameras = list;
  }

  return { init: init, attach: attach, detach: detach, setTiles: setTiles, stopAll: stopAll,
    getStats: getStats, connected: connected, updateCameras: updateCameras, disconnect: disconnect, wsUrl: wsUrl,
    healthStats: healthStats, peer: peer };
})();
