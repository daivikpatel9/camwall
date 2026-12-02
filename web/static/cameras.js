// Cameras page: every camera (Reolink/RTSP and Ring), their state and errors,
// the Ring panel and the per-Ring-camera options dialog.
topbar("cameras");
const camsEl = document.getElementById("cams");
const ringMqtt = document.getElementById("ringMqtt");
const ringDirect = document.getElementById("ringDirect");
const KINDS = { rtsp: "Reolink / RTSP", "ring-mqtt": "Ring via ring-mqtt", ring: "Ring direct" };
const STATE_TEXT = { idle: "idle", starting: "starting", waking: "waking", live: "live", error: "error", stopped: "stopped" };
let lastCams = "";
let camList = [];            // last /api/config cameras
let ringStep = "login";      // login | 2fa
let ringError = "";
let ringBusy = false;        // a request is in flight or the user is typing
let lastRing = "";

// POST (or GET) JSON; returns the body even for 4xx/5xx ({error} shapes), never throws.
async function callJson(path, body, method) {
  try {
    const res = await fetch("/api/" + path, { method: method || "POST", cache: "no-store",
      headers: { "Content-Type": "application/json" }, body: method === "GET" ? undefined : JSON.stringify(body || {}) });
    if (res.status === 401) location.href = "/login?next=" + encodeURIComponent(location.pathname);
    const j = await res.json().catch(() => ({}));
    if (!res.ok && !j.error) j.error = `failed (HTTP ${res.status})`;
    return j;
  } catch { return { error: "camwall not reachable" }; }
}
const getJson = (path) => callJson(path, null, "GET");

