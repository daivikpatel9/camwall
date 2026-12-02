// Cameras page: every camera (Reolink/RTSP and Ring) plus the Ring panel.
topbar("cameras");
const camsEl = document.getElementById("cams");
const ringMqtt = document.getElementById("ringMqtt");
const ringDirect = document.getElementById("ringDirect");
const KINDS = { rtsp: "Reolink / RTSP", "ring-mqtt": "Ring via ring-mqtt", ring: "Ring direct" };
let lastCams = "";
let ringStep = "login";      // login | 2fa
let ringError = "";
let ringBusy = false;        // a request is in flight or the user is typing
let lastRing = "";

// ------------------------------------------------------------ cameras
async function refreshCams() {
  let cfg, ov;
  try {
    [cfg, ov] = await Promise.all([api("config"), api("overview")]);
  } catch { return; }
  const usedBy = {};
  for (const p of ov.dashboards) {
    for (const t of p.thumb.tiles) if (t.camera) (usedBy[t.camera] = usedBy[t.camera] || new Set()).add(p.name);
  }
  const bucket = Math.floor(Date.now() / 30000);   // snapshots refresh every 30 s
  const json = JSON.stringify([cfg.cameras, [...Object.entries(usedBy)].map(([k, v]) => [k, [...v]]), bucket]);
  if (json === lastCams) return;
  lastCams = json;
  camsEl.innerHTML = "";
  if (!cfg.cameras.length) {
    camsEl.append(el("div", { class: "empty" }, el("h3", null, "No cameras yet"),
      el("p", { class: "hint" }, "Add a Reolink or other RTSP camera above, or connect Ring below.")));
    return;
  }
  window.allCameraIds = cfg.cameras.map((c) => c.id);
  for (const c of cfg.cameras) camsEl.append(camCard(c, usedBy[c.id] ? [...usedBy[c.id]] : [], bucket));
}

function shapeText(c) {
  if (!c.width || !c.height) return "shape not yet known";
  const r = c.width / c.height;
  const named = [[16 / 9, "16:9"], [4 / 3, "4:3"], [3 / 4, "3:4"], [9 / 16, "9:16"], [1, "1:1"], [16 / 10, "16:10"]]
    .find(([v]) => Math.abs(v - r) < 0.02);
  return `${c.width} × ${c.height}` + (named ? ` (${named[1]})` : "");
}

function camCard(c, profiles, bucket) {
  const thumb = el("div", { class: "cam-thumb" });
  const r = c.width && c.height ? c.width / c.height : 16 / 9;
  thumb.style.aspectRatio = String(Math.max(0.5, Math.min(2.4, r)));
  if (c.has_snapshot) {
    const img = el("img", { alt: "", loading: "lazy", src: `/api/cameras/${encodeURIComponent(c.id)}/snapshot?b=${bucket}` });
    img.onerror = () => { img.remove(); thumb.classList.add("none"); };
    thumb.append(img);
  } else thumb.classList.add("none");
  const state = c.state || "";
  const dotCls = state === "live" ? "dot on" : state === "error" ? "dot warn" : "dot";
  return el("div", { class: "cam" }, thumb,
    el("div", { class: "body" },
      el("div", { class: "title" }, el("span", { class: dotCls, title: state || "state unknown" }),
        el("strong", null, c.name), el("span", { class: "faint" }, c.id)),
      el("div", { class: "meta" },
        el("span", null, KINDS[c.kind] || c.kind || "camera"),
        c.on_demand ? el("span", { title: "Streams only while a screen shows it" }, "on demand") : null,
        state ? el("span", null, state) : null,
        c.battery === true ? el("span", { title: "Battery powered: keep viewing short" }, "🔋 battery") : null),
      el("div", { class: "meta" }, shapeText(c) + (c.fps ? ` · ${c.fps} fps` : "")),
      el("div", { class: "meta" }, profiles.length ? "Used in " + profiles.join(", ") : "Not used in any profile"),
      typeof cameraActions === "function" ? cameraActions(c, profiles) : null));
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
  if (st.unreachable) { ringMqtt.textContent = "Streamer not reachable; Ring status unknown."; return; }
  if (st.available === false) { ringMqtt.textContent = "This streamer version has no Ring support."; return; }
  const m = st.mqtt || {};
  ringMqtt.replaceChildren(el("span", { class: "dot" + (m.connected ? " on" : m.enabled ? " warn" : "") }), " ",
    !m.enabled ? "ring-mqtt discovery is off."
      : m.connected ? `ring-mqtt connected · ${m.cameras || 0} camera${m.cameras === 1 ? "" : "s"} discovered`
        : "ring-mqtt enabled but not connected to the MQTT broker.",
    m.error ? el("span", { class: "faint" }, " (" + m.error + ")") : null);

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
  if (btn) btn.textContent = action === "2fa" ? "Verifying…" : "Signing in… (can take a minute)";
  let res = {};
  try {
    const r = await fetch("/api/ring/" + action, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body), cache: "no-store" });
    res = await r.json().catch(() => ({}));
    if (!r.ok && !res.error) res.error = "Ring " + action + " failed (" + r.status + ")";
  } catch { res = { error: "Could not reach camwall" }; }
  body = null;
  if (res.needs_2fa) ringStep = "2fa";
  else if (res.ok) ringStep = "login";
  ringError = res.error || "";
  ringBusy = false;
  refreshRing(true);
  refreshCams();
}

async function logout() {
  if (!confirm("Sign out of Ring? This deletes camwall's saved Ring token and the Ring direct cameras disappear. " +
    "To revoke it at Ring as well, remove it in the Ring app > Control Center > Authorized Client Devices.")) return;
  await fetch("/api/ring/logout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }).catch(() => {});
  refreshRing(true);
  refreshCams();
}

refreshCams();
refreshRing(true);
setInterval(refreshCams, 5000);
setInterval(() => refreshRing(false), 5000);
