// Profile editor: a WYSIWYG preview of the screen with live (or demo) video.
// The frame is the screen's viewport; the layout canvas sits inside it with
// the profile's stretch / letterbox / cut applied exactly as view.js does.
const $ = (id) => document.getElementById(id);
const name = displayNameFromPath();
const stageArea = $("stageArea");
const frame = $("frame");
const canvas = $("editCanvas");
const MIN = 20;
const SNAP_PX = 7;           // edge snapping distance in screen pixels

let layout = newLayout();
let savedJson = "";
let cameras = [];
let selected = null;         // tile id
let undo = [], redo = [];
let frameSize = null;        // {w, h} of the previewed screen
let sizes = [];              // detected screens [{key, label, w, h, note}]
let frameKey = "canvas";
let geo = { k: 1, px: 1, py: 1 };
let Player = CamPlayer;
let previewOn = false, idleOn = false, popupsOn = false;
const tileEls = new Map();   // tile id -> {el, video, cap, status, handles, cam, fit}
let guides = [];

const tile = (id) => layout.tiles.find((t) => t.id === id);
const camName = (id) => (cameras.find((c) => c.id === id) || {}).name || id || "(no camera)";
const camInfo = (id) => cameras.find((c) => c.id === id);
const shapeKnown = (id) => { const c = camInfo(id); return !!(c && c.width && c.height); };
function aspectOf(id) {
  const c = camInfo(id);
  return c && c.width && c.height ? c.width / c.height : LayoutMath.DEFAULT_ASPECT;
}
let adjust = false;        // "Adjust picture": drag moves the picture inside the selected tile
// A playing video tells us the camera's real shape; remember it (server + here).
function learnShape(cam, video) {
  const vw = video.videoWidth, vh = video.videoHeight, c = camInfo(cam);
  if (!c || !vw || !vh || Player === CamDemo || (c.width === vw && c.height === vh)) return;
  c.width = vw; c.height = vh;
  api(`cameras/${encodeURIComponent(cam)}/aspect`, { method: "POST", body: JSON.stringify({ width: vw, height: vh }) }).catch(() => {});
  render();
}

// ------------------------------------------------------------ top bar
const saveState = el("span", { id: "saveState" });
const undoBtn = el("button", { class: "ghost", title: "Undo (Ctrl+Z)", onclick: () => doUndo() }, "Undo");
const redoBtn = el("button", { class: "ghost", title: "Redo (Ctrl+Shift+Z)", onclick: () => doRedo() }, "Redo");
const saveBtn = el("button", { class: "primary", title: "Save (Ctrl+S)", onclick: () => save() }, "Save");
topbar("admin", el("div", { class: "savebar" },
  el("span", { class: "hint" }, "Profile "), el("strong", null, name),
  el("a", { class: "btn ghost", href: "/d/" + name, target: "_blank" }, "Open view"),
  saveState, undoBtn, redoBtn, saveBtn));

// ------------------------------------------------------------ history / dirty
function snapshot() { return JSON.stringify(layout); }
function commit() {
  undo.push(snapshot());
  if (undo.length > 200) undo.shift();
  redo = [];
}
function restore(json) {
  layout = normalizeLayout(JSON.parse(json));
  if (selected && !tile(selected)) selected = null;
  render();
}
function doUndo() { if (undo.length) { redo.push(snapshot()); restore(undo.pop()); } }
function doRedo() { if (redo.length) { undo.push(snapshot()); restore(redo.pop()); } }
function isDirty() { return snapshot() !== savedJson; }
function updateSaveState(msg) {
  const dirty = isDirty();
  saveState.className = dirty ? "dirty" : "";
  saveState.textContent = msg || (dirty ? "Unsaved changes" : "Saved");
  undoBtn.disabled = !undo.length;
  redoBtn.disabled = !redo.length;
}

// ------------------------------------------------------------ geometry
function clampTile(t) {
  t.w = Math.max(MIN, Math.min(Math.round(t.w), layout.width));
  t.h = Math.max(MIN, Math.min(Math.round(t.h), layout.height));
  t.x = Math.max(0, Math.min(Math.round(t.x), layout.width - t.w));
  t.y = Math.max(0, Math.min(Math.round(t.y), layout.height - t.h));
}

function currentFrame() {
  const s = sizes.find((x) => x.key === frameKey);
  return s ? { w: s.w, h: s.h } : { w: layout.width, h: layout.height };
}

function layoutFrame() {
  frameSize = currentFrame();
  const aw = stageArea.clientWidth - 64, ah = stageArea.clientHeight - 64;
  const k = Math.max(0.05, Math.min(aw / frameSize.w, ah / frameSize.h));
  const tr = canvasTransform(layout.fit, layout.width, layout.height, frameSize.w, frameSize.h);
  geo = { k, px: k * tr.sx, py: k * tr.sy,
    tr: { sx: tr.sx, sy: tr.sy, tx: (frameSize.w - layout.width * tr.sx) / 2, ty: (frameSize.h - layout.height * tr.sy) / 2 } };
  frame.style.width = frameSize.w * k + "px";
  frame.style.height = frameSize.h * k + "px";
  frame.style.background = layout.background;
  canvas.style.width = layout.width + "px";
  canvas.style.height = layout.height + "px";
  canvas.style.background = layout.background;
  canvas.style.transform = `scale(${k}) ${tr.css}`;
}