// The streamer already sends actionable text; this only softens raw messages it did not translate.
function friendlyError(msg) {
  const m = String(msg || "");
  if (/\b401\b|unauthori[sz]ed/i.test(m) && !/password/i.test(m)) return m + " (wrong username or password?)";
  if (/connection refused/i.test(m)) return m + " (wrong port, or the camera's RTSP service is off)";
  if (/timed? ?out|no route|unreachable/i.test(m) && !/\(/.test(m)) return m + " (camera offline or wrong address?)";
  return m;
}

// ------------------------------------------------------------ cameras
const cardCache = new Map();   // camera id -> {key, node}: only changed cards are rebuilt
async function refreshCams() {
  let cfg, ov;
  try {
    [cfg, ov] = await Promise.all([api("config"), api("overview")]);
  } catch (e) {
    if (!camsEl.dataset.loaded) {
      camsEl.replaceChildren(el("div", { class: "empty" }, el("h3", null, "Cannot load the cameras"),
        el("p", { class: "hint" }, errText(e) + " The page keeps trying.")));
    }
    return;
  }
  try { sessionStorage.setItem("swr:cams", JSON.stringify([cfg, ov])); } catch { /* storage off */ }
  renderCams(cfg, ov);
}

function renderCams(cfg, ov) {
  camList = cfg.cameras;
  const usedBy = {};
  for (const p of ov.dashboards) {
    for (const t of p.thumb.tiles) if (t.camera) (usedBy[t.camera] = usedBy[t.camera] || new Set()).add(p.name);
  }
  const bucket = Math.floor(Date.now() / 30000);   // snapshots refresh every 30 s
  const json = JSON.stringify([cfg.cameras, [...Object.entries(usedBy)].map(([k, v]) => [k, [...v]]), bucket,
    typeof settingsCams !== "undefined" ? settingsCams.length : 0]);
  if (json === lastCams) return;
  lastCams = json;
  camsEl.dataset.loaded = "1";
  if (!cfg.cameras.length) {
    cardCache.clear();
    camsEl.replaceChildren(el("div", { class: "empty" }, el("h3", null, "No cameras yet"),
      el("p", { class: "hint" }, "Add a Reolink or other RTSP camera above, or connect Ring below.")));
    return;
  }
  window.allCameraIds = cfg.cameras.map((c) => c.id);
  const seen = new Set();
  let prev = null;
  for (const c of cfg.cameras) {
    const profiles = usedBy[c.id] ? [...usedBy[c.id]] : [];
    const own = typeof settingsCams !== "undefined" ? settingsCams.find((x) => x.id === c.id) : null;
    const key = JSON.stringify([c, profiles, c.still_at ? 0 : bucket, own || null]);
    let ent = cardCache.get(c.id);
    if (!ent || ent.key !== key) {
      const node = camCard(c, profiles, bucket);
      if (ent) {
        // keep the already-decoded picture: no reload, no flash
        const oldImg = ent.node.querySelector(".cam-thumb img"), newImg = node.querySelector(".cam-thumb img");
        if (oldImg && newImg && oldImg.src === newImg.src) newImg.replaceWith(oldImg);
        if (ent.node.contains(document.activeElement)) {
          const label = document.activeElement.textContent;
          requestAnimationFrame(() => [...node.querySelectorAll("button")].find((b) => b.textContent === label)?.focus());
        }
        ent.node.replaceWith(node);
      }
      ent = { key, node };
      cardCache.set(c.id, ent);
    }
    const want = prev ? prev.nextSibling : camsEl.firstChild;
    if (want !== ent.node) camsEl.insertBefore(ent.node, want);
    prev = ent.node;
    seen.add(c.id);
  }
  for (const ch of [...camsEl.children]) if (!seen.has(ch.dataset.cam)) ch.remove();
  for (const id of [...cardCache.keys()]) if (!seen.has(id)) cardCache.delete(id);
  if (opts.cam) {
    const fresh = cfg.cameras.find((c) => c.id === opts.cam.id);
    if (fresh) opts.cam = fresh;
  }
}

function shapeText(c) {
  if (!c.width || !c.height) return "shape not yet known";
  const r = c.width / c.height;
  const named = [[16 / 9, "16:9"], [4 / 3, "4:3"], [3 / 4, "3:4"], [9 / 16, "9:16"], [1, "1:1"], [16 / 10, "16:10"]]
    .find(([v]) => Math.abs(v - r) < 0.02);
  return `${c.width} × ${c.height}` + (named ? ` (${named[1]})` : "");
}

const STILL_SOURCE_NAMES = { live: "from live video", http: "camera snapshot", ring: "Ring (stored)",
  "ring-request": "Ring snapshot", "ring-mqtt": "ring-mqtt", saved: "saved", camera: "still" };

const isRing = (c) => c.kind === "ring" || c.kind === "ring-mqtt";

function camCard(c, profiles, bucket) {
  const thumb = el("div", { class: "cam-thumb" });
  const r = c.width && c.height ? c.width / c.height : 16 / 9;
  thumb.style.aspectRatio = String(Math.max(0.5, Math.min(2.4, r)));
  if (c.has_snapshot || c.still_at) {
    // versioned by the still's time: the browser re-fetches only when there is a new picture
    const v = c.still_at ? Math.round(c.still_at) : bucket;
    const img = el("img", { alt: "", loading: "lazy", decoding: "async",
      src: `/api/cameras/${encodeURIComponent(c.id)}/snapshot?w=480&v=${v}` });
    img.onload = () => img.classList.add("loaded");          // fades in once; cached pictures show at once
    if (img.complete && img.naturalWidth) img.classList.add("loaded");
    img.onerror = () => { img.remove(); thumb.classList.add("none"); };
    thumb.append(img);
    if (c.still_at) {
      const age = stillAge(c.still_at);
      // same grey "not live" dot as the wall's live indicator: this card shows a still, never video
      thumb.append(el("span", { class: "still-tag", title: "Not live: a still picture. Where it came from" },
        el("span", { class: "live-dot" }),
        (STILL_SOURCE_NAMES[c.still_source] || c.still_source || "still") + (age ? ` · ${age} ago` : "")));
    }
  } else thumb.classList.add("none");
  const state = c.state || "";
  const dotCls = state === "live" ? "dot on" : state === "error" ? "dot bad" : state === "starting" || state === "waking" ? "dot warn" : "dot";
  const rg = c.ring || {};
  let errBox = null;
  if (state === "error" || c.error) {
    errBox = el("div", { class: "cam-error" },
      el("span", null, friendlyError(c.error) || "failed (no reason reported)"),
      c.retry_in != null && state === "error" ? el("span", { class: "faint" }, ` · retrying in ${c.retry_in} s`) : null,
      c.failures > 1 ? el("span", { class: "faint" }, ` · ${c.failures} failures`) : null);
  }
  const busy = (state === "starting" || state === "waking") && c.stage
    ? el("div", { class: "meta cam-stage" }, c.stage + "…") : null;
  const ringBtns = isRing(c) ? el("button", { title: "Test, statistics, device info and settings", onclick: () => openOptions(c) }, "Options") : null;
  const action = (what, okText) => () => withBusy(null, () => callJson(`cameras/${encodeURIComponent(c.id)}/${what}`),
    { done: okText }).then(() => { lastCams = ""; setTimeout(refreshCams, 600); });
  const retry = state === "error" ? el("button", { class: "primary", onclick: (e) => withBusy(e.currentTarget,
    () => callJson(`cameras/${encodeURIComponent(c.id)}/retry`), { done: `Retrying ${c.name} now…` })
    .then(() => { lastCams = ""; setTimeout(refreshCams, 600); }) }, "Retry now") : null;
  const more = moreButton(() => [
    { label: "Retry now", onclick: action("retry", `Retrying ${c.name} now…`) },
    state === "live" || state === "starting" || state === "waking" ? { label: "Stop the stream", onclick: action("stop", `${c.name} stopped.`) } : null,
    isRing(c) ? { label: "Wake and show live", onclick: action("wake", `Waking ${c.name}…`) } : null,
    isRing(c) ? { label: "Options, stats and test…", onclick: () => openOptions(c) } : null,
    { label: "Copy camera id", onclick: () => copyText(c.id).then(() => toast(`Copied “${c.id}”.`, "ok")) },
  ], `More for ${c.name}`);
  const own = typeof cameraActions === "function" ? cameraActions(c, profiles) : null;
  return el("div", { class: "cam" + (state === "error" ? " failed" : ""), "data-cam": c.id }, thumb,
    el("div", { class: "body" },
      el("div", { class: "title" }, el("span", { class: dotCls, title: state || "state unknown" }),
        el("strong", null, c.name), el("span", { class: "faint" }, c.id), el("span", { class: "spacer" }), more),
      el("div", { class: "meta" },
        el("span", null, KINDS[c.kind] || c.kind || "camera"),
        c.on_demand ? el("span", { title: "Streams only while a screen shows it" }, "on demand") : null,
        rg.always_on ? el("span", { title: "Streams all the time" }, "always on") : null,
        state ? el("span", { class: "state-badge " + state }, STATE_TEXT[state] || state) : null,
        c.battery === true ? el("span", { title: "Battery powered: keep viewing short" },
          "🔋 battery" + (rg.battery_level != null ? ` ${rg.battery_level}%` : "")) : null),
      errBox, busy,
      rg.fallback ? el("div", { class: "meta faint" }, rg.fallback) : null,
      el("div", { class: "meta" }, shapeText(c) + (c.fps ? ` · ${c.fps} fps` : "")),
      el("div", { class: "meta" }, profiles.length ? "Used in " + profiles.join(", ") : "Not used in any profile"),
      (retry || ringBtns) ? el("div", { class: "row", style: "margin-top:6px" }, retry, ringBtns) : null,
      own));
}

// ------------------------------------------------------------ Ring
async function refreshRing(force) {
  if (ringBusy && !force) return;
  if (!force && ringDirect.contains(document.activeElement)) return;  // the user is typing
  let st;
  try {
    const res = await fetch("/api/ring/status", { cache: "no-store" });
    st = await res.json();
    if (!res.ok) st = { unreachable: true };
  } catch { st = { unreachable: true }; }
  const json = JSON.stringify([st, ringStep, ringError]);
  if (json === lastRing && !force) return;
  lastRing = json;
  renderRing(st);
}

function renderRing(st) {
  ringDirect.innerHTML = "";
  if (st.unreachable) { ringMqtt.textContent = "The streaming service is not answering, so the Ring status is unknown. It usually restarts within seconds."; return; }
  if (st.available === false) { ringMqtt.textContent = "This streamer version has no Ring support."; return; }
  const m = st.mqtt || {};
  const n = m.cameras || 0;
  // (el() skips null children; replaceChildren() would print "null")
  ringMqtt.replaceChildren(el("span", null, el("span", { class: "dot" + (m.connected ? " on" : m.enabled ? " warn" : "") }), " ",
    !m.enabled ? "ring-mqtt discovery is off."
      : m.connected ? `ring-mqtt connected · ${n} camera${n === 1 ? "" : "s"} discovered`
        : "ring-mqtt enabled but not connected to the MQTT broker.",
    m.error ? el("span", { class: "faint" }, " (" + m.error + ")") : null,
    m.enabled && m.connected && !n ? el("span", { class: "hint", style: "display:block;margin-top:4px" },
      "No cameras yet: restart the ring-mqtt add-on once so it republishes its cameras, and make sure its " +
      "RTSP port 8554 is mapped and reachable from camwall.") : null));

  const d = st.direct || {};
  if (!d.enabled) {
    ringDirect.append(el("p", { class: "hint" }, "Camwall's own Ring sign-in is off. To use it, switch on " +
      "“Built-in Ring sign-in” above and press “Save Ring settings”; the sign-in form then appears here."));
    return;
  }
  if (d.logged_in) {
    ringStep = "login";
    ringDirect.append(el("div", { class: "row" }, el("span", { class: "dot on" }),
      `Signed in to Ring · ${d.cameras || 0} camera${d.cameras === 1 ? "" : "s"}`, el("span", { class: "grow" }),
      el("button", { class: "ghost danger", onclick: logout }, "Sign out")));
    if (d.error) ringDirect.append(el("p", { class: "error" }, d.error));
    return;
  }
  if (d.needs_2fa) ringStep = "2fa";
  const err = el("p", { class: "error" }, ringError || d.error || "");
  const note = el("p", { class: "hint ring-note" },
    "Your password is sent to Ring once to sign in and is not stored. Camwall then keeps a token that grants access " +
    "to your Ring account (cameras and recordings). Sign out here deletes that token; to revoke it at Ring, remove " +
    "it in the Ring app > Control Center > Authorized Client Devices.");
  let form;
  if (ringStep === "2fa") {
    const code = el("input", { type: "text", inputMode: "numeric", autocomplete: "one-time-code", placeholder: "123456",
      maxLength: 12, required: true, "aria-label": "Verification code" });
    form = el("form", { class: "ring-form" },
      el("p", { class: "hint" }, "Ring sent a verification code (text message or app). Enter it to finish signing in."),
      el("div", { class: "row" }, code, el("button", { class: "primary" }, "Verify"),
        el("button", { type: "button", class: "ghost", onclick: () => { ringStep = "login"; ringError = ""; refreshRing(true); } }, "Start over")));
    form.onsubmit = (e) => { e.preventDefault(); ringAction("2fa", { code: code.value.trim() }, form); };
    ringDirect.append(form, err);
    code.focus();
  } else {
    const email = el("input", { type: "email", autocomplete: "off", placeholder: "Ring email", required: true, "aria-label": "Ring email" });
    const pw = el("input", { type: "password", autocomplete: "off", placeholder: "Ring password", required: true, "aria-label": "Ring password" });
    form = el("form", { class: "ring-form" },
      el("div", { class: "row" }, email, pw, el("button", { class: "primary" }, "Sign in to Ring")));
    form.onsubmit = (e) => {
      e.preventDefault();
      const body = { email: email.value.trim(), password: pw.value };
      pw.value = "";
      ringAction("login", body, form);
    };
    ringDirect.append(form, note, err);
  }
}

async function ringAction(action, body, form) {
  ringBusy = true;
  ringError = "";
  for (const x of form.querySelectorAll("input, button")) x.disabled = true;
  const btn = form.querySelector("button.primary");
  const steps = action === "2fa" ? ["Verifying the code…", "Waiting for Ring…"]
    : ["Connecting to Ring…", "Signing in…", "Still waiting for Ring (can take a minute)…"];
  let si = 0;
  if (btn) btn.textContent = steps[0];
  const stepTimer = setInterval(() => { if (btn && si < steps.length - 1) btn.textContent = steps[++si]; }, 2500);
  let res = {};
  try {
    const r = await fetch("/api/ring/" + action, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body), cache: "no-store" });
    res = await r.json().catch(() => ({}));
    if (!r.ok && !res.error) res.error = "Ring " + action + " failed (" + r.status + ")";
  } catch { res = { error: "Camwall is not reachable; nothing was sent to Ring." }; }
  clearInterval(stepTimer);
  body = null;
  if (res.ok) toast(action === "2fa" ? "Code accepted: signed in to Ring." : "Signed in to Ring.", "ok");
  else if (res.needs_2fa) toast("Ring sent a verification code: enter it below.", "info");
  if (res.needs_2fa) ringStep = "2fa";
  else if (res.ok) ringStep = "login";
  ringError = res.error || "";
  ringBusy = false;
  refreshRing(true);
  refreshCams();
}

