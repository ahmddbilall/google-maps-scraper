// Reads the data Google Maps itself loads for a search. Pure functions, tested with Node.
// If Google changes its format, this is the only file that knows the positions of the fields.

const FEATURE_ID = /^0x[0-9a-f]+:0x[0-9a-f]+$/i;

const get = (v, ...path) => {
  for (const k of path) { if (v == null) return null; v = v[k]; }
  return v ?? null;
};
const str = (v) => (typeof v === 'string' && v.trim() ? v.replace(/[\u202f\u00a0]/g, ' ').trim() : null);
const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : null);

/** Text of a response -> JSON value. Accepts )]}' prefixes and the {"c":0,"d":")]}'..."}/*""*\/ wrapper. */
export function decodePayload(text) {
  let t = String(text).replace(/\/\*""\*\/\s*$/, '').trim();
  for (let i = 0; i < 3; i++) {
    if (t.startsWith(")]}'")) t = t.slice(4).trim();
    const v = JSON.parse(t);
    if (v && !Array.isArray(v) && typeof v.d === 'string') { t = v.d.trim(); continue; }
    return v;
  }
  throw new Error('unknown wrapping');
}

const isPlace = (p) => Array.isArray(p) && p.length > 11 && typeof p[10] === 'string' && FEATURE_ID.test(p[10])
  && typeof p[11] === 'string';

function placeOf(item) {
  if (!Array.isArray(item)) return null;
  if (isPlace(item[1])) return item[1];
  return item.find(isPlace) || null;
}

/** Finds the result list wherever it is (index 64 at the time of writing). */
export function findPlaces(root) {
  let best = [];
  const walk = (node, depth) => {
    if (!Array.isArray(node) || depth > 4) return;
    const found = node.map(placeOf).filter(Boolean);
    if (found.length > best.length) best = found;
    if (!found.length) node.forEach((n) => walk(n, depth + 1));
  };
  walk(root, 0);
  return best;
}

export function cidOf(featureId) {
  try { return BigInt(featureId.split(':')[1]).toString(); } catch { return null; }
}

export function cleanWebsite(url) {
  url = str(url);
  if (!url) return null;
  try {
    const u = new URL(url, 'https://www.google.com');
    if (/(^|\.)google\.[a-z.]+$/.test(u.hostname) && u.pathname === '/url') {
      url = u.searchParams.get('q') || u.searchParams.get('url') || url;
    } else url = /^https?:/i.test(url) ? url : u.href;
  } catch { return null; }
  return /^https?:\/\//i.test(url) ? url : null;
}

export function placeUrl(featureId, name) {
  const n = encodeURIComponent(name || 'place').replace(/%20/g, '+');
  return `https://www.google.com/maps/place/${n}/data=!4m2!3m1!1s${featureId}?hl=en`;
}

/** Full global plus code calculated from coordinates (Google's open algorithm). */
export function plusCode(lat, lng) {
  const A = '23456789CFGHJMPQRVWX';
  if (lat == null || lng == null) return null;
  // Work in integer 1/8000 degree units, the size of the 10th digit.
  let la = Math.min(Math.max(Math.floor((lat + 90) * 8000 + 1e-6), 0), 180 * 8000 - 1);
  let ln = Math.floor((((lng + 180) % 360 + 360) % 360) * 8000 + 1e-6);
  let out = '';
  for (let i = 0; i < 5; i++) {
    out = A[la % 20] + A[ln % 20] + out;
    la = Math.floor(la / 20); ln = Math.floor(ln / 20);
  }
  return out.slice(0, 8) + '+' + out.slice(8);
}

function parseHours(p) {
  const days = get(p, 203, 0);
  if (!Array.isArray(days)) return null;
  const rows = days.filter((d) => Array.isArray(d) && typeof d[0] === 'string').map((d) => {
    const slots = Array.isArray(d[3]) ? d[3].map((s) => str(get(s, 0))).filter(Boolean) : [];
    return { n: num(d[1]) ?? 9, text: slots.length ? `${d[0]}: ${slots.join(', ')}` : null };
  }).filter((r) => r.text);
  rows.sort((a, b) => a.n - b.n);
  return rows.length ? rows.map((r) => r.text).join(' | ') : null;
}

