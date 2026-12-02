// Admin panel: devices (wall screens) and profiles (saved layouts).
topbar("admin");
const devicesEl = document.getElementById("devices");
const profilesEl = document.getElementById("profiles");
let data = { dashboards: [], devices: [] };
let lastJson = "";
let busy = false;       // an inline form or rename is open: do not re-render under the user

const NAME_RE = /^[a-z0-9][a-z0-9_-]{0,39}$/;

async function poll() {
  try {
    const d = await api("overview");
    const json = JSON.stringify(d);
    try { sessionStorage.setItem("swr:overview", json); } catch { /* storage off */ }
    if (json === lastJson) return;
    data = d;
    if (busy || devicesEl.contains(document.activeElement) || profilesEl.contains(document.activeElement)) return;
    lastJson = json;
    render();
  } catch (e) { /* server restarting; try again */ }
}

function render() {
  renderDevices();
  renderProfiles();
}

function deviceLabel(d) { return d.name || "Screen " + d.code; }

function renderDevices() {
  devicesEl.innerHTML = "";
  if (!data.devices.length) {
    devicesEl.append(el("div", { class: "empty" },
      el("h3", null, "No screens yet"),
      el("p", { class: "hint" }, "On the wall tablet, open this server's address and choose “Use this screen as a display”. " +
        "It shows a short code here; then pick a profile for it."),
    ));
    return;
  }
  for (const d of data.devices) devicesEl.append(deviceCard(d));
}

function profileOptions(select, current) {
  select.append(el("option", { value: "" }, "No profile (waiting page)"));
  for (const p of data.dashboards) select.append(el("option", { value: p.name, selected: p.name === current }, p.name));
}

function deviceCard(d) {
  const card = el("div", { class: "device" + (d.display ? "" : " new") });
  const prof = data.dashboards.find((p) => p.name === d.display);
  const showing = d.display ? (prof ? showingText(prof.state) : "") : "Waiting page";

  const title = el("div", { class: "title" }, el("span", null, deviceLabel(d)),
    d.display ? null : el("span", { class: "badge" }, "Needs a profile"));
  const meta = el("div", { class: "meta" },
    el("span", { class: "row", style: "gap:6px" }, el("span", { class: "dot" + (d.online ? " on" : "") }),
      d.online ? "Online" : "Offline · seen " + ago(d.last_seen)),
    d.w ? el("span", null, `${d.ew} × ${d.eh}` + (d.dpr && d.dpr !== 1 ? ` @${d.dpr}x` : "") +
      (d.rotation ? ` · rotated ${d.rotation}°` : "")) : null,
    el("span", null, showing),
    prof && d.ew && (prof.thumb.width !== d.ew || prof.thumb.height !== d.eh)
      ? el("a", { href: "/edit/" + d.display, title: "Open the editor to match the profile to this screen" },
        `profile is ${prof.thumb.width} × ${prof.thumb.height}`) : null);

  const select = el("select", { "aria-label": "Profile", title: "Profile shown on this screen" });
  profileOptions(select, d.display);
  select.onchange = () => save(d.id, { display: select.value || null });

  const rot = el("select", { "aria-label": "Rotation", title: "Rotate everything this screen shows (clockwise)" },
    ...[0, 90, 180, 270].map((r) => el("option", { value: r, selected: (d.rotation || 0) === r }, r ? `↻ ${r}°` : "Upright")));
  rot.onchange = () => save(d.id, { rotation: +rot.value });

  const controls = el("div", { class: "controls" },
    select, rot,
    el("button", { onclick: () => openNewForm(card, d) }, "New profile…"),
    el("button", { class: "ghost", onclick: () => startRename(title, d) }, "Rename"),
    el("button", { class: "ghost danger", onclick: () => forget(d) }, "Forget"));

  const dl = el("dl", null,
    el("dt", null, "IP"), el("dd", null, d.ip || "?"),
    el("dt", null, "MAC"), el("dd", null, d.mac || (d.via_proxy
      ? "not available: request came through a proxy. This device is remembered by its browser only."
      : "not available: different subnet or proxy. This device is remembered by its browser only.")),
    ...(d.mac_history && d.mac_history.length ? [el("dt", null, "Earlier MACs"),
      el("dd", null, d.mac_history.map((m) => `${m.mac} (until ${new Date(m.until * 1000).toLocaleString()})`).join(", "))] : []),
    el("dt", null, "Browser"), el("dd", null, d.ua || "?"),
    el("dt", null, "First seen"), el("dd", null, d.first_seen ? new Date(d.first_seen * 1000).toLocaleString() : "?"),
    el("dt", null, "Device id"), el("dd", null, el("code", null, d.id)));

  card.append(el("div", { class: "code" }, d.code), el("div", null, title, meta), controls,
    el("details", null, el("summary", null, "Details"), dl));
  return card;
}

