// Cameras page, settings part: add / edit / remove RTSP cameras and the Ring
// toggles. Uses saveSettings() (admin.js); secrets stay on the server: saved
// passwords come back as "***" in URLs and blank in fields.
const cf = (id) => document.getElementById(id);
let settingsCams = [];     // redacted cameras from /api/settings
let ringSettings = null;
let editing = null;        // id of the camera being edited, null = new
let idTouched = false;
let hasSavedPw = false;
const cardProbe = {};      // camera id -> [class, text] of the card's last "Test" result
const HOST_RE = /^(\[[^\]]+\]|[^:/?#@\s]+)(?::(\d{1,5}))?([/?].*)?$/;
let urlScheme = "rtsp";

// Decode one level of %-encoding; a value that is not valid %-encoding (a raw "50%off") stays as typed.
function dec(s) { try { return decodeURIComponent(s); } catch { return s; } }

// Lenient RTSP URL parser for what users paste: the user info may hold raw @ / : # ? characters.
// It ends at the LAST "@"; the user name ends at the FIRST ":" of the user info. Parts are decoded once.
function parseUrl(u) {
  const m = /^(rtsps?):\/\/(.*)$/i.exec((u || "").trim());
  if (!m) return null;
  let rest = m[2], userinfo = null;
  const at = rest.lastIndexOf("@");
  if (at >= 0) { userinfo = rest.slice(0, at); rest = rest.slice(at + 1); }
  const h = HOST_RE.exec(rest);
  if (!h) return null;
  let user = "", pass = "";
  if (userinfo !== null) {
    const c = userinfo.indexOf(":");
    user = dec(c >= 0 ? userinfo.slice(0, c) : userinfo);
    const raw = c >= 0 ? userinfo.slice(c + 1) : "";
    pass = raw === "***" ? "***" : dec(raw);
  }
  return { scheme: m[1].toLowerCase(), user, pass, host: h[1], port: h[2] || "", path: h[3] || "" };
}

// Build the stored URL from the fields: user and password are %-encoded exactly once.
function buildUrl() {
  const host = cf("cfHost").value.trim();
  if (!host) return "";
  const user = cf("cfUser").value, pass = cf("cfPass").value;
  let auth = "";
  if (user || pass || hasSavedPw) {
    auth = encodeURIComponent(user);
    if (pass) auth += ":" + encodeURIComponent(pass);
    else if (hasSavedPw) auth += ":***";
    auth += "@";
  }
  let path = cf("cfPath").value.trim();
  if (path && path[0] !== "/" && path[0] !== "?") path = "/" + path;
  return `${urlScheme}://${auth}${host}${cf("cfPort").value ? ":" + cf("cfPort").value : ""}${path}`;
}

function urlToFields() {
  const p = parseUrl(cf("cfUrl").value);
  if (!p) return;
  urlScheme = p.scheme;
  cf("cfHost").value = p.host; cf("cfPort").value = p.port; cf("cfPath").value = p.path;
  cf("cfUser").value = p.user;
  hasSavedPw = p.pass === "***";
  cf("cfPass").value = hasSavedPw ? "" : p.pass;
  cf("cfPass").placeholder = hasSavedPw ? "saved (leave blank to keep)" : "";
  syncPreset();
}
function fieldsToUrl() { cf("cfUrl").value = buildUrl(); }
function syncPreset() {
  const path = cf("cfPath").value.replace(/^\//, "");
  cf("cfPreset").value = [...cf("cfPreset").options].some((o) => o.value && o.value === path) ? path : "";
}

for (const id of ["cfHost", "cfPort", "cfPath", "cfUser", "cfPass"]) cf(id).addEventListener("input", () => { fieldsToUrl(); if (id === "cfPath") syncPreset(); });
cf("cfUrl").addEventListener("input", urlToFields);
cf("cfPreset").onchange = () => { if (cf("cfPreset").value) { cf("cfPath").value = "/" + cf("cfPreset").value; fieldsToUrl(); } };
cf("cfTabs").onclick = (e) => {
  const tab = e.target.dataset.tab;
  if (!tab) return;
  for (const b of cf("cfTabs").children) b.classList.toggle("on", b.dataset.tab === tab);
  cf("cfUrlBox").hidden = tab !== "url";
  cf("cfFieldsBox").hidden = tab !== "fields";
};

function slug(name) {
  let s = name.toLowerCase().normalize("NFKD").replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 36) || "camera";
  const taken = new Set(settingsCams.map((c) => c.id).concat(window.allCameraIds || []));
  let out = s, n = 2;
  while (taken.has(out)) out = `${s}_${n++}`;
  return out;
}
cf("cfName").addEventListener("input", () => { if (!editing && !idTouched) cf("cfId").value = slug(cf("cfName").value); });
cf("cfId").addEventListener("input", () => { idTouched = true; });

function openForm(cam) {
  editing = cam ? cam.id : null;
  idTouched = !!cam;
  cf("cfTitle").textContent = cam ? `Edit ${cam.name}` : "Add camera";
  cf("cfName").value = cam ? cam.name : "";
  cf("cfId").value = cam ? cam.id : "";
  cf("cfId").readOnly = !!cam;
  cf("cfUrl").value = cam ? cam.url : "rtsp://";
  hasSavedPw = false;
  urlScheme = "rtsp";
  ["cfHost", "cfPort", "cfPath", "cfUser", "cfPass"].forEach((id) => { cf(id).value = ""; });
  cf("cfPass").placeholder = "";
  if (cam) urlToFields(); else { cf("cfPreset").value = "h264Preview_01_main"; cf("cfPath").value = "/h264Preview_01_main"; cf("cfPort").value = "554"; }
  cf("cfCodec").value = cam ? cam.codec || "auto" : "auto";
  cf("cfMaxB").value = cam && cam.max_bitrate ? Math.round(cam.max_bitrate / 1000) : "";
  cf("cfOnDemand").checked = cam ? !!cam.on_demand : true;
  cf("cfStillSrc").value = cam && cam.still_source ? cam.still_source : "auto";
  cf("cfStillSecs").value = cam && cam.still_seconds != null ? cam.still_seconds : "";
  cf("cfSnapUrl").value = cam && cam.snapshot_url ? cam.snapshot_url : "";
  cf("cfSnapMsg").textContent = ""; cf("cfSnapMsg").className = "probe";
  cf("cfMsg").textContent = ""; cf("cfMsg").className = "probe";
  showFieldErrors(cf("camForm"), []);
  cf("camForm").hidden = false;
  cf("camForm").scrollIntoView({ behavior: "smooth", block: "nearest" });
  cf("cfName").focus();
}

function plain(c) {
  return { id: c.id, name: c.name, url: c.url, codec: c.codec || "auto", max_bitrate: c.max_bitrate ?? null,
    fps: c.fps ?? null, on_demand: !!c.on_demand, idle_stop_seconds: c.idle_stop_seconds ?? null,
    still_source: c.still_source || "auto", still_seconds: c.still_seconds ?? null, snapshot_url: c.snapshot_url || "" };
}

function formCamera() {
  // Always rebuild from the fields when the URL parses: a pasted URL with a raw "@" or "#" in its
  // password is then stored correctly %-encoded (once), whichever tab is open.
  if (!cf("cfFieldsBox").hidden || parseUrl(cf("cfUrl").value)) fieldsToUrl();
  return { id: cf("cfId").value.trim(), name: cf("cfName").value.trim(), url: cf("cfUrl").value.trim(),
    codec: cf("cfCodec").value, max_bitrate: cf("cfMaxB").value ? Math.round(+cf("cfMaxB").value * 1000) : null,
    on_demand: cf("cfOnDemand").checked, still_source: cf("cfStillSrc").value,
    still_seconds: cf("cfStillSecs").value === "" ? null : Math.round(+cf("cfStillSecs").value),
    snapshot_url: cf("cfSnapUrl").value.trim() };
}

// "Test snapshot": the server fills in saved passwords (*** / blank) and fetches the picture.
cf("cfSnapTest").onclick = async () => {
  const cam = formCamera(), out = cf("cfSnapMsg");
  if (!cam.snapshot_url) { out.className = "probe bad"; out.textContent = 'Enter a snapshot address or "reolink" first.'; return; }
  out.className = "probe"; out.textContent = "Fetching a picture… (up to 15 s)";
  let r;
  try {
    const res = await fetch("/api/cameras/snapshot-test", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: editing || cam.id, url: cam.url, snapshot_url: cam.snapshot_url }), cache: "no-store" });
    r = await res.json();
  } catch { r = { ok: false, error: "camwall not reachable" }; }
  if (r.ok) {
    out.className = "probe ok";
    out.textContent = `Works: ${r.width || "?"} × ${r.height || "?"} picture, ${Math.round((r.bytes || 0) / 1024)} KB in ${r.ms} ms`;
  } else {
    out.className = "probe bad";
    out.textContent = "Failed: " + friendlyError(r.error || "no answer");
  }
};