// ------------------------------------------------------------ stage
function syncTiles() {
  const seen = new Set();
  layout.tiles.forEach((t, i) => {
    seen.add(t.id);
    let r = tileEls.get(t.id);
    if (!r) {
      const e = el("div", { class: "etile" });
      e.dataset.id = t.id;
      const video = el("video", { muted: true, autoplay: true, playsInline: true });
      video.style.position = "absolute";
      const learn = () => { const tt = tile(e.dataset.id); if (tt) { learnShape(tt.camera, video); placeVideo(tt, video); } };
      video.addEventListener("loadedmetadata", learn);
      video.addEventListener("resize", learn);
      const status = el("div", { class: "tstatus" });
      const cap = el("div", { class: "cap" });
      const handles = ["nw", "ne", "sw", "se"].map((d) => {
        const h = el("div", { class: "handle " + d });
        h.dataset.dir = d;
        return h;
      });
      const ind = makeLiveIndicator(video);   // as on the wall (view.js)
      e.append(video, status, ind.el, el("div", { class: "outline" }), cap, ...handles);
      canvas.append(e);
      r = { el: e, video, cap, status, handles, cam: null, ind };
      tileEls.set(t.id, r);
    }
    // Live indicator exactly as the wall shows it: its setting, its corner and
    // its size on the real screen (the preview then scales it down with the rest).
    const liveMode = t.camera ? liveModeFor(layout, t) : "off";
    r.ind.setOptions(liveMode, liveCornerFor(layout, t));
    const scr = Math.min(geo.tr.sx, geo.tr.sy) || 1;
    r.ind.setSize(liveFontPx(Math.min(t.w, t.h) * scr) / scr);
    const e = r.el;
    e.classList.toggle("sel", t.id === selected);
    Object.assign(e.style, { left: t.x + "px", top: t.y + "px", width: t.w + "px", height: t.h + "px", zIndex: i + 1 });
    e.style.background = layout.background;
    e.style.borderRadius = t.radius > 0 ? t.radius + "px" : "";
    placeVideo(t, r.video);
    // Keep captions and handles a constant on-screen size despite the scaling.
    const ix = 1 / geo.px, iy = 1 / geo.py;
    r.cap.style.transform = `scale(${ix}, ${iy})`;
    let info = `${t.w}×${t.h} · ${t.fit}`;
    if (t.fit === "cut") info += ` · crops ${Math.round(LayoutMath.cropFraction(t.w, t.h, aspectOf(t.camera), t.zoom) * 100)}%`;
    if (t.camera && !shapeKnown(t.camera)) info += " · shape not yet known";
    r.cap.replaceChildren(camName(t.camera) + (t.large ? " ★" : ""), el("small", null, info));
    r.status.style.transform = `scale(${ix}, ${iy})`;
    for (const h of r.handles) { h.style.width = 12 * ix + "px"; h.style.height = 12 * iy + "px"; }
    if (r.cam !== t.camera && !document.hidden) {
      r.cam = t.camera;
      if (r.snap) { r.snap.destroy(); r.snap.img.remove(); r.snap = null; }
      if (t.camera) {
        const ci = camInfo(t.camera) || {};
        let last = null;
        const onState = (state, detail) => {
          last = [state, detail];
          const playing = state === "playing";
          snap.setPlaying(playing);
          const why = camStateText(camInfo(t.camera), state, detail);
          r.status.textContent = playing ? "" : camName(t.camera) + " · " + why;
          // the same words as the wall: a still on screen gets reason + age in the pill
          const still = !playing && snap.shown(), age = still ? stillAge((camInfo(t.camera) || {}).still_at) : "";
          r.ind.update(playing, still ? why + (age ? ` · ${age} ago` : "") : "");
        };
        const snap = r.snap = makeSnapshot(t.camera, !!ci.has_snapshot, { onChange: () => { if (last) onState(...last); } });
        r.video.after(snap.img);
        placeVideo(t, r.video);
        Player.attach(r.video, t.camera, onState);
      } else { Player.detach(r.video); r.status.textContent = "no camera"; r.ind.update(false, ""); }
    }
  });
  for (const [id, r] of tileEls) {
    if (seen.has(id)) continue;
    Player.detach(r.video);
    if (r.snap) r.snap.destroy();
    r.ind.destroy();
    r.el.remove();
    tileEls.delete(id);
  }
  drawGuides();
  sendHints();
  const cov = LayoutMath.coverage(layout.tiles, aspectOf, frameSize.w, frameSize.h, geo.tr);
  $("coverage").textContent = `Screen used: ${Math.round(cov * 100)}%`;
}