async function save(id, body) {
  try {
    await api("devices/" + encodeURIComponent(id), { method: "PUT", body: JSON.stringify(body) });
  } catch (e) { toastError(e); }
  busy = false;
  lastJson = "";
  poll();
}

function startRename(title, d) {
  busy = true;
  const input = el("input", { type: "text", class: "rename", value: d.name || "", placeholder: "Screen " + d.code, maxLength: 60 });
  let finished = false;
  const done = (ok) => {
    if (finished) return;
    finished = true;
    if (ok && input.value !== (d.name || "")) save(d.id, { name: input.value });
    else { busy = false; lastJson = ""; poll(); }
  };
  input.onkeydown = (e) => { if (e.key === "Enter") done(true); if (e.key === "Escape") done(false); };
  input.onblur = () => done(true);
  title.replaceChildren(input);
  input.focus();
  input.select();
}

function openNewForm(card, d) {
  if (card.querySelector(".inline-form")) return;
  busy = true;
  const size = d.ew ? `${d.ew} × ${d.eh}` : "the default size";
  const name = el("input", { type: "text", placeholder: "profile name", pattern: "[a-z0-9][a-z0-9_\\-]{0,39}", required: true });  // HTML patterns use the v flag: escape "-"
  const source = el("select", null, el("option", { value: "" }, `Blank, ${size}`));
  for (const p of data.dashboards) source.append(el("option", { value: p.name }, `Copy of ${p.name}, scaled to ${size}`));
  const err = el("span", { class: "error" });
  const close = () => { form.remove(); busy = false; lastJson = ""; poll(); };
  const form = el("form", { class: "inline-form" },
    name, source, el("button", { class: "primary" }, "Create and bind"),
    el("button", { type: "button", class: "ghost", onclick: close }, "Cancel"), err);
  form.onsubmit = async (e) => {
    e.preventDefault();
    const body = { new_display: name.value.trim() };
    if (source.value) body.duplicate_from = source.value;
    try {
      await api("devices/" + encodeURIComponent(d.id), { method: "PUT", body: JSON.stringify(body) });
      close();
    } catch (ex) { err.textContent = ex.message; }
  };
  card.append(form);
  name.focus();
}

async function forget(d) {
  if (!await askUser(`Forget ${deviceLabel(d)}? If it is still running it will register again as a new screen.`, { danger: true, ok: "Forget" })) return;
  await api("devices/" + encodeURIComponent(d.id), { method: "DELETE" });
  lastJson = "";
  poll();
}

function renderProfiles() {
  profilesEl.innerHTML = "";
  if (!data.dashboards.length) {
    profilesEl.append(el("div", { class: "empty", style: "grid-column:1/-1" },
      el("h3", null, "No profiles yet"),
      el("p", { class: "hint" }, "A profile is a layout of cameras for one screen size. Create a profile below, " +
        "or add a screen first and use “New profile…” on it to start at its exact size.")));
    return;
  }
  for (const p of data.dashboards) profilesEl.append(profileCard(p));
}

