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
async function saveMqtt() {
  $("mMsg").textContent = "Saving…";
  const r = await saveSettings(mqttPatch());
  const rest = showFieldErrors($("mqtt"), r.errors);
  if (!r.ok) { $("mMsg").textContent = rest.length ? rest[0].message : "Fix the fields marked above."; return false; }
  S = r.settings; fill();
  $("mMsg").textContent = "Saved.";
  return true;
}
$("mSave").onclick = saveMqtt;
$("mTest").onclick = async () => {
  if (!(await saveMqtt())) return;
  if (!$("mEnabled").checked) { $("mMsg").textContent = "Saved. MQTT is turned off."; return; }
  $("mMsg").textContent = "Connecting…";
  for (let i = 0; i < 12; i++) {
    await new Promise((r) => setTimeout(r, 750));
    const st = await api("mqtt").catch(() => null);
    if (!st) continue;
    if (st.connected) { $("mMsg").textContent = "Connected to the broker."; return mqttStatus(); }
    if (/refused|not author|bad user|password/i.test(st.last_error || "")) {
      $("mMsg").textContent = "Connection refused: " + st.last_error; return mqttStatus();
    }
  }
  const st = await api("mqtt").catch(() => ({}));
  $("mMsg").textContent = "Broker unreachable" + (st.last_error ? ": " + st.last_error : "") + ".";
  mqttStatus();
};
async function mqttStatus() {
  const st = await api("mqtt").catch(() => null);
  $("mqttStatus").replaceChildren(el("span", { class: "dot" + (st && st.connected ? " on" : st && st.enabled ? " warn" : "") }), " ",
    !st ? "status unknown" : st.connected ? "connected" : st.enabled ? "not connected" + (st.last_error ? ": " + st.last_error : "") : "off");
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
$("kReq").onchange = async () => { await api("access", { method: "PUT", body: JSON.stringify({ trigger_key_required: $("kReq").checked }) }); loadAccess(); };
$("kNew").onclick = async () => {
  if (!confirm("Make a new key? Anything using the old key stops working.")) return;
  await api("access", { method: "PUT", body: JSON.stringify({ regenerate: true }) });
  loadAccess();
};
$("kCopy").onclick = () => copyText($("kVal").value, $("kCopy"));

// ---- video
$("eSave").onclick = async () => {
  $("eMsg").textContent = "Saving…";
  const kb = (id) => Math.round((+$(id).value || 0) * 1000);
  const r = await saveSettings({ encoder: {
    mode: $("eMode").value, element: $("eElement").value, bits_per_pixel: +$("eBpp").value,
    min_height: +$("eMinH").value, min_fps: +$("eMinFps").value,
    min_bitrate: kb("eMinB"), start_bitrate: kb("eStartB"), max_bitrate: kb("eMaxB"),
    smooth_mitigation: $("eSmooth").checked, va_memory: $("eVaMem").checked } });
  const rest = showFieldErrors($("video"), r.errors);
  if (!r.ok) {
    $("video").querySelector("details").open = true;
    $("eMsg").textContent = rest.length ? rest[0].message : "Fix the fields marked above.";
    return;
  }
  S = r.settings; fill();
  $("eMsg").textContent = "Saved.";
  setTimeout(showApplied, 1500);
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

load();
loadAccess();
mqttStatus();
setInterval(mqttStatus, 10000);