cf("cfSave").onclick = async () => {
  const cam = formCamera();
  const list = settingsCams.map(plain);
  let idx = list.findIndex((c) => c.id === editing);
  if (idx >= 0) list[idx] = Object.assign(list[idx], cam, { id: editing });
  else { list.push(Object.assign({ fps: null, idle_stop_seconds: null }, cam)); idx = list.length - 1; }
  cf("cfMsg").className = "probe"; cf("cfMsg").textContent = "Saving…";
  const r = await saveSettings({ cameras: list });
  const rest = showFieldErrors(cf("camForm"), r.errors, (p) => p.startsWith(`cameras[${idx}].`) ? "cam." + p.split(".")[1] : null);
  if (!r.ok) { cf("cfMsg").className = "probe bad"; cf("cfMsg").textContent = rest.length ? rest[0].message : "Fix the fields marked in red."; return; }
  settingsCams = r.settings.cameras;
  cf("camForm").hidden = true;
  markSaved(cf("camForm"));
  toast(`Saved “${list[idx].name || list[idx].id}”. Connecting…`, "ok");
  if (typeof lastCams !== "undefined") lastCams = "";
  if (typeof refreshCams === "function") refreshCams();
};
cf("cfCancel").onclick = () => { cf("camForm").hidden = true; markSaved(cf("camForm")); };
trackDirty(cf("camForm"));
cf("addCam").onclick = () => openForm(null);