function profileCard(p) {
  const url = location.origin + "/d/" + encodeURIComponent(p.name);
  const st = p.state || {};
  const bound = data.devices.filter((d) => d.display === p.name).map(deviceLabel);
  const online = st.viewers > 0;
  const metaBits = [online ? showingText(st) : "Not on any screen right now"];
  if (st.viewers > 1) metaBits.push(st.viewers + " screens");
  metaBits.push(bound.length ? "Bound to " + bound.join(", ") : "No device bound");
  const urlInput = el("input", { type: "text", value: url, readOnly: true, "aria-label": "Permanent link" });
  urlInput.onfocus = () => urlInput.select();
  const copy = el("button", { type: "button" }, "Copy");
  copy.onclick = () => copyText(url, copy);
  return el("div", { class: "profile" },
    el("a", { class: "thumb", href: "/edit/" + p.name, html: thumbSvg(p.thumb), title: "Edit layout" }),
    el("div", { class: "body" },
      el("div", { class: "title" }, el("span", { class: "dot" + (online ? " on" : "") }),
        el("a", { href: "/edit/" + p.name }, p.name),
        p.damaged ? el("span", { class: "error", style: "margin:0" }, "file damaged") : null),
      el("div", { class: "meta" }, metaBits.join(" · ")),
      el("div", { class: "urlbox", title: "Permanent link: use as a kiosk start page or in a Home Assistant iframe" }, urlInput, copy),
      el("div", { class: "actions" },
        el("a", { class: "btn primary", href: "/edit/" + p.name }, "Edit"),
        el("button", { onclick: () => duplicate(p) }, "Duplicate"),
        el("a", { class: "btn ghost", href: url, target: "_blank" }, "Open"),
        el("span", { class: "grow" }),
        el("button", { class: "ghost danger", onclick: () => removeProfile(p, bound) }, "Delete"))));
}

async function duplicate(p) {
  const name = (await askText(`Name for the copy of "${p.name}":`, p.name + "-copy") || "").trim();
  if (!name) return;
  try {
    await api(`displays/${p.name}/duplicate`, { method: "POST", body: JSON.stringify({ name }) });
    lastJson = "";
    poll();
  } catch (e) { toastError(e); }
}

async function removeProfile(p, bound) {
  const extra = bound.length ? `\n${bound.join(", ")} will go back to the waiting page.` : "";
  if (!await askUser(`Delete profile "${p.name}"? Screens using its permanent link will show "not found".${extra}`, { danger: true, ok: "Delete" })) return;
  await api("displays/" + p.name, { method: "DELETE" });
  lastJson = "";
  poll();
}

document.getElementById("create").onsubmit = async (e) => {
  e.preventDefault();
  const name = document.getElementById("newName").value.trim();
  const err = document.getElementById("createError");
  err.textContent = "";
  try {
    if (data.dashboards.some((p) => p.name === name)) throw new Error(`Profile "${name}" already exists`);
    await api("displays/" + name, { method: "PUT", body: JSON.stringify(newLayout()) });
    location.href = "/edit/" + name;
  } catch (ex) { err.textContent = ex.message; }
};

// ------------------------------------------------------------ "Get started" checklist
const setupEl = document.getElementById("setup");
let lastSetup = "";
let setupFull = false;   // opened from the Settings page's "Setup guide": show every step even when complete

function setupStep(n, s, title, body, action) {
  return el("li", { class: "setup-step" + (s.done ? " done" : "") },
    el("span", { class: "setup-mark", title: s.done ? "done" : "to do" }, s.done ? "✓" : String(n)),
    el("div", { class: "grow" }, el("div", { class: "setup-title" }, title,
      el("span", { class: "setup-state" }, s.done ? "done" : "to do")), body ? el("div", { class: "hint" }, ...[].concat(body)) : null),
    action || null);
}

