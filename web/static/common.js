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

// Still picture of a camera shown while its video is not playing (waiting,
// starting, stalled). Refreshed every 30 s while visible and right away when
// the tile stops playing; hidden as soon as frames flow.
//   const s = makeSnapshot(camId, hasSnapshot); tile.appendChild(s.img);
//   s.setPlaying(bool); s.destroy();
function makeSnapshot(cam, hasSnapshot) {
  const img = document.createElement("img");
  img.className = "snap";
  img.alt = "";
  img.setAttribute("draggable", "false");
  img.style.visibility = "hidden";
  let playing = true, alive = true, timer = null;
  img.onload = function () { if (alive && !playing) img.style.visibility = "visible"; };
  img.onerror = function () { img.style.visibility = "hidden"; };
  function load() {
    if (!alive || playing || !hasSnapshot || document.hidden) return;
    img.src = "/api/cameras/" + encodeURIComponent(cam) + "/snapshot?t=" + Date.now();
  }
  return {
    img: img,
    setPlaying: function (p) {
      p = !!p;
      if (p === playing) return;
      playing = p;
      clearInterval(timer);
      timer = null;
      if (p) img.style.visibility = "hidden";
      else if (hasSnapshot) { load(); timer = setInterval(load, 30000); }
    },
    destroy: function () {
      alive = false;
      clearInterval(timer);
      timer = null;
      img.onload = img.onerror = null;
    },
  };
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
