// Shared bits of the admin pages (index, editor, popups). Desktop browsers.
const LOGO = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
  'stroke-linejoin="round"><rect x="2" y="4" width="9" height="7" rx="1"/><rect x="13" y="4" width="9" height="7" rx="1"/>' +
  '<rect x="2" y="13" width="9" height="7" rx="1"/><rect x="13" y="13" width="9" height="7" rx="1"/></svg>';

function el(tag, props, ...children) {
  const e = document.createElement(tag);
  if (props) {
    for (const [k, v] of Object.entries(props)) {
      if (k === "class") e.className = v;
      else if (k === "html") e.innerHTML = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else if (k in e) e[k] = v;
      else e.setAttribute(k, v);
    }
  }
  for (const c of children) if (c != null && c !== false) e.append(c);
  return e;
}

// Top bar with navigation and the Home Assistant (MQTT) link status.
function topbar(active, extra) {
  const pill = el("span", { class: "pill", title: "Home Assistant link (MQTT)" }, el("span", { class: "dot" }), el("span", null, "MQTT"));
  const bar = el("header", { class: "topbar" },
    el("a", { class: "brand", href: "/admin", html: LOGO + "<span>Camwall</span>" }),
    el("nav", { class: "nav" },
      el("a", { href: "/admin", class: active === "admin" ? "on" : "", title: "Devices & profiles" },
        el("span", { class: "long" }, "Devices & profiles"), el("span", { class: "short" }, "Devices")),
      el("a", { href: "/cameras", class: active === "cameras" ? "on" : "" }, "Cameras"),
      el("a", { href: "/popups", class: active === "popups" ? "on" : "" }, "Popups"),
      el("a", { href: "/sounds", class: active === "sounds" ? "on" : "" }, "Sounds"),
      el("a", { href: "/settings", class: active === "settings" ? "on" : "" }, "Settings")),
    el("span", { class: "spacer" }),
    extra || null,
    pill);
  document.body.prepend(bar);
  videoBanner(bar);
  // Login state: sign-out button, or a warning bar while the admin is open.
  fetch("/api/auth", { cache: "no-store" }).then((r) => r.json()).then((a) => {
    if (a.open_mode) {
      bar.after(el("div", { class: "warnbar" },
        el("strong", null, "Admin pages are open to anyone on the network. "),
        ...(a.password_via === "env"
          ? ["Set ", el("code", null, "CAMWALL_ADMIN_PASSWORD"), " in the container's settings (on Unraid: edit the camwall " +
             "container's “Admin password” field; with Docker Compose: its environment) and restart camwall."]
          : ["Set ", el("code", null, "[admin] password"), " in the config file (anything but change-me) and restart camwall."])));
    } else if (a.logged_in) {
      bar.append(el("button", { class: "ghost signout", title: "Sign out", onclick: async () => {
        await fetch("/api/logout", { method: "POST" }).catch(() => {});
        location.href = "/login";
      } }, "Sign out"));
    }
  }).catch(() => {});
  const update = async () => {
    let cls = "dot", text = "MQTT off", title = "The Home Assistant (MQTT) link is off: Settings > Home Assistant";
    try {
      const m = await api("mqtt");
      if (m.enabled && m.connected) { cls = "dot on"; text = "Home Assistant linked"; title = "MQTT connected"; }
      else if (m.enabled) { cls = "dot warn"; text = "MQTT not connected"; title = m.last_error || ""; }
      else if (m.last_error) title = m.last_error;
    } catch (e) { cls = "dot warn"; text = "Server unreachable"; }
    pill.firstChild.className = cls;
    pill.lastChild.textContent = text;
    pill.title = title;
  };
  update();
  setInterval(update, 10000);
}