// Test a camera address through the streamer; shows the result in `out` (a span.probe).
async function probeCamera(url, id, out) {
  out.className = "probe"; out.textContent = "Connecting to the camera…";
  const slow = setTimeout(() => { if (out.textContent.startsWith("Connecting")) out.textContent = "Waiting for the first picture… (up to 20 s)"; }, 3000);
  let r;
  try {
    const res = await fetch("/api/cameras/probe", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, id }), cache: "no-store" });
    r = await res.json();
  } catch { r = { ok: false, error: "Camwall is not reachable." }; }
  clearTimeout(slow);
  if (r.ok) {
    out.className = "probe ok";
    out.textContent = `Works: ${(r.codec || "").toUpperCase()} ${r.width || "?"} × ${r.height || "?"}` + (r.fps ? ` at ${r.fps} fps` : "");
  } else if (r.unavailable) {
    out.className = "probe";
    out.textContent = "The streaming service is not running, so the camera cannot be tested now. You can still save.";
  } else {
    out.className = "probe bad";
    out.textContent = "Failed: " + friendlyError(r.message || r.error || "the camera did not answer.") + (r.hint ? " " + r.hint : "");
  }
}
cf("cfTest").onclick = () => { const cam = formCamera(); probeCamera(cam.url, editing || cam.id, cf("cfMsg")); };

// Called by cameras.js when it draws a card for one of our RTSP cameras.
function cameraActions(c, profiles) {
  const own = settingsCams.find((x) => x.id === c.id);
  if (!own) return null;
  // the card is redrawn when its state changes: keep the last test result across redraws
  const memo = cardProbe[c.id] || ["probe", ""];
  const out = el("span", { class: memo[0] + " cam-probe" }, memo[1]);
  const watch = new MutationObserver(() => { cardProbe[c.id] = [out.className.replace(" cam-probe", ""), out.textContent]; });
  watch.observe(out, { childList: true, characterData: true, subtree: true, attributes: true });
  return el("div", { class: "row", style: "margin-top:6px" },
    el("button", { onclick: () => openForm(own) }, "Edit"),
    el("button", { title: "Open the stream with the saved address and password", onclick: () => probeCamera(own.url, own.id, out) }, "Test"),
    el("button", { class: "ghost danger", onclick: async () => {
      const used = profiles.length ? `\nIt is used in: ${profiles.join(", ")}. Those tiles will show "offline".` : "";
      if (!await askUser(`Remove camera "${own.name}"?${used}`, { danger: true, ok: "Remove" })) return;
      const r = await saveSettings({ cameras: settingsCams.filter((x) => x.id !== own.id).map(plain) });
      if (!r.ok) { toast(r.errors.map((e) => e.message).join(" "), "bad"); return; }
      settingsCams = r.settings.cameras;
      lastCams = "";
      refreshCams();
    } }, "Remove"), out);
}

// ---- Ring settings
async function loadSettings() {
  try {
    const s = await api("settings");
    settingsCams = s.cameras;
    fillRing(s.ring);
    lastCams = "";
    refreshCams();
  } catch { /* not logged in: api() redirects */ }
}

