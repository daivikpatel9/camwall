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

// ------------------------------------------------------------ feedback helpers
// Errors: the server answers {error, code, message, hint}. This api() replaces
// the one in common.js on admin pages: thrown errors carry .code and .hint and
// their text is always a full sentence (never "undefined"/"null").
async function api(path, options) {
  let res;
  try {
    res = await fetch("/api/" + path, Object.assign({ cache: "no-store" }, options));
  } catch {
    throw Object.assign(new Error("Camwall is not reachable."), { status: 0, code: "offline",
      hint: "Check the network connection; camwall may be restarting." });
  }
  if (res.status === 401) location.href = "/login?next=" + encodeURIComponent(location.pathname);
  if (!res.ok) {
    const b = await res.json().catch(() => ({}));
    throw Object.assign(new Error(b.message || b.error || `The request failed (HTTP ${res.status}).`),
      { status: res.status, code: b.code || "failed", hint: b.hint || "", body: b });
  }
  return res.json();
}

// "message. hint" from an Error or an {error, hint} answer.
function errText(e, fallback) {
  const msg = (e && (e.message || e.error)) || fallback || "Something went wrong.";
  const s = String(msg);
  const hint = e && e.hint ? " " + e.hint : "";
  return (/^(undefined|null|error)$/i.test(s.trim()) ? fallback || "Something went wrong." : s) + hint;
}

function toastHost() {
  let h = document.getElementById("toasts");
  if (!h) { h = el("div", { id: "toasts", class: "toasts", role: "status", "aria-live": "polite" }); document.body.append(h); }
  return h;
}
// toast("Saved", {kind: "ok"|"bad"|"info", hint, timeout, action: {label, onclick}})
function toast(message, opt) {
  opt = typeof opt === "string" ? { kind: opt } : opt || {};
  const kind = opt.kind || "info";
  const t = el("div", { class: "toast " + kind, role: kind === "bad" ? "alert" : "status" },
    el("span", { class: "toast-icon", "aria-hidden": "true" }, kind === "ok" ? "✓" : kind === "bad" ? "!" : "i"),
    el("div", { class: "toast-text" }, el("div", null, String(message || "")),
      opt.hint ? el("div", { class: "toast-hint" }, opt.hint) : null),
    opt.action ? el("button", { class: "ghost", onclick: () => { opt.action.onclick(); close(); } }, opt.action.label) : null,
    el("button", { class: "ghost toast-x", "aria-label": "Dismiss", onclick: () => close() }, "×"));
  const host = toastHost();
  host.append(t);
  while (host.children.length > 4) host.firstChild.remove();
  let timer = setTimeout(close, opt.timeout || (kind === "bad" ? 9000 : 3500));
  t.onmouseenter = () => clearTimeout(timer);
  t.onmouseleave = () => { timer = setTimeout(close, 2500); };
  function close() { clearTimeout(timer); t.classList.add("out"); setTimeout(() => t.remove(), 160); }
  return close;
}
function toastError(e, fallback) {
  if (e && typeof e === "object") return toast(e.message || e.error || fallback, { kind: "bad", hint: e.hint });
  return toast(errText({ message: e }, fallback), "bad");
}

// withBusy: run an async action from a button: disabled while running, a spinner only
// after 250 ms (fast actions never flicker), then a short ✓ or the error.
// Returns the action's result (or undefined after an error, shown as a toast).
async function withBusy(button, fn, opt) {
  opt = opt || {};
  const label = button && button.innerHTML;
  let spin = null;
  if (button) {
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    spin = setTimeout(() => { button.classList.add("is-busy"); if (opt.busyText) button.textContent = opt.busyText; }, 250);
  }
  try {
    const r = await fn();
    if (r && r.error && !r.ok) throw r;
    if (opt.done) toast(typeof opt.done === "function" ? opt.done(r) : opt.done, "ok");
    if (button) flash(button, "ok");
    return r;
  } catch (e) {
    if (opt.onError) opt.onError(e); else toastError(e, opt.failText);
    if (button) flash(button, "bad");
    return undefined;
  } finally {
    clearTimeout(spin);
    if (button) {
      button.classList.remove("is-busy");
      button.removeAttribute("aria-busy");
      if (opt.busyText) button.innerHTML = label;
      button.disabled = false;
    }
  }
}
function flash(node, kind) {
  node.classList.remove("flash-ok", "flash-bad");
  void node.offsetWidth;
  node.classList.add("flash-" + kind);
  setTimeout(() => node.classList.remove("flash-" + kind), 700);
}