// Tiny SVG of a layout: canvas + tile rectangles.
function thumbSvg(t) {
  const w = t.width || 1280, h = t.height || 800;
  const sw = Math.max(w, h) / 160;
  let s = `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="xMidYMid meet">` +
    `<rect width="${w}" height="${h}" fill="${/^#[0-9a-f]{6}$/i.test(t.background) ? t.background : "#000"}" stroke="#343c45" stroke-width="${sw}"/>`;
  for (const r of t.tiles || []) {
    s += `<rect x="${+r.x || 0}" y="${+r.y || 0}" width="${+r.w || 0}" height="${+r.h || 0}" fill="#2a3644" stroke="#5aa9ff" stroke-opacity=".6" stroke-width="${sw}"/>`;
  }
  return s + "</svg>";
}

async function copyText(text, button) {
  try { await navigator.clipboard.writeText(text); } catch {
    const ta = el("textarea", { value: text });
    document.body.append(ta); ta.select(); document.execCommand("copy"); ta.remove();
  }
  if (button) {
    const old = button.textContent;
    button.textContent = "Copied";
    setTimeout(() => { button.textContent = old; }, 1400);
  }
}

// Show server field errors ([{path, message}]) under the inputs whose
// data-path matches (prefix of the error path). Returns errors not placed.
function showFieldErrors(container, errors, pathMap) {
  container.querySelectorAll(".field-error").forEach((e) => e.remove());
  const rest = [];
  for (const err of errors || []) {
    const path = pathMap ? pathMap(err.path) : err.path;
    const target = path != null && container.querySelector(`[data-path="${CSS.escape(path)}"]`);
    if (target) target.closest(".field, .switch, label, div").append(el("p", { class: "field-error" }, err.message));
    else rest.push(err);
  }
  return rest;
}

// PUT /api/settings with a partial patch; returns {ok, settings, errors}.
async function saveSettings(patch) {
  const res = await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch), cache: "no-store" });
  const j = await res.json().catch(() => ({}));
  if (res.status === 401) location.href = "/login?next=" + encodeURIComponent(location.pathname);
  return { ok: res.ok, settings: j.settings, errors: j.errors || (res.ok ? [] : [{ path: "", message: j.error || "save failed" }]) };
}

// Restart the whole service (streamer exits, container restarts), then wait
// until the web server answers again and reload the page.
async function restartCamwall() {
  if (!confirm("Restart camwall? Screens go dark for a few seconds and reconnect on their own.")) return;
  const r = await fetch("/api/restart", { method: "POST" }).then((x) => x.json()).catch(() => ({ ok: true }));
  if (r.error) { alert("Could not restart: " + r.error); return; }
  document.body.append(el("div", { class: "warnbar restarting" }, "Restarting camwall… this page reloads when it is back."));
  await new Promise((res) => setTimeout(res, 3000));
  for (;;) {
    try {
      const x = await fetch("/api/auth", { cache: "no-store" });
      if (x.ok) break;
    } catch { /* still down */ }
    await new Promise((res) => setTimeout(res, 1500));
  }
  location.reload();
}

// "Video is not running" banner when the streamer could not start its engine.
async function videoBanner(bar) {
  try {
    const st = await (await fetch("/api/settings/status", { cache: "no-store" })).json();
    const env = (st.errors || []).filter((e) => e.path === "environment" && e.level !== "warning");
    if (env.length) {
      bar.after(el("div", { class: "warnbar" }, el("strong", null, "Video is not running: "),
        env.map((e) => e.message).join("; ") + " ", el("button", { onclick: restartCamwall }, "Restart")));
    }
  } catch { /* not logged in or server restarting */ }
}

function ago(ts) {
  if (!ts) return "never";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "just now";
  if (s < 3600) return Math.round(s / 60) + " min ago";
  if (s < 86400) return Math.round(s / 3600) + " h ago";
  return Math.round(s / 86400) + " d ago";
}

function showingText(st) {
  if (!st) return "";
  const e = st.effective || "";
  if (e === "cameras") return "Cameras";
  if (e === "idle") return "Idle page";
  if (e.startsWith("camera:")) return "Camera " + e.slice(7);
  return e;
}