const numOr = (id, dflt) => (cf(id).value === "" ? dflt : +cf(id).value);
function fillRing(r) {
  ringSettings = r;
  cf("rMqtt").checked = r.mqtt;
  cf("rDirect").checked = r.direct;
  cf("rHost").value = r.rtsp_host || "";
  cf("rPort").value = r.rtsp_port || "";
  cf("rPrefer").value = r.prefer || "mqtt";
  cf("rIdle").value = r.idle_stop_seconds ?? "";
  cf("rSnap").value = r.snapshot_seconds ?? "";
  cf("rBatSnap").value = r.battery_snapshot_seconds ?? "";
  cf("rPassiveSnap").value = r.passive_snapshot_seconds ?? "";
  cf("rStun").value = r.stun_server ?? "";
  cf("rFallback").checked = r.fallback !== false;
  cf("rFeedback").checked = r.webrtc_feedback !== false;
  cf("rFallbackAfter").value = r.fallback_after ?? "";
  cf("rWakeGap").value = r.wake_min_gap_seconds ?? "";
  cf("rMaxLive").value = r.battery_max_live_seconds_per_hour ?? "";
  loadDiscovered();
}

// Discovered Ring cameras as a checkbox list (unticked = in ring.exclude).
async function loadDiscovered() {
  let d;
  try { d = await api("ring/discovered"); } catch { d = null; }
  const box = cf("rDiscovered");
  const list = (d && d.cameras) || [];
  cf("rDiscoveredBox").hidden = !list.length;
  const ex = new Set((ringSettings && ringSettings.exclude) || []);
  box.replaceChildren(...list.map((c) => el("label", { class: "check" },
    el("input", { type: "checkbox", value: c.id, checked: !(c.excluded || ex.has(c.id)) }),
    el("span", null, c.name, " ", el("span", { class: "faint" }, (c.sources || []).map((s) => (s === "ring" ? "direct" : s)).join(" + ")
      + (c.battery ? " · battery" : ""))))));
}

// Save the whole ring object (keeps ring.cameras and anything this page does not show).
async function saveRing(ring) {
  const r = await saveSettings({ ring });
  if (r.ok) fillRing(r.settings.ring);
  return r;
}

function ringFromForm() {
  const r = Object.assign({}, ringSettings || {});
  const ex = new Set(r.exclude || []);
  for (const cb of cf("rDiscovered").querySelectorAll("input[type=checkbox]")) {
    if (cb.checked) ex.delete(cb.value); else ex.add(cb.value);
  }
  Object.assign(r, { mqtt: cf("rMqtt").checked, direct: cf("rDirect").checked,
    rtsp_host: cf("rHost").value, rtsp_port: cf("rPort").value ? +cf("rPort").value : null,
    prefer: cf("rPrefer").value, idle_stop_seconds: numOr("rIdle", 20),
    snapshot_seconds: numOr("rSnap", 60), battery_snapshot_seconds: numOr("rBatSnap", 0), passive_snapshot_seconds: numOr("rPassiveSnap", 120),
    stun_server: cf("rStun").value.trim(), fallback: cf("rFallback").checked,
    webrtc_feedback: cf("rFeedback").checked, fallback_after: numOr("rFallbackAfter", 3),
    wake_min_gap_seconds: numOr("rWakeGap", 30), battery_max_live_seconds_per_hour: numOr("rMaxLive", 900),
    exclude: [...ex] });
  return r;
}

cf("rSave").onclick = async () => {
  cf("rMsg").textContent = "Saving…";
  const r = await withBusy(cf("rSave"), () => saveRing(ringFromForm()), { onError: () => {} }) || { ok: false, errors: [] };
  const rest = showFieldErrors(cf("ringSettings"), r.errors);
  if (!r.ok && rest.length !== (r.errors || []).length) cf("ringSettings").querySelector("details.advanced").open = true;
  cf("rMsg").textContent = r.ok ? "Saved; the streaming service applies it within a few seconds."
    : (rest[0] ? (rest[0].path ? rest[0].path + ": " : "") + rest[0].message : "Fix the fields marked above.");
  if (r.ok) { toast("Ring settings saved.", "ok"); markSaved(cf("ringSettings")); setTimeout(() => { refreshRing(true); lastCams = ""; refreshCams(); }, 2500); }
};
loadSettings();
trackDirty(cf("ringSettings"));
// /cameras#add (from the "Get started" checklist and the editor) opens the add form.
if (location.hash === "#add") openForm(null);
