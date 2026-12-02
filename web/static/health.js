// Health page: camera (ingest), server and screen side, plus plain-language verdicts.
topbar("health");
const H = (id) => document.getElementById(id);
const nil = (v) => v === null || v === undefined || v === "" || (typeof v === "number" && !isFinite(v));
const f = (v, d = 0, unit = "") => (nil(v) ? "—" : (+v).toFixed(d) + unit);
const txt = (v) => (nil(v) ? "—" : String(v));
const dur = (s) => {
  if (nil(s)) return "—";
  s = Math.round(s);
  if (s < 120) return s + " s";
  if (s < 7200) return Math.round(s / 60) + " min";
  if (s < 172800) return (s / 3600).toFixed(1) + " h";
  return (s / 86400).toFixed(1) + " d";
};
const SEV = { ok: "ok", warn: "warn", bad: "bad" };
const SIDE = { camera: "Camera", server: "Server", network: "Network", screen: "Screen", ok: "OK" };

function spark(values, w = 120, h = 24) {
  const vals = (values || []).map((v) => (nil(v) ? null : +v));
  const ok = vals.filter((v) => v !== null);
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  svg.setAttribute("class", "spark");
  svg.setAttribute("width", w); svg.setAttribute("height", h);
  if (ok.length < 2) return svg;
  const max = Math.max(...ok), min = Math.min(0, ...ok);
  let d = "", pen = false;
  vals.forEach((v, i) => {
    if (v === null) { pen = false; return; }
    const x = (i / (vals.length - 1)) * (w - 2) + 1, y = h - 1 - ((v - min) / (max - min || 1)) * (h - 2);
    d += (pen ? "L" : "M") + x.toFixed(1) + " " + y.toFixed(1);
    pen = true;
  });
  const p = document.createElementNS(ns, "path");
  p.setAttribute("d", d);
  const t = document.createElementNS(ns, "title");
  t.textContent = `now ${ok[ok.length - 1].toFixed(1)}, max ${max.toFixed(1)}`;
  svg.append(p, t);
  return svg;
}

function card(title, rows, extra) {
  const dl = el("dl", { class: "kv" });
  for (const [k, v] of rows) dl.append(el("dt", null, k), el("dd", null, v instanceof Node ? v : txt(v)));
  return el("div", { class: "hcard" }, el("h3", null, title), dl, extra || null);
}

function renderVerdicts(list, available) {
  const box = H("verdicts");
  box.innerHTML = "";
  if (!available) box.append(el("div", { class: "verdict bad" }, el("strong", null, "Streaming service not reachable. "),
    "No camera or server data; check the container log (Settings > Diagnostics) and restart camwall if needed."));
  if (!list || !list.length) {
    if (available) box.append(el("div", { class: "verdict ok" }, "Nothing to report: no problems detected."));
    return;
  }
  const order = { bad: 0, warn: 1, ok: 2 };
  for (const v of [...list].sort((a, b) => (order[a.severity] ?? 3) - (order[b.severity] ?? 3))) {
    box.append(el("div", { class: "verdict " + (SEV[v.severity] || "") },
      el("div", null, el("span", { class: "side" }, SIDE[v.side] || v.side || ""), " ", el("strong", null, v.text)),
      v.evidence && v.evidence.length ? el("ul", null, ...v.evidence.map((e) => el("li", null, e))) : null));
  }
}