function placeVideo(t, video) {
  const a = video.videoWidth && video.videoHeight ? video.videoWidth / video.videoHeight : aspectOf(t.camera);
  const p = LayoutMath.pictureRect(t.fit, t.w, t.h, a, t.zoom, t.fx, t.fy);
  const box = { left: p.x + "px", top: p.y + "px", width: p.w + "px", height: p.h + "px" };
  Object.assign(video.style, box, { objectFit: "fill" });
  const r = tileEls.get(t.id);
  if (r && r.snap) {
    Object.assign(r.snap.img.style, box);
    r.snap.setWidth(p.w * geo.px * (window.devicePixelRatio || 1));   // a tile-sized still, not the full picture
  }
}

function sendHints() {
  const map = {};
  const dpr = window.devicePixelRatio || 1;
  for (const t of layout.tiles) {
    if (!t.camera || !(t.w > 0 && t.h > 0)) continue;
    const c = camInfo(t.camera) || {};
    const { w, h } = LayoutMath.hintSize(t, aspectOf(t.camera), geo.px, geo.py, dpr, c.width, c.height);
    if (!(w > 0 && h > 0)) continue;   // never send zero-size tiles
    if (!map[t.camera] || w * h > map[t.camera].w * map[t.camera].h) map[t.camera] = { w, h, fit: t.fit };
  }
  // A hidden editor tab must not keep (on-demand) cameras running.
  Player.setTiles(document.hidden ? {} : map);
}

function drawGuides() {
  canvas.querySelectorAll(".guide").forEach((g) => g.remove());
  for (const g of guides) {
    const d = el("div", { class: "guide" });
    if (g.axis === "x") Object.assign(d.style, { left: g.pos + "px", top: 0, width: 1 / geo.px + "px", height: layout.height + "px" });
    else Object.assign(d.style, { top: g.pos + "px", left: 0, height: 1 / geo.py + "px", width: layout.width + "px" });
    canvas.append(d);
  }
}

// Ends all sessions and sends an EMPTY hint (by beacon when the page is
// going away) so the editor never holds encoders or on-demand cameras.
function stopVideo(e) {
  Player.stopAll(e === true || !!(e && e.type === "pagehide"));
  for (const r of tileEls.values()) {
    r.cam = null;
    if (r.snap) { r.snap.destroy(); r.snap.img.remove(); r.snap = null; }
    r.ind.update(false, "idle");
  }
}

// ------------------------------------------------------------ overlays
async function renderOverlays() {
  frame.classList.toggle("preview", previewOn);
  $("tPreview").classList.toggle("on", previewOn);
  $("tIdle").classList.toggle("on", idleOn);
  $("tPopups").classList.toggle("on", popupsOn);
  $("tIdle").disabled = !layout.idle_url;
  $("tIdle").title = layout.idle_url ? "Show the idle page over the cameras" : "Set an idle page URL first";
  let idle = $("frameIdle");
  if (idleOn && layout.idle_url) {
    if (!idle) { idle = el("iframe", { id: "frameIdle" }); frame.append(idle); }
    if (idle.getAttribute("src") !== layout.idle_url) idle.src = layout.idle_url;
    Object.assign(idle.style, { width: frameSize.w + "px", height: frameSize.h + "px", transform: `scale(${geo.k})` });
  } else if (idle) idle.remove();
  const layer = $("framePopups");
  layer.hidden = !popupsOn;
  if (popupsOn) {
    let list = [];
    try {
      const all = await api("popups");
      const applies = (p) => p.displays === "all" || p.displays.includes(name);
      const on = all.filter((p) => p.on && (p.active_display ? p.active_display === name : applies(p)));
      list = on.length ? on : all.filter(applies);
    } catch { /* ignore */ }
    CamIcons.renderPopups(layer, list, Math.min(frameSize.w, frameSize.h) / 100 * geo.k);
  }
}

// ------------------------------------------------------------ sidebar
function setVal(id, v) { const e = $(id); if (document.activeElement !== e) e.value = v; }

