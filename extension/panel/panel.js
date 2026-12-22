// The side panel: options, progress and files. It can be closed at any time; the scrape goes on without it.
// Text from Google or websites is only ever written with textContent.
import * as db from '../lib/db.js';
import { selectPlaces, whatOf, whereOf, queryFromUrl } from '../lib/planner.js';
import { parseAt, searchUrl } from '../lib/grid.js';
import { buildRows, toCsv, toXlsx, COLUMNS, REVIEW_COLUMNS, slug } from '../lib/export.js';

const $ = (id) => document.getElementById(id);
const MAPS = /^https:\/\/(www\.google\.com(\.pk)?\/maps|maps\.google\.com)(\/|$|\?)/;
const CHECKS = ['area', 'reviews', 'emails'];
const NUMBERS = { maxPlaces: [0, 100000], minCell: [100, 5000], maxCells: [1, 5000], maxReviews: [1, 1000] };
let job = null; let kept = []; let lastRev = null; let queryEdited = false; let shown = null;

const hint = (text) => { $('hint').textContent = text || ''; $('hint').hidden = !text; };
const send = async (m) => { const r = await chrome.runtime.sendMessage(m); if (r?.error) throw new Error(r.error); return r; };

/** The Maps tab of this window: the active one, else the last used one. */
async function mapsTab() {
  const [active] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (active?.url && MAPS.test(active.url)) return active;
  const tabs = (await chrome.tabs.query({})).filter((t) => t.url && MAPS.test(t.url));
  return tabs.sort((a, b) => (b.windowId === active?.windowId) - (a.windowId === active?.windowId) || b.lastAccessed - a.lastAccessed)[0] || null;
}
const askView = (tab) => chrome.tabs.sendMessage(tab.id, { type: 'view' }).catch(() => null);

function readOptions() {
  const o = { where: $('where').value.trim() };
  for (const c of CHECKS) o[c] = $(c).checked;
  for (const [n, [lo, hi]] of Object.entries(NUMBERS)) { o[n] = Math.min(hi, Math.max(lo, $(n).value.trim() === '' || !Number.isFinite(+$(n).value) ? +$(n).defaultValue : Math.round(+$(n).value))); $(n).value = o[n]; }
  return o;
}
function showOptions(o = {}) {
  for (const c of CHECKS) if (c in o) $(c).checked = o[c];
  for (const n of Object.keys(NUMBERS)) if (o[n] != null) $(n).value = o[n];
  if (o.where != null) $('where').value = o.where;
  unfold();
}
const unfold = () => { $('areaRow').hidden = !!$('where').value.trim(); more(); };
const more = () => document.querySelectorAll('.more').forEach((d) => { d.hidden = !$(d.dataset.for).checked; });
const saveOptions = () => chrome.storage.local.set({ options: readOptions() });

function ask(text, a, b) { // buttons inside the panel; resolves to 'a', 'b' or null
  $('askText').textContent = text; $('askA').textContent = a; $('askB').textContent = b || ''; $('askB').hidden = !b; $('ask').hidden = false; $('askA').focus();
  return new Promise((ok) => { const end = (v) => () => { $('ask').hidden = true; ok(v); }; $('askA').onclick = end('a'); $('askB').onclick = end('b'); $('askC').onclick = end(null); });
}
/** Must be the first thing after the click, or Chrome refuses to show its question. */
const emailPermission = () => (!$('emails').checked ? Promise.resolve(true) : chrome.permissions.request({ origins: ['https://*/*', 'http://*/*'] }).catch(() => false));
const noPermission = () => { $('emails').checked = false; hint('Without the permission, emails cannot be collected. The option is now off. Press the button again to go on without emails.'); };