function renderServer(s) {
  const box = H("server");
  box.innerHTML = "";
  if (!s) { box.append(el("p", { class: "hint" }, "No server data.")); return; }
  const sys = s.system || {}, host = sys.host || {}, gpu = sys.gpu || {}, enc = s.encoder || {}, hist = s.history || {};
  const v = s.versions || {};
  box.append(card("CPU and memory", [
    ["Host CPU", f(host.cpu_pct, 0, " %") + (host.cpus ? ` of ${host.cpus} cores` : "")],
    ["Load average", host.load ? host.load.map((x) => f(x, 2)).join(" / ") : "—"],
    ["Memory", nil(host.mem_used_mb) ? "—" : `${f(host.mem_used_mb / 1024, 1)} of ${f(host.mem_total_mb / 1024, 1)} GB (${f(host.mem_pct, 0)} %)`],
    ["CPU history", spark(hist.cpu)], ["Memory history", spark(hist.mem)],
  ]));
  box.append(card("GPU", gpu.available ? [
    ["Busy", f(gpu.busy_pct, 0, " %")], ["Video engine", f(gpu.video_pct, 0, " %")],
    ["Frequency", nil(gpu.freq_mhz) ? "—" : `${f(gpu.freq_mhz)} of ${f(gpu.max_freq_mhz)} MHz`],
    ["Measured with", gpu.source], ["History", spark(hist.gpu)],
  ] : [["Status", "not available"], ["Why", gpu.reason || "unknown"]]));
  box.append(card("Encoder", [
    ["Element", enc.element], ["Type", nil(enc.hardware) ? "—" : enc.hardware ? "hardware" : "software (CPU)"],
    ["Mode", enc.mode], ["Encoder sessions", enc.sessions],
  ]));
  const procs = sys.processes || [];
  box.append(card("Processes", procs.length ? procs.map((p) => [`${p.name} (${p.pid})`, `${f(p.cpu_pct, 1, " %")} CPU · ${f(p.rss_mb, 0, " MB")}`])
    : [["", "no process data"]]));
  box.append(card("System", [
    ["camwall uptime", dur(s.uptime_s)], ["Container uptime", dur(sys.container_uptime_s)], ["Host uptime", dur(host.uptime_s)],
    ...(sys.temps || []).map((t) => [t.name, f(t.c, 0, " °C")]),
    ["Versions", `camwall ${txt(v.camwall)} · GStreamer ${txt(v.gstreamer)} · Python ${txt(v.python)}`],
  ]));
}

function renderCameras(cams) {
  const t = H("cameras");
  t.innerHTML = "";
  const list = Object.values(cams || {});
  if (!list.length) { t.append(el("tr", null, el("td", { class: "hint" }, "No camera data."))); return; }
  t.append(el("thead", null, el("tr", null, ...["Camera", "State", "Still", "fps (nominal)", "kbit/s", "Max gap", "Stalls", "Key frame",
    "RTP loss / jitter", "Drops", "Decode err", "Viewers", "Last error", "History"].map((h) => el("th", null, h)))));
  const tb = el("tbody");
  for (const c of list.sort((a, b) => (a.name || a.id).localeCompare(b.name || b.id))) {
    const fpsLow = !nil(c.fps_in) && !nil(c.fps_nominal) && c.fps_in < c.fps_nominal * 0.7;
    const viewers = (c.viewers || []).map((v) => el("div", { class: "viewer" },
      `${v.peer}: cap ${f(v.cap_kbps)} · ${txt(v.level)} · est ${f(v.estimated_kbps)} · ${txt(v.encoder)}` +
      (v.hardware === false ? " (sw)" : "") + ` @ ${f(v.encode_fps, 1)} fps`));
    tb.append(el("tr", { class: c.state === "error" ? "bad" : "" },
      el("td", null, el("strong", null, c.name || c.id), el("div", { class: "faint" }, `${c.kind || ""}${c.codec ? " · " + c.codec.toUpperCase() : ""}` +
        (c.width ? ` · ${c.width}×${c.height}` : ""))),
      el("td", null, txt(c.state), el("div", { class: "faint" }, c.state === "live" ? "up " + dur(c.uptime_s)
        : c.stage || (c.failures ? c.failures + " failures" : ""))),
      el("td", { class: c.still_at && Date.now() / 1000 - c.still_at > 3600 ? "warn" : "",
        title: "Age and source of the picture shown while the video is not playing" },
        c.still_at ? ago(c.still_at) : "none", el("div", { class: "faint" }, c.still_source || "")),
      el("td", { class: fpsLow ? "warn" : "" }, `${f(c.fps_in, 1)} (${f(c.fps_nominal, 0)})`),
      el("td", null, f(c.kbps_in)),
      el("td", { class: c.max_gap_ms > 1000 ? "warn" : "" }, f(c.max_gap_ms, 0, " ms")),
      el("td", { class: c.stalls ? "warn" : "" }, txt(c.stalls)),
      el("td", null, f(c.keyframe_interval_s, 1, " s")),
      el("td", null, c.rtp ? `${txt(c.rtp.lost)} / ${f(c.rtp.jitter_ms, 1, " ms")}` : "—"),
      el("td", { class: c.queue_drops ? "warn" : "" }, txt(c.queue_drops)),
      el("td", { class: c.decode_errors ? "warn" : "" }, txt(c.decode_errors)),
      el("td", null, viewers.length ? el("div", null, ...viewers) : "none"),
      el("td", { class: "err-cell" }, c.error ? `${c.error}${c.last_error_at ? " (" + ago(c.last_error_at) + ")" : ""}` : "—"),
      el("td", null, spark((c.history || {}).fps), spark((c.history || {}).kbps))));
  }
  t.append(tb);
}

