// Shared helpers for the index, editor and viewer pages.
// Runs on old Android WebViews too: plain ES2017, no ?. / ?? / replaceAll etc.
"use strict";
const FIT_CSS = { stretch: "fill", letterbox: "contain", cut: "cover" };

// Throws an Error with .status set (0 = network failure) when the request fails.
async function api(path, options) {
  let res;
  try {
    res = await fetch("/api/" + path, Object.assign({ cache: "no-store" }, options));
  } catch (e) {
    const err = new Error("network error");
    err.status = 0;
    throw err;
  }
  if (res.status === 401 && document.body && /\badmin\b/.test(document.body.className)) {
    // Admin page whose login expired: go to the login page and come back.
    location.href = "/login?next=" + encodeURIComponent(location.pathname);
  }
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    const err = new Error(body.error || res.statusText || "HTTP " + res.status);
    err.status = res.status;
    throw err;
  }
  return res.json();
}

function displayNameFromPath() {
  return decodeURIComponent(location.pathname.split("/").filter(Boolean)[1] || "");
}

function newLayout() {
  return {
    width: 1280, height: 800, fit: "letterbox", background: "#000000",
    idle_url: "",        // page shown when idle, e.g. the Immich Kiosk address
    default: "cameras",  // "cameras" or "idle": shown when nothing switched the display
    gap: 0,              // spacing used by the editor's auto layouts
    live_indicator: "text",        // per-tile live badge: "off" | "dot" | "text" (dot + LIVE / reason)
    live_corner: "bottom-right",   // where it sits; the name label is top-left
    tiles: [],           // {id, camera, x, y, w, h, fit, zoom, fx, fy, radius, label, large, live_indicator?}
  };
}

const LIVE_MODES = ["off", "dot", "text"];
const LIVE_CORNERS = ["top-left", "top-right", "bottom-left", "bottom-right"];