async function start() {
  hint('');
  if (!await emailPermission()) { noPermission(); return; }
  const where = $('where').value.trim();
  let tab = await mapsTab();
  if (!tab && where) tab = await chrome.tabs.create({ url: 'about:blank' });
  if (!tab) { hint('Open Google Maps in a tab, search for something, then press Start. Or fill in an Area.'); return; }
  const view = await askView(tab);
  const url = view?.url || tab.url;
  const typed = $('query').value.trim();
  const onPage = queryFromUrl(url) || view?.search || '';
  const query = typed || (where ? whatOf(onPage) : onPage);
  if (!query) { hint('Search for something in Google Maps first, or type it in the Search field.'); return; }
  const same = query.toLowerCase() === onPage.toLowerCase();
  const isSearch = /\/maps\/search\//.test(url);
  const startUrl = same && isSearch ? `${url.split('?')[0]}?hl=en` : searchUrl(query, parseAt(url));
  let clear = true;
  if ((await db.all('places')).length) {
    const a = await ask('There are saved results from an earlier search.', 'Delete them and start', 'Keep them and add');
    if (!a) return;
    clear = a === 'a';
  }
  queryEdited = false;
  await saveOptions();
  await send({ type: 'start', tabId: tab.id, clear, options: readOptions(), query: where ? `${query} in ${where}` : query, what: where ? query : whatOf(query), startUrl, inPage: !!(!where && view?.hasFeed && same && isSearch) });
  await refresh();
}

async function resume() {
  hint('');
  if (!await emailPermission()) { noPermission(); return; }
  let tab = job?.tabId != null ? await chrome.tabs.get(job.tabId).catch(() => null) : null;
  if (!tab?.url || !/^https:\/\/([\w.]+\.)?google\./.test(tab.url)) tab = await mapsTab();
  if (!tab) tab = await chrome.tabs.create({ url: 'about:blank' });
  await saveOptions();
  await send({ type: 'resume', tabId: tab.id, options: readOptions() });
  await refresh();
}

function progress(cells) {
  if (!job) return ['Search in Google Maps, then press Start.', ''];
  if (job.status !== 'running') return [job.reason, ''];
  const sub = [];
  if (job.areaName) sub.push(`Inside the boundary of ${job.areaName}`);
  const waiting = cells.filter((c) => c.id && c.status === 'pending').length; const done = cells.filter((c) => c.id && c.status !== 'pending').length;
  if (done + waiting) sub.push(`Map parts: ${done} done, ${waiting} waiting`);
  if (job.options.reviews) sub.push(`Reviews: ${kept.filter((p) => p.reviewState).length} of ${kept.length} places`);
  if (job.options.emails) { const w = kept.filter((p) => p.website); sub.push(`Websites: ${w.filter((p) => p.emailState).length} of ${w.length}`); }
  if (job.pace > 1.5) sub.push('Going slower because Google Maps is slow');
  let line = 'Working';
  if (job.hidden) line = 'Waiting: please bring the Google Maps tab to the front. Chrome does not load maps in hidden tabs.';
  else if (job.nav) { const s = Math.max(0, Math.round((job.nav.at - Date.now()) / 1000)); line = `${job.note || 'Waiting before the next page'} (${s} s)`; } else if (job.task?.kind === 'area') line = `Reading the boundary of ${job.options.where}`; else if (job.task?.kind === 'list') line = job.task.first ? 'Reading the search results' : 'Reading one part of the map';
  else if (job.task) line = `Reading reviews of ${job.task.name}${job.note ? `: ${job.note}` : ''}`;
  else if (job.note) line = job.note;
  return [line, sub.join(' · ')];
}