async function logout() {
  if (!await askUser("Sign out of Ring? This deletes camwall's saved Ring token and the Ring direct cameras disappear. " +
    "To revoke it at Ring as well, remove it in the Ring app > Control Center > Authorized Client Devices.", { danger: true, ok: "Sign out" })) return;
  const r = await callJson("ring/logout");
  if (r.error) toastError(r); else toast("Signed out of Ring.", "ok");
  refreshRing(true);
  refreshCams();
}

// ------------------------------------------------------------ Ring camera options dialog
const dlg = document.getElementById("camOpts");
const opts = { cam: null, tab: "actions", timer: null, testTimer: null };
const dash = (v) => (v === null || v === undefined || v === "" || Number.isNaN(v) ? "—" : v);
const num = (v, d = 0, unit = "") => (v === null || v === undefined || !isFinite(v) ? "—" : (+v).toFixed(d) + unit);
const secs = (s) => {
  if (s == null || !isFinite(s)) return "—";
  s = Math.round(s);
  return s < 120 ? s + " s" : s < 7200 ? Math.round(s / 60) + " min" : (s / 3600).toFixed(1) + " h";
};

// Tiny SVG line chart of numbers (nulls are gaps).
function sparkline(values, w = 160, h = 28, cls = "") {
  const vals = (values || []).map((v) => (v == null || !isFinite(v) ? null : +v));
  const ok = vals.filter((v) => v !== null);
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  svg.setAttribute("class", "spark " + cls);
  svg.setAttribute("width", w); svg.setAttribute("height", h);
  if (ok.length < 2) return svg;
  const max = Math.max(...ok) || 1, min = Math.min(0, ...ok);
  let d = "", pen = false;
  vals.forEach((v, i) => {
    if (v === null) { pen = false; return; }
    const x = (i / (vals.length - 1)) * (w - 2) + 1, y = h - 1 - ((v - min) / (max - min || 1)) * (h - 2);
    d += (pen ? "L" : "M") + x.toFixed(1) + " " + y.toFixed(1);
    pen = true;
  });
  const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
  p.setAttribute("d", d);
  svg.append(p);
  const t = document.createElementNS("http://www.w3.org/2000/svg", "title");
  t.textContent = `max ${max.toFixed(1)}`;
  svg.append(t);
  return svg;
}

