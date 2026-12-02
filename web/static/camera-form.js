// Cameras page, settings part: add / edit / remove RTSP cameras and the Ring
// toggles. Uses saveSettings() (admin.js); secrets stay on the server: saved
// passwords come back as "***" in URLs and blank in fields.
const cf = (id) => document.getElementById(id);
let settingsCams = [];     // redacted cameras from /api/settings
let ringSettings = null;
let editing = null;        // id of the camera being edited, null = new
let idTouched = false;
let hasSavedPw = false;
const URL_RE = /^(rtsps?):\/\/(?:([^:@/]*)(?::([^@/]*))?@)?([^:/?#@]+|\[[^\]]+\])(?::(\d+))?(\/[^#]*)?$/i;

function dec(s) { try { return decodeURIComponent(s); } catch { return s; } }

function parseUrl(u) {
  const m = URL_RE.exec((u || "").trim());
  if (!m) return null;
  return { scheme: m[1].toLowerCase(), user: dec(m[2] || ""), pass: m[3] === undefined ? "" : (m[3] === "***" ? "***" : dec(m[3])),
    host: m[4], port: m[5] || "", path: m[6] || "" };
}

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
  if (path && path[0] !== "/") path = "/" + path;
  return `rtsp://${auth}${host}${cf("cfPort").value ? ":" + cf("cfPort").value : ""}${path}`;
}

function urlToFields() {
  const p = parseUrl(cf("cfUrl").value);
  if (!p) return;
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
  ["cfHost", "cfPort", "cfPath", "cfUser", "cfPass"].forEach((id) => { cf(id).value = ""; });
  cf("cfPass").placeholder = "";
  if (cam) urlToFields(); else { cf("cfPreset").value = "h264Preview_01_main"; cf("cfPath").value = "/h264Preview_01_main"; cf("cfPort").value = "554"; }
  cf("cfCodec").value = cam ? cam.codec || "auto" : "auto";
  cf("cfMaxB").value = cam && cam.max_bitrate ? Math.round(cam.max_bitrate / 1000) : "";
  cf("cfOnDemand").checked = cam ? !!cam.on_demand : false;
  cf("cfMsg").textContent = ""; cf("cfMsg").className = "probe";
  showFieldErrors(cf("camForm"), []);
  cf("camForm").hidden = false;
  cf("camForm").scrollIntoView({ behavior: "smooth", block: "nearest" });
  cf("cfName").focus();
}

function plain(c) {
  return { id: c.id, name: c.name, url: c.url, codec: c.codec || "auto", max_bitrate: c.max_bitrate ?? null,
    fps: c.fps ?? null, on_demand: !!c.on_demand, idle_stop_seconds: c.idle_stop_seconds ?? null };
}

function formCamera() {
  if (!cf("cfFieldsBox").hidden) fieldsToUrl();
  return { id: cf("cfId").value.trim(), name: cf("cfName").value.trim(), url: cf("cfUrl").value.trim(),
    codec: cf("cfCodec").value, max_bitrate: cf("cfMaxB").value ? Math.round(+cf("cfMaxB").value * 1000) : null,
    on_demand: cf("cfOnDemand").checked };
}

cf("cfSave").onclick = async () => {
  const cam = formCamera();
  const list = settingsCams.map(plain);
  let idx = list.findIndex((c) => c.id === editing);
  if (idx >= 0) list[idx] = Object.assign(list[idx], cam, { id: editing });
  else { list.push(Object.assign({ fps: null, idle_stop_seconds: null }, cam)); idx = list.length - 1; }
  cf("cfMsg").className = "probe"; cf("cfMsg").textContent = "Saving…";
  const r = await saveSettings({ cameras: list });
  const rest = showFieldErrors(cf("camForm"), r.errors, (p) => p.startsWith(`cameras[${idx}].`) ? "cam." + p.split(".")[1] : null);
  if (!r.ok) { cf("cfMsg").className = "probe bad"; cf("cfMsg").textContent = rest.length ? rest[0].path + " " + rest[0].message : "Fix the fields marked above."; return; }
  settingsCams = r.settings.cameras;
  cf("camForm").hidden = true;
  if (typeof lastCams !== "undefined") lastCams = "";
  if (typeof refreshCams === "function") refreshCams();
};
cf("cfCancel").onclick = () => { cf("camForm").hidden = true; };
cf("addCam").onclick = () => openForm(null);

cf("cfTest").onclick = async () => {
  const cam = formCamera();
  cf("cfMsg").className = "probe"; cf("cfMsg").textContent = "Testing… (up to 20 s)";
  let r;
  try {
    const res = await fetch("/api/cameras/probe", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: cam.url, id: editing || cam.id }), cache: "no-store" });
    r = await res.json();
  } catch { r = { ok: false, error: "camwall not reachable" }; }
  if (r.ok) {
    cf("cfMsg").className = "probe ok";
    cf("cfMsg").textContent = `Works: ${(r.codec || "").toUpperCase()} ${r.width || "?"} × ${r.height || "?"}` + (r.fps ? ` at ${r.fps} fps` : "");
  } else if (r.unavailable) {
    cf("cfMsg").className = "probe";
    cf("cfMsg").textContent = "Streaming service not running; you can save without testing.";
  } else {
    cf("cfMsg").className = "probe bad";
    cf("cfMsg").textContent = "Failed: " + (r.error || "no answer");
  }
};

// Called by cameras.js when it draws a card for one of our RTSP cameras.
function cameraActions(c, profiles) {
  const own = settingsCams.find((x) => x.id === c.id);
  if (!own) return null;
  return el("div", { class: "row", style: "margin-top:6px" },
    el("button", { onclick: () => openForm(own) }, "Edit"),
    el("button", { class: "ghost danger", onclick: async () => {
      const used = profiles.length ? `\nIt is used in: ${profiles.join(", ")}. Those tiles will show "offline".` : "";
      if (!confirm(`Remove camera "${own.name}"?${used}`)) return;
      const r = await saveSettings({ cameras: settingsCams.filter((x) => x.id !== own.id).map(plain) });
      if (!r.ok) { alert(r.errors.map((e) => e.message).join("\n")); return; }
      settingsCams = r.settings.cameras;
      lastCams = "";
      refreshCams();
    } }, "Remove"));
}

// ---- Ring settings
async function loadSettings() {
  try {
    const s = await api("settings");
    settingsCams = s.cameras;
    ringSettings = s.ring;
    cf("rMqtt").checked = s.ring.mqtt;
    cf("rDirect").checked = s.ring.direct;
    cf("rHost").value = s.ring.rtsp_host;
    cf("rPort").value = s.ring.rtsp_port || "";
    lastCams = "";
    refreshCams();
  } catch { /* not logged in: api() redirects */ }
}
cf("rSave").onclick = async () => {
  cf("rMsg").textContent = "Saving…";
  const r = await saveSettings({ ring: { mqtt: cf("rMqtt").checked, direct: cf("rDirect").checked,
    rtsp_host: cf("rHost").value, rtsp_port: cf("rPort").value ? +cf("rPort").value : null } });
  const rest = showFieldErrors(cf("ringSettings"), r.errors);
  cf("rMsg").textContent = r.ok ? "Saved; the streaming service applies it within a few seconds." : (rest[0] ? rest[0].message : "Fix the fields marked above.");
  if (r.ok) setTimeout(() => refreshRing(true), 2500);
};
loadSettings();
// /cameras#add (from the "Get started" checklist and the editor) opens the add form.
if (location.hash === "#add") openForm(null);
