// /device: this screen is a display. Registers with the server, then shows the
// profile bound to it (same viewer as /d/<name>), or a waiting page with a
// short code until one is bound. Rebinding takes effect live.
// Identity: server-issued id kept in a cookie (set by the server) AND
// localStorage; either restores the other. Every storage access is guarded.
// ES2017 only (runs on wall devices).
"use strict";
(function () {
  const KEY = "camwall_device";
  const waitEl = document.getElementById("waiting");
  let deviceId = null;
  let current = null;       // {id, code, name, display, w, h}
  let view = null, viewName = null;
  let es = null, helloTimer = null, resizeTimer = null, helloing = false;
  let remembers = true;

  function lsGet() {
    try { return window.localStorage.getItem(KEY); } catch (e) { return null; }
  }
  function lsSet(v) {
    try {
      window.localStorage.setItem(KEY, v);
      return window.localStorage.getItem(KEY) === v;
    } catch (e) { return false; }
  }
  function lsRemove() {
    try { window.localStorage.removeItem(KEY); } catch (e) { /* ignore */ }
  }
  function cookieHas(id) {
    try { return (document.cookie || "").indexOf(KEY + "=" + id) >= 0; } catch (e) { return false; }
  }

  function text(id, value) { document.getElementById(id).textContent = value; }

  function showWaiting(d, note) {
    waitEl.style.display = "";
    text("wCode", d ? d.code : "··");
    text("wName", d && d.name ? d.name : "");
    const v = CamView.viewport();
    text("wSize", v.w + " × " + v.h + (d && d.rotation ? " · rotated " + d.rotation + "°" : ""));
    text("wText", note || "Assign a profile to this screen from the admin panel.");
    text("wWarn", remembers ? "" :
      "This browser cannot remember its identity (storage is disabled). It will be recognised " +
      "again only if the server can match it; for a screen that must never change, use the " +
      "profile's permanent link /d/<name> as the start page instead.");
  }

  function apply(d) {
    current = d;
    CamView.setRotation(d.rotation || 0);  // live, no reload
    const want = d.display || null;
    if (want !== viewName) {
      if (view) { view.destroy(); view = null; }
      viewName = want;
      if (viewName) view = CamView.create(viewName, { report: false, via: "device", device: (d.name || d.id || null) });
    }
    if (viewName) waitEl.style.display = "none";
    else showWaiting(d);
  }

  async function hello() {
    clearTimeout(helloTimer);
    if (helloing) return;
    helloing = true;
    let d = null;
    try {
      const res = await fetch("/api/devices/hello", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          id: deviceId || lsGet(), w: window.innerWidth, h: window.innerHeight,
          dpr: window.devicePixelRatio || 1, ua: navigator.userAgent,
        }),
      });
      if (!res.ok) throw new Error("HTTP " + res.status);
      d = await res.json();
    } catch (e) {
      helloing = false;
      if (!viewName) showWaiting(current, "Connecting to the camwall server…");
      helloTimer = setTimeout(hello, 3000);
      return;
    }
    helloing = false;
    const newId = d.id !== deviceId;
    deviceId = d.id;
    const stored = lsSet(d.id);
    remembers = stored || cookieHas(d.id);
    apply(d);
    if (newId || !es) connectEvents();
  }

  function connectEvents() {
    if (es) { es.onmessage = es.onerror = null; es.close(); es = null; }
    if (!window.EventSource || !deviceId) return;
    const src = new EventSource("/api/devices/" + encodeURIComponent(deviceId) + "/events");
    // This screen is the audio player dev_<id>; commands come on this stream.
    CamAudio.init("dev_" + deviceId);
    src.addEventListener("audio", function (e) {
      let cmd = null;
      try { cmd = JSON.parse(e.data); } catch (err) { return; }
      CamAudio.handle(cmd);
    });
    es = src;
    src.onmessage = function (e) {
      let m;
      try { m = JSON.parse(e.data); } catch (err) { return; }
      if (!m.device) {
        // Forgotten in the admin panel: start over as a new device.
        src.close();
        if (es === src) es = null;
        deviceId = null;
        lsRemove();
        hello();
        return;
      }
      apply(m.device);
    };
    src.onerror = function () {
      // CLOSED: e.g. 404 because the device is unknown. Re-register.
      if (src.readyState === 2 && es === src) {
        es = null;
        helloTimer = setTimeout(hello, 3000);
      }
    };
  }

  window.addEventListener("resize", function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () {
      if (!viewName) showWaiting(current);
      hello();  // reports the new size
    }, 1000);
  });

  showWaiting(null, "Connecting to the camwall server…");
  hello();
})();
