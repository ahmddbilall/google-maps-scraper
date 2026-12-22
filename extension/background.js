// The manager. It keeps the whole state in IndexedDB (lib/db.js) and only reacts to events, because
// Chrome stops this worker whenever it is idle. content.js does the work in the tab and asks for the next step.
import * as db from './lib/db.js';
import { parseSearch, parseLink, mergePlace, missingFields, placeUrl, cleanWebsite } from './lib/parser.js';
import { parseAt, visibleBox, makeGrid, split4, cellUrl, searchUrl, boundsOf, touches, center, contains } from './lib/grid.js';
import { traceBoundary } from './lib/boundary.js';
import { isFull, canSplit, placeVerdict, selectPlaces, adjustPace, nextDelay, clickDelay, sameTarget, mayHaveReviews, MAX_HIDDEN } from './lib/planner.js';
import { findContacts } from './lib/contacts.js';

const ALARM = 'watchdog';
const MAX_TRIES = 3;
chrome.sidePanel?.setPanelBehavior({ openPanelOnActionClick: true }).catch(() => {});

// One change of the state at a time.
let queue = Promise.resolve();
const serial = (fn) => { const p = queue.then(fn); queue = p.catch(() => {}); return p; };

chrome.runtime.onMessage.addListener((m, sender, reply) => {
  if (sender.id !== chrome.runtime.id) return false;
  const fromPanel = sender.url?.startsWith(chrome.runtime.getURL(''));
  serial(() => (fromPanel ? onPanel(m) : onTab(m, sender))).then((r) => reply(r || {}), (e) => { console.error(e); reply({ error: String(e.message || e) }); });
  return true;
});

const running = (job) => job?.status === 'running';
const warn = (job, text) => { job.warnings ??= []; if (!job.warnings.includes(text)) job.warnings.push(text); };

async function halt(job, status, reason) {
  Object.assign(job, { status, reason, nav: null, note: '', hidden: false });
  await db.putJob(job);
  await chrome.alarms.clear(ALARM);
  chrome.action.setBadgeText({ text: status === 'paused' ? '!' : '' });
  if (job.tabId != null) chrome.tabs.sendMessage(job.tabId, { type: 'halt' }).catch(() => {});
}

// ---- commands from the side panel -------------------------------------------------------
async function onPanel(m) {
  let job = await db.getJob();
  if (m.type === 'start') {
    if (running(job)) return { error: 'A scrape is already running.' };
    if (m.clear) await db.clearAll();
    await db.tx(['cells'], 'readwrite', (t) => { t.objectStore('cells').clear(); if (!m.options.where) t.objectStore('cells').put({ id: 0, depth: 0, bbox: null, status: 'pending', tries: 0 }); });
    job = {
      id: Date.now(), status: 'running', reason: '', warnings: [], startedAt: Date.now(), tabId: m.tabId, options: m.options, query: m.query, what: m.what,
      startUrl: m.startUrl, boundary: null, areaName: '', listCell: null, clicks: 0, area: null, view: null, task: null, nav: null, taskNo: 0, pace: 1, pages: 0, breakAt: 15 + Math.floor(Math.random() * 10),
      fails: 0, stalls: 0, hiddenReviews: 0, last: Date.now(), limited: false, rev: job?.rev || 0,
    };
    await begin(job, m.inPage);
    return { ok: true };
  }
  if (!job) return { ok: true };
  if (m.type === 'stop') await halt(job, 'stopped', 'Stopped. Everything found so far is saved. Press Resume to continue.');
  else if (m.type === 'resume') {
    if (running(job)) return { ok: true };
    if ((m.options.where || '') !== (job.options.where || '')) return { error: 'The area was changed. Press "Start new search" to search there.' };
    Object.assign(job, { listCell: null, status: 'running', reason: '', tabId: m.tabId, options: m.options, fails: 0, stalls: 0, hiddenReviews: 0, last: Date.now(), task: null, rev: job.rev });
    await db.update('places', (await db.all('places')).filter((p) => p.reviewState === 'failed' || p.emailState === 'failed').map((p) => p.key), (p) => {
      if (p.reviewState === 'failed') Object.assign(p, { reviewState: '', reviewTries: 0 });
      if (p.emailState === 'failed') Object.assign(p, { emailState: '', emailTries: 0 });
      return p;
    });
    await db.update('cells', (await db.all('cells')).filter((c) => c.status === 'failed').map((c) => c.id), (c) => ({ ...c, status: 'pending', tries: 0 }));
    await planArea(job);
    await begin(job, false);
  } else if (m.type === 'options') { // the neighbourhood filter can change at any time
    job.options.neighbourhood = m.neighbourhood; await db.putJob(job);
  } else if (m.type === 'clear') { if (running(job)) return { error: 'Stop the scrape first.' }; await db.clearAll(); chrome.action.setBadgeText({ text: '' }); }
  return { ok: true };
}