// Promise-based confirm / prompt in a styled <dialog> (no native popups).
function askUser(text, opt) {
  opt = opt || {};
  return new Promise((resolve) => {
    const input = opt.input != null ? el("input", { type: "text", value: opt.input, class: "grow" }) : null;
    const ok = el("button", { class: opt.danger ? "primary danger-fill" : "primary", value: "ok" }, opt.ok || "OK");
    const dlg = el("dialog", { class: "ask" },
      el("form", { method: "dialog" },
        opt.title ? el("h3", null, opt.title) : null,
        el("p", { class: "ask-text" }, text),
        input,
        el("div", { class: "row ask-buttons" }, el("button", { value: "cancel", class: "ghost" }, opt.cancel || "Cancel"), ok)));
    dlg.addEventListener("close", () => {
      const yes = dlg.returnValue === "ok";
      dlg.remove();
      resolve(input ? (yes ? input.value.trim() : null) : yes);
    });
    dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close("cancel"); });
    document.body.append(dlg);
    dlg.showModal();
    (input || ok).focus();
    if (input) input.select();
  });
}
const askText = (label, value, opt) => askUser(label, Object.assign({ input: value || "" }, opt));

// "⋯" menus: [{label, onclick, danger, disabled}] in a popover under the button.
function popMenu(anchor, items) {
  document.querySelectorAll(".popmenu").forEach((m) => m.remove());
  const menu = el("div", { class: "popmenu", role: "menu" },
    ...items.filter(Boolean).map((it) => el("button", { role: "menuitem", class: "ghost" + (it.danger ? " danger" : ""),
      disabled: !!it.disabled, onclick: () => { close(); it.onclick(); } }, it.label)));
  const supportsPopover = typeof menu.showPopover === "function";
  if (supportsPopover) menu.setAttribute("popover", "auto");
  document.body.append(menu);
  const r = anchor.getBoundingClientRect();
  const w = Math.max(180, menu.offsetWidth || 180);
  menu.style.left = Math.max(8, Math.min(innerWidth - w - 8, r.right - w)) + "px";
  menu.style.top = Math.min(innerHeight - 8 - items.length * 36, r.bottom + 6) + "px";
  if (supportsPopover) {
    menu.showPopover();
    menu.addEventListener("toggle", (e) => { if (e.newState === "closed") menu.remove(); });
  } else {
    menu.classList.add("open");
    setTimeout(() => document.addEventListener("click", close, { once: true }), 0);
  }
  menu.querySelector("button:not(:disabled)")?.focus();
  menu.addEventListener("keydown", (e) => {
    const bs = [...menu.querySelectorAll("button:not(:disabled)")];
    const i = bs.indexOf(document.activeElement);
    if (e.key === "ArrowDown") { e.preventDefault(); bs[(i + 1) % bs.length]?.focus(); }
    if (e.key === "ArrowUp") { e.preventDefault(); bs[(i - 1 + bs.length) % bs.length]?.focus(); }
    if (e.key === "Escape") close();
  });
  function close() {
    if (supportsPopover) { try { menu.hidePopover(); } catch { /* already closed */ } } else menu.remove();
    anchor.focus();
  }
  return menu;
}
const moreButton = (items, title) => el("button", { class: "ghost icon-btn", title: title || "More actions",
  "aria-haspopup": "menu", onclick: (e) => popMenu(e.currentTarget, typeof items === "function" ? items() : items) }, "⋯");