function renderScreens(screens) {
  const box = H("screens");
  box.innerHTML = "";
  if (!screens || !screens.length) { box.append(el("p", { class: "hint" }, "No screen reports in the last minute.")); return; }
  for (const s of screens) {
    const head = el("div", { class: "row" }, el("strong", null, s.device || s.display || s.peer),
      s.display ? el("span", { class: "faint" }, "profile " + s.display) : null,
      el("span", { class: "faint" }, s.visible === false ? "page hidden" : "visible"),
      el("span", { class: "faint" }, `reported ${dur(s.age_s)} ago`),
      s.ip ? el("span", { class: "faint" }, s.ip) : null,
      el("span", { class: "faint" }, [s.cores ? s.cores + " cores" : "", s.mem_gb ? s.mem_gb + " GB" : ""].filter(Boolean).join(" · ")),
      el("span", { class: s.long_frames > 5 ? "warn" : "faint" }, `${txt(s.long_frames)} long frames` +
        (nil(s.max_frame_gap_ms) ? "" : ` (max ${f(s.max_frame_gap_ms)} ms)`)));
    const t = el("table", { class: "htable" }, el("thead", null, el("tr", null, ...["Camera", "Size", "fps", "kbit/s", "Lost",
      "Jitter", "Buffer", "Dropped / decoded", "Freezes", "Decoder", "RTT", "Path", "History"].map((h) => el("th", null, h)))));
    const tb = el("tbody");
    for (const x of s.tiles || []) {
      tb.append(el("tr", null, el("td", null, x.cam), el("td", null, x.w ? `${x.w}×${x.h}` : "—"),
        el("td", null, f(x.fps, 1)), el("td", null, f(x.kbps)),
        el("td", { class: x.lost_pct > 2 ? "warn" : "" }, `${txt(x.lost)} (${f(x.lost_pct, 1, " %")})`),
        el("td", null, f(x.jitter_ms, 0, " ms")), el("td", null, f(x.jb_delay_ms, 0, " ms")),
        el("td", { class: x.decoded && x.dropped / x.decoded > 0.1 ? "warn" : "" }, `${txt(x.dropped)} / ${txt(x.decoded)}`),
        el("td", { class: x.freezes ? "warn" : "" }, `${txt(x.freezes)}` + (x.freeze_s ? ` (${f(x.freeze_s, 1)} s)` : "")),
        el("td", null, txt(x.decoder)), el("td", null, f(x.rtt_ms, 0, " ms")), el("td", null, txt(x.cand)),
        el("td", null, spark((x.history || {}).fps), spark((x.history || {}).lost_pct))));
    }
    t.append(tb);
    box.append(el("div", { class: "hcard screen" }, head, s.ua ? el("div", { class: "faint ua" }, s.ua) : null,
      el("div", { class: "table-wrap" }, t)));
  }
}

let busy = false;
const shown = {};          // section -> JSON last drawn: unchanged sections are not redrawn
function draw(h) {
  const parts = { verdicts: [h.verdicts, h.available !== false], server: h.server, cameras: h.cameras, screens: h.screens };
  for (const [k, v] of Object.entries(parts)) {
    const j = JSON.stringify(v);
    if (shown[k] === j) continue;
    shown[k] = j;
    if (k === "verdicts") renderVerdicts(h.verdicts, h.available !== false);
    else ({ server: renderServer, cameras: renderCameras, screens: renderScreens })[k](v);
  }
}
async function refresh() {
  if (busy) return;
  busy = true;
  try {
    await swr("health", (h, stale) => {
      draw(h);
      H("hUpdated").textContent = stale ? "showing the last result… updating"
        : "updated " + new Date().toLocaleTimeString([], { hour12: false });
    });
  } catch (e) {
    H("hUpdated").textContent = "Could not update: " + errText(e);
  } finally { busy = false; }
}

H("hReport").onclick = () => withBusy(H("hReport"), async () => {
  const r = await api("debug-report");
  await copyText(JSON.stringify(r, null, 1), H("hReport"));
  H("hMsg").textContent = "Debug report copied (passwords and tokens are masked).";
}, { failText: "Could not build the debug report." });

for (const id of ["verdicts", "server", "screens"]) H(id).replaceChildren(...skeleton(id === "verdicts" ? 2 : 3, id === "verdicts" ? "row" : ""));
refresh();
every(5000, () => { if (H("hAuto").checked) refresh(); });