function kv(rows) {
  const dl = el("dl", { class: "kv" });
  for (const [k, v] of rows) {
    if (v === undefined) continue;
    dl.append(el("dt", null, k), el("dd", null, v instanceof Node ? v : String(dash(v))));
  }
  return dl;
}

function openOptions(c) {
  opts.cam = c;
  opts.tab = "actions";
  renderOptions();
  if (!dlg.open) dlg.showModal();
}
dlg.addEventListener("close", () => { clearInterval(opts.timer); clearTimeout(opts.testTimer); opts.timer = opts.testTimer = null; opts.cam = null; });
dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });   // click on the backdrop

function renderOptions() {
  const c = opts.cam;
  clearInterval(opts.timer); opts.timer = null;
  const tabs = [["actions", "Test & actions"], ["stats", "Live stats"], ["device", "Device"], ["settings", "Settings"]];
  const body = el("div", { class: "dlg-body" });
  dlg.replaceChildren(
    el("div", { class: "section-head dlg-head" }, el("h3", null, c.name), el("span", { class: "faint" }, KINDS[c.kind] || c.kind),
      el("span", { class: "spacer" }), el("button", { class: "ghost", onclick: () => dlg.close(), "aria-label": "Close" }, "✕")),
    el("div", { class: "tabs" }, ...tabs.map(([k, t]) => el("button", { type: "button", class: opts.tab === k ? "on" : "",
      onclick: () => { opts.tab = k; renderOptions(); } }, t))),
    body);
  ({ actions: tabActions, stats: tabStats, device: tabDevice, settings: tabSettings })[opts.tab](body, c);
}

