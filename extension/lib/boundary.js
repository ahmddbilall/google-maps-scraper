// Reads the outline Google Maps draws around an area. Google sends it only as map images, so the same
// images are loaded with and without the highlight: outside the area they differ, inside they are equal.
// The part between the two marks is used unchanged in gmaps_scraper.py (a unit test compares them).
// [boundary-code
const BOUNDARY_BLOCK = 4; // pixels per grid step
function tileUrl(z, x, y, fid) {
  const id = fid ? fid.split(':').map((h) => BigInt(h).toString()) : null;
  return `https://www.google.com/maps/vt/pb=!1m4!1m3!1i${z}!2i${x}!3i${y}!2m2!1e0!2sm${id ? '!2m2!1e2!2sspotlit' : ''}`
    + '!3m8!2sen!3s!5e1105!12m4!1e68!2m2!1sset!2sRoadmap!4e0!5m1!1e0'
    + (id ? `!27m11!299174093m10!14m9!1m4!1m2!1y${id[0]}!2y${id[1]}!8b1!2b0!6b0!8b0!9b0` : '');
}
async function loadPixels(url) {
  const r = await fetch(url, { signal: AbortSignal.timeout(15000) });
  if (!r.ok) throw new Error(`map image: HTTP ${r.status}`);
  const img = await createImageBitmap(await r.blob());
  const c = new OffscreenCanvas(256, 256).getContext('2d', { willReadFrequently: true });
  c.drawImage(img, 0, 0, 256, 256);
  return c.getImageData(0, 0, 256, 256).data;
}
/** Marks the connected parts of `value` cells in `grid`. Returns {label, parts: [{id, size, edge}]}. */
function findParts(grid, w, h, value) {
  const label = new Int32Array(w * h); const parts = [];
  for (let s = 0; s < w * h; s++) {
    if (label[s] || grid[s] !== value) continue;
    const part = { id: parts.length + 1, size: 0, edge: false }; const stack = [s]; label[s] = part.id; parts.push(part);
    while (stack.length) {
      const i = stack.pop(); part.size++; const x = i % w; const y = (i - x) / w;
      if (x === 0 || y === 0 || x === w - 1 || y === h - 1) part.edge = true;
      for (const j of [x > 0 ? i - 1 : -1, x < w - 1 ? i + 1 : -1, y > 0 ? i - w : -1, y < h - 1 ? i + w : -1]) {
        if (j >= 0 && !label[j] && grid[j] === value) { label[j] = part.id; stack.push(j); }
      }
    }
  }
  return { label, parts };
}
function fillHoles(grid, w, h, maxSize) {
  const { label, parts } = findParts(grid, w, h, 0);
  for (let i = 0; i < w * h; i++) if (label[i]) { const p = parts[label[i] - 1]; if (!p.edge && p.size <= maxSize) grid[i] = 1; }
}
/** Shrink (value 0) or grow (value 1) by r cells. */
function spread(grid, w, h, r, value) {
  for (const [dx, dy] of [[1, 0], [0, 1]]) {
    const old = grid.slice();
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        for (let k = -r; k <= r; k++) {
          const X = x + k * dx; const Y = y + k * dy;
          if (X >= 0 && Y >= 0 && X < w && Y < h && old[Y * w + X] === value) { grid[y * w + x] = value; break; }
        }
      }
    }
  }
}
/** Grid of 1 (inside) / 0 (outside) -> outer rings of the parts, as [column, row] corners. */
function gridToRings(inside, w, h) {
  fillHoles(inside, w, h, 60); // labels and icons drawn inside the area
  spread(inside, w, h, 2, 0); spread(inside, w, h, 2, 1); // main roads and labels outside are not shaded: drop thin things
  fillHoles(inside, w, h, w * h);
  const { label, parts } = findParts(inside, w, h, 1);
  const biggest = Math.max(0, ...parts.map((p) => p.size));
  return parts.filter((p) => p.size >= Math.max(25, biggest * 0.1)).map((p) => {
    const is = (x, y) => x >= 0 && y >= 0 && x < w && y < h && label[y * w + x] === p.id;
    const next = new Map(); const add = (a, b) => { const k = a.join(); if (!next.has(k)) next.set(k, []); next.get(k).push(b); };
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        if (!is(x, y)) continue;
        if (!is(x, y - 1)) add([x, y], [x + 1, y]);
        if (!is(x + 1, y)) add([x + 1, y], [x + 1, y + 1]);
        if (!is(x, y + 1)) add([x + 1, y + 1], [x, y + 1]);
        if (!is(x - 1, y)) add([x, y + 1], [x, y]);
      }
    }
    let best = [];
    while (next.size) {
      const start = next.keys().next().value; let k = start; const ring = [];
      do { const l = next.get(k); const b = l.pop(); if (!l.length) next.delete(k); ring.push(b); k = b.join(); } while (k !== start && next.has(k));
      if (ring.length > best.length) best = ring;
    }
    return simplifyRing(best, 0.8);
  });
}
function simplifyRing(ring, tol) { // Douglas-Peucker
  const keep = new Uint8Array(ring.length); keep[0] = keep[ring.length - 1] = 1; const todo = [[0, ring.length - 1]];
  while (todo.length) {
    const [a, b] = todo.pop(); const [ax, ay] = ring[a]; const dx = ring[b][0] - ax; const dy = ring[b][1] - ay; const len = Math.hypot(dx, dy) || 1;
    let far = 0; let at = -1;
    for (let i = a + 1; i < b; i++) {
      const d = Math.abs((ring[i][0] - ax) * dy - (ring[i][1] - ay) * dx) / len;
      if (d > far) { far = d; at = i; }
    }
    if (far > tol) { keep[at] = 1; todo.push([a, at], [at, b]); }
  }
  return ring.filter((_, i) => keep[i]);
}
/** Returns rings of [lng, lat] points, or null when Google draws no outline for this area. */
async function traceBoundary(fid, lat, lng, zoom, load = loadPixels) {
  const B = BOUNDARY_BLOCK; const N = 256 / B; const T = 5; // T x T map images
  let z = Math.max(3, Math.min(18, Math.floor(zoom)));
  for (let turn = 0; turn < 5 && z >= 3; turn++, z--) {
    const n = 2 ** z; const s = Math.sin((lat * Math.PI) / 180);
    const x0 = Math.floor(((lng + 180) / 360) * n) - 2; const y0 = Math.floor((0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI)) * n) - 2;
    const w = T * N; const inside = new Uint8Array(w * w); let differs = 0;
    const jobs = [];
    for (let ty = 0; ty < T; ty++) for (let tx = 0; tx < T; tx++) jobs.push([tx, ty]);
    const worker = async () => {
      for (let j = jobs.pop(); j; j = jobs.pop()) {
        const [tx, ty] = j; const x = ((x0 + tx) % n + n) % n; const y = y0 + ty;
        if (y < 0 || y >= n) continue;
        const [a, b] = await Promise.all([load(tileUrl(z, x, y, fid)), load(tileUrl(z, x, y, null))]);
        for (let by = 0; by < N; by++) {
          for (let bx = 0; bx < N; bx++) {
            let same = 0;
            for (let py = 0; py < B; py++) {
              for (let px = 0; px < B; px++) {
                const i = ((by * B + py) * 256 + bx * B + px) * 4;
                if (Math.abs(a[i] - b[i]) + Math.abs(a[i + 1] - b[i + 1]) + Math.abs(a[i + 2] - b[i + 2]) <= 6) same++;
              }
            }
            if (same * 2 >= B * B) inside[(ty * N + by) * w + tx * N + bx] = 1; else differs++;
          }
        }
      }
    };
    await Promise.all(Array.from({ length: 8 }, worker));
    if (!differs) { if (turn < 2) continue; return null; } // no highlight, or too close to see its edge
    const rings = gridToRings(inside, w, w);
    const cut = rings.some((r) => r.some(([x, y]) => x <= 0 || y <= 0 || x >= w || y >= w));
    if (cut) continue; // the area is larger than the images: look from further away
    if (!rings.length) return null;
    return rings.map((r) => r.map(([x, y]) => [((x0 + x / N) / n) * 360 - 180,
      (Math.atan(Math.sinh(Math.PI * (1 - (2 * (y0 + y / N)) / n))) * 180) / Math.PI]));
  }
  return null;
}
// boundary-code]
export { tileUrl, gridToRings, traceBoundary };
