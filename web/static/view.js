// Viewer: the camera wall, the idle page and popups for one profile.
//   CamView.create(name, {report: bool}) -> {destroy()}
// /d/<name> uses it with the name from the URL only: nothing here reads or
// writes localStorage, sessionStorage or cookies, and it never navigates away.
// /device uses it for whatever profile the device is bound to.
// A page that is hidden (screen off, tab in the background) for HIDDEN_STOP_MS
// stops its cameras like the idle page does (empty size hint), and restarts
// them when it is visible again.
// ES2017 only (old Android WebViews): no ?. / ?? / replaceAll / Array.at.
"use strict";
var CamView = (function () {
  const query = parseQuery();
  const DEMO = query.demo === "1";
  const STATS = query.stats === "1";
  const HEALTH_EVERY = 5000;       // playback report to /api/health/screen (?stats=1 or a /device screen)
  const CONFIG_EVERY = 12000;      // camera states (waking / error reasons) while a tile is not playing
  const HIDDEN_STOP_MS = 10000;    // page hidden this long: stop the cameras (releases on-demand demand)
  const Player = DEMO ? CamDemo : CamPlayer;
  let playerStarted = false;

  function parseQuery() {
    const out = {};
    const q = location.search.replace(/^\?/, "");
    if (!q) return out;
    q.split("&").forEach(function (kv) {
      const i = kv.indexOf("=");
      try {
        const k = decodeURIComponent(i < 0 ? kv : kv.slice(0, i));
        out[k] = i < 0 ? "1" : decodeURIComponent(kv.slice(i + 1).replace(/\+/g, " "));
      } catch (e) { /* ignore malformed */ }
    });
    return out;
  }

  // ---------------------------------------------------------- rotation
  // Everything the screen shows lives in #root. For a rotated screen #root
  // is sized to the swapped viewport and turned with one transform, so all
  // maths inside uses the logical viewport() as the viewer sees it.
  let rotation = 0;
  const relayouts = [];

  function viewport() {
    const vw = window.innerWidth, vh = window.innerHeight;
    return rotation === 90 || rotation === 270 ? { w: vh, h: vw } : { w: vw, h: vh };
  }

  function applyRotation() {
    const root = document.getElementById("root");
    if (!root) return;
    const vw = window.innerWidth, vh = window.innerHeight, v = viewport();
    root.style.width = v.w + "px";
    root.style.height = v.h + "px";
    let t = "translate(0px, 0px)";  // always a transform: #root contains its fixed children
    if (rotation === 90) t = `translate(${vw}px, 0px) rotate(90deg)`;
    else if (rotation === 180) t = `translate(${vw}px, ${vh}px) rotate(180deg)`;
    else if (rotation === 270) t = `translate(0px, ${vh}px) rotate(270deg)`;
    root.style.webkitTransform = t;
    root.style.transform = t;
  }

  function setRotation(deg) {
    deg = parseRotation(deg);
    const changed = deg !== rotation;
    rotation = deg;
    applyRotation();
    if (changed) relayouts.slice().forEach(function (fn) { fn(); });
  }

  window.addEventListener("resize", applyRotation);
  // Leaving the page: stop sessions and clear this page's hint even if the
  // page is being torn down (beacon), so on-demand cameras can stop.
  window.addEventListener("pagehide", function () { Player.stopAll(true); });

  function host() { return document.getElementById("root") || document.body; }

  function startPlayer() {
    if (playerStarted) return;
    playerStarted = true;
    api("config").then(function (cfg) { Player.init(cfg); }, function () { Player.init(null); });
  }

  // ---------------------------------------------------------- kiosk chrome
  // Hidden cursor, no context menu / selection / drag. Installed once.
  let chromeDone = false;
  function kioskChrome() {
    if (chromeDone) return;
    chromeDone = true;
    let cursorTimer = null;
    const showCursor = function () {
      document.body.className = document.body.className.replace(/\s*\bnocursor\b/g, "");
      clearTimeout(cursorTimer);
      cursorTimer = setTimeout(function () { document.body.className += " nocursor"; }, 3000);
    };
    document.addEventListener("mousemove", showCursor);
    document.addEventListener("contextmenu", function (e) { e.preventDefault(); });
    document.addEventListener("dragstart", function (e) { e.preventDefault(); });
    document.addEventListener("selectstart", function (e) {
      const m = document.getElementById("message");
      if (!(m && m.contains && m.contains(e.target))) e.preventDefault();
    });
    showCursor();
  }

  function create(name, opts) {
    opts = opts || {};
    kioskChrome();
    startPlayer();

    const canvasEl = document.getElementById("canvas");
    const messageEl = document.getElementById("message");
    let destroyed = false;
    let config = { cameras: [] };
    let camNames = {};
    let layout = null;              // normalized layout, null = not loaded / not found
    let layoutJson = "";
    let wall = [];                  // [{tile, el, video, status, stats}]
    let single = null;              // {el, video, status, stats, cam}
    let idleFrame = null, idleSrc = "";
    // A blank idle page must not be silent: the server's check (idle_embeddable) or no
    // "load" within 15 s shows a dim note over it.
    let idleLoaded = false, idleTimedOut = false, idleTimer = null, idleEmbeddable = null, idleMsgEl = null;
    let idleStopTimer = null, camerasRunning = false;
    let show = "default", rev = null, popups = [], popupsJson = "";
    let popupLayer = null;
    let mode = "";
    let scaleX = 1, scaleY = 1;
    let loadSeq = 0, loadRetry = null;
    let es = null, esRetry = null, esOpened = 0;
    let resizeTimer = null, statsTimer = null, reportTimer = null;
    let hiddenTimer = null, pausedForHidden = false, cfgTimer = null;
    let healthTimer = null, rafId = null, rafLast = 0, longFrames = 0, maxGap = 0;

    function setMessage(text, link, linkText, quiet) {
      messageEl.className = quiet ? "quiet" : "";
      messageEl.innerHTML = "";
      if (!text) return;
      const span = document.createElement("span");
      span.textContent = text + (link ? " " : "");
      messageEl.appendChild(span);
      if (link) {
        const a = document.createElement("a");
        a.href = link;
        a.textContent = linkText;
        span.appendChild(a);
      }
    }

    // -------------------------------------------------------- layout
    async function reload() {
      clearTimeout(loadRetry);
      const seq = ++loadSeq;
      try {
        const saved = await api("displays/" + encodeURIComponent(name));
        let cfg = config;
        try { cfg = await api("config"); } catch (e) { if (!DEMO) throw e; }
        if (seq !== loadSeq || destroyed) return;
        config = cfg;
        camNames = {};
        (config.cameras || []).forEach(function (c) { camNames[c.id] = c.name || c.id; });
        if (Player.setNames) Player.setNames(camNames);
        if (Player.setShapes) Player.setShapes(config.cameras || []);
        if (Player.updateCameras) Player.updateCameras(config.cameras || []);
        // A profile with no tiles would be a plain black screen: say why.
        if (saved && Array.isArray(saved.tiles) && !saved.tiles.length) {
          setMessage(`Profile "${name}" has no cameras yet.`, "/edit/" + encodeURIComponent(name), "Open the editor", true);
        } else setMessage("");
        // Only the stable camera fields: state / error / stage change all the time
        // and must not rebuild the wall.
        const json = JSON.stringify(saved) + JSON.stringify(stableCams(config.cameras || []));
        if (!layout || json !== layoutJson) {
          layoutJson = json;
          layout = normalizeLayout(saved);
          buildWall();
        }
        applyMode(true);
      } catch (err) {
        if (seq !== loadSeq || destroyed) return;
        if (err.status === 404) return notFound();
        // Server still starting, restarting or unreachable: keep trying, quietly.
        if (!layout) setMessage("connecting…", null, null, true);
        loadRetry = setTimeout(reload, 3000);
      }
    }

    function notFound() {
      layout = null;
      layoutJson = "";
      clearWall();
      hideSingle();
      stopCameras();
      if (idleFrame) idleFrame.style.visibility = "hidden";
      mode = "";
      updateIdleMsg();
      setMessage(`Profile "${name}" not found.`, "/edit/" + encodeURIComponent(name), "Create it in the editor");
    }

    function clearWall() {
      for (let i = 0; i < wall.length; i++) {
        Player.detach(wall[i].video);
        if (wall[i].snap) wall[i].snap.destroy();
        if (wall[i].ind) wall[i].ind.destroy();
      }
      wall = [];
      canvasEl.innerHTML = "";
    }

    function buildWall() {
      clearWall();
      document.body.style.background = layout.background;
      document.documentElement.style.background = layout.background;
      canvasEl.style.width = layout.width + "px";
      canvasEl.style.height = layout.height + "px";
      canvasEl.style.background = layout.background;
      layout.tiles.forEach(function (t, i) {
        const el = document.createElement("div");
        el.className = "tile";
        el.style.left = t.x + "px";
        el.style.top = t.y + "px";
        el.style.width = t.w + "px";
        el.style.height = t.h + "px";
        el.style.zIndex = String(i + 1);
        el.style.background = layout.background;   // letterbox bars follow the profile background
        if (t.radius > 0) el.style.borderRadius = t.radius + "px";
        const video = makeVideo("fill");
        video.style.position = "absolute";
        video.style.background = layout.background;
        el.appendChild(video);
        // Still picture in the video's exact box (same crop/fit/zoom): shown at
        // once, faded out while frames flow, back when they stop.
        const info = t.camera ? cameraInfo(t.camera) : null;
        const entryRef = {};
        const snap = t.camera ? makeSnapshot(t.camera, !!(info && info.has_snapshot), {
          onChange: function () { if (entryRef.e && entryRef.e.onState) entryRef.e.onState.refresh(); },
        }) : null;
        if (snap) el.appendChild(snap.img);
        const status = document.createElement("div");
        status.className = "status";
        el.appendChild(status);
        const liveMode = t.camera ? liveModeFor(layout, t, query.live) : "off";
        let ind = null;
        if (liveMode !== "off") {
          ind = makeLiveIndicator(video);
          ind.setOptions(liveMode, liveCornerFor(layout, t));
          el.appendChild(ind.el);
          el.className += " li";
        }
        if (t.label) {
          const label = document.createElement("div");
          label.className = "label";
          label.textContent = camNames[t.camera] || t.camera || "";
          el.appendChild(label);
        }
        let stats = null;
        if (STATS) {
          stats = document.createElement("div");
          stats.className = "stats";
          el.appendChild(stats);
        }
        canvasEl.appendChild(el);
        const entry = { tile: t, el: el, video: video, status: status, stats: stats, snap: snap, ind: ind };
        entryRef.e = entry;
        wall.push(entry);
        placeTile(entry);
        const onShape = function () { placeTile(entry); learnShape(t.camera, video); };
        video.addEventListener("loadedmetadata", onShape);
        video.addEventListener("resize", onShape);
        if (!t.camera) status.textContent = "no camera selected";
      });
      if (idleFrame && idleSrc !== layout.idle_url && layout.idle_url) setIdleSrc(layout.idle_url);
      applyTransform();
      mode = "";  // force the next applyMode to re-attach
    }

    function stableCams(list) {
      return list.map(function (c) {
        return [c.id, c.name, c.kind, !!c.on_demand, c.width, c.height, c.battery];   // (stills load by themselves)
      });
    }

    // ---- picture shape: zoom / focal point / letterbox alignment per tile
    function cameraInfo(cam) {
      const list = config.cameras || [];
      for (let i = 0; i < list.length; i++) if (list[i].id === cam) return list[i];
      return null;
    }
    function shapeOf(cam, video) {
      if (video && video.videoWidth > 0 && video.videoHeight > 0) return video.videoWidth / video.videoHeight;
      const c = cameraInfo(cam);
      return c && c.width && c.height ? c.width / c.height : LayoutMath.DEFAULT_ASPECT;
    }
    function placeTile(w) {
      const t = w.tile;
      const r = LayoutMath.pictureRect(t.fit, t.w, t.h, shapeOf(t.camera, w.video), t.zoom, t.fx, t.fy);
      const st = w.video.style;
      st.left = r.x + "px"; st.top = r.y + "px"; st.width = r.w + "px"; st.height = r.h + "px";
      if (w.snap) {
        const ss = w.snap.img.style;
        ss.left = st.left; ss.top = st.top; ss.width = st.width; ss.height = st.height;
      }
    }
    // Tell the server a camera's real shape once per page when it is new.
    const learned = {};
    function learnShape(cam, video) {
      const vw = video.videoWidth, vh = video.videoHeight;
      if (!cam || !vw || !vh || DEMO || learned[cam] === vw + "x" + vh) return;
      learned[cam] = vw + "x" + vh;
      const c = cameraInfo(cam);
      if (c && c.width === vw && c.height === vh) return;
      if (c) { c.width = vw; c.height = vh; }
      fetch("/api/cameras/" + encodeURIComponent(cam) + "/aspect", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ width: vw, height: vh }),
      }).then(function () {}, function () {});
      updateHints();
    }

    // The returned handler re-renders with fresh camera info on .refresh()
    // (after /api/config was polled again).
    // ind: the tile's live indicator (or null). While it is on, it carries the
    // state and the still's age itself, so the old still badge is hidden (CSS
    // .li); a tile with no still keeps its centred line and the pill shows only the dot.
    function stateHandler(el, status, cam, snap, ind) {
      const label = camNames[cam] || cam;
      let last = null;
      const fn = function (state, detail) {
        last = [state, detail];
        const playing = state === "playing";
        if (snap) snap.setPlaying(playing);
        // With a still on screen the state is a small corner badge (plus the
        // picture's age when it is old) instead of a centred line.
        const still = !playing && !!snap && snap.shown();
        el.className = el.className.replace(/\s*\b(playing|still)\b/g, "") + (playing ? " playing" : "") +
          (still ? " still" : "");
        if (playing) {
          status.textContent = "";
          // LIVE once frames are seen; until then (or if they stop before the player
          // notices) just the grey dot: the video covers the still, so no picture age.
          if (ind) ind.update(true, "");
          return;
        }
        const info = cameraInfo(cam);
        const age = still && info ? stillAge(info.still_at) : "";
        const why = tileText(cam, state, detail) + (age ? " · " + age + " ago" : "");
        status.textContent = (still ? "" : label + " · ") + why;
        if (ind) ind.update(false, still ? why : "");
      };
      fn.refresh = function () { if (last) fn(last[0], last[1]); };
      fn.playing = function () { return !!last && last[0] === "playing"; };
      return fn;
    }

    // Tile status line (see camStateText in common.js).
    function tileText(cam, state, detail) {
      return camStateText(cameraInfo(cam), state, detail);
    }

    function eachHandler(fn) {
      for (let i = 0; i < wall.length; i++) if (wall[i].onState) fn(wall[i].onState);
      if (single && single.cam && single.onState) fn(single.onState);
    }

    function applyTransform() {
      if (!layout) return;
      const v = viewport();
      const tr = canvasTransform(layout.fit, layout.width, layout.height, v.w, v.h);
      canvasEl.style.webkitTransform = tr.css;
      canvasEl.style.transform = tr.css;
      scaleX = tr.sx;
      scaleY = tr.sy;
      sizeIndicators();
    }

    // The indicator lives inside the scaled canvas: its size is set in canvas
    // px so that it comes out at liveFontPx() on the real screen.
    function sizeIndicators() {
      const s = Math.min(scaleX, scaleY) || 1;
      for (let i = 0; i < wall.length; i++) {
        const w = wall[i];
        if (!w.ind) continue;
        const px = liveFontPx(Math.min(w.tile.w, w.tile.h) * s) / s;
        w.ind.setSize(px);
        // ?stats=1 numbers sit bottom-right too: lift them above the pill.
        if (w.stats) w.stats.style.bottom = w.ind.el.className.indexOf("c-bottom-right") >= 0 ? Math.round(6 + px * 2.4) + "px" : "";
      }
      if (single && single.ind) {
        const v = viewport();
        single.ind.setSize(liveFontPx(Math.min(v.w, v.h)));
      }
    }

    // -------------------------------------------------------- show modes
    function effectiveMode() {
      if (!layout) return "";
      let m = show;
      if (m === "default") m = layout.default;
      if (m === "idle" && !layout.idle_url) m = "cameras";
      if (m !== "idle" && m !== "cameras" && m.indexOf("camera:") !== 0) m = "cameras";
      return m;
    }

    function applyMode(force) {
      if (destroyed) return;
      const m = effectiveMode();
      if (!m) return;
      if (m === mode && !force) return;
      if (pausedForHidden && !pageVisible()) {
        mode = "";          // hidden: nothing to show; applied for real when visible again
        return;
      }
      mode = m;
      updateIdleMsg();
      if (m === "idle") {
        ensureIdleFrame();
        idleFrame.style.visibility = "visible";
        updateIdleMsg();
        // Keep the cameras briefly in case the switch is flipped back, then
        // stop them: stopAll sends an EMPTY hint, so the server's encoders
        // (and on-demand Ring streams) stop too.
        if (camerasRunning && !idleStopTimer) {
          idleStopTimer = setTimeout(function () {
            idleStopTimer = null;
            if (mode === "idle") stopCameras();
          }, 5000);
        }
        return;
      }
      clearTimeout(idleStopTimer);
      idleStopTimer = null;
      if (idleFrame) idleFrame.style.visibility = "hidden";
      if (m === "cameras") {
        canvasEl.style.visibility = "visible";
        for (let i = 0; i < wall.length; i++) {
          const w = wall[i];
          if (w.tile.camera) {
            w.onState = stateHandler(w.el, w.status, w.tile.camera, w.snap, w.ind);
            Player.attach(w.video, w.tile.camera, w.onState);
          }
        }
        hideSingle();
      } else {
        showSingle(m.slice(7));
        canvasEl.style.visibility = "hidden";
        for (let i = 0; i < wall.length; i++) Player.detach(wall[i].video);
      }
      camerasRunning = true;
      startStats();
      startHealth();
      startConfigPoll();
      updateHints();
    }

    function ensureIdleFrame() {
      if (idleFrame) {
        if (idleSrc !== layout.idle_url) setIdleSrc(layout.idle_url);
        return;
      }
      setIdleSrc(layout.idle_url);
    }

    // A new URL always gets a fresh iframe with its src set before it enters the page: an appended
    // blank frame fires "load" for about:blank, and a frame that showed an error page (refused to be
    // framed, unreachable) fires "load" again at once when its src changes, which would hide a hang.
    function setIdleSrc(url) {
      idleSrc = url;
      idleLoaded = false;
      idleTimedOut = false;
      clearTimeout(idleTimer);
      idleTimer = setTimeout(function () { idleTimedOut = true; updateIdleMsg(); }, 15000);
      const f = document.createElement("iframe");
      f.id = "idle";
      f.setAttribute("allow", "autoplay; fullscreen");
      f.setAttribute("frameborder", "0");
      f.setAttribute("scrolling", "no");
      f.onload = function () { if (f === idleFrame) { idleLoaded = true; updateIdleMsg(); } };
      f.src = url;
      const old = idleFrame;
      idleFrame = f;
      if (old && old.parentNode) {
        f.style.visibility = old.style.visibility;
        old.onload = null;
        old.parentNode.replaceChild(f, old);
      } else {
        host().appendChild(f);
      }
      updateIdleMsg();
    }

    function updateIdleMsg() {
      const show = mode === "idle" && !destroyed && (idleEmbeddable === false || (idleTimedOut && !idleLoaded));
      if (show && !idleMsgEl) {
        idleMsgEl = document.createElement("div");
        idleMsgEl.id = "idleMsg";
        idleMsgEl.textContent = "Idle page cannot be shown here";
        host().appendChild(idleMsgEl);
      }
      if (idleMsgEl) idleMsgEl.style.display = show ? "block" : "none";
    }

    function showSingle(cam) {
      if (!single) {
        const el = document.createElement("div");
        el.id = "single";
        const video = makeVideo("contain");
        const status = document.createElement("div");
        status.className = "status";
        el.appendChild(video);
        el.appendChild(status);
        let stats = null;
        if (STATS) {
          stats = document.createElement("div");
          stats.className = "stats";
          el.appendChild(stats);
        }
        host().appendChild(el);
        single = { el: el, video: video, status: status, stats: stats, cam: null, ind: null };
      }
      single.el.style.display = "block";
      if (layout) single.el.style.background = layout.background;
      // Full-screen camera: the profile's indicator setting (no tile, no label).
      const liveMode = layout ? liveModeFor(layout, null, query.live) : "off";
      if (liveMode === "off" && single.ind) { single.ind.destroy(); single.ind = null; single.cam = null; }
      if (liveMode !== "off" && !single.ind) {
        single.ind = makeLiveIndicator(single.video);
        single.el.insertBefore(single.ind.el, single.stats || null);
        single.cam = null;   // re-attach below so the new indicator gets the state
      }
      if (single.ind) {
        single.ind.setOptions(liveMode, liveCornerFor(layout, null));
        const v = viewport(), px = liveFontPx(Math.min(v.w, v.h));
        single.ind.setSize(px);
        if (single.stats) single.stats.style.bottom = liveCornerFor(layout, null) === "bottom-right" ? Math.round(6 + px * 2.4) + "px" : "";
      } else if (single.stats) single.stats.style.bottom = "";
      if (single.cam !== cam) {
        single.cam = cam;
        single.el.className = single.ind ? "li" : "";
        if (single.snap) { single.snap.destroy(); single.el.removeChild(single.snap.img); }
        const info = cameraInfo(cam);
        single.snap = makeSnapshot(cam, !!(info && info.has_snapshot), {
          onChange: function () { if (single && single.onState) single.onState.refresh(); },
        });
        single.el.insertBefore(single.snap.img, single.status);
        single.onState = stateHandler(single.el, single.status, cam, single.snap, single.ind);
        Player.attach(single.video, cam, single.onState);
      }
    }

    function hideSingle() {
      if (!single) return;
      single.el.style.display = "none";
      if (single.cam) Player.detach(single.video);
      single.cam = null;
      if (single.snap) single.snap.setPlaying(true);
    }

    function stopCameras() {
      Player.stopAll();
      camerasRunning = false;
      if (single) {
        single.cam = null;
        if (single.snap) single.snap.setPlaying(true);
      }
      for (let i = 0; i < wall.length; i++) {
        if (wall[i].snap) { wall[i].snap.setPlaying(true); wall[i].snap.suspend(); }
        if (wall[i].ind) wall[i].ind.update(false, "idle");
      }
      if (single && single.snap) single.snap.suspend();
      if (single && single.ind) single.ind.update(false, "idle");
      stopStats();
      stopHealth();
      clearInterval(cfgTimer);
      cfgTimer = null;
    }

    // Device-pixel size of every camera on screen; largest wins per camera.
    function updateHints() {
      const map = {};
      const dpr = window.devicePixelRatio || 1;
      const put = function (cam, w, h, fit) {
        w = Math.round(w); h = Math.round(h);
        if (!(w > 0 && h > 0)) return;   // never send zero-size tiles
        const cur = map[cam];
        if (!cur || w * h > cur.w * cur.h) map[cam] = { w: w, h: h, fit: fit };
      };
      if (mode === "cameras") {
        for (let i = 0; i < wall.length; i++) {
          const t = wall[i].tile;
          if (!t.camera || !(t.w > 0 && t.h > 0)) continue;
          const c = cameraInfo(t.camera);
          const hs = LayoutMath.hintSize(t, shapeOf(t.camera, wall[i].video), scaleX, scaleY, dpr,
            c && c.width, c && c.height);
          put(t.camera, hs.w, hs.h, t.fit || "letterbox");
          if (wall[i].snap) wall[i].snap.setWidth(hs.w);
        }
      } else if (mode.indexOf("camera:") === 0 && single) {
        const v = viewport();
        put(single.cam, v.w * dpr, v.h * dpr, "letterbox");
        if (single.snap) single.snap.setWidth(v.w * dpr);
      }
      Player.setTiles(map);
    }

    // -------------------------------------------------------- stats overlay
    function startStats() {
      if (!STATS || statsTimer) return;
      statsTimer = setInterval(function () {
        Player.getStats().then(function (all) {
          const fill = function (el, cam) {
            if (!el) return;
            const s = all[cam];
            el.textContent = s ? `${s.width}x${s.height} ${s.fps}fps ${s.kbps}kbps` : "";
          };
          for (let i = 0; i < wall.length; i++) fill(wall[i].stats, wall[i].tile.camera);
          if (single) fill(single.stats, single.cam);
        }, function () {});
      }, 2000);
    }

    function stopStats() {
      clearInterval(statsTimer);
      statsTimer = null;
    }

    // -------------------------------------------------------- camera states
    // /api/config carries each camera's state, stage ("waking camera") and
    // last error. Poll it while some tile is not playing, so the status line
    // says why (and "waking" for slow Ring cameras).
    function startConfigPoll() {
      if (DEMO || cfgTimer) return;
      cfgTimer = setInterval(function () {
        if (destroyed || !camerasRunning || !pageVisible()) return;
        let waiting = false;
        eachHandler(function (h) { if (!h.playing()) waiting = true; });
        if (!waiting) return;
        api("config").then(function (cfg) {
          if (destroyed || !cfg || !Array.isArray(cfg.cameras)) return;
          const changed = JSON.stringify(stableCams(cfg.cameras)) !== JSON.stringify(stableCams(config.cameras || []));
          if (changed) return reload();       // cameras or names changed: the normal path
          config.cameras = cfg.cameras;
          if (Player.updateCameras) Player.updateCameras(cfg.cameras);
          eachHandler(function (h) { h.refresh(); });
        }, function () {});
      }, CONFIG_EVERY);
    }

    // -------------------------------------------------------- page visibility
    function pageVisible() {
      return document.visibilityState !== "hidden" && document.hidden !== true;
    }

    function onVisibility() {
      if (destroyed) return;
      if (!pageVisible()) {
        if (!hiddenTimer && camerasRunning) {
          hiddenTimer = setTimeout(function () {
            hiddenTimer = null;
            if (destroyed || pageVisible() || !camerasRunning) return;
            sendHealth();          // a last report says "hidden"
            pausedForHidden = true;
            stopCameras();         // empty hint: the server may stop on-demand cameras
          }, HIDDEN_STOP_MS);
        }
        return;
      }
      clearTimeout(hiddenTimer);
      hiddenTimer = null;
      if (pausedForHidden) {
        pausedForHidden = false;
        applyMode(true);
      } else if (healthTimer) startRaf();
    }
    document.addEventListener("visibilitychange", onVisibility);

    // -------------------------------------------------------- health report
    // Small playback report every HEALTH_EVERY ms for the admin Health page.
    // Only for ?stats=1 pages and registered screens (/device); errors ignored.
    function healthWanted() {
      return !DEMO && (STATS || opts.via === "device") && !!Player.healthStats && !!Player.peer && !!window.fetch;
    }
    function startHealth() {
      if (healthTimer || !healthWanted()) return;
      healthTimer = setInterval(sendHealth, HEALTH_EVERY);
      startRaf();
    }
    function stopHealth() {
      clearInterval(healthTimer);
      healthTimer = null;
      stopRaf();
    }
    function rafLoop(t) {
      rafId = null;
      if (!healthTimer || !pageVisible()) { rafLast = 0; return; }
      if (rafLast) {
        const gap = t - rafLast;
        if (gap > 50) longFrames++;
        if (gap > maxGap) maxGap = gap;
      }
      rafLast = t;
      rafId = window.requestAnimationFrame(rafLoop);
    }
    function startRaf() {
      if (rafId !== null || !window.requestAnimationFrame) return;
      rafLast = 0;
      rafId = window.requestAnimationFrame(rafLoop);
    }
    function stopRaf() {
      if (rafId !== null && window.cancelAnimationFrame) window.cancelAnimationFrame(rafId);
      rafId = null;
      rafLast = 0;
    }
    function sendHealth() {
      if (destroyed || !healthWanted()) return;
      const peer = Player.peer();
      if (!peer) return;
      Player.healthStats().then(function (tiles) {
        const nav = window.navigator || {};
        const body = {
          peer: peer, display: name, device: opts.device || null,
          ua: String(nav.userAgent || "").slice(0, 300), visible: pageVisible(),
          mem_gb: typeof nav.deviceMemory === "number" ? nav.deviceMemory : null,
          cores: typeof nav.hardwareConcurrency === "number" ? nav.hardwareConcurrency : null,
          long_frames: longFrames, max_frame_gap_ms: maxGap ? Math.round(maxGap) : null,
          tiles: tiles || [],
        };
        longFrames = 0;
        maxGap = 0;
        return fetch("/api/health/screen", { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body) });
      }).then(function () {}, function () {});
    }

    // -------------------------------------------------------- popups
    function renderPopups() {
      const json = JSON.stringify(popups);
      if (json === popupsJson) return;
      popupsJson = json;
      if (!popupLayer) {
        popupLayer = document.createElement("div");
        popupLayer.id = "popups";
        host().appendChild(popupLayer);
      }
      CamIcons.renderPopups(popupLayer, popups);
    }

    // -------------------------------------------------------- size report
    function report() {
      if (!opts.report) return;
      clearTimeout(reportTimer);
      reportTimer = setTimeout(function () {
        fetch("/api/displays/" + encodeURIComponent(name) + "/device", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ w: window.innerWidth, h: window.innerHeight, rotation: rotation,
            dpr: window.devicePixelRatio || 1, ua: navigator.userAgent }),
        }).then(function () {}, function () {});
      }, 1000);
    }

    // -------------------------------------------------------- events
    function connectEvents() {
      clearTimeout(esRetry);
      esRetry = null;
      if (es) { es.onmessage = es.onerror = es.onopen = null; es.close(); }
      if (destroyed || !window.EventSource) return;
      // A /device page gets its audio on the device stream (via=device);
      // permanent-link viewers get the profile's audio here.
      const src = new EventSource("/api/displays/" + encodeURIComponent(name) + "/events" +
        (opts.via ? "?via=" + encodeURIComponent(opts.via) : ""));
      if (opts.onAudio) {
        src.addEventListener("audio", function (e) {
          let cmd = null;
          try { cmd = JSON.parse(e.data); } catch (err) { return; }
          opts.onAudio(cmd);
        });
      }
      es = src;
      esOpened = Date.now();
      let fresh = true;
      src.onopen = function () { fresh = true; };
      src.onmessage = function (e) {
        let d;
        try { d = JSON.parse(e.data); } catch (err) { return; }
        const reconnected = fresh;
        fresh = false;
        const first = rev === null;
        const revChanged = !first && d.layout_rev !== rev;
        rev = d.layout_rev;
        show = typeof d.show === "string" ? d.show : "default";
        popups = Array.isArray(d.popups) ? d.popups : [];
        renderPopups();
        idleEmbeddable = d.idle_embeddable === true || d.idle_embeddable === false ? d.idle_embeddable : null;
        updateIdleMsg();
        // On every reconnect after the first, and on layout changes, re-fetch
        // the layout (the server may have restarted). Unchanged layouts are
        // not rebuilt.
        if (revChanged || (reconnected && !first) || (first && loadSeq === 0)) {
          reload();
          if (reconnected) report();
        } else applyMode();
      };
      src.onerror = function () {
        // CLOSED means the browser gave up (e.g. a non-200 answer); retry ourselves.
        if (src.readyState === 2 && es === src) esRetry = setTimeout(connectEvents, 3000);
      };
    }

    // A half-open connection never errors; recycle the stream every 10 minutes.
    const recycle = setInterval(function () {
      if (Date.now() - esOpened > 10 * 60 * 1000) connectEvents();
    }, 60 * 1000);

    function onResize() {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(function () { applyTransform(); updateHints(); }, 200);
      report();
    }
    window.addEventListener("resize", onResize);
    function relayout() { applyTransform(); updateHints(); report(); }
    relayouts.push(relayout);

    function destroy() {
      destroyed = true;
      loadSeq++;
      clearTimeout(loadRetry); clearTimeout(idleStopTimer); clearTimeout(esRetry);
      clearTimeout(resizeTimer); clearTimeout(reportTimer); clearTimeout(idleTimer);
      clearInterval(recycle);
      clearTimeout(hiddenTimer);
      clearInterval(cfgTimer);
      document.removeEventListener("visibilitychange", onVisibility);
      stopStats();
      stopHealth();
      window.removeEventListener("resize", onResize);
      if (relayouts.indexOf(relayout) >= 0) relayouts.splice(relayouts.indexOf(relayout), 1);
      if (es) { es.onmessage = es.onerror = es.onopen = null; es.close(); es = null; }
      clearWall();
      Player.stopAll();
      if (single && single.snap) single.snap.destroy();
      if (single && single.ind) single.ind.destroy();
      [single && single.el, idleFrame, popupLayer, idleMsgEl].forEach(function (el) {
        if (el && el.parentNode) el.parentNode.removeChild(el);
      });
      single = idleFrame = popupLayer = idleMsgEl = null;
      setMessage("");
    }

    // -------------------------------------------------------- start
    if (!name) {
      setMessage("No profile in the URL.", "/admin", "Open the admin panel");
      return { destroy: destroy };
    }
    reload();
    connectEvents();
    report();
    return { destroy: destroy };
  }

  function makeVideo(fit) {
    const v = document.createElement("video");
    v.muted = true;
    v.autoplay = true;
    v.playsInline = true;
    v.controls = false;
    v.setAttribute("muted", "");
    v.setAttribute("autoplay", "");
    v.setAttribute("playsinline", "");
    v.setAttribute("webkit-playsinline", "");
    v.setAttribute("disablepictureinpicture", "");
    v.setAttribute("disableremoteplayback", "");
    v.style.objectFit = fit;
    return v;
  }

  return { create: create, makeVideo: makeVideo, query: query, setRotation: setRotation, viewport: viewport };
})();