const camPath = (c, what) => `cameras/${encodeURIComponent(c.id)}/${what}`;

function tabActions(body, c) {
  const msg = el("p", { class: "probe" });
  const stages = el("ol", { class: "stages" });
  const act = (label, what, after, confirmText) => el("button", { onclick: async (e) => {
    if (confirmText && !await askUser(confirmText)) return;
    e.target.disabled = true;
    msg.className = "probe"; msg.textContent = label + "…";
    const r = await callJson(camPath(c, what));
    e.target.disabled = false;
    if (r.error) {
      msg.className = "probe bad";
      msg.textContent = r.error + (r.retry_in ? ` (possible again in ${secs(r.retry_in)})` : "");
    } else {
      msg.className = "probe ok";
      msg.textContent = after(r);
      lastCams = ""; setTimeout(refreshCams, 800);
    }
  } }, label);
  const test = el("button", { class: "primary", onclick: async () => {
    test.disabled = true;
    stages.replaceChildren(el("li", { class: "faint" }, "Starting the test…"));
    const r = await callJson(camPath(c, "test"));
    if (r.error) { test.disabled = false; stages.replaceChildren(el("li", { class: "bad" }, r.error)); return; }
    pollTest(c, stages, () => { test.disabled = false; });
  } }, "Test live view");
  body.append(
    el("p", { class: "hint" }, "Test live view starts a one-off session and reports every step. " +
      (c.battery ? "This wakes the battery camera." : "")),
    el("div", { class: "row" }, test,
      act("Test snapshot", "snapshot", () => { lastCams = ""; return "New snapshot requested; the picture updates shortly."; }),
      act("Wake now", "wake", (r) => `Waking; the camera stays on for ${r.seconds || 60} s.`,
        c.battery ? "Wake this battery camera? Each wake costs battery." : null),
      act("Retry", "retry", () => "Restarting this camera."),
      act("Stop", "stop", () => "Stopped.")),
    msg, stages);
  getJson(camPath(c, "test")).then((t) => {     // show the last result, or follow a running test
    if (opts.cam !== c || opts.tab !== "actions" || !t || t.error) return;
    if (t.running) { test.disabled = true; pollTest(c, stages, () => { test.disabled = false; }); }
    else if (t.stages && t.stages.length) renderStages(stages, t);
  });
}

