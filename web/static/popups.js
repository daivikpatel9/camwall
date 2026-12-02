// Popups admin: list, add, edit, delete, test.
topbar("popups");
const $ = (id) => document.getElementById(id);
const POSITIONS = ["top-left", "top", "top-right", "left", "center", "right", "bottom-left", "bottom", "bottom-right"];
let displays = [];
let editing = null; // id being edited, null = new

for (const k of CamIcons.keys) $("picon").add(new Option(k, k));
$("picon").add(new Option("(none)", ""));
for (const p of POSITIONS) $("pposition").add(new Option(p, p));
$("pposition").value = "top-right";

function formData() {
  const chosen = [...document.querySelectorAll("#pdisplays input:checked")].map((el) => el.value);
  return {
    name: $("pname").value.trim(),
    icon: $("picon").value,
    text: $("ptext").value,
    color: $("pcolor").value,
    flash: $("pflash").checked,
    position: $("pposition").value,
    size: $("psize").value,
    seconds: +$("pseconds").value || 0,
    displays: $("pall").checked ? "all" : chosen,
    sound: $("psound").value,
    sound_repeat_seconds: +$("prepeat").value || 0,
  };
}

function preview() {
  const d = formData();
  const el = $("preview");
  el.className = "popup size-medium" + (d.flash ? " flash" : "");
  el.style.color = d.color;
  el.innerHTML = "";
  if (d.icon) {
    const ic = document.createElement("span");
    ic.className = "picon";
    ic.innerHTML = CamIcons.svg(d.icon);
    el.append(ic);
  }
  if (d.text) {
    const tx = document.createElement("span");
    tx.className = "ptext";
    tx.textContent = d.text;
    el.append(tx);
  }
}

function renderDisplays(selected) {
  const box = $("pdisplays");
  box.innerHTML = "";
  for (const n of displays) {
    const label = document.createElement("label");
    label.className = "check";
    const cb = Object.assign(document.createElement("input"), { type: "checkbox", value: n });
    cb.checked = Array.isArray(selected) && selected.includes(n);
    label.append(cb, " " + n);
    box.append(label);
  }
  box.hidden = $("pall").checked;
}

function fill(p) {
  editing = p ? p.id : null;
  $("formTitle").textContent = p ? "Edit popup " + p.id : "New popup";
  if (p) $("form").scrollIntoView({ behavior: "smooth" });
  $("pid").value = p ? p.id : "";
  $("pid").readOnly = !!p;
  $("pname").value = p ? p.name : "";
  $("picon").value = p ? p.icon : "warning";
  $("ptext").value = p ? p.text : "";
  $("pcolor").value = p ? p.color : "#ffcc00";
  $("pflash").checked = p ? p.flash : false;
  $("pposition").value = p ? p.position : "top-right";
  $("psize").value = p ? p.size : "medium";
  $("pseconds").value = p ? p.seconds : 0;
  $("pall").checked = !p || p.displays === "all";
  $("psound").value = p && p.sound ? p.sound : "";
  $("prepeat").value = p ? p.sound_repeat_seconds || 0 : 0;
  renderDisplays(p ? p.displays : []);
  $("pmsg").textContent = "";
  preview();
}

async function refresh() {
  const list = await api("popups");
  const box = $("list");
  box.innerHTML = "";
  if (!list.length) {
    box.append(el("div", { class: "empty" }, el("h3", null, "No popups yet"),
      el("p", { class: "hint" }, "Create one below, e.g. a garage icon that Home Assistant turns on while the door is open.")));
    return;
  }
  for (const p of list) {
    const icon = CamIcons.popupEl(p) || el("span");
    icon.classList.remove("flash");
    const where = p.displays === "all" ? "all profiles" : p.displays.join(", ") || "no profiles";
    const state = p.on ? "on" + (p.seconds_left ? ` · ${Math.ceil(p.seconds_left)} s left` : "") : "off";
    const test = el("button", { onclick: async () => {
      await api(`popups/${p.id}/on`, { method: "POST", body: JSON.stringify({ seconds: 10 }) }); refresh();
    } }, "Test 10 s");
    const off = el("button", { class: "ghost", onclick: async () => { await api(`popups/${p.id}/off`, { method: "POST" }); refresh(); } }, "Turn off");
    const del = el("button", { class: "ghost danger", onclick: async () => {
      if (!await askUser(`Delete popup "${p.id}"? Its Home Assistant switch is removed too.`, { danger: true, ok: "Delete" })) return;
      await api("popups/" + p.id, { method: "DELETE" });
      if (editing === p.id) fill(null);
      refresh();
    } }, "Delete");
    box.append(el("div", { class: "popup-row" }, icon,
      el("div", { class: "grow" }, el("div", { class: "name" }, `${p.name} `, el("span", { class: "faint" }, p.id)),
        el("div", { class: "hint" }, `${where} · ${p.position} · `,
          el("span", { class: "dot" + (p.on ? " on" : ""), style: "margin:0 4px 0 0;vertical-align:middle" }), state)),
      test, p.on ? off : null, el("button", { class: "ghost", onclick: () => fill(p) }, "Edit"), del));
  }
}

$("form").addEventListener("input", preview);
$("form").addEventListener("change", preview);
$("pall").onchange = () => { $("pdisplays").hidden = $("pall").checked; };
$("pnew").onclick = () => { fill(null); $("form").scrollIntoView({ behavior: "smooth" }); $("pid").focus(); };
$("form").onsubmit = async (e) => {
  e.preventDefault();
  const id = $("pid").value.trim();
  const p = await withBusy(e.submitter || $("form").querySelector("button.primary"),
    () => api("popups/" + id, { method: "PUT", body: JSON.stringify(formData()) }),
    { onError: (err) => { $("pmsg").textContent = "Not saved: " + errText(err); } });
  if (p) {
    fill(p);
    $("pmsg").textContent = "Saved.";
    toast(`Popup “${id}” saved.`, "ok");
    refresh();
  }
};

(async () => {
  try { displays = await api("displays"); } catch { displays = []; }
  try {
    for (const s of (await api("sounds")).sounds) $("psound").add(new Option(s.name, s.id));
  } catch { /* older server */ }
  fill(null);
  refresh();
  every(5000, refresh);
})();
