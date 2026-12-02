// Audio on wall screens, driven by "audio" events on the screen's stream and
// reporting back to /api/audio/players/<id>/report.
// Plays through the static <audio id="camwallAudio"> in the page's HTML
// (Fully Kiosk's "Autoplay Audio" only applies to such an element), never
// new Audio(). Browsers that block sound get a small speaker icon: one tap
// anywhere unlocks sound and plays a pending item if it is under 10 s old.
// Reports go out only on state changes (start, pause, resume, seek, end),
// with position, duration and position_at. Camera video stays muted.
// ES2017 only (old Android WebViews): no ?. / ??.
"use strict";
var CamAudio = (function () {
  let pid = null;
  let el = null;
  let unlocked = false;
  let pending = null;          // {cmd, at} play that was blocked
  let seq = 0;
  let icon = null;
  let quiet = false;           // ignore media events we cause ourselves
  let current = null;          // {url, title, loop, volume}
  let saved = null;            // item interrupted by an announcement: {url, title, loop, volume, time}
  let announcing = false;
  let silentUrl = null;

  function silentWav() {
    if (silentUrl) return silentUrl;
    const n = 800, rate = 8000;
    const bytes = [];
    const str = function (s) { for (let i = 0; i < s.length; i++) bytes.push(s.charCodeAt(i)); };
    const u32 = function (v) { bytes.push(v & 255, (v >> 8) & 255, (v >> 16) & 255, (v >> 24) & 255); };
    const u16 = function (v) { bytes.push(v & 255, (v >> 8) & 255); };
    str("RIFF"); u32(36 + n); str("WAVE"); str("fmt "); u32(16); u16(1); u16(1); u32(rate); u32(rate); u16(1); u16(8);
    str("data"); u32(n);
    for (let i = 0; i < n; i++) bytes.push(128);
    let bin = "";
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    silentUrl = "data:audio/wav;base64," + btoa(bin);
    return silentUrl;
  }

  function report(state, extra) {
    if (!pid) return;
    const playingReal = el && current && el.getAttribute("src") && el.getAttribute("src").indexOf("data:") !== 0;
    const body = { state: state, seq: seq, position_at: Date.now() / 1000,
      position: playingReal && isFinite(el.currentTime) ? el.currentTime : null,
      duration: playingReal && isFinite(el.duration) ? el.duration : null };
    if (current && (state === "playing" || state === "paused")) { body.url = current.url; body.title = current.title; }
    if (extra) for (const k in extra) body[k] = extra[k];
    try {
      fetch("/api/audio/players/" + encodeURIComponent(pid) + "/report", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      }).then(function () {}, function () {});
    } catch (e) { /* ignore */ }
  }

  function isReal() {
    const src = el.getAttribute("src") || "";
    return src && src.indexOf("data:") !== 0;
  }

  function ensure() {
    if (el) return el;
    el = document.getElementById("camwallAudio");
    if (!el) {  // pages without the static element (should not happen on screens)
      el = document.createElement("audio");
      el.id = "camwallAudio";
      document.body.appendChild(el);
    }
    el.preload = "auto";
    el.addEventListener("playing", function () { if (!quiet && isReal()) report("playing"); });
    el.addEventListener("pause", function () { if (!quiet && !el.ended && isReal()) report("paused"); });
    el.addEventListener("seeked", function () { if (!quiet && isReal()) report(el.paused ? "paused" : "playing"); });
    el.addEventListener("ended", function () {
      if (quiet || !isReal()) return;
      if (announcing && saved) return restore();
      announcing = false;
      current = null;
      report("idle", { ended: true });
    });
    el.addEventListener("error", function () {
      if (quiet || !isReal()) return;
      if (announcing && saved) return restore();
      announcing = false;
      current = null;
      report("idle", { ended: true, error: "cannot play this sound" });
    });
    return el;
  }

  // After an announcement: continue the interrupted item where it was.
  function restore() {
    const s = saved;
    saved = null;
    announcing = false;
    current = { url: s.url, title: s.title, loop: s.loop, volume: s.volume };
    quiet = true;
    el.loop = s.loop;
    el.volume = s.volume;
    el.src = s.url;
    const seekThenPlay = function () {
      el.removeEventListener("loadedmetadata", seekThenPlay);
      try { el.currentTime = s.time; } catch (e) { /* not seekable: start over */ }
      quiet = false;
      const p = el.play();
      if (p && p.catch) p.catch(function () { report("idle", { ended: true }); });
    };
    el.addEventListener("loadedmetadata", seekThenPlay);
    try { el.load(); } catch (e) { seekThenPlay(); }
  }

  function showIcon() {
    if (icon) return;
    icon = document.createElement("div");
    icon.className = "audio-unlock";
    icon.title = "Tap to enable sound";
    icon.innerHTML = '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" ' +
      'stroke-linecap="round" stroke-linejoin="round"><path d="M11 5L6 9H2v6h4l5 4z"/><path d="M23 9l-6 6M17 9l6 6"/></svg>';
    (document.getElementById("root") || document.body).appendChild(icon);
    document.addEventListener("touchstart", unlock, true);
    document.addEventListener("mousedown", unlock, true);
    document.addEventListener("keydown", unlock, true);
  }

  function hideIcon() {
    if (icon && icon.parentNode) icon.parentNode.removeChild(icon);
    icon = null;
    document.removeEventListener("touchstart", unlock, true);
    document.removeEventListener("mousedown", unlock, true);
    document.removeEventListener("keydown", unlock, true);
  }

  // Play a silent clip; resolves true if the browser lets this page make sound.
  function trySilent() {
    ensure();
    if (isReal() && !el.paused) return Promise.resolve(true);   // already making sound
    quiet = true;
    el.loop = false;
    el.src = silentWav();
    let p;
    try { p = el.play(); } catch (e) { p = null; }
    if (!p || !p.then) { quiet = false; return Promise.resolve(true); }
    return p.then(function () { quiet = false; return true; }, function () { quiet = false; return false; });
  }

  // Called inside a user gesture (tap anywhere).
  function unlock() {
    trySilent().then(function (ok) {
      if (!ok) return;
      unlocked = true;
      hideIcon();
      report("idle");
      if (pending && Date.now() - pending.at < 10000) handle(pending.cmd);
      pending = null;
    });
  }

  function clamp(v) { v = Number(v); return v >= 0 && v <= 1 ? v : 1; }

  function play(cmd) {
    if (cmd.announce && current && isReal() && !el.paused && !announcing) {
      saved = { url: current.url, title: current.title, loop: current.loop, volume: current.volume, time: el.currentTime || 0 };
      announcing = true;
    } else if (!cmd.announce) {
      saved = null;
      announcing = false;
    }
    current = { url: cmd.url, title: cmd.title || "", loop: !!cmd.loop && !cmd.announce, volume: clamp(cmd.volume) };
    quiet = true;
    el.pause();
    el.loop = current.loop;
    el.volume = current.volume;
    el.muted = !!cmd.muted;
    el.src = cmd.url;
    quiet = false;
    let p;
    try { p = el.play(); } catch (e) { p = null; }
    if (p && p.then) {
      p.then(function () { unlocked = true; }, function (err) {
        if (err && err.name === "NotAllowedError") {
          unlocked = false;
          pending = { cmd: cmd, at: Date.now() };
          showIcon();
          report("blocked");
        } else {
          current = null;
          report("idle", { ended: true, error: String((err && err.message) || err || "cannot play") });
        }
      });
    }
  }

  function handle(cmd) {
    if (!cmd || !cmd.cmd) return;
    ensure();
    if (cmd.seq) seq = cmd.seq;
    if (cmd.cmd === "play") {
      play(cmd);
    } else if (cmd.cmd === "stop") {
      pending = null;
      saved = null;
      announcing = false;
      current = null;
      quiet = true;
      el.pause();
      el.removeAttribute("src");
      try { el.load(); } catch (e) { /* ignore */ }
      quiet = false;
      report("idle", { ended: true });
    } else if (cmd.cmd === "pause") {
      el.pause();
    } else if (cmd.cmd === "resume") {
      if (isReal()) {
        const p = el.play();
        if (p && p.catch) p.catch(function () {});
      }
    } else if (cmd.cmd === "volume") {
      if (cmd.volume != null) { el.volume = clamp(cmd.volume); if (current) current.volume = el.volume; }
      if (cmd.muted != null) el.muted = !!cmd.muted;
    }
  }

  // Start (or switch) the player identity; report whether sound is allowed.
  function init(playerId) {
    if (pid === playerId) return;
    pid = playerId;
    trySilent().then(function (ok) {
      unlocked = ok;
      if (ok) { hideIcon(); report("idle"); } else { showIcon(); report("blocked"); }
    });
  }

  return { init: init, handle: handle, isUnlocked: function () { return unlocked; } };
})();