function renderSetup(st) {
  const json = JSON.stringify(st);
  if (json === lastSetup) return;
  lastSetup = json;
  setupEl.innerHTML = "";
  if (st.complete && st.dismissed) { setupEl.hidden = true; return; }
  setupEl.hidden = false;
  const video = el("span", { class: "hint" }, el("span", { class: "dot" + (st.video ? " on" : " warn") }), " Video service: ",
    st.video ? "running" : "not running (dashboard only)");
  if (st.complete && !setupFull) {
    setupEl.append(el("div", { class: "setup-done row" }, el("span", null, "✓ Setup complete."), video,
      el("span", { class: "spacer" }),
      el("button", { class: "ghost", onclick: () => setDismissed(true) }, "Dismiss")));
    return;
  }
  const S = {};
  for (const s of st.steps.concat(st.optional)) S[s.id] = s;
  const link = (href, text) => el("a", { class: "btn", href: href }, text);
  const pw = S.password;
  const steps = [
    setupStep(1, pw, "Set an admin password", pw.done ? "The admin pages need a sign-in." : pw.via === "env" ? [
      "Set the environment variable ", el("code", null, pw.variable || "CAMWALL_ADMIN_PASSWORD"),
      " to your own password (not change-me) in the container's settings. On Unraid: Docker tab, click camwall, ",
      "Edit, fill in “Admin password”, Apply. With Docker Compose: add it under ", el("code", null, "environment:"),
      " and run ", el("code", null, "docker compose up -d"), "."] : [
      "This is the one thing set in the config file. In ", el("code", null, pw.config),
      pw.line ? ` (line ${pw.line}: ` : " (", el("code", null, pw.line_text || 'password = "change-me"'),
      ") put your own password instead of change-me, then restart camwall (",
      el("code", null, "docker compose restart"), "). Or set ", el("code", null, "CAMWALL_ADMIN_PASSWORD"),
      " in the container's environment instead."]),
    setupStep(2, S.cameras, "Add your cameras",
      S.cameras.done ? `${S.cameras.count} camera${S.cameras.count === 1 ? "" : "s"}.` : "RTSP cameras (e.g. Reolink) with their address and password; Test checks each one.",
      link("/cameras#add", "Add camera")),
    setupStep(3, S.mqtt, "Connect Home Assistant (MQTT)",
      S.mqtt.done ? "Connected; the Camwall device appears in Home Assistant." :
        S.mqtt.enabled ? "Switched on but not connected" + (S.mqtt.error ? ": " + S.mqtt.error : ".") :
          "Lets Home Assistant switch screens and show popups.",
      link("/settings#mqtt", "Settings")),
    setupStep(4, S.screen, "Add a wall screen",
      S.screen.done ? `${S.screen.count} screen${S.screen.count === 1 ? "" : "s"} registered.` : [
        "On the wall screen, open ",
        ...(S.screen.urls.length ? S.screen.urls.map((u, i) => [i ? " or " : "", el("code", null, u)]).flat()
          : [el("code", null, "http://<this server's address>:8080/")]),
        " and choose “Use this screen as a display”. It appears below with a short code."]),
    setupStep(5, S.profile, "Create a profile and bind it",
      S.profile.done ? "A screen shows a profile with cameras." :
        "On the screen's card below choose “New profile…” (made at the screen's size), then place the cameras in the editor and save.",
      el("button", { onclick: () => document.getElementById("devicesSection").scrollIntoView({ behavior: "smooth" }) }, "Go to screens")),
  ];
  const opt = (s, title, href, text) => el("li", { class: "setup-opt" + (s.done ? " done" : "") },
    el("span", { class: "setup-mark small" }, s.done ? "✓" : "·"), el("a", { href: href }, title), " ",
    el("span", { class: "faint" }, text));
  setupEl.append(
    el("div", { class: "section-head" }, el("h2", null, "Get started"), el("span", { class: "spacer" }), video,
      st.complete ? el("button", { class: "ghost", onclick: () => { setupFull = false; setDismissed(true); } }, "Dismiss") : null),
    el("ol", { class: "setup-list" }, ...steps),
    el("div", { class: "hint setup-optional-head" }, "Optional"),
    el("ul", { class: "setup-optlist" },
      opt(S.ring, "Ring cameras", "/cameras#ringSettings", "through ring-mqtt or camwall's own Ring sign-in"),
      opt(S.sounds, "Sounds", "/sounds", "your own chimes and announcements"),
      opt(S.popups, "Popups", "/popups", "icons such as “garage open” over the cameras"),
      opt(S.idle, "Idle page", "#profilesSection", "e.g. Immich Kiosk, set in a profile's editor")));
}

async function setDismissed(v) {
  try { renderSetup(await api("setup", { method: "PUT", body: JSON.stringify({ dismissed: v }) })); } catch (e) { /* ignore */ }
}

async function pollSetup() {
  try { renderSetup(await api("setup")); } catch (e) { /* not signed in or restarting */ }
}

if (/[?&]setup=1\b/.test(location.search)) {
  history.replaceState(null, "", "/admin");
  setupFull = true;
  setDismissed(false);   // "Setup guide" link on the Settings page
} else pollSetup();
every(10000, pollSetup);

// first paint from this tab's last answer (stale-while-revalidate), else skeletons
try {
  const cached = JSON.parse(sessionStorage.getItem("swr:overview") || "null");
  if (cached) { data = cached; render(); }
} catch { /* no cache */ }
if (!lastJson && !devicesEl.children.length) {
  devicesEl.replaceChildren(...skeleton(2, "row"));
  profilesEl.replaceChildren(...skeleton(2, "card"));
}
poll();
every(3000, poll);