let cells = [];
async function refresh() {
  job = await db.getJob() || null;
  if ((job?.rev ?? 0) !== lastRev) {
    lastRev = job?.rev ?? 0;
    const [all, c] = await Promise.all([db.all('places'), db.all('cells')]);
    cells = c;
    const verdict = selectPlaces(all, job);
    kept = verdict.keep;
    const n = new Intl.NumberFormat();
    $('count').textContent = n.format(kept.length);
    $('countLabel').textContent = [kept.length === 1 ? 'place' : 'places', verdict.outside.length && `(${n.format(verdict.outside.length)} outside the area left out)`].filter(Boolean).join(' ');
    const warnings = [...(job?.warnings || [])];
    if (job?.limited) warnings.push('Google shows its limited view: about 20 places per search and few reviews. Use "Scan the whole visible map", or sign in to Google in this Chrome profile (see README for the risk).');
    $('warnings').replaceChildren(...warnings.map((w) => { const li = document.createElement('li'); li.textContent = w; return li; }));
    $('list').replaceChildren(...kept.slice(-15).reverse().map((p) => {
      const li = document.createElement('li'); const s = document.createElement('span');
      s.textContent = [p.category, p.rating && `${p.rating} stars`, p.phone, (p.emails || [])[0]].filter(Boolean).join(' · ');
      li.append(p.name || '(no name)', s); return li;
    }));
    $('latest').hidden = !kept.length;
    const on = job?.status === 'running';
    $('start').hidden = on; $('stop').hidden = !on; $('resume').hidden = on || !job; $('clear').hidden = on || !job;
    $('resume').className = job && !on && job.status !== 'done' ? 'primary' : ''; $('start').className = $('resume').className ? '' : 'primary';
    $('start').textContent = job ? 'Start new search' : 'Start scraping';
    $('options').disabled = on;
    for (const b of ['xlsx', 'csv', 'csvReviews']) $(b).disabled = !kept.length;
    $('badge').textContent = { running: 'Running', paused: 'Paused', stopped: 'Stopped', done: 'Finished' }[job?.status] || 'Ready';
    $('badge').className = `badge ${job?.status || ''}`;
  }
  const [line, sub] = progress(cells);
  if ($('line').textContent !== line) $('line').textContent = line;
  $('sub').textContent = sub;
}

async function save(kind) {
  const reviews = new Map();
  for (const r of (await db.all('reviews')).sort((a, b) => a.n - b.n)) { if (!reviews.has(r.place)) reviews.set(r.place, []); reviews.get(r.place).push(r); }
  const { rows, reviewRows } = buildRows(kept, reviews, job?.options);
  let blob; let ext = 'csv'; let count = rows.length;
  if (kind === 'xlsx') { blob = await toXlsx([{ name: 'Places', columns: COLUMNS, rows }, { name: 'Reviews', columns: REVIEW_COLUMNS, rows: reviewRows }]); ext = 'xlsx'; } else if (kind === 'csv') blob = new Blob([toCsv(COLUMNS, rows)], { type: 'text/csv;charset=utf-8' });
  else { blob = new Blob([toCsv(REVIEW_COLUMNS, reviewRows)], { type: 'text/csv;charset=utf-8' }); count = reviewRows.length; }
  const d = new Date(); const stamp = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob); a.download = `${slug(job?.query)}_${stamp}${kind === 'csvReviews' ? '_reviews' : ''}.${ext}`;
  a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 60000);
  $('saved').textContent = `Saved ${count} ${kind === 'csvReviews' ? 'reviews' : 'places'} to ${a.download} in your Downloads folder.`;
}

/** Copy the current search of the Maps tab into the form. */
async function followTab() {
  if (job || queryEdited) return; // never change what the user typed, nor the fields of a saved search
  const tab = await mapsTab().catch(() => null);
  if (!tab) return;
  const q = queryFromUrl(tab.url) || (await askView(tab))?.search || '';
  if (!q || q === shown) return;
  shown = q;
  if (whereOf(q)) { $('query').value = whatOf(q); $('where').value = whereOf(q); unfold(); } else if (!$('where').value.trim()) $('query').value = q;
}

const guarded = (fn) => async () => { try { await fn(); } catch (e) { hint(`Something went wrong: ${e.message || e}`); } };
$('start').onclick = guarded(start);
$('resume').onclick = guarded(resume);
$('stop').onclick = guarded(async () => { await send({ type: 'stop' }); await refresh(); });
$('clear').onclick = guarded(async () => { if (await ask('Delete all saved results of this extension?', 'Delete')) { await send({ type: 'clear' }); lastRev = null; await refresh(); } });
for (const k of ['xlsx', 'csv', 'csvReviews']) $(k).onclick = guarded(() => save(k));
$('query').oninput = () => { queryEdited = $('query').value.trim() !== ''; };
$('where').oninput = () => { queryEdited = true; unfold(); };
$('options').addEventListener('change', () => { unfold(); saveOptions(); });

showOptions((await chrome.storage.local.get('options')).options);
await refresh();
if (job) $('query').value = job.what || '';
await followTab();
setInterval(() => refresh().catch(() => {}), 1000);
setInterval(followTab, 3000);