// Password fields get a show/hide button (added automatically, also to forms built later).
function enhancePasswords(root) {
  for (const inp of (root || document).querySelectorAll("input[type=password]:not([data-reveal])")) {
    inp.dataset.reveal = "1";
    const wrap = el("span", { class: "pw-wrap" });
    inp.replaceWith(wrap);
    const b = el("button", { type: "button", class: "ghost pw-eye", "aria-label": "Show password", title: "Show password",
      onclick: () => {
        const show = inp.type === "password";
        inp.type = show ? "text" : "password";
        b.setAttribute("aria-pressed", String(show));
        b.title = show ? "Hide password" : "Show password";
        b.setAttribute("aria-label", b.title);
        inp.focus();
      } }, el("span", { class: "eye", "aria-hidden": "true" }));
    wrap.append(inp, b);
  }
}

// Inline validation: a field's own constraints (required/min/max/pattern) are
// checked as soon as it loses focus, with the reason under it.
function fieldMessage(inp) {
  const v = inp.validity;
  if (v.valid) return "";
  if (v.valueMissing) return "Required.";
  if (v.badInput) return "Enter a number.";
  if (v.rangeUnderflow) return `At least ${inp.min}.`;
  if (v.rangeOverflow) return `At most ${inp.max}.`;
  if (v.stepMismatch) return "Use a whole number.";
  if (v.typeMismatch) return inp.type === "url" ? "Enter a full address (http://…)." : "Check the format.";
  if (v.patternMismatch) return inp.title || "Check the format.";
  return inp.validationMessage;
}
function validateField(inp) {
  const box = inp.closest(".field, .switch, label, div");
  if (!box) return true;
  box.querySelectorAll(":scope > .field-error.live").forEach((e) => e.remove());
  const msg = fieldMessage(inp);
  inp.toggleAttribute("aria-invalid", !!msg);
  if (msg) box.append(el("p", { class: "field-error live" }, msg));
  return !msg;
}
document.addEventListener("focusout", (e) => {
  const t = e.target;
  if (document.body.classList.contains("admin") && t.matches && t.matches("input:not([type=checkbox]):not([type=range]), select")) validateField(t);
});
document.addEventListener("input", (e) => {
  const t = e.target;
  if (t.matches && t.matches("[aria-invalid]") && t.validity.valid) validateField(t);
});

// Unsaved changes: watch a section; any edit marks it (dot + "Unsaved") until
// markSaved(section). Leaving the page with unsaved edits asks first.
function trackDirty(section, label) {
  const tag = el("span", { class: "chip warn unsaved", hidden: true }, "Unsaved changes");
  (label || section.querySelector(".section-head") || section).append(tag);
  const mark = (e) => {
    if (e.target.closest("[data-nodirty]")) return;
    if (!section.classList.contains("dirty")) { section.classList.add("dirty"); tag.hidden = false; }
  };
  section.addEventListener("input", mark);
  section.addEventListener("change", mark);
}
function markSaved(section) {
  section.classList.remove("dirty");
  const tag = section.querySelector(".unsaved");
  if (tag) tag.hidden = true;
}
addEventListener("beforeunload", (e) => {
  if (document.querySelector("body.admin .dirty")) { e.preventDefault(); e.returnValue = ""; }
});

// Stale-while-revalidate for non-secret GETs: show the last answer at once
// (sessionStorage, this tab only), then refresh. Only for listed paths.
const SWR_OK = new Set(["config", "overview", "health", "popups", "sounds", "audio/players"]);
async function swr(path, render) {
  const key = "swr:" + path;
  let cached = null;
  if (SWR_OK.has(path)) {
    try { cached = JSON.parse(sessionStorage.getItem(key) || "null"); } catch { cached = null; }
    if (cached) render(cached, true);
  }
  const fresh = await api(path);
  if (SWR_OK.has(path)) { try { sessionStorage.setItem(key, JSON.stringify(fresh)); } catch { /* full */ } }
  render(fresh, false);
  return fresh;
}

