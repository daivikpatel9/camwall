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
    tiles: [],           // {id, camera, x, y, w, h, fit, zoom, fx, fy, radius, label, large}
  };
}

// Fill in keys missing from layouts saved by older versions.
function normalizeLayout(saved) {
  const layout = Object.assign(newLayout(), saved || {});
  if (!Array.isArray(layout.tiles)) layout.tiles = [];
  if (layout.default !== "idle") layout.default = "cameras";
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