export function parsePlace(p) {
  const fid = p[10].toLowerCase();
  let lat = num(get(p, 9, 2)); let lng = num(get(p, 9, 3));
  if (lat == null || lng == null || Math.abs(lat) > 90 || Math.abs(lng) > 180) lat = lng = null;
  const rating = num(get(p, 4, 7));
  const cats = Array.isArray(p[13]) ? p[13].map(str).filter(Boolean) : [];
  const parts = Array.isArray(p[2]) ? p[2].map(str).filter(Boolean) : [];
  const areas = Array.isArray(get(p, 245, 0)) ? p[245][0].map((a) => str(get(a, 2, 0, 0))).filter(Boolean) : [];
  const summary = str(get(p, 203, 1, 4, 0));
  const flag = str(get(p, 88, 0)) || '';
  const closed = /^(permanently|temporarily)[ _]closed/i.exec(summary || '') || /^(permanently|temporarily)?_?closed$/i.exec(flag);
  let status = null;
  if (closed) status = /temp/i.test(closed[1] || '') ? 'Temporarily closed' : 'Permanently closed';
  else if (summary) status = 'Operational';
  const address = str(p[39]) || parts.join(', ') || null;
  const code = /(?:^|[\s,])([23456789CFGHJMPQRVWX]{4,8}\+[23456789CFGHJMPQRVWX]{2,3})(?=$|[\s,])/.exec(address || '');
  const placeId = str(p[78]);
  return {
    key: fid,
    name: str(p[11]),
    alt_name: str(p[101]),
    category: cats[0] || null,
    categories: cats,
    rating: rating != null && rating > 0 && rating <= 5 ? rating : null,
    review_count: num(get(p, 4, 8)),
    address,
    phone: str(get(p, 178, 0, 0)),
    website: cleanWebsite(get(p, 7, 0)),
    hours: parseHours(p),
    hours_summary: summary,
    business_status: status,
    price: str(get(p, 4, 2)),
    plus_code: code ? code[1] : plusCode(lat, lng),
    latitude: lat,
    longitude: lng,
    place_id: placeId && /^[\w-]{10,}$/.test(placeId) ? placeId : null,
    cid: cidOf(fid),
    area_names: [...new Set(areas)],
    source: 'payload',
  };
}

/** Parse one response. Returns {places, query, error}. Never throws. */
export function parseSearch(text) {
  try {
    const root = decodePayload(text);
    const places = findPlaces(root).map((p) => { try { return parsePlace(p); } catch { return null; } })
      .filter((p) => p && p.name);
    return { places, query: str(get(root, 0, 0)), error: null };
  } catch (e) {
    return { places: [], query: null, error: String(e.message || e) };
  }
}

/** Google moved a field if it is empty for every place of a decent sample. */
export function missingFields(places) {
  if (places.length < 10) return [];
  return ['address', 'latitude', 'category', 'rating', 'place_id'].filter((f) => places.every((p) => p[f] == null));
}

/** Record from a link in the visible list: the backup when the payload cannot be read. */
export function parseLink(link) {
  const href = link.href || '';
  const f = /!1s(0x[0-9a-f]+:0x[0-9a-f]+)/i.exec(href);
  const ll = /!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)/.exec(href);
  const pid = /!19s([^!?&/#]+)/.exec(href);
  if (!f) return null;
  const key = f[1].toLowerCase();
  const lat = ll ? +ll[1] : null; const lng = ll ? +ll[2] : null;
  return {
    key, name: str(link.name), rating: num(link.rating), review_count: num(link.review_count),
    phone: str(link.phone), website: cleanWebsite(link.website), latitude: lat, longitude: lng,
    plus_code: plusCode(lat, lng), place_id: pid ? decodeURIComponent(pid[1]) : null, cid: cidOf(key),
    href: href.split('?')[0] + '?hl=en', source: 'dom',
  };
}

/** Combine two records of one place. Payload data wins over data read from the page. */
export function mergePlace(old, add) {
  if (!old) return { ...add };
  const strong = !(old.source === 'payload' && add.source !== 'payload');
  const out = { ...old };
  for (const [k, v] of Object.entries(add)) {
    if (v == null || v === '' || (Array.isArray(v) && !v.length)) continue;
    const empty = out[k] == null || out[k] === '' || (Array.isArray(out[k]) && !out[k].length);
    if (empty || strong || k === 'href') out[k] = v;
  }
  out.source = old.source === 'payload' || add.source === 'payload' ? 'payload' : add.source || old.source;
  return out;
}
