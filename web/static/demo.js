// Demo player: same API as CamPlayer, but every camera plays a locally drawn
// 16:9 test pattern (canvas.captureStream), so layouts and fit modes can be
// checked with no cameras or streamer. Used by the viewer (?demo=1) and as
// the editor preview fallback. ES2017 only (runs on wall devices).
"use strict";
var CamDemo = (function () {
  const sources = {};   // cam -> {stream, timer}
  const tiles = [];     // {video, cam}
  let names = {};

  let shapes = {};       // cam -> aspect (width / height)

  function source(cam) {
    if (sources[cam]) return sources[cam];
    const a = shapes[cam] || 16 / 9;
    const W = a >= 1 ? 640 : Math.round(360 * a), H = a >= 1 ? Math.round(640 / a) : 360;
    const c = document.createElement("canvas");
    c.width = W; c.height = H;
    const ctx = c.getContext("2d");
    let hue = 0;
    for (let i = 0; i < cam.length; i++) hue = (hue * 31 + cam.charCodeAt(i)) % 360;
    const t0 = Date.now();
    const label = a > 1.7 && a < 1.8 ? "16:9" : a.toFixed(2) + ":1";
    const draw = function () {
      const t = (Date.now() - t0) / 1000;
      ctx.fillStyle = `hsl(${hue}, 35%, 22%)`;
      ctx.fillRect(0, 0, W, H);
      ctx.fillStyle = `hsl(${hue}, 45%, 35%)`;
      for (let x = -80; x < W + 80; x += 80) ctx.fillRect((x + t * 40) % (W + 80) - 40, 0, 40, H);
      ctx.fillStyle = "rgba(255,255,255,.8)";
      ctx.beginPath();
      ctx.arc(W / 2 + Math.cos(t) * W * 0.34, H / 2 + Math.sin(t * 1.3) * H * 0.33, 18, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = "#fff";
      ctx.lineWidth = 6;
      ctx.strokeRect(3, 3, W - 6, H - 6);          // frame edge, to check fit modes
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(W / 2, 0); ctx.lineTo(W / 2, H); ctx.moveTo(0, H / 2); ctx.lineTo(W, H / 2);
      ctx.stroke();
      ctx.fillStyle = "#fff";
      ctx.font = "bold " + Math.round(Math.min(W, H) / 9) + "px sans-serif";
      ctx.textAlign = "center";
      ctx.fillText(names[cam] || cam, W / 2, H / 2 - 15);
      ctx.font = Math.round(Math.min(W, H) / 18) + "px sans-serif";
      ctx.fillText("demo " + label + " · " + new Date().toLocaleTimeString(), W / 2, H / 2 + 35);
    };
    draw();
    const s = { stream: c.captureStream ? c.captureStream(15) : null, timer: setInterval(draw, 66), w: W, h: H };
    sources[cam] = s;
    return s;
  }

  function detach(video) {
    for (let i = tiles.length - 1; i >= 0; i--) {
      if (tiles[i].video === video) tiles.splice(i, 1);
    }
    try { video.srcObject = null; } catch (e) { /* ignore */ }
  }

  return {
    init: function () {},
    setNames: function (map) { names = map || {}; },
    // cameras: [{id, width, height}] from /api/config; demo pictures take their shape.
    setShapes: function (cameras) {
      shapes = {};
      (cameras || []).forEach(function (c) { if (c.width && c.height) shapes[c.id] = c.width / c.height; });
    },
    connected: function () { return true; },
    attach: function (video, cam, onState) {
      detach(video);
      const s = source(cam);
      tiles.push({ video: video, cam: cam });
      if (!s.stream) { if (onState) onState("error", "no captureStream"); return; }
      video.muted = true;
      video.srcObject = s.stream;
      const p = video.play();
      if (p && p.catch) p.catch(function () {});
      if (onState) onState("playing");
    },
    detach: detach,
    setTiles: function () {},
    stopAll: function () {
      while (tiles.length) detach(tiles[0].video);
      Object.keys(sources).forEach(function (cam) {
        clearInterval(sources[cam].timer);
        if (sources[cam].stream) sources[cam].stream.getTracks().forEach(function (tr) { tr.stop(); });
        delete sources[cam];
      });
    },
    getStats: function () {
      const out = {};
      tiles.forEach(function (t) {
        const s = sources[t.cam];   // the demo stream's real size (its picture shape)
        out[t.cam] = { width: s ? s.w : 0, height: s ? s.h : 0, fps: 15, kbps: 0 };
      });
      return Promise.resolve(out);
    },
  };
})();