// Polling that pauses while the tab is hidden and catches up when it is back.
function every(ms, fn) {
  let last = 0;
  const tick = () => { if (!document.hidden) { last = Date.now(); fn(); } };
  const id = setInterval(tick, ms);
  document.addEventListener("visibilitychange", () => { if (!document.hidden && Date.now() - last > ms) tick(); });
  return id;
}

// Skeleton placeholders (shimmer) while a list loads the first time.
const skeleton = (n, cls) => Array.from({ length: n || 3 }, () => el("div", { class: "skel " + (cls || "") }));

// Small "live" status chip: dot + text.
const statusChip = (kind, text, title) => el("span", { class: "chip " + (kind || ""), title: title || "" },
  el("span", { class: "dot " + (kind === "ok" ? "on" : kind === "bad" ? "bad" : kind === "warn" ? "warn" : "") }), text);

// Same-page updates inside a View Transition where supported (instant otherwise).
function transition(fn) {
  if (document.startViewTransition && !matchMedia("(prefers-reduced-motion: reduce)").matches) return document.startViewTransition(fn);
  fn();
  return null;
}

const NAV = [
  ["admin", "/admin", "Screens", "Devices & profiles",
    '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>'],
  ["cameras", "/cameras", "Cameras", "",
    '<path d="M15 10l5-3v10l-5-3z"/><rect x="3" y="6" width="12" height="12" rx="2"/>'],
  ["popups", "/popups", "Popups", "", '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M7 10h6"/>'],
  ["sounds", "/sounds", "Sounds", "", '<path d="M4 10v4h4l5 4V6L8 10z"/><path d="M16 9a4 4 0 010 6"/>'],
  ["health", "/health", "Health", "", '<path d="M3 12h4l3-7 4 14 3-7h4"/>'],
  ["settings", "/settings", "Settings", "",
    '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9L7 7M17 17l2.1 2.1M4.9 19.1L7 17M17 7l2.1-2.1"/>'],
];

