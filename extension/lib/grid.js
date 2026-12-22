// Map geometry for "Scan whole area". Pure functions. A box is {s, w, n, e} in degrees.
const MPP_Z0 = 156543.03392; // metres per pixel at zoom 0 on the equator
const M_LAT = 110574;
const mLng = (lat) => 111320 * Math.max(Math.cos((lat * Math.PI) / 180), 0.01);

export const center = (b) => ({ lat: (b.s + b.n) / 2, lng: (b.w + b.e) / 2 });
export const widthM = (b) => (b.e - b.w) * mLng(center(b).lat);
export const heightM = (b) => (b.n - b.s) * M_LAT;
export const sizeM = (b) => Math.max(widthM(b), heightM(b));
export const contains = (b, lat, lng, margin = 0) => {
  const dy = (b.n - b.s) * margin; const dx = (b.e - b.w) * margin;
  return lat >= b.s - dy && lat <= b.n + dy && lng >= b.w - dx && lng <= b.e + dx;
};

/** Position in a Maps address: /@31.5,74.3,15z (map) or /@31.5,74.3,1200m (satellite). */
export function parseAt(url) {
  const m = /\/@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(\d+(?:\.\d+)?)([zm])/.exec(url || '');
  return m ? { lat: +m[1], lng: +m[2], value: +m[3], unit: m[4] } : null;
}

/** The part of the map the user can see. The address holds the centre of the whole map,
 *  and the results list covers `view.left` pixels of it. */
export function visibleBox(at, view) {
  const mpp = at.unit === 'm' ? at.value / view.h
    : (MPP_Z0 * Math.cos((at.lat * Math.PI) / 180)) / 2 ** at.value;
  const dy = (mpp * view.h) / 2 / M_LAT;
  const k = mpp / mLng(at.lat);
  const left = Math.min(view.left || 0, view.w * 0.7);
  return { s: at.lat - dy, n: at.lat + dy, w: at.lng + (left - view.w / 2) * k, e: at.lng + (view.w / 2) * k };
}

export function split4(b) {
  const c = center(b);
  return [
    { s: b.s, w: b.w, n: c.lat, e: c.lng }, { s: b.s, w: c.lng, n: c.lat, e: b.e },
    { s: c.lat, w: b.w, n: b.n, e: c.lng }, { s: c.lat, w: c.lng, n: b.n, e: b.e },
  ];
}

/** First cells: about `cellM` metres wide, but never more than `maxStart` of them. */
export function makeGrid(b, cellM = 2000, maxStart = 16) {
  let cols; let rows; let size = cellM;
  for (;;) {
    cols = Math.max(1, Math.ceil(widthM(b) / size - 0.05));
    rows = Math.max(1, Math.ceil(heightM(b) / size - 0.05));
    if (cols * rows <= maxStart) break;
    size *= 1.2;
  }
  const out = [];
  const dx = (b.e - b.w) / cols; const dy = (b.n - b.s) / rows;
  for (let r = 0; r < rows; r++) {
    for (let c = 0; c < cols; c++) out.push({ s: b.s + r * dy, n: b.s + (r + 1) * dy, w: b.w + c * dx, e: b.w + (c + 1) * dx });
  }
  return out;
}

// ---- exact outline of an area: a list of rings of [lng, lat] points ----
const inRing = (ring, lat, lng) => {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const [xi, yi] = ring[i]; const [xj, yj] = ring[j];
    if ((yi > lat) !== (yj > lat) && lng < ((xj - xi) * (lat - yi)) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
};
export const inRings = (rings, lat, lng) => rings.some((r) => inRing(r, lat, lng));
export function boundsOf(rings) {
  const x = rings.flat().map((p) => p[0]); const y = rings.flat().map((p) => p[1]);
  return { s: Math.min(...y), n: Math.max(...y), w: Math.min(...x), e: Math.max(...x) };
}
/** Does the box overlap the area? Tests a 9 x 9 grid of points and the corners of the outline. */
export function touches(b, rings) {
  if (rings.some((r) => r.some(([x, y]) => contains(b, y, x)))) return true;
  for (let i = 0; i <= 8; i++) for (let j = 0; j <= 8; j++) if (inRings(rings, b.s + ((b.n - b.s) * i) / 8, b.w + ((b.e - b.w) * j) / 8)) return true;
  return false;
}

/** Zoom at which the cell just fits in the map area. */
export function zoomFor(b, view) {
  const vw = Math.max(view.w - (view.left || 0), 200); const vh = Math.max(view.h, 200);
  const mpp = Math.max(widthM(b) / vw, heightM(b) / vh, 0.05);
  const z = Math.log2((MPP_Z0 * Math.cos((center(b).lat * Math.PI) / 180)) / mpp);
  return Math.max(3, Math.min(21, Math.floor(z * 10) / 10));
}

export function searchUrl(query, at) {
  const q = encodeURIComponent(query.trim()).replace(/%20/g, '+');
  const pos = at ? `/@${at.lat.toFixed(6)},${at.lng.toFixed(6)},${at.value}${at.unit}` : '';
  return `https://www.google.com/maps/search/${q}${pos}?hl=en`;
}
export const cellUrl = (query, b, view) => searchUrl(query, { ...center(b), value: zoomFor(b, view), unit: 'z' });