// Fill in keys missing from layouts saved by older versions.
function normalizeLayout(saved) {
  const layout = Object.assign(newLayout(), saved || {});
  if (!Array.isArray(layout.tiles)) layout.tiles = [];
  if (layout.default !== "idle") layout.default = "cameras";
  if (LIVE_MODES.indexOf(layout.live_indicator) < 0) layout.live_indicator = "text";
  if (LIVE_CORNERS.indexOf(layout.live_corner) < 0) layout.live_corner = "bottom-right";
  // Only web pages in the idle iframe (never javascript: or data: URLs).
  if (typeof layout.idle_url !== "string" || !/^https?:\/\//i.test(layout.idle_url.trim())) layout.idle_url = "";
  return layout;
}

// Still picture of a camera, so a tile is never blank: loaded at once (before
// the video connects), faded out over the live video when frames flow and
// faded back in when they stop. The caller gives it the same box as the
// video, so crop, fit and zoom match exactly. Refreshed every 30 s while it
// is shown and every 2 min while the video plays (so it is recent when the
// video stops), only while the page is visible; at about the tile's size
// (the server keeps a few fixed sizes). A new picture is decoded off-screen
// first, so the tile never flashes.
//   const s = makeSnapshot(camId, hasSnapshot, {onChange: fn});
//   tile.appendChild(s.img); s.setPlaying(bool); s.setWidth(devicePx);
//   s.shown() -> bool; s.suspend(); s.destroy();
const STILL_SIZES = [160, 240, 320, 480, 640, 960, 1280, 1920];
function stillWidth(px) {
  if (!(px > 0)) return 0;
  for (let i = 0; i < STILL_SIZES.length; i++) if (px <= STILL_SIZES[i]) return STILL_SIZES[i];
  return 0;   // larger: the original picture
}
function makeSnapshot(cam, hasSnapshot, opts) {
  opts = opts || {};
  const img = document.createElement("img");
  img.className = "snap";
  img.alt = "";
  img.setAttribute("draggable", "false");
  img.style.opacity = "0";
  let playing = false, alive = true, timer = null, loaded = false, width = 0, pending = null, started = false;
  const base = "/api/cameras/" + encodeURIComponent(cam) + "/snapshot?";
  function changed() { if (opts.onChange) { try { opts.onChange(); } catch (e) { /* ignore */ } } }
  function url() {
    const period = playing ? 120000 : 30000;
    return base + (width ? "w=" + width + "&" : "") + "b=" + Math.floor(Date.now() / period);
  }
  function load() {
    if (!alive || document.hidden) return;
    const u = url();
    if (u === img.getAttribute("src") || (pending && pending.u === u)) return;
    const pre = new Image();
    pending = { img: pre, u: u };
    pre.onload = function () {
      if (!alive || !pending || pending.img !== pre) return;
      pending = null;
      img.src = u;              // from the browser cache: no flash
      if (!loaded) { loaded = true; changed(); }
      if (!playing) img.style.opacity = "1";
    };
    pre.onerror = function () {   // no still yet (404) or the server is busy: keep the old one
      if (pending && pending.img === pre) pending = null;
    };
    pre.src = u;
  }
  function schedule() {
    clearInterval(timer);
    timer = setInterval(load, playing ? 120000 : 30000);
  }
  function start() {
    if (started || !alive) return;
    started = true;
    load();
    schedule();
  }
  // first load after the caller had a chance to say the tile's size
  setTimeout(start, 0);
  return {
    img: img,
    setPlaying: function (p) {
      p = !!p;
      const was = playing;
      playing = p;
      img.style.opacity = p || !loaded ? "0" : "1";
      if (!started) return;
      if (p !== was || !timer) {
        if (!p) load();          // the video stopped: freshen the picture now
        schedule();
      }
      if (p !== was) changed();
    },
    setWidth: function (px) {
      const w = stillWidth(px);
      if (w === width || (width === 0 && loaded && w === 0)) return;
      const bigger = width !== 0 && (w === 0 || w > width);
      width = w;
      if (started && (bigger || !loaded)) load();
    },
    shown: function () { return loaded && !playing; },
    suspend: function () { clearInterval(timer); timer = null; },
    destroy: function () {
      alive = false;
      clearInterval(timer);
      timer = null;
      pending = null;
      img.onload = img.onerror = null;
    },
  };
}

// "3 min" / "2 h" / "4 d" since a unix time (s), or "" when under 2 minutes.
function stillAge(at) {
  if (!(at > 0)) return "";
  const s = Date.now() / 1000 - at;
  if (s < 120) return "";
  if (s < 3600) return Math.round(s / 60) + " min";
  if (s < 172800) return Math.round(s / 3600) + " h";
  return Math.round(s / 86400) + " d";
}

// Short words for a camera tile that is not playing: the server's reason when
// the camera is in error, "waking" while an on-demand (Ring) camera starts, else
// the player's own state. info: the camera from /api/config (or null).
function camStateText(info, state, detail) {
  const short = function (s, n) {
    s = String(s || "");
    return s.length > n ? s.slice(0, n - 1) + "…" : s;
  };
  if (info && info.state === "error" && info.error) return short(info.error, 40);
  if (info && info.on_demand) {
    if (state === "connecting" || state === "stalled" || state === "waiting") {
      if (info.state === "waking") return info.battery === true ? "waking camera…" : "waking…";
      if (info.state === "starting") {
        if (info.stage && info.stage !== "live") return short(info.stage, 30) + "…";
        if (info.battery === true) return "waking camera…";
      }
    }
    // Not running until someone looks: that is normal, so a calm word instead of an error.
    const calm = { waiting: "standby", connecting: "starting", stalled: "starting", error: "standby" };
    return calm[state] || detail || state;
  }
  const texts = { waiting: "offline", connecting: "connecting", stalled: "reconnecting", error: "no connection" };
  return texts[state] || detail || state;
}

// Which live indicator a tile gets: the tile's own setting, else the profile's;
// a ?live=0|1|dot|text URL value wins over both ("1" = on, as text unless the
// tile/profile asked for the dot only).
function liveModeFor(layout, tile, override) {
  let m = tile && LIVE_MODES.indexOf(tile.live_indicator) >= 0 ? tile.live_indicator : layout.live_indicator;
  if (LIVE_MODES.indexOf(m) < 0) m = "text";
  if (override === "0" || override === "off") return "off";
  if (override === "dot" || override === "text") return override;
  if (override === "1" && m === "off") return "text";
  return m;
}
// The corner, moved off the name label (top-left) when the tile shows one.
function liveCornerFor(layout, tile) {
  const c = LIVE_CORNERS.indexOf(layout.live_corner) >= 0 ? layout.live_corner : "bottom-right";
  return c === "top-left" && tile && tile.label ? "top-right" : c;
}

// Live indicator of one tile: a small translucent pill with a dot, "LIVE" while
// the <video> really shows new frames, else a grey dot and a short reason.
// "Live" is frame progress, not the connection: requestVideoFrameCallback where
// the browser has it, else webkitDecodedFrameCount / getVideoPlaybackQuality,
// else currentTime moving; a frame within LIVE_FRESH_MS counts. Flips between
// live and not live only once the new value held for LIVE_SETTLE_MS (no flicker).
//   const ind = makeLiveIndicator(video); tile.appendChild(ind.el);
//   ind.setOptions(mode, corner); ind.setSize(fontPx);
//   ind.update(mayBeLive, reasonText);   // mayBeLive: playing and no still over the video
//   ind.destroy();
const LIVE_FRESH_MS = 2000, LIVE_SETTLE_MS = 1000, LIVE_POLL_MS = 400;
function makeLiveIndicator(video) {
  const el = document.createElement("div");
  const dot = document.createElement("span");
  const txt = document.createElement("span");
  dot.className = "live-dot";
  txt.className = "live-text";
  el.appendChild(dot);
  el.appendChild(txt);
  let mode = "text", corner = "bottom-right", allowed = false, reason = "";
  let shown = false, pending = null, pendingSince = 0, lastFrame = 0, lastCount = -1, lastTime = -1;
  let rvfc = null, alive = true, lastHtml = null;
  const hasRvfc = typeof video.requestVideoFrameCallback === "function";
  function onFrame() {
    if (!alive) return;
    lastFrame = Date.now();
    rvfc = video.requestVideoFrameCallback(onFrame);
  }
  if (hasRvfc) rvfc = video.requestVideoFrameCallback(onFrame);
  function frameCount() {
    if (typeof video.webkitDecodedFrameCount === "number") return video.webkitDecodedFrameCount;
    if (typeof video.getVideoPlaybackQuality === "function") {
      try { return video.getVideoPlaybackQuality().totalVideoFrames; } catch (e) { /* ignore */ }
    }
    return -1;
  }
  function render() {
    const text = mode === "text" ? (shown ? "LIVE" : reason) : "";
    const cls = "live c-" + corner + (shown ? " on" : "") + (mode === "off" ? " off" : "") + (text ? "" : " bare");
    const key = cls + "|" + text;
    if (key === lastHtml) return;
    lastHtml = key;
    el.className = cls;
    txt.textContent = text;
    el.title = shown ? "Live" : "Not live" + (reason ? ": " + reason : "");
  }
  function poll() {
    if (!alive) return;
    const now = Date.now();
    if (!hasRvfc) {
      const n = frameCount();
      if (n >= 0) {
        if (lastCount >= 0 && n > lastCount) lastFrame = now;
        lastCount = n;
      } else {
        const t = video.currentTime || 0;
        if (lastTime >= 0 && t > lastTime) lastFrame = now;
        lastTime = t;
      }
    }
    const live = allowed && !video.paused && video.readyState >= 2 && now - lastFrame < LIVE_FRESH_MS;
    if (live === shown) { pending = null; return; }
    if (pending !== live) { pending = live; pendingSince = now; return; }
    if (now - pendingSince >= LIVE_SETTLE_MS) {
      shown = live;
      pending = null;
      render();
    }
  }
  const timer = setInterval(poll, LIVE_POLL_MS);
  render();
  return {
    el: el,
    setOptions: function (m, c) {
      mode = LIVE_MODES.indexOf(m) >= 0 ? m : "text";
      corner = LIVE_CORNERS.indexOf(c) >= 0 ? c : "bottom-right";
      render();
    },
    // font size in the tile's own CSS px (the pill's padding and offsets follow it)
    setSize: function (px) { el.style.fontSize = Math.round(px * 10) / 10 + "px"; },
    update: function (mayBeLive, why) {
      allowed = !!mayBeLive;
      reason = why || "";
      render();
      poll();
    },
    live: function () { return shown; },
    destroy: function () {
      alive = false;
      clearInterval(timer);
      if (hasRvfc && rvfc !== null && typeof video.cancelVideoFrameCallback === "function") {
        try { video.cancelVideoFrameCallback(rvfc); } catch (e) { /* ignore */ }
      }
      if (el.parentNode) el.parentNode.removeChild(el);
    },
  };
}
// On-screen text size (CSS px) for a tile whose shorter side is `side` screen px:
// 10 px on small tiles, growing gently to 12 px on large ones.
function liveFontPx(side) {
  return Math.max(10, Math.min(12, 9.5 + (side > 0 ? side : 0) / 400));
}

// Screen rotation in degrees clockwise: exactly "0", "90", "180" or "270"
// (number or string); anything else is 0.
function parseRotation(v) {
  const s = String(v == null ? "" : v).trim();
  return s === "90" || s === "180" || s === "270" ? Number(s) : 0;
}

// How a display's design canvas (w x h) maps into the real viewport (vw x vh).
// Returns the CSS transform plus the effective scale used for picking stream quality.
function canvasTransform(fit, w, h, vw, vh) {
  let sx = vw / w, sy = vh / h;
  if (fit === "letterbox") sx = sy = Math.min(sx, sy);
  else if (fit === "cut") sx = sy = Math.max(sx, sy);
  const tx = (vw - w * sx) / 2, ty = (vh - h * sy) / 2;
  return { css: `translate(${tx}px, ${ty}px) scale(${sx}, ${sy})`, sx, sy };
}