function renderStages(box, t) {
  const mark = (ok) => (ok === true ? "✓" : ok === false ? "✗" : "…");
  box.replaceChildren(...(t.stages || []).map((s) => el("li", { class: s.ok === true ? "ok" : s.ok === false ? "bad" : "" },
    el("span", { class: "mark" }, mark(s.ok)), " ", el("strong", null, s.name),
    s.ms != null ? el("span", { class: "faint" }, ` ${s.ms} ms`) : null,
    s.detail ? el("div", { class: "faint stage-detail" }, s.detail) : null)));
  const res = t.result;
  if (res && !t.running) {
    box.append(el("li", { class: res.ok ? "ok" : "bad" }, el("strong", null, res.ok
      ? `Works: ${(res.codec || "").toUpperCase()} ${dash(res.width)} × ${dash(res.height)}${res.fps ? ` at ${num(res.fps, 1)} fps` : ""}`
      : "Failed: " + (res.error || "no reason"))));
  }
}

function pollTest(c, box, done) {
  clearTimeout(opts.testTimer);
  const tick = async () => {
    if (opts.cam !== c) return;
    const t = await getJson(camPath(c, "test"));
    if (opts.cam !== c) return;
    if (t.error) { box.replaceChildren(el("li", { class: "bad" }, t.error)); done(); return; }
    if (opts.tab === "actions") renderStages(box, t);
    if (t.running) opts.testTimer = setTimeout(tick, 1000);
    else { done(); lastCams = ""; refreshCams(); }
  };
  opts.testTimer = setTimeout(tick, 600);
}

function tabStats(body, c) {
  const box = el("div", null, el("p", { class: "faint" }, "Loading…"));
  body.append(box);
  const load = async () => {
    const s = await getJson(camPath(c, "stats"));
    if (opts.cam !== c || opts.tab !== "stats") return;
    if (s.error) { box.replaceChildren(el("p", { class: "error" }, s.error)); return; }
    const rg = (opts.cam && opts.cam.ring) || {};
    const h = s.history || {};
    const viewers = (s.viewers || []).map((v) => `${v.peer}: ${num(v.cap_kbps, 0)} kbit/s cap, ${dash(v.level)}` +
      (v.estimated_kbps != null ? `, est. ${num(v.estimated_kbps, 0)} kbit/s` : "") +
      (v.encoder ? `, ${v.encoder}${v.hardware === false ? " (software)" : ""}` : "") +
      (v.encode_fps != null ? ` @ ${num(v.encode_fps, 1)} fps` : ""));
    box.replaceChildren(
      kv([
        ["State", (s.state || "—") + (s.stage ? ` · ${s.stage}` : "")],
        ["Source", KINDS[s.kind] || s.kind],
        ["Setting", rg.source ? `source ${rg.source}${rg.always_on ? ", always on" : ", on demand"}` : undefined],
        ["Codec", s.codec ? s.codec.toUpperCase() : null],
        ["Resolution", s.width ? `${s.width} × ${s.height}` : null],
        ["Frame rate", `${num(s.fps_in, 1)} fps measured / ${num(s.fps_nominal, 1)} nominal`],
        ["Incoming", num(s.kbps_in, 0, " kbit/s")],
        ["Last frame", s.last_frame_age_s != null ? secs(s.last_frame_age_s) + " ago" : "—"],
        ["Largest gap", num(s.max_gap_ms, 0, " ms")],
        ["Stalls (10 min)", s.stalls],
        ["Key frames every", num(s.keyframe_interval_s, 1, " s")],
        ["Session age", secs(s.session_age_s) + (s.renew_in_s != null ? ` (renews in ${secs(s.renew_in_s)})` : "")],
        ["Wake time", s.wake_s != null ? num(s.wake_s, 1, " s") : undefined],
        ["Uptime", secs(s.uptime_s)],
        ["Failures", `${s.failures || 0} now, ${s.restarts || 0} restarts`],
        ["Last error", s.error ? friendlyError(s.error) + (s.last_error_at ? ` (${ago(s.last_error_at)})` : "") : null],
        ["ICE", s.ice ? `local ${dash(s.ice.local)}, remote ${dash(s.ice.remote)}, ${dash(s.ice.state)}` : undefined],
        ["RTP", s.rtp ? `${s.rtp.lost || 0} lost, ${s.rtp.late || 0} late, jitter ${num(s.rtp.jitter_ms, 1, " ms")}` : undefined],
        ["Queue drops", s.queue_drops],
        ["Decode errors", s.decode_errors],
        ["Viewers", viewers.length ? el("div", null, ...viewers.map((v) => el("div", null, v))) : "none"],
      ]),
      el("div", { class: "row spark-row" }, el("span", { class: "faint" }, "fps"), sparkline(h.fps),
        el("span", { class: "faint" }, "kbit/s"), sparkline(h.kbps)));
  };
  load();
  opts.timer = setInterval(load, 3000);
}