function renderSide() {
  const list = $("tileList");
  list.innerHTML = "";
  if (!layout.tiles.length) {
    list.append(el("li", { class: "dim", style: "cursor:default" }, ...(cameras.length ? ["No cameras yet. Add one below."]
      : ["No cameras are set up yet. ", el("a", { href: "/cameras#add" }, "Add your cameras"), " first."])));
  }
  layout.tiles.forEach((t) => {
    const li = el("li", { class: t.id === selected ? "sel" : "", onclick: () => select(t.id) },
      el("span", null, camName(t.camera)), el("span", { class: "dim" }, `${t.w}×${t.h}`));
    list.append(li);
  });
  const t = tile(selected);
  $("tileProps").hidden = !t;
  if (t) {
    setVal("tcam", t.camera);
    setVal("tx", t.x); setVal("ty", t.y); setVal("tw", t.w); setVal("th", t.h);
    for (const b of $("tfit").children) b.classList.toggle("on", b.dataset.fit === t.fit);
    $("tlabel").checked = !!t.label;
    setVal("tlive", LIVE_MODES.includes(t.live_indicator) ? t.live_indicator : "");
    $("tlarge").checked = !!t.large;
    setVal("tradius", t.radius || 0);
    setVal("tzoom", t.zoom || 1);
    $("tzoomVal").textContent = (t.zoom || 1).toFixed(2) + "×";
    $("tzoomRow").hidden = t.fit !== "cut";
    $("pictureBox").hidden = t.fit === "stretch";
    $("tadjust").classList.toggle("primary", adjust);
    $("tcrop").textContent = t.fit === "cut"
      ? `crops ${Math.round(LayoutMath.cropFraction(t.w, t.h, aspectOf(t.camera), t.zoom) * 100)}% of the picture` : "";
  }
  setVal("dgap", layout.gap || 0);
  setVal("dw", layout.width); setVal("dh", layout.height);
  setVal("dfit", layout.fit); setVal("dbg", layout.background);
  setVal("didle", layout.idle_url); setVal("ddefault", layout.default);
  setVal("dlive", layout.live_indicator); setVal("dlivecorner", layout.live_corner);
  const size = `${layout.width}x${layout.height}`;
  setVal("preset", [...$("preset").options].some((o) => o.value === size) ? size : "");
  renderDetected();
}

function renderDetected() {
  const box = $("detected");
  box.innerHTML = "";
  if (!sizes.length) {
    box.append(el("span", null, "No screen has reported its size yet. Open this profile on the screen " +
      "(bind a device to it, or open its permanent link) and its size appears here."));
  }
  for (const s of sizes) {
    box.append(el("div", { class: "d" }, el("span", { class: "dot" + (s.online ? " on" : "") }),
      el("span", null, `${s.label} reports ${s.w} × ${s.h}`), s.note ? el("span", { class: "faint" }, s.note) : null));
  }
  if (sizes.length) box.append(el("span", { class: "faint" },
    "Inside a Home Assistant iframe the reported size is the iframe's, which is the right one to design for."));
  const sel = $("frameSel");
  const opts = [{ key: "canvas", text: `Canvas ${layout.width} × ${layout.height}` }]
    .concat(sizes.map((s) => ({ key: s.key, text: `${s.label} · ${s.w} × ${s.h}` })));
  const sig = JSON.stringify(opts);
  if (sel.dataset.sig !== sig) {
    sel.dataset.sig = sig;
    sel.replaceChildren(...opts.map((o) => el("option", { value: o.key }, o.text)));
  }
  sel.value = frameKey;
  const m = $("mismatch");
  const s = sizes.find((x) => x.key === frameKey);
  m.hidden = !(s && (s.w !== layout.width || s.h !== layout.height));
  if (!m.hidden) {
    m.replaceChildren(
      el("div", null, `${s.label} is ${s.w} × ${s.h}; the layout is ${layout.width} × ${layout.height}, ` +
        `so the screen shows it ${{ letterbox: "letterboxed", stretch: "stretched", cut: "cropped" }[layout.fit]}.`),
      el("div", { class: "row" }, el("button", { onclick: () => matchDevice(s) }, "Match device"),
        el("span", { class: "faint" }, "Resizes the canvas and scales the cameras.")));
  }
}

function render() {
  layoutFrame();
  syncTiles();
  renderSide();
  renderOverlays();
  updateSaveState();
}

function select(id) {
  selected = id;
  render();
}

// ------------------------------------------------------------ edits
function change(fn) {
  commit();
  fn();
  layout.tiles.forEach(clampTile);
  render();
}

function matchDevice(s) {
  change(() => {
    const fx = s.w / layout.width, fy = s.h / layout.height;
    for (const t of layout.tiles) { t.x *= fx; t.w *= fx; t.y *= fy; t.h *= fy; }
    layout.width = s.w;
    layout.height = s.h;
  });
}

function onTile(id, apply, ev) {
  $(id).addEventListener(ev || "change", () => {
    const t = tile(selected);
    if (t) change(() => apply(t, $(id)));
  });
}
onTile("tcam", (t, e) => { t.camera = e.value; });
onTile("tx", (t, e) => { t.x = +e.value; });
onTile("ty", (t, e) => { t.y = +e.value; });
onTile("tw", (t, e) => { t.w = +e.value; });
onTile("th", (t, e) => { t.h = +e.value; });
onTile("tlabel", (t, e) => { t.label = e.checked; });
onTile("tlive", (t, e) => { if (e.value) t.live_indicator = e.value; else delete t.live_indicator; });
$("tfit").addEventListener("click", (e) => {
  const fit = e.target.dataset.fit, t = tile(selected);
  if (fit && t && t.fit !== fit) change(() => { t.fit = fit; });
});

