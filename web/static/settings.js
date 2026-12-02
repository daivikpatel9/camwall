// Settings page: Home Assistant (MQTT), HTTP trigger key, video quality.
topbar("settings");
const $ = (id) => document.getElementById(id);
let S = null;          // redacted settings from the server
const QUALITY = [
  { bpp: 0.05, name: "Data saver", text: "Smaller streams for slow Wi-Fi or many screens; pictures soften in motion." },
  { bpp: 0.08, name: "Balanced", text: "Good pictures at moderate bandwidth (recommended)." },
  { bpp: 0.12, name: "Sharp", text: "Crisper detail; about 50% more bandwidth than Balanced." },
];

function nearestQuality(bpp) {
  let best = 0;
  QUALITY.forEach((q, i) => { if (Math.abs(q.bpp - bpp) < Math.abs(QUALITY[best].bpp - bpp)) best = i; });
  return best;
}

function fill() {
  const m = S.mqtt, e = S.encoder;
  $("mEnabled").checked = m.enabled;
  $("mHost").value = m.host; $("mPort").value = m.port; $("mUser").value = m.username;
  $("mPass").value = "";
  $("mPass").placeholder = m.has_password ? "saved (leave blank to keep)" : "";
  $("mDisc").value = m.discovery_prefix; $("mBase").value = m.base_topic;
  $("eMode").value = e.mode; $("eElement").value = e.element; $("eBpp").value = e.bits_per_pixel;
  $("eMinH").value = e.min_height; $("eMinFps").value = e.min_fps;
  $("eMinB").value = Math.round(e.min_bitrate / 1000); $("eStartB").value = Math.round(e.start_bitrate / 1000);
  $("eMaxB").value = Math.round(e.max_bitrate / 1000);
  $("eSmooth").checked = e.smooth_mitigation; $("eVaMem").checked = e.va_memory;
  syncSlider();
  const st = S.stills || {};
  $("stLive").value = st.live_sample_seconds ?? 10; $("stHttp").value = st.http_seconds ?? 300;
}

$("stSave").onclick = () => saveSection("stills", $("stSave"), $("stMsg"), () => {
  const num = (id, d) => ($(id).value === "" ? d : Math.round(+$(id).value));
  return { stills: { live_sample_seconds: num("stLive", 10), http_seconds: num("stHttp", 300) } };
}, "Saved. Applies within a few seconds.");

// Save one section: progress on the button, errors under the fields, a toast with the outcome.
async function saveSection(id, button, msgEl, patchFn, okText) {
  const sec = $(id);
  if ([...sec.querySelectorAll("input, select")].some((i) => !validateField(i))) {
    msgEl.className = "hint error"; msgEl.textContent = "Fix the fields marked in red first.";
    return false;
  }
  msgEl.className = "hint"; msgEl.textContent = "";
  let ok = false;
  await withBusy(button, async () => {
    const r = await saveSettings(patchFn());
    const rest = showFieldErrors(sec, r.errors);
    if (!r.ok) {
      const d = sec.querySelector("details");
      if (d && d.querySelector(".field-error")) d.open = true;
      throw { message: rest.length ? rest[0].message : "Some values were not accepted: see the fields marked in red." };
    }
    S = r.settings; fill();
    markSaved(sec);
    ok = true;
    msgEl.textContent = okText || "Saved.";
  }, { done: okText || "Saved.", onError: (e) => { msgEl.className = "hint error"; msgEl.textContent = errText(e); } });
  return ok;
}

function syncSlider() {
  const i = nearestQuality(+$("eBpp").value);
  $("qSlider").value = i;
  const exact = Math.abs(QUALITY[i].bpp - +$("eBpp").value) < 1e-6;
  $("qText").textContent = `${QUALITY[i].name}${exact ? "" : " (custom: " + $("eBpp").value + " bits per pixel)"}. ${QUALITY[i].text}`;
}
$("qSlider").oninput = () => { $("eBpp").value = QUALITY[+$("qSlider").value].bpp; syncSlider(); };
$("eBpp").oninput = syncSlider;

async function load() {
  S = await api("settings");
  fill();
  showApplied();
}