const INFO_LABELS = [
  ["model", "Model"], ["kind", "Kind"], ["firmware", "Firmware"], ["location", "Location"],
  ["battery_level", "Battery", (v) => v + " %"], ["battery_level2", "Second battery", (v) => v + " %"],
  ["power", "Power source"], ["charging", "Charging", (v) => (v ? "yes" : "no")],
  ["wifi_name", "Wi-Fi network"], ["wifi_rssi", "Wi-Fi signal", (v) => v + " dBm"], ["wifi_health", "Wi-Fi health"],
  ["last_motion_at", "Last motion", (v) => ago(v)], ["last_ding_at", "Last ding", (v) => ago(v)],
  ["subscribed", "Ring subscription", (v) => (v ? "yes" : "no (no recordings or event snapshots)")],
  ["motion_detection", "Motion detection", (v) => (v ? "on" : "off")],
  ["has_light", "Light", (v) => (v ? "yes" : "no")], ["has_siren", "Siren", (v) => (v ? "yes" : "no")],
  ["volume", "Volume"],
];

function tabDevice(body, c) {
  const box = el("div", null, el("p", { class: "faint" }, "Loading…"));
  const msg = el("p", { class: "probe" });
  const load = async () => {
    box.replaceChildren(el("p", { class: "faint" }, "Loading…"));
    const d = await getJson(camPath(c, "device"));
    if (opts.cam !== c || opts.tab !== "device") return;
    if (d.error) { box.replaceChildren(el("p", { class: "error" }, d.error)); return; }
    const info = d.info || {};
    const rows = INFO_LABELS.filter(([k]) => info[k] !== null && info[k] !== undefined)
      .map(([k, label, f]) => [label, f ? f(info[k]) : info[k]]);
    const known = new Set(INFO_LABELS.map((x) => x[0]));
    for (const [k, v] of Object.entries(info)) {
      if (!known.has(k) && v !== null && v !== undefined && typeof v !== "object") rows.push([k.replace(/_/g, " "), v]);
    }
    const ctl = d.controls || {};
    const controls = [];
    const toggle = (what, label, on, ask) => el("button", { onclick: async (e) => {
      if (ask && !await askUser(ask, { danger: true, ok: "Sound the siren" })) return;
      e.target.disabled = true;
      const r = await callJson(camPath(c, "control"), { what, on });
      e.target.disabled = false;
      msg.className = r.error ? "probe bad" : "probe ok";
      msg.textContent = r.error || `${label}: done.`;
      if (!r.error) setTimeout(load, 1500);
    } }, label);
    if (ctl.light != null) controls.push(toggle("light", ctl.light ? "Light off" : "Light on", !ctl.light));
    if (ctl.siren != null) controls.push(toggle("siren", ctl.siren ? "Siren off" : "Siren on", !ctl.siren,
      ctl.siren ? null : `Sound the siren on "${c.name}" now? It is loud and real.`));
    if (ctl.motion_detection != null) controls.push(toggle("motion_detection",
      ctl.motion_detection ? "Turn motion detection off" : "Turn motion detection on", !ctl.motion_detection,
      ctl.motion_detection ? "Turn off motion detection on this camera? Ring stops recording motion events until you turn it on again." : null));
    box.replaceChildren(rows.length ? kv(rows) : el("p", { class: "hint" }, "Ring reports nothing more for this camera."),
      d.updated_at ? el("p", { class: "hint" }, "Updated " + ago(d.updated_at) + " (cached to respect Ring's limits).") : null,
      controls.length ? el("div", { class: "notice quiet" }, el("strong", null, "Controls act on the real camera. "),
        el("div", { class: "row" }, ...controls)) : null);
  };
  body.append(el("div", { class: "row" }, el("button", { onclick: load }, "Refresh")), box, msg);
  load();
}