function onDisplay(id, apply) {
  $(id).addEventListener("change", () => change(() => {
    apply($(id));
    layout.width = Math.max(100, Math.min(7680, Math.round(layout.width) || 1280));
    layout.height = Math.max(100, Math.min(4320, Math.round(layout.height) || 800));
  }));
}
onDisplay("dw", (e) => { layout.width = +e.value; });
onDisplay("dh", (e) => { layout.height = +e.value; });
onDisplay("dfit", (e) => { layout.fit = e.value; });
onDisplay("dbg", (e) => { layout.background = e.value; });
onDisplay("didle", (e) => {
  let u = e.value.trim();
  // "192.168.1.10:3000" or "immich.local:3000" -> http://...; other schemes are refused on save.
  if (u && !/^[a-z][a-z0-9+-]*:(?!\d)/i.test(u)) u = "http://" + u;
  layout.idle_url = u;
  e.value = u;
  checkIdle();
});

// "Can the wall show this idle page?" Asked of the server (it fetches the page's headers);
// never blocks saving.
let idleCheckSeq = 0;
async function checkIdle() {
  const out = $("idleResult");
  const url = layout.idle_url;
  const seq = ++idleCheckSeq;
  if (!url) { out.hidden = true; return; }
  out.hidden = false;
  out.className = "idle-check";
  out.textContent = "Checking the idle page…";
  let r;
  try {
    r = await api("idle-check", { method: "POST", body: JSON.stringify({ url }) });
  } catch (e) { r = { reachable: false, embeddable: null, reason: "Could not check: " + e.message, warnings: [] }; }
  if (seq !== idleCheckSeq) return;
  showIdleResult(r);
}
function showIdleResult(r) {
  const out = $("idleResult");
  const bad = r.embeddable === false || !r.reachable || (r.warnings || []).length;
  out.hidden = false;
  out.className = "idle-check " + (bad ? "bad" : r.embeddable ? "ok" : "");
  out.textContent = [r.reason].concat(r.warnings || []).filter(Boolean).join(" ");
}
$("idleCheck").onclick = checkIdle;
onDisplay("ddefault", (e) => { layout.default = e.value; });
onDisplay("dlive", (e) => { layout.live_indicator = e.value; });
onDisplay("dlivecorner", (e) => { layout.live_corner = e.value; });
onDisplay("dgap", (e) => { layout.gap = Math.max(0, Math.min(200, +e.value || 0)); });
onDisplay("preset", (e) => { if (e.value) [layout.width, layout.height] = e.value.split("x").map(Number); });

function newTile(props) {
  const camera = (props && props.camera) || $("addCam").value || (cameras[0] || {}).id || "";
  const w = Math.round(layout.width / 2);
  return Object.assign({
    id: "t" + Date.now().toString(36) + Math.floor(Math.random() * 1e6).toString(36),
    camera, x: 0, y: 0, w, h: Math.round(Math.min(layout.height, w / aspectOf(camera))),
    fit: "letterbox", label: false,
  }, props);
}
function addTile(props) {
  const t = newTile(props);
  change(() => { layout.tiles.push(t); });
  select(t.id);
}
function removeSelected() {
  if (!tile(selected)) return;
  change(() => { layout.tiles = layout.tiles.filter((t) => t.id !== selected); });
  select(null);
}
function reorder(toFront) {
  const t = tile(selected);
  if (!t) return;
  change(() => {
    layout.tiles = layout.tiles.filter((x) => x !== t);
    toFront ? layout.tiles.push(t) : layout.tiles.unshift(t);
  });
}

$("add").onclick = () => addTile({});
$("del").onclick = removeSelected;
$("front").onclick = () => reorder(true);
$("back").onclick = () => reorder(false);
$("dup").onclick = () => {
  const t = tile(selected);
  if (!t) return;
  const copy = Object.assign({}, t, { x: t.x + 20, y: t.y + 20 });
  delete copy.id;      // newTile() gives the copy its own id
  delete copy.large;   // only one tile can be the favoured one
  addTile(copy);
};
$("fitShape").onclick = () => {
  const t = tile(selected);
  if (t) change(() => { t.h = Math.round(t.w / aspectOf(t.camera)); });
};
$("fillW").onclick = () => {
  const t = tile(selected);
  if (t) change(() => { t.x = 0; t.w = layout.width; if (t.fit === "letterbox") t.h = Math.round(t.w / aspectOf(t.camera)); });
};
$("fillH").onclick = () => {
  const t = tile(selected);
  if (t) change(() => { t.y = 0; t.h = layout.height; if (t.fit === "letterbox") t.w = Math.round(t.h * aspectOf(t.camera)); });
};
onTile("tradius", (t, e) => { t.radius = Math.max(0, +e.value || 0); });
onTile("tlarge", (t, e) => {
  for (const x of layout.tiles) if (x !== t) delete x.large;
  t.large = e.checked;
});
// Zoom slider: one undo step per slider gesture.
$("tzoom").addEventListener("pointerdown", () => { if (tile(selected)) commit(); });
$("tzoom").addEventListener("keydown", () => { if (tile(selected)) commit(); });
$("tzoom").addEventListener("input", () => {
  const t = tile(selected);
  if (!t) return;
  t.zoom = +$("tzoom").value;
  syncTiles(); renderSide(); updateSaveState();
});
$("treset").onclick = () => {
  const t = tile(selected);
  if (t) change(() => { t.zoom = 1; t.fx = 0.5; t.fy = 0.5; });
};
$("tadjust").onclick = () => { adjust = !adjust; render(); };

