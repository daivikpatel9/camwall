// Sounds page: the sound library and the screens' audio players.
topbar("sounds");
const listEl = document.getElementById("list");
const playersEl = document.getElementById("players");
let sounds = [];
let players = [];
let busy = false;

async function refresh() {
  try {
    sounds = (await api("sounds")).sounds;
    players = (await api("audio/players")).players;
  } catch { return; }
  if (!busy) render();
}

function render() {
  listEl.innerHTML = "";
  if (!sounds.length) listEl.append(el("div", { class: "empty" }, el("h3", null, "No sounds yet"),
    el("p", { class: "hint" }, "Upload a chime, a doorbell or an announcement.")));
  for (const s of sounds) listEl.append(soundRow(s));
  playersEl.innerHTML = "";
  if (!players.length) playersEl.append(el("div", { class: "empty" }, el("p", { class: "hint" }, "No screens or profiles yet.")));
  for (const p of players) playersEl.append(playerRow(p));
}

function soundRow(s) {
  const name = el("input", { type: "text", value: s.name, maxLength: 60, "aria-label": "Name", class: "grow" });
  const vol = el("input", { type: "range", min: 0, max: 1, step: 0.05, value: s.volume == null ? 1 : s.volume,
    title: "Default volume", style: "width:120px" });
  const save = async (body) => {
    try { await api("sounds/" + s.id, { method: "PUT", body: JSON.stringify(body) }); } catch (e) { toastError(e); }
    busy = false;
    refresh();
  };
  name.onfocus = () => { busy = true; };
  name.onchange = () => save({ name: name.value });
  name.onblur = () => { busy = false; };
  vol.onchange = () => save({ volume: +vol.value });
  const play = el("button", { title: "Play here, in this browser" }, "Preview");
  play.onclick = () => {
    const a = document.getElementById("preview");
    a.pause();
    a.src = s.url;
    a.volume = +vol.value;
    a.play().catch((e) => toast("Cannot play in this browser: " + e.message, "bad"));
  };
  const del = el("button", { class: "ghost danger" }, "Delete");
  del.onclick = async () => {
    if (!await askUser(`Delete sound "${s.name}"? Popups and Home Assistant automations using it will play nothing.`, { danger: true, ok: "Delete" })) return;
    await api("sounds/" + s.id, { method: "DELETE" });
    refresh();
  };
  return el("div", { class: "popup-row" },
    el("div", { class: "grow" }, el("div", { class: "row" }, name, el("span", { class: "faint" }, s.id + " · " + s.type))),
    el("span", { class: "hint" }, "volume"), vol, play, del);
}

function playerRow(p) {
  const sel = el("select", { "aria-label": "Sound" }, ...sounds.map((s) => el("option", { value: s.id }, s.name)));
  const play = el("button", { disabled: !p.online || !sounds.length }, "Play");
  play.onclick = async () => {
    try { await api(`audio/players/${p.id}/play`, { method: "POST", body: JSON.stringify({ sound: sel.value }) }); }
    catch (e) { toastError(e); }
    setTimeout(refresh, 800);
  };
  const stop = el("button", { class: "ghost", disabled: !p.online }, "Stop");
  stop.onclick = async () => { await api(`audio/players/${p.id}/stop`, { method: "POST", body: "{}" }).catch(() => {}); setTimeout(refresh, 500); };
  const vol = el("input", { type: "range", min: 0, max: 1, step: 0.05, value: p.volume, title: "Screen volume", style: "width:110px" });
  vol.onchange = async () => { await api(`audio/players/${p.id}/volume`, { method: "POST", body: JSON.stringify({ volume: +vol.value }) }); refresh(); };
  const stateText = {
    offline: "offline", idle: "ready", playing: "playing" + (p.media ? ": " + p.media.title : ""),
    paused: "paused", blocked: "sound blocked by the browser (tap the screen once)",
  }[p.state] || p.state;
  return el("div", { class: "popup-row" },
    el("span", { class: "dot" + (p.online ? (p.state === "blocked" ? " warn" : " on") : "") }),
    el("div", { class: "grow" }, el("div", { class: "name" }, p.name + " "),
      el("div", { class: "hint" }, `${p.kind === "device" ? "screen" : "profile link viewers"} · ${p.id} · ${stateText}`)),
    sel, play, stop, el("span", { class: "hint" }, "volume"), vol);
}

document.getElementById("file").onchange = async (e) => {
  const f = e.target.files[0];
  e.target.value = "";
  const err = document.getElementById("upErr");
  err.textContent = "";
  if (!f) return;
  if (f.size > 10 * 1024 * 1024) { err.textContent = "That file is larger than 10 MB."; return; }
  const name = (await askText("Name for this sound:", f.name.replace(/\.[^.]+$/, "").replace(/[_-]+/g, " ")) || "").trim();
  if (!name) return;
  const res = await fetch("/api/sounds?name=" + encodeURIComponent(name), { method: "POST", body: f,
    headers: { "Content-Type": f.type || "application/octet-stream" } });
  if (!res.ok) {
    const j = await res.json().catch(() => ({}));
    err.textContent = "Upload failed: " + errText(j, `HTTP ${res.status}.`);
  } else toast(`Added “${name}”.`, "ok");
  refresh();
};

refresh();
every(4000, refresh);