// App shell: a sidebar on wide screens, a top bar with a menu on phones (the
// editor keeps its compact top bar). Shows the Home Assistant (MQTT) link status.
function topbar(active, extra) {
  const pill = el("span", { class: "pill", title: "Home Assistant link (MQTT)" }, el("span", { class: "dot" }), el("span", null, "MQTT"));
  const icon = (d) => `<svg class="nav-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" ` +
    `stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
  const prefetched = new Set();
  const nav = el("nav", { class: "nav", id: "mainNav" }, ...NAV.map(([id, href, short, long, svg]) => {
    const a = el("a", { href, class: active === id ? "on" : "", title: id === "health" ? "Cameras, server, network and screens" : long || short,
      html: icon(svg) + (long ? `<span class="long">${long}</span><span class="short">${short}</span>` : `<span>${short}</span>`) });
    if (active === id) a.setAttribute("aria-current", "page");
    // prefetch the page on hover/focus so the click feels instant
    const pre = () => {
      if (prefetched.has(href) || active === id) return;
      prefetched.add(href);
      document.head.append(el("link", { rel: "prefetch", href }));
    };
    a.addEventListener("pointerenter", pre);
    a.addEventListener("focus", pre);
    return a;
  }));
  const menuBtn = el("button", { class: "ghost menu-btn", "aria-label": "Menu", "aria-controls": "mainNav", "aria-expanded": "false",
    onclick: () => {
      const open = document.body.classList.toggle("nav-open");
      menuBtn.setAttribute("aria-expanded", String(open));
    } }, el("span", { class: "burger", "aria-hidden": "true" }));
  const bar = el("header", { class: "topbar" },
    menuBtn,
    el("a", { class: "brand", href: "/admin", html: LOGO + "<span>Camwall</span>" }),
    nav,
    el("span", { class: "spacer" }),
    extra || null,
    pill);
  document.body.prepend(bar);
  document.body.classList.add("has-shell");
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") document.body.classList.remove("nav-open"); });
  enhancePasswords();
  new MutationObserver((muts) => {
    for (const m of muts) for (const n of m.addedNodes) {
      if (n.nodeType === 1 && (n.matches("input[type=password]") || n.querySelector("input[type=password]"))) {
        enhancePasswords(n.parentNode || n);
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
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
      bar.append(el("button", { class: "ghost signout", title: "Sign out", onclick: async (e) => {
        e.currentTarget.textContent = "Signing out…";
        await fetch("/api/logout", { method: "POST" }).catch(() => {});
        location.href = "/login";
      } }, "Sign out"));
    }
  }).catch(() => {});
  const update = async () => {
    let cls = "dot", text = "Home Assistant off", title = "The Home Assistant (MQTT) link is off: Settings > Home Assistant";
    try {
      const m = await api("mqtt");
      if (m.enabled && m.connected) { cls = "dot on"; text = "Home Assistant linked"; title = "MQTT connected"; }
      else if (m.enabled) { cls = "dot warn"; text = "Home Assistant: connecting…"; title = m.last_error || "Connecting to the MQTT broker"; }
      else if (m.last_error) title = m.last_error;
    } catch (e) { cls = "dot bad"; text = "Camwall unreachable"; title = "The page will reconnect on its own"; }
    if (pill.lastChild.textContent !== text) {
      pill.firstChild.className = cls;
      pill.lastChild.textContent = text;
    }
    pill.title = title;
  };
  update();
  every(10000, update);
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
    button.textContent = "Copied ✓";
    flash(button, "ok");
    setTimeout(() => { button.textContent = old; }, 1400);
  }
}

// Show server field errors ([{path, message}]) under the inputs whose
// data-path matches (prefix of the error path). Returns errors not placed.
function showFieldErrors(container, errors, pathMap) {
  container.querySelectorAll(".field-error").forEach((e) => e.remove());
  container.querySelectorAll("[aria-invalid]").forEach((e) => e.removeAttribute("aria-invalid"));
  const rest = [];
  for (const err of errors || []) {
    const path = pathMap ? pathMap(err.path) : err.path;
    const target = path != null && container.querySelector(`[data-path="${CSS.escape(path)}"]`);
    if (target) {
      target.setAttribute("aria-invalid", "");
      target.closest(".field, .switch, label, div").append(el("p", { class: "field-error" }, err.message));
    }
    else rest.push(err);
  }
  return rest;
}

// PUT /api/settings with a partial patch; returns {ok, settings, errors}.
async function saveSettings(patch) {
  let res;
  try {
    res = await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch), cache: "no-store" });
  } catch {
    return { ok: false, errors: [{ path: "", message: "Camwall is not reachable; nothing was saved. Try again in a moment." }] };
  }
  const j = await res.json().catch(() => ({}));
  if (res.status === 401) location.href = "/login?next=" + encodeURIComponent(location.pathname);
  return { ok: res.ok, settings: j.settings, errors: j.errors || (res.ok ? [] : [{ path: "", message: errText(j, "Saving failed.") }]) };
}

// Restart the whole service (streamer exits, container restarts), then wait
// until the web server answers again and reload the page.
async function restartCamwall() {
  if (!await askUser("Screens go dark for a few seconds and reconnect on their own.", { title: "Restart camwall?", ok: "Restart" })) return;
  const r = await fetch("/api/restart", { method: "POST" }).then((x) => x.json()).catch(() => ({ ok: true }));
  if (r.error) { toast("Could not restart: " + r.error, { kind: "bad", hint: r.hint }); return; }
  toast("Restarting camwall… this page reloads when it is back.", { timeout: 60000 });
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