// ---- auto arrange: keep each picture's real shape, minimise black space
function autoArrange(fill) {
  change(() => {
    let ts = layout.tiles.filter((t) => t.camera);
    if (!ts.length) ts = tilesFor(Math.min(cameras.length, 8));
    if (!ts.length) return;
    const W = layout.width, H = layout.height, gap = layout.gap || 0;
    const aspects = ts.map((t) => aspectOf(t.camera));
    const best = LayoutMath.autoArrange(aspects, W, H, { gap, large: ts.findIndex((t) => t.large) });
    if (!best) return;
    const rects = fill ? LayoutMath.fillCompletely(best, aspects, W, H, gap).rects : best.rects;
    ts.forEach((t, i) => {
      const r = rects[i];
      Object.assign(t, { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.w), h: Math.round(r.h),
        fit: fill ? "cut" : "letterbox", zoom: 1, fx: 0.5, fy: 0.5 });
    });
  });
}
$("lAuto").onclick = () => autoArrange(false);
$("lAutoFill").onclick = () => autoArrange(true);

// ---- one-click arrangements, built from the cameras already added
function tilesFor(n) {
  const have = layout.tiles.slice(0, n);
  const used = new Set(layout.tiles.map((t) => t.camera));
  const spare = cameras.filter((c) => !used.has(c.id));
  while (have.length < n && spare.length) {
    const t = newTile({ camera: spare.shift().id });
    layout.tiles.push(t);
    have.push(t);
  }
  return have;
}
$("lFill").onclick = () => change(() => {
  const t = tile(selected) || tilesFor(1)[0];
  if (!t) return;
  Object.assign(t, { x: 0, y: 0, w: layout.width, h: layout.height });
  layout.tiles = layout.tiles.filter((x) => x !== t).concat([t]);
});
$("lGrid").onclick = () => change(() => {
  const W = layout.width, H = layout.height, hw = Math.round(W / 2), hh = Math.round(H / 2);
  tilesFor(4).forEach((t, i) => Object.assign(t, {
    x: i % 2 ? hw : 0, y: i < 2 ? 0 : hh, w: i % 2 ? W - hw : hw, h: i < 2 ? hh : H - hh,
  }));
});
$("lSide").onclick = () => change(() => {
  const ts = tilesFor(Math.max(2, Math.min(4, layout.tiles.length || 4)));
  if (!ts.length) return;
  const W = layout.width, H = layout.height;
  const main = ts.length > 1 ? Math.round(W * 0.75) : W;
  Object.assign(ts[0], { x: 0, y: 0, w: main, h: H });
  const rest = ts.slice(1);
  rest.forEach((t, i) => {
    const y0 = Math.round(H * i / rest.length), y1 = Math.round(H * (i + 1) / rest.length);
    Object.assign(t, { x: main, y: y0, w: W - main, h: y1 - y0 });
  });
});

// ------------------------------------------------------------ drag / resize / snap
function snapTargets(axis, exclude) {
  const L = axis === "x" ? layout.width : layout.height;
  const out = [0, L / 2, L];
  for (const t of layout.tiles) {
    if (t === exclude) continue;
    if (axis === "x") out.push(t.x, t.x + t.w); else out.push(t.y, t.y + t.h);
  }
  return out;
}
// Best snap of any of `edges` onto a target: returns {delta, pos} or null.
function bestSnap(edges, targets, thresh) {
  let best = null;
  for (const e of edges) for (const p of targets) {
    const d = p - e;
    if (Math.abs(d) <= thresh && (!best || Math.abs(d) < Math.abs(best.delta))) best = { delta: d, pos: p };
  }
  return best;
}
function grid(v) {
  const g = +$("snap").value || 0;
  return g > 0 ? Math.round(v / g) * g : Math.round(v);
}

