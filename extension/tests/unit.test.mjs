// Run with:  node tests/unit.test.mjs     (inside the extension folder)
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import * as P from '../lib/parser.js';
import * as G from '../lib/grid.js';
import * as L from '../lib/planner.js';
import * as X from '../lib/export.js';
import * as C from '../lib/contacts.js';
import * as B from '../lib/boundary.js';

const fix = JSON.parse(readFileSync(new URL('./fixture.json', import.meta.url), 'utf8'));
const places = fix.flatMap((c) => P.parseSearch(c.text).places);

test('parses real search data', () => {
  assert.equal(places.length, 7);
  const h = places[0];
  assert.equal(h.name, 'Howdy Rooftop'); assert.equal(h.rating, 4.5); assert.equal(h.review_count, 13931);
  assert.equal(h.phone, '+92 310 4448807'); assert.equal(h.website, 'https://www.howdy.pk/');
  assert.equal(h.category, 'Hamburger restaurant'); assert.equal(h.place_id, 'ChIJFbBYhfgEGTkRXDIYUGHygBs');
  assert.equal(h.cid, BigInt('0x1b80f2615018325c').toString()); assert.equal(h.hours_summary, 'Open · Closes 1 AM');
  assert.match(h.hours, /^Monday: 12 PM–1 AM \| Tuesday: /); assert.ok(h.area_names.includes('Gulberg III'));
  assert.equal(places.find((p) => /Chandni/.test(p.name)).alt_name, 'چاندنی چوک ریسٹورنٹ');
  assert.equal(P.parseSearch(fix[0].text).query, 'restaurants');
});
test('accepts other wrappings and another list position', () => {
  const inner = fix[0].text;
  assert.equal(P.parseSearch(`${JSON.stringify({ c: 0, d: inner })}/*""*/`).places.length, 4);
  const j = JSON.parse(inner.slice(5)); const moved = [j[0], null, [null, j[64]]];
  assert.equal(P.parseSearch(JSON.stringify(moved)).places.length, 4);
});
test('bad data gives an error, not an exception', () => {
  assert.ok(P.parseSearch('<html>').error); assert.deepEqual(P.parseSearch('[]').places, []);
  assert.deepEqual(P.parsePlace(Object.assign(Array(12).fill(null), { 10: '0x1:0x2', 11: 'A' })).name, 'A');
  assert.deepEqual(P.missingFields(Array(10).fill({ ...places[0], address: null })), ['address']);
});
test('plus codes', () => {
  assert.equal(P.plusCode(47.365590, 8.524997), '8FVC9G8F+6X'); // example of the Open Location Code project
  const p = places.find((x) => x.address.startsWith('G8FW+4Q4')); assert.equal(p.plus_code, 'G8FW+4Q4');
  assert.ok(P.plusCode(p.latitude, p.longitude).endsWith('G8FW+4Q'));
});
test('links and merging', () => {
  const dom = P.parseLink({ href: 'https://www.google.com/maps/place/Howdy/data=!4m7!3m6!1s0x391904f88558b015:0x1b80f2615018325c!8m2!3d31.5!4d74.3!16s%2Fg%2F1!19sChIJFbBYhfgEGTkRXDIYUGHygBs?authuser=0', name: 'Howdy' });
  assert.equal(dom.key, places[0].key); assert.equal(dom.latitude, 31.5); assert.equal(dom.place_id, places[0].place_id);
  for (const m of [P.mergePlace(dom, places[0]), P.mergePlace(places[0], dom)]) { assert.equal(m.name, 'Howdy Rooftop'); assert.equal(m.source, 'payload'); assert.ok(m.href); }
});
test('grid covers the area and splits', () => {
  const b = G.visibleBox({ lat: 31.51, lng: 74.345, value: 15, unit: 'z' }, { w: 1400, h: 800, left: 400 });
  assert.ok(Math.abs(G.widthM(b) / G.heightM(b) - 1000 / 800) < 0.02);
  const g = G.makeGrid(b, 2000); assert.ok(g.length >= 2 && g.length <= 16);
  assert.ok(Math.abs(Math.max(...g.map((c) => c.e)) - b.e) < 1e-9 && Math.abs(Math.max(...g.map((c) => c.n)) - b.n) < 1e-9);
  assert.equal(G.makeGrid({ s: 31, n: 32, w: 74, e: 75 }).length <= 16, true);
  const kids = G.split4(g[0]); assert.ok(Math.abs(G.widthM(kids[0]) * 2 - G.widthM(g[0])) < 1);
  assert.ok(G.zoomFor(kids[0], { w: 1400, h: 800, left: 400 }) - G.zoomFor(g[0], { w: 1400, h: 800, left: 400 }) > 0.85);
  assert.deepEqual(G.parseAt('https://www.google.com/maps/search/x/@31.5,-74.25,15.5z/data=1'), { lat: 31.5, lng: -74.25, value: 15.5, unit: 'z' });
  assert.equal(G.parseAt('/@1,2,900m/').unit, 'm');
});
test('planning', () => {
  assert.equal(L.isFull({ count: 20, limited: true, end: false }), true); assert.equal(L.isFull({ count: 120, limited: false, end: true }), false);
  assert.equal(L.isFull({ count: 9, limited: true, end: false }), false); assert.equal(L.isFull({ count: 118, end: false }), true);
  assert.equal(L.canSplit({ s: 0, w: 0, n: 0.009, e: 0.009 }, 300), true); assert.equal(L.canSplit({ s: 0, w: 0, n: 0.004, e: 0.004 }, 300), false); assert.equal(L.canSplit(null, 300), false);
  assert.equal(L.whatOf('restaurants in Gulberg III, Lahore'), 'restaurants'); assert.equal(L.whatOf('drive in cinema'), 'drive'); assert.equal(L.whatOf('pizza'), 'pizza');
  assert.equal(L.queryFromUrl('https://www.google.com/maps/search/caf%C3%A9+in+Lahore/@1,2,3z'), 'café in Lahore');
  assert.equal(L.sameTarget('https://www.google.com/maps/search/a+b/@1,2,3z?hl=en', 'https://www.google.com/maps/search/a%20b?hl=en'), true);
  assert.equal(L.sameTarget('https://www.google.com/maps/place/a', 'https://www.google.com/maps/search/a'), false);
  let pace = 1; pace = L.adjustPace(pace, { ok: false }); assert.ok(pace > 1.5); for (let i = 0; i < 20; i++) pace = L.adjustPace(pace, { ok: true }); assert.equal(pace, 1);
  assert.equal(L.nextDelay({ pages: 20, breakAt: 20, pace: 1 }).isBreak, true);
});
test('places that may have reviews', () => {
  const p = { source: 'payload' };
  assert.equal(L.mayHaveReviews({ ...p, review_count: 3 }), true); assert.equal(L.mayHaveReviews({ ...p, review_count: 0, rating: 4 }), false);
  assert.equal(L.mayHaveReviews({ ...p, review_count: null, rating: 4.2 }), true); // limited view: rating without count
  assert.equal(L.mayHaveReviews({ ...p, review_count: null, rating: null }), false); assert.equal(L.mayHaveReviews({ source: 'dom' }), true);
});
test('boundary: outline, places inside, limit', async () => {
  const w = 60; const g = new Uint8Array(w * w); const set = (x0, y0, x1, y1, v) => { for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) g[y * w + x] = v; };
  set(20, 20, 40, 40, 1); set(28, 28, 31, 30, 0); set(0, 30, 60, 32, 1); // an area, a label in it, and a road through everything
  const rings = B.gridToRings(g, w, w); assert.equal(rings.length, 1);
  const xs = rings[0].map((p) => p[0]); const ys = rings[0].map((p) => p[1]); assert.deepEqual([Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)], [20, 40, 20, 40]);
  // fake map images: the area is a square of 0.02 degrees; everything outside it is darker when highlighted
  const inside = (lng, lat) => Math.abs(lng - 74.24) < 0.01 && Math.abs(lat - 31.49) < 0.01;
  const load = async (url) => {
    const [, z, x, y] = /!1i(\d+)!2i(\d+)!3i(\d+)/.exec(url).map(Number); const n = 2 ** z; const d = new Uint8ClampedArray(256 * 256 * 4).fill(240);
    if (url.includes('spotlit')) for (let j = 0; j < 256; j++) for (let i = 0; i < 256; i++) {
      const lng = ((x + i / 256) / n) * 360 - 180; const lat = (Math.atan(Math.sinh(Math.PI * (1 - (2 * (y + j / 256)) / n))) * 180) / Math.PI;
      if (!inside(lng, lat)) d.fill(220, (j * 256 + i) * 4, (j * 256 + i) * 4 + 3);
    }
    return d;
  };
  const r = await B.traceBoundary('0x1:0x2', 31.49, 74.24, 17, load); const b = G.boundsOf(r); // starts too close: must zoom out by itself
  for (const [a, e] of [[b.w, 74.23], [b.e, 74.25], [b.s, 31.48], [b.n, 31.5]]) assert.ok(Math.abs(a - e) < 0.0005, `${a} ${e}`);
  assert.equal(await B.traceBoundary('0x1:0x2', 31.49, 74.24, 15, async () => new Uint8ClampedArray(256 * 256 * 4)), null);
  assert.equal(G.touches({ s: 31.49, n: 31.491, w: 74.24, e: 74.241 }, r), true); assert.equal(G.touches({ s: 31.6, n: 31.7, w: 74.2, e: 74.3 }, r), false);
  const ps = [1, 2, 3].map((n) => ({ key: n, order: n, latitude: 31.49, longitude: 74.24 })); ps.push({ key: 9, order: 0, latitude: 31.55, longitude: 74.24 });
  const s = L.selectPlaces(ps, { boundary: r, options: { maxPlaces: 2 } }); assert.deepEqual([s.keep.length, s.extra.length, s.outside.length], [2, 1, 1]);
  assert.equal(L.whereOf('hospitals in Thokar Niaz Baig, Lahore'), 'Thokar Niaz Baig, Lahore'); assert.equal(L.whereOf('hospitals'), '');
});
test('the Python script has the same boundary code', () => {
  const part = (f) => readFileSync(new URL(f, import.meta.url), 'utf8').replace(/\r\n/g, '\n').split('// [boundary-code\n')[1].split('// boundary-code]')[0];
  assert.equal(part('../../gmaps_scraper.py'), part('../lib/boundary.js'));
});
test('neighbourhood filter', () => {
  const p = { area_names: ['Gulberg', 'Gulberg III', 'Lahore'], address: 'x' };
  assert.equal(L.inNeighbourhood(p, 'gulberg iii, lahore'), true); assert.equal(L.inNeighbourhood(p, 'Gulberg II'), false);
  assert.equal(L.inNeighbourhood({ address: 'Block A Gulberg III, Lahore' }, 'Gulberg II'), false); assert.equal(L.inNeighbourhood({ address: 'Block A Gulberg III, Lahore' }, 'Gulberg III'), true);
  assert.equal(L.inNeighbourhood({}, 'Gulberg'), null); assert.equal(L.inNeighbourhood({}, ''), true);
});
test('csv is safe and keeps phone numbers', () => {
  for (const s of ['+92 42 111 100 678', '+1 (212) 555-1234', '-33.86', '0310 4448807']) assert.equal(X.csvSafe(s), s);
  for (const s of ['=1+1', '+A1', '-cmd|x', '@SUM(A1)', '\t=1', ' =1', '-', '+(A1)']) assert.equal(X.csvSafe(s), `'${s}`);
  assert.equal(X.toCsv(['a', 'b'], [{ a: 'x "y", z', b: null }]), '\ufeffa,b\r\n"x ""y"", z",\r\n');
});
test('rows and xlsx', async () => {
  const reviews = new Map([[places[0].key, Array.from({ length: 200 }, (_, i) => ({ id: i, author: 'A', rating: 5, date: 'a day ago', text: 'x'.repeat(300) }))]]);
  const { rows, reviewRows } = X.buildRows(places, reviews, { reviews: true });
  assert.equal(reviewRows.length, 200); assert.equal(rows[0].reviews_scraped, 200); assert.ok(rows[0].reviews.length <= 32000); JSON.parse(rows[0].reviews);
  assert.equal(X.xmlText('a\u0001<&"_x0041_\ud800'), 'a&lt;&amp;&quot;_x005F_x0041_\ufffd');
  const blob = await X.toXlsx([{ name: 'Places', columns: X.COLUMNS, rows }]);
  assert.equal(new DataView(await blob.arrayBuffer()).getUint32(0, true), 0x04034b50);
});
test('contacts', async () => {
  const enc = (s) => `2a${[...s].map((c) => (c.charCodeAt(0) ^ 0x2a).toString(16).padStart(2, '0')).join('')}`;
  const home = `<a href="/contact-us">Contact</a><a href="https://other.com/about">About</a><img src="a@2x.png"><a href="https://www.facebook.com/shop/">f</a><a href="https://www.facebook.com/sharer/x">s</a><span data-cfemail="${enc('cf@shop.pk')}"></span>`;
  const seen = [];
  const r = await C.findContacts('http://shop.pk', async (u) => { seen.push(u); return { html: seen.length === 1 ? home : '<a href="mailto:Info@Shop.pk?subject=x">m</a> test@example.com', url: u }; });
  assert.deepEqual(r.emails, ['cf@shop.pk', 'info@shop.pk']); assert.deepEqual(r.socials, ['https://www.facebook.com/shop']); assert.deepEqual(seen, ['http://shop.pk', 'http://shop.pk/contact-us']);
  assert.equal((await C.findContacts('http://192.168.1.1/', () => { throw new Error('must not be called'); })).ok, false);
  assert.deepEqual((await C.findContacts('https://www.facebook.com/a', null)).socials, ['https://www.facebook.com/a']);
});