async function begin(job, inPage) {
  await chrome.alarms.create(ALARM, { periodInMinutes: 0.5 });
  chrome.action.setBadgeText({ text: '...' });
  await setTask(job);
  await db.putJob(job);
  if (job.task) {
    let ok = false;
    if (inPage) ok = await chrome.tabs.sendMessage(job.tabId, { type: 'task', task: job.task }).then(() => true, () => false);
    if (!ok) await openTask(job);
  } else await maybeFinish(job);
  pump();
}

// ---- choosing the next piece of work ---------------------------------------------------
async function setTask(job) {
  job.task = null;
  const o = job.options; job.placeLimit = false;
  if (o.where && !job.boundary) {
    job.task = { kind: 'area', url: searchUrl(o.where), id: ++job.taskNo, pace: job.pace }; job.tabDone = false;
    return;
  }
  const cells = await db.all('cells');
  const { keep } = selectPlaces(await db.all('places'), job);
  const unread = o.reviews && !(job.hiddenReviews >= MAX_HIDDEN) ? keep.filter((x) => !x.reviewState && mayHaveReviews(x)) : [];
  const placeTask = (p, inline) => ({ kind: 'place', inline, key: p.key, name: p.name, url: placeUrl(p.key, p.name), max: o.maxReviews, total: p.review_count, needHours: !p.hours });
  const here = job.listCell == null ? null : unread.find((p) => p.cell === job.listCell); // in the list that is open now
  const enough = !!o.maxPlaces && keep.length >= o.maxPlaces;
  const scan = o.area || !!job.boundary;
  const done = cells.filter((c) => c.id > 0 && c.status !== 'pending').length;
  const cell = cells.find((c) => c.status === 'pending');
  if (here) job.task = placeTask(here, true);
  else if (cell && !enough && (cell.id === 0 || (scan && done < o.maxCells))) {
    job.task = { kind: 'list', cell: cell.id, first: cell.id === 0, url: cell.id === 0 ? job.startUrl : cellUrl(job.what, cell.bbox, job.view) };
  } else if (unread.length) job.task = placeTask(unread[0], false);
  job.placeLimit = !!(cell && enough);
  if (job.task) Object.assign(job.task, { id: ++job.taskNo, pace: job.pace });
  job.cellLimit = !!(cell && !enough && scan && cell.id !== 0 && done >= o.maxCells);
  job.tabDone = !job.task;
}

async function openTask(job) {
  job.pages++; job.nav = null; job.listCell = null; if (job.task.inline) job.task.inline = false; job.last = Date.now(); job.note = '';
  await db.putJob(job);
  try {
    const tab = await chrome.tabs.get(job.tabId);
    // Opening the address the tab already has would not reload it in every case.
    if (tab.url === job.task.url) await chrome.tabs.reload(job.tabId); else await chrome.tabs.update(job.tabId, { url: job.task.url });
  } catch { await halt(job, 'paused', 'The Google Maps tab was closed. Press Resume to continue in a new one.'); }
}

/** Plan the next page and tell the tab how long to wait. */
async function advance(job, { ok, loadMs }) {
  job.pace = adjustPace(job.pace, { ok, loadMs });
  job.fails = ok ? 0 : job.fails + 1;
  if (ok) job.stalls = 0;
  if (job.fails >= 4) { await halt(job, 'paused', 'Google Maps failed to load 4 times in a row. Check your internet connection, wait a few minutes, then press Resume.'); return { stop: true }; }
  await setTask(job);
  if (!job.task) { await maybeFinish(job); return {}; }
  if (job.task.inline) {
    const wait = clickDelay(job); job.clicks++; job.nav = null; job.note = '';
    await db.putJob(job);
    return { task: job.task, wait };
  }
  const d = nextDelay(job);
  job.breakAt = d.breakAt;
  job.nav = { id: job.task.id, at: Date.now() + d.ms };
  job.note = d.isBreak ? 'Short break, to be polite to Google' : '';
  await db.putJob(job);
  return { nav: job.nav.id, wait: d.ms };
}

