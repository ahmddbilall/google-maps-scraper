// Decisions of the scraper that do not need a browser. Pure functions.
import { contains, sizeM, inRings } from './grid.js';

/** Did Google cut this list? About 20 in limited view, about 120 otherwise; a complete list has an end marker. */
export function isFull(r) {
  if (r.end) return false;
  return r.count >= (r.limited ? 18 : 20);
}
export const canSplit = (bbox, minCellM) => !!bbox && sizeM(bbox) / 2 >= minCellM * 0.95;

const norm = (s) => String(s || '').toLowerCase().normalize('NFKC').replace(/\s+/g, ' ').trim();
const hasPhrase = (text, phrase) => {
  const esc = phrase.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return new RegExp(`(^|[^\\p{L}\\p{N}])${esc}($|[^\\p{L}\\p{N}])`, 'u').test(text);
};

/** true / false, or null when the place has no area data to judge by. "Gulberg III, Lahore" needs both parts. */
export function inNeighbourhood(place, filter) {
  const wanted = norm(filter).split(',').map((s) => s.trim()).filter(Boolean);
  if (!wanted.length) return true;
  const names = (place.area_names || []).map(norm);
  const addr = norm(place.address);
  if (!names.length && !addr) return null;
  return wanted.every((w) => names.includes(w) || hasPhrase(addr, w));
}

/** 'keep', 'outside' (not on the scanned map) or 'filtered' (other neighbourhood). Hidden places stay stored. */
export function placeVerdict(place, job) {
  if (job?.boundary) return place.latitude != null && inRings(job.boundary, place.latitude, place.longitude) ? 'keep' : 'outside';
  if (inNeighbourhood(place, job?.options?.neighbourhood) === false) return 'filtered';
  if (job?.area && !place.fromFirst && place.latitude != null
      && !contains(job.area, place.latitude, place.longitude, 0.03)) return 'outside';
  return 'keep';
}

/** All saved places in the order they were found, sorted by verdict. `keep` stops at the user's limit, the rest is `extra`. */
export function selectPlaces(places, job) {
  const out = { keep: [], outside: [], filtered: [], extra: [] }; const max = job?.options?.maxPlaces || Infinity;
  for (const p of [...places].sort((a, b) => a.order - b.order)) {
    const v = placeVerdict(p, job); out[v === 'keep' && out.keep.length >= max ? 'extra' : v].push(p);
  }
  return out;
}

/** "restaurants in Gulberg III, Lahore" -> "restaurants" (the words to search in every map cell). */
export function whatOf(query) {
  const m = /^(.+?)\s+(?:in|near|around|at)\s+\S/i.exec(String(query || '').trim());
  return (m ? m[1] : String(query || '')).trim();
}
/** "restaurants in Gulberg III, Lahore" -> "Gulberg III, Lahore" */
export const whereOf = (query) => (/^.+?\s+(?:in|near|around|at)\s+(\S.*)$/i.exec(String(query || '').trim())?.[1] || '').trim();
export function queryFromUrl(url) {
  const m = /\/maps\/search\/([^/@?]+)/.exec(url || '');
  if (!m) return '';
  try { return decodeURIComponent(m[1].replace(/\+/g, ' ')).trim(); } catch { return ''; }
}

/** In its limited view Google leaves out the review count, but a place with a rating does have reviews.
 *  The visible list may not show either of them. */
export const mayHaveReviews = (p) => p.review_count > 0 || (p.review_count == null && (p.source !== 'payload' || p.rating != null));
/** After this many places in a row without a Reviews tab, opening more place pages is pointless. */
export const MAX_HIDDEN = 5;

// ---- politeness -------------------------------------------------------------------
export function adjustPace(pace, { ok, loadMs = 0 }) {
  if (!ok) return Math.min(pace * 1.6, 8);
  if (loadMs > 12000) return Math.min(pace * 1.3, 8);
  return Math.max(pace * 0.93, 1);
}
/** Wait before the next page. Every 15-25 pages a break of 25-60 seconds. */
export function nextDelay(job, rnd = Math.random) {
  if (job.pages >= job.breakAt) {
    return { ms: Math.round((25 + rnd() * 35) * 1000), isBreak: true, breakAt: job.pages + 15 + Math.floor(rnd() * 11) };
  }
  return { ms: Math.round((2000 + rnd() * 3000) * job.pace), isBreak: false, breakAt: job.breakAt };
}

/** Pause before the next place of the open list. No page is loaded, so it can be short. */
export const clickDelay = (job, rnd = Math.random) => Math.round((job.clicks % 40 === 0 ? 6000 + rnd() * 6000 : 250 + rnd() * 500) * job.pace);

/** Same page? Google rewrites the end of its addresses, so only the start is compared. */
export function sameTarget(actual, wanted) {
  const head = (u) => {
    try {
      const x = new URL(u);
      const m = /\/maps\/(search|place)\/([^/]*)/.exec(x.pathname);
      return m ? `${m[1]}/${decodeURIComponent(m[2].replace(/\+/g, ' ')).toLowerCase()}` : x.pathname;
    } catch { return String(u); }
  };
  return head(actual) === head(wanted);
}