let drag = null;
frame.addEventListener("pointerdown", (e) => {
  if (previewOn) return;
  const te = e.target.closest(".etile");
  if (!te) { if (selected) select(null); return; }
  const t = tile(te.dataset.id);
  const panning = adjust && selected === t.id && !e.target.dataset.dir && t.fit !== "stretch";
  if (selected !== t.id) select(t.id);
  drag = { t, dir: panning ? "pan" : e.target.dataset.dir || "move", px: e.clientX, py: e.clientY,
    x: t.x, y: t.y, w: t.w, h: t.h, moved: false,
    pic: LayoutMath.pictureRect(t.fit, t.w, t.h, aspectOf(t.camera), t.zoom, t.fx, t.fy) };
  frame.setPointerCapture(e.pointerId);
  e.preventDefault();
});
frame.addEventListener("pointermove", (e) => {
  if (!drag) return;
  const dx = (e.clientX - drag.px) / geo.px, dy = (e.clientY - drag.py) / geo.py;
  if (!drag.moved) {
    if (Math.abs(e.clientX - drag.px) + Math.abs(e.clientY - drag.py) < 3) return;
    drag.moved = true;
    commit();
  }
  const { t, dir } = drag;
  const tx = SNAP_PX / geo.px, ty = SNAP_PX / geo.py;
  const X = snapTargets("x", t), Y = snapTargets("y", t);
  guides = [];
  if (dir === "pan") {
    // Move the picture inside the tile: the focal point follows the drag.
    const p = drag.pic;
    if (Math.abs(t.w - p.w) > 0.5) t.fx = Math.max(0, Math.min(1, (p.x + dx) / (t.w - p.w)));
    if (Math.abs(t.h - p.h) > 0.5) t.fy = Math.max(0, Math.min(1, (p.y + dy) / (t.h - p.h)));
    syncTiles(); renderSide(); updateSaveState();
    return;
  }
  if (dir === "move") {
    let nx = drag.x + dx, ny = drag.y + dy;
    const sx = bestSnap([nx, nx + t.w / 2, nx + t.w], X, tx);
    const sy = bestSnap([ny, ny + t.h / 2, ny + t.h], Y, ty);
    if (sx) { nx += sx.delta; guides.push({ axis: "x", pos: sx.pos }); } else nx = grid(nx);
    if (sy) { ny += sy.delta; guides.push({ axis: "y", pos: sy.pos }); } else ny = grid(ny);
    t.x = nx; t.y = ny;
  } else {
    let left = drag.x, top = drag.y, right = drag.x + drag.w, bottom = drag.y + drag.h;
    const edge = (v, targets, th, axis) => {
      const s = bestSnap([v], targets, th);
      if (s) { guides.push({ axis, pos: s.pos }); return s.pos; }
      return grid(v);
    };
    if (dir.includes("w")) left = Math.min(edge(left + dx, X, tx, "x"), right - MIN);
    if (dir.includes("e")) right = Math.max(edge(right + dx, X, tx, "x"), left + MIN);
    if (dir.includes("n")) top = Math.min(edge(top + dy, Y, ty, "y"), bottom - MIN);
    if (dir.includes("s")) bottom = Math.max(edge(bottom + dy, Y, ty, "y"), top + MIN);
    left = Math.max(0, left); top = Math.max(0, top);
    right = Math.min(layout.width, right); bottom = Math.min(layout.height, bottom);
    const a = aspectOf(t.camera);
    if (!e.shiftKey && t.fit === "letterbox" && Math.abs(drag.w / drag.h - a) / a < 0.03) {
      // Keep the picture's shape (Shift resizes freely).
      let w = right - left, h = w / a;
      const maxH = dir.includes("n") ? bottom : layout.height - top;
      if (h > maxH) { h = maxH; w = h * a; }
      if (dir.includes("w")) left = right - w; else right = left + w;
      if (dir.includes("n")) top = bottom - h; else bottom = top + h;
      guides = guides.filter((g) => g.axis === "x");
    }
    Object.assign(t, { x: left, y: top, w: right - left, h: bottom - top });
  }
  clampTile(t);
  syncTiles();
  renderSide();
  updateSaveState();
});
const endDrag = () => {
  drag = null;
  if (guides.length) { guides = []; drawGuides(); }
};
frame.addEventListener("pointerup", endDrag);
frame.addEventListener("pointercancel", endDrag);

let wheelCommitAt = 0;
frame.addEventListener("wheel", (e) => {
  const t = tile(selected);
  if (!adjust || !t || t.fit !== "cut") return;
  e.preventDefault();
  if (Date.now() - wheelCommitAt > 800) commit();
  wheelCommitAt = Date.now();
  t.zoom = Math.max(1, Math.min(4, (t.zoom || 1) * Math.exp(-e.deltaY * 0.0015)));
  syncTiles(); renderSide(); updateSaveState();
}, { passive: false });

// ------------------------------------------------------------ keyboard
document.addEventListener("keydown", (e) => {
  const mod = e.ctrlKey || e.metaKey;
  if (mod && e.key.toLowerCase() === "s") { e.preventDefault(); save(); return; }
  if (/^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) return;
  if (mod && e.key.toLowerCase() === "z") { e.preventDefault(); e.shiftKey ? doRedo() : doUndo(); return; }
  if (mod && e.key.toLowerCase() === "y") { e.preventDefault(); doRedo(); return; }
  if (e.key === "Escape") { select(null); return; }
  const t = tile(selected);
  if (!t) return;
  const step = e.shiftKey ? 10 : 1;
  const moves = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] };
  if (moves[e.key]) {
    e.preventDefault();
    change(() => { t.x += moves[e.key][0]; t.y += moves[e.key][1]; });
  } else if (e.key === "Delete" || e.key === "Backspace") {
    e.preventDefault();
    removeSelected();
  }
});

