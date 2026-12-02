// Built-in popup icons: simple single-colour line drawings on a 24x24 grid,
// drawn in currentColor. Used by the viewer and the popups admin page.
// Keep the key list in sync with ICONS in server.py. ES2017 only.
"use strict";
var CamIcons = (function () {
  const D = "fill=\"currentColor\" stroke=\"none\"";
  const BODIES = {
    garage: '<path d="M3 21V9l9-6 9 6v12"/><path d="M7 21v-9h10v9"/><path d="M7 15h10M7 18h10"/>',
    door: '<path d="M6 21V3h12v18"/><path d="M3 21h18"/><circle cx="14.5" cy="12" r="1.2" ' + D + "/>",
    window: '<rect x="4" y="3" width="16" height="18" rx="1"/><path d="M12 3v18M4 12h16"/>',
    lock: '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/><path d="M12 15v2"/>',
    bell: '<path d="M6 17v-6a6 6 0 0 1 12 0v6l2 2H4z"/><path d="M10 21a2 2 0 0 0 4 0"/>',
    person: '<circle cx="12" cy="7" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>',
    car: '<path d="M3 17v-5l2.5-5h13l2.5 5v5z"/><path d="M3 12h18"/><circle cx="7.5" cy="14.5" r="1" ' + D +
      '/><circle cx="16.5" cy="14.5" r="1" ' + D + '/><path d="M5 17v3M19 17v3"/>',
    package: '<path d="M3 7l9-4 9 4v10l-9 4-9-4z"/><path d="M3 7l9 4 9-4M12 11v10"/>',
    warning: '<path d="M12 3l10 18H2z"/><path d="M12 10v5"/><circle cx="12" cy="18" r="1" ' + D + "/>",
    water: '<path d="M12 3c4 5 6 8 6 11a6 6 0 0 1-12 0c0-3 2-6 6-11z"/>',
    fire: '<path d="M12 22a7 7 0 0 0 7-7c0-4-3-6-4-10-2 2-3 4-3 6-1-1-2-2-2-4-3 3-5 5-5 8a7 7 0 0 0 7 7z"/>',
    smoke: '<path d="M6.5 17h10a4 4 0 0 0 .4-8 5.5 5.5 0 0 0-10.6 1.5A3.3 3.3 0 0 0 6.5 17z"/><path d="M7 21h10"/>',
    thermometer: '<path d="M10 14V5a2 2 0 0 1 4 0v9a4 4 0 1 1-4 0z"/><path d="M12 9v8"/>',
    light: '<path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 0-4 10.5c1 1 1.5 2 1.5 3.5h5c0-1.5.5-2.5 1.5-3.5A6 6 0 0 0 12 3z"/>',
    mail: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/>',
  };
  const KEYS = Object.keys(BODIES);
  const POSITIONS = ["top-left", "top", "top-right", "left", "center", "right", "bottom-left", "bottom", "bottom-right"];
  const SIZE_VMIN = { small: 4.5, medium: 7, large: 11 };

  function svg(key) {
    const body = BODIES[key];
    if (!body) return "";
    return '<svg viewBox="0 0 24 24" width="1em" height="1em" fill="none" stroke="currentColor" ' +
      'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + "</svg>";
  }

  // One popup element (icon on a dark backing, optional text).
  function popupEl(p) {
    const el = document.createElement("div");
    el.className = "popup size-" + (SIZE_VMIN[p.size] ? p.size : "medium") + (p.flash ? " flash" : "");
    el.style.color = p.color || "#ffcc00";
    const icon = p.icon ? svg(p.icon) : "";
    if (icon) {
      const ic = document.createElement("span");
      ic.className = "picon";
      ic.innerHTML = icon;
      el.appendChild(ic);
    }
    if (p.text) {
      const tx = document.createElement("span");
      tx.className = "ptext";
      tx.textContent = p.text;
      el.appendChild(tx);
    }
    return el.firstChild ? el : null;
  }

  // Fill `layer` with popups grouped by position. unitPx: size of 1vmin of
  // the target screen in px (editor preview); omit to use real vmin (viewer).
  function renderPopups(layer, popups, unitPx) {
    layer.innerHTML = "";
    const groups = {};
    for (let i = 0; i < popups.length; i++) {
      const p = popups[i];
      const pos = POSITIONS.indexOf(p.position) >= 0 ? p.position : "top-right";
      const el = popupEl(p);
      if (!el) continue;
      if (!groups[pos]) {
        const g = document.createElement("div");
        g.className = "pgroup p-" + pos;
        if (unitPx) {
          const off = 2 * unitPx + "px";
          if (pos.indexOf("top") === 0) g.style.top = off;
          if (pos.indexOf("bottom") === 0) g.style.bottom = off;
          if (/left$/.test(pos)) g.style.left = off;
          if (/right$/.test(pos)) g.style.right = off;
        }
        groups[pos] = g;
        layer.appendChild(g);
      }
      if (unitPx) el.style.fontSize = SIZE_VMIN[p.size in SIZE_VMIN ? p.size : "medium"] * unitPx + "px";
      groups[pos].appendChild(el);
    }
  }

  return { keys: KEYS, svg: svg, popupEl: popupEl, renderPopups: renderPopups, positions: POSITIONS };
})();