async function maybeFinish(job) {
  if (!running(job) || !job.tabDone) return;
  if (job.options.emails && (await emailWork(job)).length) { job.note = 'Reading business websites'; await db.putJob(job); return; }
  await halt(job, 'done', job.placeLimit ? `Finished: your limit of ${job.options.maxPlaces} places is reached. For more, raise the limit and press Resume.` : job.cellLimit ? 'Stopped at your limit of map cells. Raise the limit and press Resume to scan the rest.' : 'Finished.');
}

// ---- messages from the Maps tab ----------------------------------------------------------
async function onTab(m, sender) {
  const job = await db.getJob();
  if (!job || sender.tab?.id !== job.tabId || !running(job)) return { stop: m.type !== 'hello' };
  job.last = Date.now();
  if (m.type === 'hello') {
    if (!job.task) return {};
    if (!sameTarget(m.url, job.task.url)) { // the user opened something else in this tab
      job.stalls++;
      if (job.stalls > 2) { await halt(job, 'paused', 'The Maps tab was used for something else. Press Resume to continue.'); return {}; }
      await openTask(job); return {};
    }
    job.nav = null;
    await db.putJob(job);
    return { task: job.task };
  }
  if (m.type === 'blocked') {
    job.pace = Math.max(job.pace, 3);
    await halt(job, 'paused', m.kind === 'captcha'
      ? 'Google is asking if you are a robot. Everything is saved. Answer the question in the Maps tab yourself, best wait an hour, then press Resume. The extension will continue more slowly.'
      : 'Google shows its cookie question. Answer it in the Maps tab, then press Resume.');
    return { stop: true };
  }
  if (m.type === 'ping') {
    job.hidden = !!m.hidden; if (m.note) job.note = m.note;
    await db.putJob(job); return {};
  }
  if (m.type === 'go') {
    if (job.nav?.id === m.nav && job.task) await openTask(job);
    return {};
  }
  if (m.taskId !== job.task?.id) return { stop: true }; // a late message of an older task
  job.hidden = false;
  if (m.type === 'area') return onArea(job, m);
  if (m.type === 'view') return onView(job, m.view);
  if (m.type === 'places') return onPlaces(job, m);
  if (m.type === 'reviews') { await saveReviews(m.key, m.reviews); await db.putJob(job); return {}; }
  if (m.type === 'cellDone') return onCellDone(job, m);
  if (m.type === 'placeDone') return onPlaceDone(job, m);
  if (m.type === 'fail') return onFail(job, m.reason);
  return {};
}