// ------------------------------------------------------------ preview toggles
$("tPreview").onclick = () => { previewOn = !previewOn; if (previewOn) selected = null; render(); };
$("tIdle").onclick = () => { idleOn = !idleOn; renderOverlays(); };
$("tPopups").onclick = () => { popupsOn = !popupsOn; renderOverlays(); };
$("frameSel").onchange = () => { frameKey = $("frameSel").value; render(); };

// ------------------------------------------------------------ save
async function save() {
  try {
    await api("displays/" + name, { method: "PUT", body: JSON.stringify(layout) });
    savedJson = snapshot();
    updateSaveState("Saved. Open screens update immediately.");
  } catch (err) {
    updateSaveState("Save failed: " + err.message);
  }
}
window.addEventListener("beforeunload", (e) => {
  if (!isDirty()) return;
  e.preventDefault();
  e.returnValue = "";   // older Chrome/Safari only ask when returnValue is set
});
window.addEventListener("resize", () => render());

// ------------------------------------------------------------ streams: only while visible
document.addEventListener("visibilitychange", () => {
  if (document.hidden) stopVideo(true); else if (frameSize) syncTiles();   // not before the first render
});
window.addEventListener("pagehide", stopVideo);

// ------------------------------------------------------------ detected sizes
async function refreshSizes() {
  try {
    const st = await api(`displays/${name}/state`);
    const list = (st.devices || []).map((d) => ({
      key: "dev:" + d.device, label: d.label, w: d.w, h: d.h, online: d.online,
    }));
    if (st.device) list.push({ key: "link", label: "Permanent-link viewer", w: st.device.ew || st.device.w, h: st.device.eh || st.device.h,
      online: st.viewers > 0, note: ago(st.device.ts) });
    // The server checks the saved idle page in the background; show that result once.
    if (st.idle_check && st.idle_check.url === layout.idle_url && $("idleResult").hidden) showIdleResult(st.idle_check);
    const first = !sizes.length && list.length && frameKey === "canvas";
    const changed = JSON.stringify(list) !== JSON.stringify(sizes);
    sizes = list;
    if (first) frameKey = list[0].key;
    if (!sizes.some((s) => s.key === frameKey)) frameKey = "canvas";
    if (changed) render();
  } catch { /* new profile or server restarting */ }
}

// ------------------------------------------------------------ load
(async () => {
  document.title = "Edit " + name;
  let config = null;
  try {
    config = await api("config");
    cameras = config.cameras;
  } catch (err) {
    updateSaveState("Could not read camera list: " + err.message);
  }
  const names = {};
  for (const c of cameras) names[c.id] = c.name;
  CamDemo.setNames(names);
  CamDemo.setShapes(cameras);
  for (const id of ["addCam", "tcam"]) {
    for (const c of cameras) $(id).add(new Option(c.name + (c.width ? "" : " (shape not yet known)"), c.id));
  }
  try {
    layout = normalizeLayout(await api("displays/" + name));
  } catch (err) {
    if (err.status !== 404) updateSaveState("Could not load layout: " + err.message);
  }
  savedJson = snapshot();
  await refreshSizes();
  render();
  setInterval(refreshSizes, 10000);

  // Live video when the signalling server answers, otherwise the demo pattern.
  $("videoMode").textContent = "Connecting to the streamer…";
  CamPlayer.init(config);
  setTimeout(() => {
    if (CamPlayer.connected()) {
      $("videoMode").textContent = "Live video";
      return;
    }
    stopVideo();
    CamPlayer.disconnect();          // no more reconnect attempts (and console errors) every few seconds
    Player = CamDemo;
    $("videoMode").textContent = "Demo pattern (streamer not reachable)";
    syncTiles();
    // One quiet try every 30 s: live video comes back once the streaming service runs.
    const probe = setInterval(() => {
      let ws;
      try { ws = new WebSocket(CamPlayer.wsUrl()); } catch (e) { return; }
      const done = setTimeout(() => { try { ws.close(); } catch (e) { /* ignore */ } }, 5000);
      ws.onerror = () => {};
      ws.onmessage = (ev) => {
        let m = null;
        try { m = JSON.parse(ev.data); } catch (e) { /* ignore */ }
        if (!m || m.type !== "welcome") return;
        clearTimeout(done);
        clearInterval(probe);
        ws.close();
        stopVideo();
        CamDemo.stopAll();
        Player = CamPlayer;
        CamPlayer.init(config);
        $("videoMode").textContent = "Live video";
        syncTiles();
      };
    }, 30000);
  }, 4000);
})();
