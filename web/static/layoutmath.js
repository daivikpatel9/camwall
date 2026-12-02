// Layout maths for camwall: picture placement inside tiles, screen coverage,
// and the auto-arrange packers. No DOM access; ES2017 only (the viewer on old
// Android WebViews loads it too). Self-test: /static/layout-test.html.
"use strict";
var LayoutMath = (function () {
  const DEFAULT_ASPECT = 16 / 9;

  function clamp(v, lo, hi) { return v < lo ? lo : v > hi ? hi : v; }
  function num(v, d) { return typeof v === "number" && isFinite(v) ? v : d; }

  // Where the picture sits inside a W x H tile, relative to the tile.
  //   letterbox: whole picture, bars placed by fx/fy (0 = left/top, .5 = centre)
  //   cut:       covers the tile, then zoom (1..4); fx/fy pick the kept part
  //   stretch:   fills the tile
  // The result may extend beyond the tile for cut (the tile clips it).
  function pictureRect(fit, W, H, aspect, zoom, fx, fy) {
    const a = aspect > 0 ? aspect : DEFAULT_ASPECT;
    fx = clamp(num(fx, 0.5), 0, 1);
    fy = clamp(num(fy, 0.5), 0, 1);
    let w, h;
    if (fit === "stretch") return { x: 0, y: 0, w: W, h: H };
    if (fit === "cut") {
      w = Math.max(W, H * a);
      h = w / a;
      const z = clamp(num(zoom, 1), 1, 4);
      w *= z; h *= z;
    } else {
      w = Math.min(W, H * a);
      h = w / a;
    }
    return { x: (W - w) * fx, y: (H - h) * fy, w: w, h: h };
  }

  // Share of the picture that a cut tile hides (0 = nothing cropped).
  function cropFraction(W, H, aspect, zoom) {
    const r = pictureRect("cut", W, H, aspect, zoom, 0.5, 0.5);
    return r.w * r.h > 0 ? 1 - (W * H) / (r.w * r.h) : 0;
  }

  function intersect(a, b) {
    const x = Math.max(a.x, b.x), y = Math.max(a.y, b.y);
    const r = Math.min(a.x + a.w, b.x + b.w), btm = Math.min(a.y + a.h, b.y + b.h);
    return r > x && btm > y ? { x: x, y: y, w: r - x, h: btm - y } : null;
  }

  // Area of the union of rectangles (overlaps counted once).
  function unionArea(rects) {
    const rs = rects.filter(function (r) { return r && r.w > 0 && r.h > 0; });
    if (!rs.length) return 0;
    const xs = [];
    rs.forEach(function (r) { xs.push(r.x, r.x + r.w); });
    xs.sort(function (a, b) { return a - b; });
    let area = 0;
    for (let i = 0; i + 1 < xs.length; i++) {
      const x0 = xs[i], x1 = xs[i + 1];
      if (x1 <= x0) continue;
      const spans = [];
      rs.forEach(function (r) { if (r.x <= x0 && r.x + r.w >= x1) spans.push([r.y, r.y + r.h]); });
      if (!spans.length) continue;
      spans.sort(function (a, b) { return a[0] - b[0]; });
      let cov = 0, s = spans[0][0], e = spans[0][1];
      for (let j = 1; j < spans.length; j++) {
        if (spans[j][0] > e) { cov += e - s; s = spans[j][0]; e = spans[j][1]; } else if (spans[j][1] > e) e = spans[j][1];
      }
      cov += e - s;
      area += cov * (x1 - x0);
    }
    return area;
  }

  // Visible picture of a tile in canvas coordinates (clipped to the tile).
  function tilePicture(t, aspect) {
    const p = pictureRect(t.fit, t.w, t.h, aspect, t.zoom, t.fx, t.fy);
    return intersect({ x: t.x + p.x, y: t.y + p.y, w: p.w, h: p.h }, { x: t.x, y: t.y, w: t.w, h: t.h });
  }

  // Fraction of the screen (sw x sh) showing actual picture. tr = the
  // canvas -> screen mapping {sx, sy, tx, ty} (canvasTransform in common.js).
  // Tiles later in the list are drawn on top and their background is opaque,
  // so a picture only counts where no tile above it covers it.
  function coverage(tiles, aspectOf, sw, sh, tr) {
    const screen = { x: 0, y: 0, w: sw, h: sh };
    const toScreen = function (r) {
      return intersect({ x: r.x * tr.sx + tr.tx, y: r.y * tr.sy + tr.ty, w: r.w * tr.sx, h: r.h * tr.sy }, screen);
    };
    const above = [];
    let area = 0;
    for (let i = tiles.length - 1; i >= 0; i--) {
      const t = tiles[i];
      const p = tilePicture(t, aspectOf(t.camera));
      const pr = p ? toScreen(p) : null;
      if (pr) area += above.length ? unionArea([pr].concat(above)) - unionArea(above) : pr.w * pr.h;
      const tr2 = toScreen({ x: t.x, y: t.y, w: t.w, h: t.h });
      if (tr2) above.push(tr2);
    }
    return sw * sh > 0 ? area / (sw * sh) : 0;
  }

  // ---------------------------------------------------------------- packers
  // Justified rows: items (aspects, in order) split into consecutive rows of
  // the given sizes; each row fills the width, then everything is scaled
  // down uniformly if too tall, and centred. No cropping, no distortion.
  function packRows(aspects, order, groups, W, H, gap) {
    const rows = [];
    let k = 0, sumH = 0;
    for (let g = 0; g < groups.length; g++) {
      const items = order.slice(k, k + groups[g]);
      k += groups[g];
      let sa = 0;
      for (let i = 0; i < items.length; i++) sa += aspects[items[i]];
      const avail = W - gap * (items.length - 1);
      if (avail <= 0) return null;
      const h = avail / sa;
      rows.push({ items: items, h: h });
      sumH += h;
    }
    const vgap = gap * (rows.length - 1);
    if (H - vgap <= 0) return null;
    const s = Math.min(1, (H - vgap) / sumH);
    const rects = [];
    let y = (H - (sumH * s + vgap)) / 2;
    rows.forEach(function (row) {
      const rh = row.h * s;
      let rowW = gap * (row.items.length - 1);
      row.items.forEach(function (i) { rowW += aspects[i] * rh; });
      let x = (W - rowW) / 2;
      row.items.forEach(function (i) {
        const w = aspects[i] * rh;
        rects[i] = { x: x, y: y, w: w, h: rh };
        x += w + gap;
      });
      y += rh + gap;
    });
    return { rects: rects, groups: rows.map(function (r) { return r.items; }) };
  }

  function transpose(r) { return { x: r.y, y: r.x, w: r.h, h: r.w }; }

  function packCols(aspects, order, groups, W, H, gap) {
    const inv = aspects.map(function (a) { return 1 / a; });
    const res = packRows(inv, order, groups, H, W, gap);
    if (!res) return null;
    return { rects: res.rects.map(transpose), groups: res.groups };
  }

  function compositions(n) {
    const out = [];
    const total = 1 << (n - 1);
    for (let mask = 0; mask < total; mask++) {
      const parts = [];
      let run = 1;
      for (let b = 0; b < n - 1; b++) {
        if (mask & (1 << b)) { parts.push(run); run = 1; } else run++;
      }
      parts.push(run);
      out.push(parts);
    }
    return out;
  }

  function permutations(n) {
    const a = [];
    for (let i = 0; i < n; i++) a.push(i);
    const out = [a.slice()];
    const c = [];
    for (let i = 0; i < n; i++) c.push(0);
    let i = 0;
    while (i < n) {
      if (c[i] < i) {
        const j = i % 2 ? c[i] : 0;
        const tmp = a[j]; a[j] = a[i]; a[i] = tmp;
        out.push(a.slice());
        c[i]++;
        i = 0;
      } else { c[i] = 0; i++; }
    }
    return out;
  }

  function score(rects, W, H, large) {
    let area = 0, sum = 0, sum2 = 0, n = 0, maxOther = 0;
    for (let i = 0; i < rects.length; i++) {
      const a = rects[i].w * rects[i].h;
      area += a;
      if (i === large) continue;
      sum += a; sum2 += a * a; n++;
      if (a > maxOther) maxOther = a;
    }
    const cov = area / (W * H);
    let cv = 0;
    if (n > 1) {
      const mean = sum / n;
      cv = Math.sqrt(Math.max(0, sum2 / n - mean * mean)) / mean;
    }
    let s = cov - 0.15 * cv;
    if (large >= 0 && large < rects.length) {
      const la = rects[large].w * rects[large].h;
      s += la >= maxOther ? 0.25 * la / (W * H) : -0.5;
    }
    return { score: s, coverage: cov };
  }

  // Best no-crop arrangement of pictures with the given aspects.
  // opts: {gap, large: index of the camera to favour or -1, maxPermute}
  function autoArrange(aspects, W, H, opts) {
    opts = opts || {};
    const gap = num(opts.gap, 0);
    const large = num(opts.large, -1);
    const n = aspects.length;
    if (!n) return null;
    const asp = aspects.map(function (a) { return a > 0 ? a : DEFAULT_ASPECT; });
    let orders;
    if (n <= num(opts.maxPermute, 7)) orders = permutations(n);
    else {
      const idx = asp.map(function (_, i) { return i; });
      const wide = idx.slice().sort(function (a, b) { return asp[b] - asp[a]; });
      const narrow = wide.slice().reverse();
      orders = [idx, wide, narrow];
      if (large >= 0) orders = orders.map(function (o) { return [large].concat(o.filter(function (i) { return i !== large; })); });
    }
    const comps = compositions(n);
    let best = null;
    for (let o = 0; o < orders.length; o++) {
      for (let c = 0; c < comps.length; c++) {
        for (let k = 0; k < 2; k++) {
          const res = k ? packCols(asp, orders[o], comps[c], W, H, gap) : packRows(asp, orders[o], comps[c], W, H, gap);
          if (!res) continue;
          const sc = score(res.rects, W, H, large);
          if (!best || sc.score > best.score + 1e-9) {
            best = { kind: k ? "cols" : "rows", groups: res.groups, rects: res.rects, score: sc.score, coverage: sc.coverage };
          }
        }
      }
    }
    return best;
  }

  // Stretch an autoArrange result to cover the whole screen: rows (or
  // columns) grow to fill, pictures become "cut" with the least crop needed.
  // Returns {rects, crops} (crops[i] = share of picture i hidden).
  function fillCompletely(best, aspects, W, H, gap) {
    gap = num(gap, 0);
    const asp = aspects.map(function (a) { return a > 0 ? a : DEFAULT_ASPECT; });
    const rows = best.kind === "rows";
    const LW = rows ? W : H, LH = rows ? H : W;          // work in "rows" space
    const r0 = rows ? best.rects : best.rects.map(transpose);
    const rects = [];
    const vgap = gap * (best.groups.length - 1);
    let sumH = 0;
    best.groups.forEach(function (g) { sumH += r0[g[0]].h; });
    let y = 0;
    best.groups.forEach(function (g, gi) {
      const rh = gi === best.groups.length - 1 ? LH - y : r0[g[0]].h * (LH - vgap) / sumH;
      let sumW = 0;
      g.forEach(function (i) { sumW += r0[i].w; });
      const avail = LW - gap * (g.length - 1);
      let x = 0;
      g.forEach(function (i, j) {
        const w = j === g.length - 1 ? LW - x : r0[i].w * avail / sumW;
        rects[i] = { x: x, y: y, w: w, h: rh };
        x += w + gap;
      });
      y += rh + gap;
    });
    const out = rows ? rects : rects.map(transpose);
    const crops = out.map(function (r, i) {
      const a = rows ? asp[i] : asp[i];
      return cropFraction(r.w, r.h, a, 1);
    });
    return { rects: out, crops: crops };
  }

  // Size the full picture is drawn at, in device pixels, for the stream
  // hint: zoomed crops need proportionally more pixels; capped at the
  // camera's real resolution when known.
  function hintSize(t, aspect, scaleX, scaleY, dpr, realW, realH) {
    const p = pictureRect(t.fit, t.w, t.h, aspect, t.zoom, t.fx, t.fy);
    let w = p.w * scaleX * dpr, h = p.h * scaleY * dpr;
    if (realW && realH && w > realW) { h = h * realW / w; w = realW; }
    if (realW && realH && h > realH) { w = w * realH / h; h = realH; }
    return { w: Math.max(16, Math.round(w)), h: Math.max(16, Math.round(h)) };
  }

  return {
    DEFAULT_ASPECT: DEFAULT_ASPECT, pictureRect: pictureRect, cropFraction: cropFraction,
    unionArea: unionArea, tilePicture: tilePicture, coverage: coverage,
    packRows: packRows, packCols: packCols, compositions: compositions, permutations: permutations,
    autoArrange: autoArrange, fillCompletely: fillCompletely, hintSize: hintSize,
  };
})();