async function onView(job, view) {
  if (view.lang && !/^en/i.test(view.lang) && !job.langTried) { // the texts we read ("Reviews", opening hours) must be English
    job.langTried = true;
    let u = view.url.split('?')[0];
    if (!/\/maps\/search\//.test(u)) u = searchUrl(job.query, parseAt(view.url));
    job.startUrl = job.task.url = `${u.split('?')[0]}?hl=en`;
    await db.putJob(job);
    return { go: job.startUrl };
  }
  job.view = { w: view.w, h: view.h, left: view.left };
  job.at = parseAt(view.url);
  await planArea(job);
  await db.putJob(job);
  return {};
}

/** The Maps page of the area is open: read the outline Google draws around it and plan the search inside. */
async function onArea(job, m) {
  const at = parseAt(m.view.url);
  const fid = /\/maps\/place\//.test(m.view.url) && /!1s(0x[0-9a-f]+:0x[0-9a-f]+)/i.exec(m.view.url)?.[1];
  let rings = null;
  if (fid && at) {
    try { rings = await traceBoundary(fid, at.lat, at.lng, at.unit === 'z' ? at.value : 14); } catch (e) {
      if (job.fails >= 2) { await halt(job, 'paused', `The boundary of the area could not be loaded (${e.message || e}). Check your internet connection, then press Resume.`); return { stop: true }; }
      return advance(job, { ok: false });
    }
  }
  if (!rings) {
    await halt(job, 'stopped', `Google Maps shows no boundary for "${job.options.where}"${m.name ? ` (it found "${m.name}")` : ''}. Try the name as Google writes it, for example "Thokar Niaz Baig, Lahore". Or leave Area empty and use "Scan the whole visible map".`);
    return { stop: true };
  }
  const box = boundsOf(rings); const mid = center(box); const far = (b) => Math.hypot(center(b).lat - mid.lat, center(b).lng - mid.lng);
  Object.assign(job, { boundary: rings, areaName: m.name || job.options.where, view: { w: m.view.w, h: m.view.h, left: m.view.left } });
  const cells = makeGrid(box, 2000, 36).filter((b) => touches(b, rings)).sort((a, b) => far(a) - far(b))
    .map((bbox, i) => ({ id: i + 1, depth: 0, bbox, status: 'pending', tries: 0 }));
  await db.tx(['cells'], 'readwrite', (t) => { t.objectStore('cells').clear(); cells.forEach((c) => t.objectStore('cells').put(c)); });
  return advance(job, { ok: true, loadMs: m.loadMs });
}

async function planArea(job) {
  if (!job.options.area || job.area || !job.view) return;
  if (!job.at) { warn(job, 'The position of the map could not be read, so only the current search was scraped.'); return; }
  job.area = visibleBox(job.at, job.view);
  const cells = makeGrid(job.area).map((bbox, i) => ({ id: i + 1, depth: 0, bbox, status: 'pending', tries: 0 }));
  await db.tx(['cells'], 'readwrite', (t) => { cells.forEach((c) => t.objectStore('cells').put(c)); });
}

async function savePlaces(job, records) {
  const map = new Map();
  for (const r of records) if (r) map.set(r.key, map.has(r.key) ? mergePlace(map.get(r.key), r) : r);
  let added = 0; const base = Date.now() * 1000;
  let i = 0;
  await db.update('places', [...map.keys()], (old, key) => {
    if (!old) added++;
    const p = mergePlace(old, map.get(key));
    return { ...p, cell: job.task?.cell ?? old?.cell, order: old?.order ?? base + i++, updated: Date.now(), fromFirst: old?.fromFirst || !!job.task?.first };
  });
  return added;
}

async function onPlaces(job, m) {
  const parsed = (m.payloads || []).map(parseSearch);
  const fromPayload = parsed.flatMap((r) => r.places);
  const t = job.task;
  t.payloadPlaces = (t.payloadPlaces || 0) + fromPayload.length;
  t.parseError = parsed.find((r) => r.error)?.error || t.parseError;
  const missing = missingFields(fromPayload);
  if (missing.length) warn(job, `Google seems to have changed its data: no place had ${missing.join(', ')}. Check the file before you use it.`);
  const records = [...fromPayload, ...(m.links || []).map(parseLink)];
  if (m.detail) {
    const { url, ...d } = m.detail;
    const base = parseLink({ href: url, name: d.name });
    if (base) records.push({ ...base, ...d, website: cleanWebsite(d.website), latitude: base.latitude, longitude: base.longitude, source: 'dom' });
  }
  t.added = (t.added || 0) + await savePlaces(job, records);
  await db.putJob(job);
  pump();
  // Is it useful to scroll on? Google continues a list with places further and further away.
  const batch = records.filter((r) => r?.latitude != null); const isIn = (r) => placeVerdict(r, job) === 'keep';
  if (job.boundary || t.cell > 0) {
    const { bbox } = (await db.get('cells', t.cell)) || {};
    const near = batch.filter((r) => !bbox || contains(bbox, r.latitude, r.longitude, 0.1)).length;
    t.seen = (t.seen || 0) + batch.length; t.near = (t.near || 0) + near;
    if (batch.length >= 10 && !batch.some(isIn)) t.far = true;
  }
  t.enough = !!job.options.maxPlaces && selectPlaces(await db.all('places'), job).keep.length >= job.options.maxPlaces;
  await db.putJob(job);
  return { last: !!(t.far || t.enough) };
}

async function onCellDone(job, m) {
  const t = job.task;
  if (m.limited) job.limited = true;
  if (m.count > 1 && !t.payloadPlaces) {
    warn(job, 'Google\'s detailed data could not be read (Google may have changed its format). Only basic data from the visible list was saved: name, rating, position and link. Check for a newer version of this extension.');
  }
  const cells = await db.all('cells');
  const cell = cells.find((c) => c.id === t.cell);
  // A list that already continues outside this part of the map holds everything inside it.
  const full = !t.far && !(t.seen && t.near < t.seen / 2) && isFull({ count: Math.max(m.count, t.payloadPlaces || 0), end: m.end, limited: m.limited });
  Object.assign(cell, { status: t.enough && !m.end && !t.far ? 'pending' : 'done', count: m.count, added: t.added || 0, full });
  const extra = [];
  job.listCell = cell.id;
  if (cell.status === 'done' && full && canSplit(cell.bbox, job.options.minCell)) {
    cell.status = 'split';
    let id = Math.max(...cells.map((c) => c.id));
    for (const bbox of split4(cell.bbox)) if (!job.boundary || touches(bbox, job.boundary)) extra.push({ id: ++id, depth: cell.depth + 1, bbox, status: 'pending', tries: 0 });
  }
  await db.tx(['cells'], 'readwrite', (x) => { [cell, ...extra].forEach((c) => x.objectStore('cells').put(c)); });
  return advance(job, { ok: true, loadMs: m.loadMs });
}

const saveReviews = (key, reviews) => db.tx(['reviews'], 'readwrite', (t) => {
  reviews.forEach((r, i) => t.objectStore('reviews').put({ ...r, id: `${key}|${r.id}`, place: key, n: i }));
});

async function onPlaceDone(job, m) {
  await saveReviews(m.key, m.reviews);
  if (m.limited) job.limited = true;
  job.hiddenReviews = m.hidden ? (job.hiddenReviews || 0) + 1 : 0;
  if (m.hidden) warn(job, 'Google hides the reviews of some places because this Chrome is not signed in. Sign in to Google (see README for the risk) or try later, then press Resume.');
  const { name, website, ...detail } = m.detail;
  await db.update('places', [m.key], (p) => {
    if (!p) return null;
    const plus = detail.plus_code || p.plus_code;
    const q = mergePlace(p, { ...detail, name, website: cleanWebsite(website), source: 'dom' });
    // The place page is the better source for these.
    Object.assign(q, { plus_code: plus, business_status: detail.business_status || p.business_status, reviewsLimited: m.limited, updated: Date.now() });
    if (m.hidden) Object.assign(q, { reviewState: 'failed', reviewError: 'hidden by Google, not signed in' }); // Resume tries again
    else if (m.failed && (p.reviewTries || 0) + 1 < 2) q.reviewTries = (p.reviewTries || 0) + 1;
    else Object.assign(q, { reviewState: m.failed ? 'failed' : 'done', reviewError: m.failed });
    return q;
  });
  pump();
  return advance(job, { ok: !m.failed, loadMs: m.loadMs });
}

async function onFail(job, reason) {
  const t = job.task;
  if (t.inline) { // could not be opened from the list: open its own page later
    await db.update('places', [t.key], (p) => p && { ...p, cell: null, listError: reason }); // the reason helps to find problems
    return advance(job, { ok: true });
  }
  if (t.kind === 'area') { warn(job, `The page of the area had a problem (${reason}).`); return advance(job, { ok: false }); }
  if (t.kind === 'list') {
    await db.update('cells', [t.cell], (c) => { c.tries++; c.error = reason; if (c.tries >= MAX_TRIES) c.status = 'failed'; return c; });
  } else {
    await db.update('places', [t.key], (p) => { p.reviewTries = (p.reviewTries || 0) + 1; if (p.reviewTries >= MAX_TRIES) Object.assign(p, { reviewState: 'failed', reviewError: reason }); return p; });
  }
  warn(job, `Some pages had problems (last one: ${reason}).`);
  return advance(job, { ok: false });
}

// ---- emails and social links ---------------------------------------------------------------
const inFlight = new Set();
let pumping = false;

async function emailWork(job) {
  if (job.options.where && !job.boundary) return [];
  return selectPlaces(await db.all('places'), job).keep.filter((p) => p.website && !p.emailState);
}

async function fetchPage(url) {
  const r = await fetch(url, { signal: AbortSignal.timeout(12000), credentials: 'omit', redirect: 'follow', headers: { Accept: 'text/html,application/xhtml+xml' } });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  const type = r.headers.get('content-type') || '';
  if (type && !/html|text\/plain/i.test(type)) throw new Error('not a web page');
  const reader = r.body.getReader(); const chunks = []; let size = 0;
  while (size < 2e6) { const { done, value } = await reader.read(); if (done) break; chunks.push(value); size += value.length; }
  reader.cancel().catch(() => {});
  let dec; try { dec = new TextDecoder(/charset=["']?([\w-]+)/i.exec(type)?.[1] || 'utf-8'); } catch { dec = new TextDecoder(); }
  return { html: dec.decode(await new Blob(chunks).arrayBuffer()), url: r.url || url };
}

async function pump() {
  if (pumping) return;
  pumping = true;
  const awake = setInterval(() => chrome.runtime.getPlatformInfo(), 20000); // keeps this worker alive while websites load
  try {
    const allowed = await chrome.permissions.contains({ origins: ['https://*/*', 'http://*/*'] });
    const worker = async () => {
      for (;;) {
        const job = await db.getJob();
        if (!running(job) || !job.options.emails) return;
        if (!allowed) { await serial(async () => { const j = await db.getJob(); j.options.emails = false; warn(j, 'Emails were skipped: the permission to read business websites is missing.'); await db.putJob(j); }); return; }
        const p = (await emailWork(job)).find((x) => !inFlight.has(x.key));
        if (!p) return;
        inFlight.add(p.key);
        try {
          // Count the try first: a site that crashes the worker must not be tried for ever.
          await db.update('places', [p.key], (x) => { if (!x) return null; x.emailTries = (x.emailTries || 0) + 1; if (x.emailTries > 2) Object.assign(x, { emailState: 'failed', emailError: x.emailError || 'no answer' }); return x; });
          if ((p.emailTries || 0) >= 2) continue;
          let r; try { r = await findContacts(p.website, fetchPage); } catch (e) { r = { emails: [], socials: [], ok: false, error: String(e.message || e) }; }
          await db.update('places', [p.key], (x) => x && Object.assign(x, { emails: r.emails, socials: r.socials, emailState: r.ok ? 'done' : 'failed', emailError: r.error || '', updated: Date.now() }));
          await serial(async () => { const j = await db.getJob(); if (j) await db.putJob(j); }); // tells the panel to refresh
        } finally { inFlight.delete(p.key); }
      }
    };
    await Promise.all([worker(), worker(), worker(), worker()]);
  } catch (e) { console.error('emails', e); } finally { clearInterval(awake); pumping = false; }
  await serial(async () => { const j = await db.getJob(); if (running(j)) await maybeFinish(j); });
}

// ---- safety net ----------------------------------------------------------------------------
chrome.alarms.onAlarm.addListener((a) => { if (a.name === ALARM) serial(watchdog); });
chrome.runtime.onStartup.addListener(() => serial(async () => {
  const job = await db.getJob();
  if (running(job)) await halt(job, 'paused', 'Chrome was closed during the scrape. Everything is saved. Press Resume to continue.');
}));
chrome.tabs.onRemoved.addListener((id) => serial(async () => {
  const job = await db.getJob();
  if (running(job) && job.tabId === id && !job.tabDone) await halt(job, 'paused', 'The Google Maps tab was closed. Press Resume to continue in a new one.');
}));

async function watchdog() {
  const job = await db.getJob();
  if (!running(job)) { await chrome.alarms.clear(ALARM); return; }
  pump();
  if (!job.task) { await maybeFinish(job); return; }
  if (Date.now() - Math.max(job.last, job.nav?.at || 0) < 150000) return;
  job.stalls++;
  if (job.stalls > 3) { await halt(job, 'paused', 'The Maps tab stopped answering. Look at the tab, then press Resume.'); return; }
  await openTask(job); // load the same page again
}