// ---- MQTT
function mqttPatch() {
  return { mqtt: { enabled: $("mEnabled").checked, host: $("mHost").value, port: +$("mPort").value || 1883,
    username: $("mUser").value, password: $("mPass").value,
    discovery_prefix: $("mDisc").value, base_topic: $("mBase").value } };
}
const saveMqtt = () => saveSection("mqtt", $("mSave"), $("mMsg"), mqttPatch,
  $("mEnabled").checked ? "Saved. Connecting to the broker…" : "Saved. The Home Assistant link is off.").then((ok) => {
  if (ok) setTimeout(mqttStatus, 1500);
  return ok;
});
$("mSave").onclick = saveMqtt;
// Test the values typed in the form (nothing is saved): look up -> connect -> sign in.
$("mTest").onclick = async () => {
  const out = $("mMsg");
  const p = mqttPatch().mqtt;
  const where = (p.host || "the broker") + ":" + p.port;
  out.className = "hint";
  out.textContent = `Connecting to ${where} and signing in…`;
  const tick = setTimeout(() => { out.textContent = `Still waiting for ${where}… (gives up after 5 s)`; }, 1500);
  await withBusy($("mTest"), async () => {
    let r;
    try {
      r = await api("mqtt/test", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ host: p.host, port: p.port, username: p.username, password: p.password }) });
    } catch (e) { r = e.body && e.body.message ? e.body : { ok: false, message: e.message, hint: e.hint }; }
    clearTimeout(tick);
    out.className = "hint " + (r.ok ? "ok-text" : "error");
    out.textContent = (r.message || r.error || "No answer.") + (r.hint ? " " + r.hint : "") + (r.ms != null ? ` (${r.ms} ms)` : "");
    if (r.ok && !$("mEnabled").checked) out.textContent += " Turn on “Connect to an MQTT broker” and save to use it.";
    else if (r.ok && $("mqtt").classList.contains("dirty")) out.textContent += " Not saved yet.";
    if (!r.ok) throw { message: r.message || r.error, hint: r.hint };
  }, { onError: () => {} });
  clearTimeout(tick);
};
async function mqttStatus() {
  const st = await api("mqtt").catch(() => null);
  const chip = !st ? statusChip("", "Status unknown", "Camwall did not answer")
    : st.connected ? statusChip("ok", "Connected")
    : st.enabled ? statusChip(st.last_error ? "bad" : "warn", st.last_error ? "Not connected" : "Connecting…", st.last_error || "")
    : statusChip("", "Off");
  const box = $("mqttStatus");
  if (box.textContent !== chip.textContent) box.replaceChildren(chip);
  $("mqttWhy").textContent = st && st.enabled && !st.connected && st.last_error ? "Last problem: " + st.last_error : "";
}

// ---- trigger key
async function loadAccess() {
  const a = await api("access");
  $("kReq").checked = a.trigger_key_required;
  $("kVal").value = a.trigger_key;
  $("kRow").hidden = !a.trigger_key_required;
  const auth = await api("auth").catch(() => ({}));
  $("kExample").textContent = !a.trigger_key_required ? ""
    : auth.open_mode ? "No effect yet: while the admin pages are open (no admin password set) anyone can trigger, " +
      "key or not. " + (auth.password_via === "env" ? "Set CAMWALL_ADMIN_PASSWORD in the container's settings"
        : "Set [admin] password in the config file") + " and restart camwall."
    : `Example: ${location.origin}/api/displays/kitchen/show?show=cameras&seconds=60&key=${a.trigger_key}`;
}
// optimistic: the switch flips at once and flips back if the server says no
$("kReq").onchange = async () => {
  const want = $("kReq").checked;
  $("kRow").hidden = !want;
  try {
    await api("access", { method: "PUT", body: JSON.stringify({ trigger_key_required: want }) });
    toast(want ? "Triggers now need the key." : "Triggers work without a key.", "ok");
  } catch (e) {
    $("kReq").checked = !want; $("kRow").hidden = want;
    toastError(e, "Could not change the setting.");
  }
  loadAccess().catch(() => {});
};
$("kNew").onclick = async () => {
  if (!await askUser("Anything using the old key stops working.", { title: "Make a new key?", ok: "Make new key", danger: true })) return;
  await withBusy($("kNew"), () => api("access", { method: "PUT", body: JSON.stringify({ regenerate: true }) }),
    { done: "New key made. Update anything that used the old one." });
  loadAccess().catch(() => {});
};
$("kCopy").onclick = () => copyText($("kVal").value, $("kCopy"));

// ---- video
$("eSave").onclick = async () => {
  const kb = (id) => Math.round((+$(id).value || 0) * 1000);
  const ok = await saveSection("video", $("eSave"), $("eMsg"), () => ({ encoder: {
    mode: $("eMode").value, element: $("eElement").value, bits_per_pixel: +$("eBpp").value,
    min_height: +$("eMinH").value, min_fps: +$("eMinFps").value,
    min_bitrate: kb("eMinB"), start_bitrate: kb("eStartB"), max_bitrate: kb("eMaxB"),
    smooth_mitigation: $("eSmooth").checked, va_memory: $("eVaMem").checked } }), "Saved.");
  if (ok) setTimeout(showApplied, 1500);
};