function tabSettings(body, c) {
  if (typeof ringSettings === "undefined" || !ringSettings) {
    body.append(el("p", { class: "hint" }, "Settings not loaded (are you signed in?)."));
    return;
  }
  const own = Object.assign({ name: "", always_on: false, source: "auto", snapshot_seconds: null,
    wake_min_gap_seconds: null, max_live_seconds_per_hour: null }, (ringSettings.cameras || {})[c.id] || {});
  const shown = !(ringSettings.exclude || []).includes(c.id);
  const f = (id, label, input, hint) => el("div", { class: "field" }, el("label", { for: id }, label), input,
    hint ? el("p", { class: "hint" }, hint) : null);
  const name = el("input", { type: "text", id: "rcName", maxLength: 60, value: own.name || "", placeholder: c.name, "data-path": "cam.name" });
  const mode = el("select", { id: "rcMode", "data-path": "cam.always_on" },
    el("option", { value: "0" }, "On demand (only while a screen shows it)"), el("option", { value: "1" }, "Always on"));
  mode.value = own.always_on ? "1" : "0";
  const warn = el("div", { class: "notice" }, "Always on keeps a live session open around the clock. " +
    (c.battery ? "This is a BATTERY camera: always on drains it within hours to days, and Ring may throttle or block live view."
      : "Ring may still end sessions every ~10 minutes; camwall reconnects."));
  const syncWarn = () => { warn.hidden = mode.value !== "1"; };
  mode.onchange = syncWarn; syncWarn();
  const src = el("select", { id: "rcSource", "data-path": "cam.source" },
    el("option", { value: "auto" }, "Automatic (preferred source, with fallback)"),
    el("option", { value: "direct" }, "Built-in sign-in (direct)"), el("option", { value: "mqtt" }, "ring-mqtt"));
  src.value = own.source || "auto";
  const numIn = (id, v, path, ph) => el("input", { type: "number", id, min: 0, value: v ?? "", placeholder: ph, "data-path": path });
  const snap = numIn("rcSnap", own.snapshot_seconds, "cam.snapshot_seconds", "global");
  const gap = numIn("rcGap", own.wake_min_gap_seconds, "cam.wake_min_gap_seconds", "global");
  const maxLive = numIn("rcMaxLive", own.max_live_seconds_per_hour, "cam.max_live_seconds_per_hour", "global");
  const show = el("input", { type: "checkbox", checked: shown });
  const msg = el("span", { class: "hint" });
  const form = el("div", { class: "cam-settings" },
    (c.ring && c.ring.fallback) ? el("p", { class: "hint" }, c.ring.fallback) : null,
    el("div", { class: "form-grid" },
      f("rcName", "Display name", name, "Empty = the name from Ring."),
      f("rcMode", "Streaming", mode),
      f("rcSource", "Source", src, (c.ring && c.ring.sources) ? "Found via: " + c.ring.sources.map((s) => (s === "ring" ? "direct" : s)).join(", ") : null),
      f("rcSnap", "Snapshot interval (s)", snap, "Empty = global setting; 0 = off; at least 30."),
      c.battery ? f("rcGap", "Minimum gap between wakes (s)", gap, "Empty = global setting.") : null,
      c.battery ? f("rcMaxLive", "Max live seconds per hour", maxLive, "Empty = global; 0 = unlimited.") : null),
    warn,
    el("label", { class: "switch" }, show, el("span", null, "Show this camera",
      el("small", null, "Unticked: hidden everywhere (no snapshots, no live view)."))),
    el("div", { class: "row" }, el("button", { class: "primary", onclick: async () => {
      const intOrNull = (x) => (x.value === "" ? null : Math.round(+x.value));
      const entry = { name: name.value.trim(), always_on: mode.value === "1", source: src.value,
        snapshot_seconds: intOrNull(snap), wake_min_gap_seconds: intOrNull(gap), max_live_seconds_per_hour: intOrNull(maxLive) };
      const ring = Object.assign({}, ringSettings);
      ring.cameras = Object.assign({}, ring.cameras || {});
      const isDefault = !entry.name && !entry.always_on && entry.source === "auto" && entry.snapshot_seconds == null &&
        entry.wake_min_gap_seconds == null && entry.max_live_seconds_per_hour == null;
      if (isDefault) delete ring.cameras[c.id]; else ring.cameras[c.id] = entry;
      const ex = new Set(ring.exclude || []);
      if (show.checked) ex.delete(c.id); else ex.add(c.id);
      ring.exclude = [...ex];
      msg.textContent = "Saving…";
      const r = await saveRing(ring);
      const rest = showFieldErrors(form, r.errors, (p) => {
        const m = /^ring\.cameras\.[^.]+\.(\w+)$/.exec(p) || /^ring\.cameras\[[^\]]+\]\.(\w+)$/.exec(p);
        return m ? "cam." + m[1] : null;
      });
      msg.textContent = r.ok ? "Saved; applied within a few seconds." : (rest[0] ? rest[0].message : "Fix the fields marked above.");
      if (r.ok) { lastCams = ""; setTimeout(refreshCams, 2500); }
    } }, "Save"), msg));
  body.append(form);
}

// First paint: the last answer from this tab (stale-while-revalidate), else skeleton cards.
try {
  const cached = JSON.parse(sessionStorage.getItem("swr:cams") || "null");
  if (cached) renderCams(cached[0], cached[1]);
} catch { /* no cache */ }
if (!camsEl.dataset.loaded) camsEl.replaceChildren(...skeleton(3, "card"));
refreshCams();
refreshRing(true);
every(5000, refreshCams);
every(5000, () => refreshRing(false));