// ---- what the streamer made of the settings
async function showApplied() {
  const st = await api("settings/status").catch(() => ({ available: false }));
  const box = $("applied");
  box.innerHTML = "";
  if (!st.available) {
    box.append(el("div", { class: "notice quiet" }, "The streaming service is not answering; settings are saved and will apply when it runs."));
    return;
  }
  if (st.restart_required) {
    box.append(el("div", { class: "notice quiet" }, "Restart camwall to apply the video quality changes. ",
      el("button", { onclick: restartCamwall }, "Restart")));
  }
  const all = (st.errors || []).filter((e) => e.path !== "environment");
  // level "warning": the streamer adjusted a value but applied the file; only errors mark fields as rejected.
  const warnings = all.filter((e) => e.level === "warning");
  const errors = all.filter((e) => e.level !== "warning");
  if (errors.length) {
    const rest = showFieldErrors(document.querySelector("main"), errors);
    if (rest.length) box.append(el("div", { class: "notice" }, "The streaming service reported: " +
      rest.map((e) => `${e.path}: ${e.message}`).join("; ")));
  }
  if (warnings.length) {
    box.append(el("div", { class: "notice quiet" }, "Note from the streaming service (settings applied): " +
      warnings.map((e) => `${e.path}: ${e.message}`).join("; ")));
  }
}

// ---- diagnostics: logs, self-test, debug report
let logLines = [];
async function loadCamerasForLogs() {
  try {
    const cfg = await api("config");
    const sel = $("lCam");
    for (const c of cfg.cameras) sel.append(el("option", { value: c.id }, `${c.name} (${c.id})`));
  } catch { /* streamer down: "All cameras" still works */ }
}
const LEVELS = { DEBUG: 10, INFO: 20, WARNING: 30, ERROR: 40, CRITICAL: 50 };
function fmtLine(l) {
  const d = new Date((l.t || 0) * 1000);
  const ts = d.toLocaleTimeString([], { hour12: false });
  return `${ts} ${(l.src || "").padEnd(8)} ${(l.level || "").padEnd(7)} ${l.msg || ""}`;
}
function showLogs() {
  const min = LEVELS[$("lLevel").value] || 0;
  const find = $("lFind").value.trim().toLowerCase();
  const lines = logLines.filter((l) => (LEVELS[l.level] || 20) >= min && (!find || (l.msg || "").toLowerCase().includes(find)));
  const box = $("logBox");
  const atEnd = box.scrollTop + box.clientHeight >= box.scrollHeight - 20;
  const text = lines.length ? lines.map(fmtLine).join("\n")
    : logLines.length ? "No lines match the filter." : "Nothing logged yet.";
  if (box.textContent !== text) box.textContent = text;
  if (atEnd) box.scrollTop = box.scrollHeight;
}
async function loadLogs() {
  const cam = $("lCam").value;
  try {
    const r = await api("logs?n=400" + (cam ? "&camera=" + encodeURIComponent(cam) : ""));
    logLines = r.lines || [];
  } catch (e) {
    logLines = [{ t: Date.now() / 1000, src: "page", level: "ERROR", msg: "Could not load the logs: " + errText(e) }];
  }
  showLogs();
}
$("lRefresh").onclick = () => withBusy($("lRefresh"), loadLogs);
$("lCam").onchange = loadLogs;
$("lLevel").onchange = showLogs;
$("lFind").oninput = showLogs;
$("lCopy").onclick = () => copyText($("logBox").textContent, $("lCopy"));
every(5000, () => { if ($("lAuto").checked) loadLogs(); });

$("stRun").onclick = async () => {
  const b = $("stRun"), out = $("stOut");
  b.disabled = true; b.classList.add("is-busy");
  out.hidden = false; out.textContent = "Checking every GStreamer element, the GPU encoder and decoder…";
  try {
    const res = await fetch("/api/selftest", { method: "POST", cache: "no-store" });
    const r = await res.json().catch(() => ({}));
    if (r.error) toastError(r); else toast(r.rc === 0 ? "Self-test passed." : "Self-test found problems: see the FAIL lines.", r.rc === 0 ? "ok" : "bad");
    out.textContent = r.error ? "Self-test could not run: " + errText(r)
      : (r.output || "(no output)") + `\n\nExit code ${r.rc}` + (r.rc === 0 ? " (all essential checks passed)" : " (see FAIL lines above)");
  } catch { out.textContent = "Camwall is not reachable; the self-test did not run."; }
  b.disabled = false; b.classList.remove("is-busy");
};

async function copyDebugReport(button, msgEl) {
  await withBusy(button, async () => {
    const r = await api("debug-report");
    await copyText(JSON.stringify(r, null, 1), button);
    if (msgEl) msgEl.textContent = "Debug report copied (passwords and tokens are masked). Paste it where you asked for help.";
  }, { failText: "Could not build the report." });
}
$("dReport").onclick = () => copyDebugReport($("dReport"), $("dMsg"));

load().catch((e) => {
  $("applied").replaceChildren(el("div", { class: "notice" }, "Could not load the settings: " + errText(e)));
});
loadAccess().catch(() => {});
mqttStatus();
every(10000, mqttStatus);
for (const id of ["mqtt", "video", "stills"]) trackDirty($(id));
loadCamerasForLogs();
loadLogs();
