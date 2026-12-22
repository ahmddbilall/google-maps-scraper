// Works inside the Maps tab: scrolls lists, reads place pages, and reports to background.js,
// which decides what comes next. All Google page selectors are in this file.
(() => {
  if (globalThis.__mrc) return;
  globalThis.__mrc = true;

  const startUrl = location.href;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const rnd = (a, b) => a + Math.random() * (b - a);
  const txt = (el) => (el ? (el.innerText || el.textContent || '').trim() : '');
  const lab = (el) => (el?.getAttribute('aria-label') || '').trim();
  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => Array.from(root.querySelectorAll(s));
  const bodyText = (n) => (document.body ? document.body.innerText || '' : '').slice(0, n);

  class Halt extends Error {} // stopped, blocked or replaced: end quietly
  let current = 0; // number of the running piece of work; a new one ends the old one

  async function send(msg) {
    let r;
    try { r = await chrome.runtime.sendMessage(msg); } catch (e) { throw new Halt(String(e)); }
    if (r?.error) throw new Error(r.error);
    if (r?.stop) throw new Halt('stop');
    return r || {};
  }

  // ---- search answers seen by hook.js ------------------------------------------------
  let caps = [];
  document.addEventListener('mrc:payload', (e) => {
    try {
      const c = JSON.parse(e.detail);
      if (caps.some((x) => x.text === c.text)) return;
      if (c.url === 'initial') { if (!caps.some((x) => x.url !== 'initial')) caps.push(c); return; }
      // An answer without an offset belongs to a new search: forget the old list.
      if (!/(?:!|%21)8i[1-9]/i.test(c.url)) caps = [];
      caps.push(c);
    } catch { /* not ours */ }
  });

  // ---- state of the page -------------------------------------------------------------
  function state() {
    const url = location.href;
    const main = $('[role="main"][aria-label]');
    const head = bodyText(5000);
    return {
      blocked: /\/sorry\//.test(url) || !!$('#captcha-form, form[action*="sorry"], iframe[src*="recaptcha"]')
        || (!$('[role="feed"]') && /unusual traffic|automated queries/i.test(head)),
      consent: location.hostname.startsWith('consent.') || !!$('form[action*="consent.google"]'),
      feed: !!$('[role="feed"]'),
      place: !!(main && $('h1', main)) && /\/maps\/place\//.test(url),
      none: /Google Maps can't find|No results found|did not match any/i.test(head),
    };
  }
  const isLimited = () => /limited view of Google Maps/i.test(document.body?.innerText || '');

  function dismissSignIn() {
    let hit = false;
    for (const d of $$('[role="dialog"]')) {
      if (!/sign.?in/i.test(txt(d))) continue;
      const b = $$('button', d).find((x) => /^(dismiss|not now|no thanks|close)$/i.test(txt(x) || lab(x)));
      if (b) { b.click(); hit = true; }
    }
    return hit;
  }

  /** Checks to make between all steps: blocked page, hidden tab, stop button. */
  async function guard(run) {
    if (run !== current) throw new Halt('replaced');
    const s = state();
    if (s.blocked || s.consent) { await send({ type: 'blocked', kind: s.blocked ? 'captcha' : 'consent' }); throw new Halt('blocked'); }
    while (document.hidden) { // Chrome does not draw hidden tabs, so Maps loads nothing in them
      await send({ type: 'ping', hidden: true });
      await sleep(3000);
      if (run !== current) throw new Halt('replaced');
    }
    return s;
  }
  async function waitFor(run, test, ms, step = 400) {
    let left = ms; let last = Date.now();
    while (left > 0) {
      const s = await guard(run);
      if (test(s)) return s;
      await sleep(step);
      left -= Math.min(Date.now() - last, 1500); last = Date.now(); // time in a hidden tab does not count
    }
    return null;
  }

  function view() {
    const feed = $('[role="feed"]') || $('[role="main"]');
    const r = feed?.getBoundingClientRect();
    return {
      w: innerWidth, h: innerHeight, left: r && r.width > 100 && r.right < innerWidth * 0.8 ? Math.round(r.right) : 0,
      url: location.href, lang: document.documentElement.lang || '', hasFeed: !!$('[role="feed"]'),
      search: ($('#searchboxinput') || $('form input[name="q"]') || $('input[role="combobox"]'))?.value?.trim() || '',
    };
  }

  // ---- result list -------------------------------------------------------------------
  function readLinks() {
    const feed = $('[role="feed"]'); const out = [];
    for (const a of feed ? $$('a[href*="/maps/place/"]', feed) : []) {
      let card = a.parentElement;
      while (card && card.parentElement !== feed && !$('[role="img"][aria-label*="star" i]', card)) card = card.parentElement;
      const stars = card && lab($('[role="img"][aria-label*="star" i]', card));
      const m = /([\d.,]+)\s*stars?(?:\s+([\d.,]+)\s+review)?/i.exec(stars || '');
      const web = card && $('a[data-value="Website"], a[aria-label^="Visit"]', card);
      const phone = card && /(?:^|[\s·])(\+?\(?\d[\d\s()-]{7,16}\d)(?=$|\n)/.exec(txt(card));
      out.push({
        href: a.href, name: lab(a) || txt(a), rating: m ? parseFloat(m[1].replace(',', '.')) : null,
        review_count: m?.[2] ? parseInt(m[2].replace(/\D/g, ''), 10) : null, website: web?.href || null, phone: phone ? phone[1].trim() : null,
      });
    }
    return out;
  }

  /** The page of an area ("Gulberg III, Lahore"): wait until Maps has moved there. */
  async function doArea(task, run) {
    const t0 = Date.now();
    const ready = () => /\/@-?\d/.test(location.href);
    if (!await waitFor(run, (x) => x.none || (ready() && (x.feed || /\/maps\/place\//.test(location.href))), 30000)) { await finish(run, { type: 'fail', taskId: task.id, reason: 'the area did not load' }); return; }
    await sleep(1200); // the address follows the map with a delay
    await finish(run, { type: 'area', taskId: task.id, view: view(), name: /\/maps\/place\//.test(location.href) ? txt($('[role="main"] h1')) : '', loadMs: Date.now() - t0 });
  }

  async function doList(task, run) {
    const t0 = Date.now();
    let s = await waitFor(run, (x) => x.feed || x.place || x.none, 30000);
    if (!s) { await finish(run, { type: 'fail', taskId: task.id, reason: 'the result list did not load' }); return; }
    const loadMs = Date.now() - t0;
    if (!s.feed) {
      await sleep(1500);
      s = await guard(run); // the list can appear a moment later
    }
    if (!s.feed) {
      if (s.place) await send({ type: 'places', taskId: task.id, detail: { ...readDetails(), url: location.href } });
      await finish(run, { type: 'cellDone', taskId: task.id, count: s.place ? 1 : 0, end: true, loadMs });
      return;
    }
    if (task.first) {
      await waitFor(run, () => /\/@-?\d/.test(location.href), 6000);
      const r = await send({ type: 'view', taskId: task.id, view: view() });
      if (r.go) { location.href = r.go; return; }
    }
    document.dispatchEvent(new CustomEvent('mrc:initial'));
    await waitFor(run, () => caps.length > 0, 4000, 150); // the detailed data can come a moment after the list
    const sentCaps = new Set(); const sentLinks = new Set();
    let count = 0; let end = false; let limited = false; let last = false;
    const flush = async () => {
      const links = readLinks(); const inDom = new Set(links.map((l) => /!1s(0x[0-9a-f]+:0x[0-9a-f]+)/i.exec(l.href)?.[1]?.toLowerCase()));
      count = links.length;
      // Data stored in the page can be from an older search: use it only if it shows places of this list.
      const fresh = caps.filter((c) => !sentCaps.has(c) && (c.url !== 'initial' || (c.text.match(/0x[0-9a-f]+:0x[0-9a-f]+/gi) || []).some((f) => inDom.has(f.toLowerCase()))));
      const newLinks = links.filter((l) => !sentLinks.has(l.href));
      if (!fresh.length && !newLinks.length) { await send({ type: 'ping' }); return; }
      const r = await send({ type: 'places', taskId: task.id, payloads: fresh.map((c) => c.text), links: newLinks });
      last = last || !!r.last;
      fresh.forEach((c) => sentCaps.add(c)); newLinks.forEach((l) => sentLinks.add(l.href));
    };
    let stable = 0; let prev = -1;
    for (let i = 0; i < 90; i++) {
      await guard(run);
      dismissSignIn();
      const feed = $('[role="feed"]');
      if (!feed) { // the user clicked something, or Maps switched the view
        if (!await waitFor(run, (x) => x.feed, 15000)) { await finish(run, { type: 'fail', taskId: task.id, reason: 'the result list disappeared' }); return; }
        continue;
      }
      if (stable >= 2) { feed.scrollTop = Math.max(0, feed.scrollHeight - feed.clientHeight * 2); await sleep(350); }
      feed.scrollTop = feed.scrollHeight;
      const n = $$('a[href*="/maps/place/"]', feed).length; const until = Date.now() + rnd(900, 1500) * Math.min(task.pace || 1, 2.5);
      await sleep(400);
      while (Date.now() < until && $$('a[href*="/maps/place/"]', feed).length === n) await sleep(150); // go on as soon as more places are there
      await flush();
      const ft = txt(feed);
      end = /reached the end of the list/i.test(ft) || !!$('.HlvSq', feed);
      limited = limited || isLimited();
      if (end || last) break;
      stable = count === prev ? stable + 1 : 0;
      prev = count;
      if (stable >= (limited && count >= 18 ? 3 : 7)) break;
    }
    if (!last) { await sleep(400); await flush(); }
    await finish(run, { type: 'cellDone', taskId: task.id, count, end, limited, loadMs });
  }

  // ---- place page --------------------------------------------------------------------
  function readDetails() {
    const main = $('[role="main"][aria-label]') || document;
    const els = $$('[aria-label]', main);
    const pre = (p) => els.find((e) => lab(e).toLowerCase().startsWith(p.toLowerCase()));
    const field = (el, p) => (el ? lab(el).replace(new RegExp(`^${p}\\s*`, 'i'), '').trim() || txt(el) : null);
    const h1 = $('h1', main);
    let head = h1?.parentElement;
    for (let i = 0; head && i < 3 && !$('button', head); i++) head = head.parentElement;
    const rating = els.find((e) => /^\d+(?:[.,]\d+)?\s+stars?$/i.test(lab(e)));
    const rc = els.find((e) => /^[\d,.]+\s+reviews?$/i.test(lab(e)));
    const body = txt(main === document ? document.body : main);
    return {
      name: txt(h1) || null, alt_name: txt(head && $('h2', head)) || null,
      category: txt($('button.DkEaL', main) || $('button[jsaction*="category"]', main)) || null,
      rating: rating ? parseFloat(lab(rating).replace(',', '.')) : null,
      review_count: rc ? parseInt(lab(rc).replace(/\D/g, ''), 10) : null,
      address: field($('[data-item-id="address"]', main) || pre('Address:'), 'Address:'),
      phone: field($('[data-item-id^="phone:tel:"]', main) || pre('Phone:'), 'Phone:'),
      website: $('a[data-item-id="authority"]', main)?.href || null,
      plus_code: field($('[data-item-id="oloc"]', main) || pre('Plus code:'), 'Plus code:'),
      located_in: field(pre('Located in:'), 'Located in:'), price: field(pre('Price:'), 'Price:'),
      business_status: /Permanently closed/i.test(body.slice(0, 3000)) ? 'Permanently closed' : /Temporarily closed/i.test(body.slice(0, 3000)) ? 'Temporarily closed' : h1 ? 'Operational' : null,
    };
  }
  async function readHours() {
    const read = () => {
      const seen = new Map();
      for (const b of $$('[aria-label$="Copy open hours"]')) {
        const [day, ...rest] = lab(b).replace(/,\s*Copy open hours$/i, '').split(',');
        const d = day.replace(/\s*\(.*\)\s*$/, '').trim();
        if (d && !seen.has(d)) seen.set(d, `${d}: ${rest.join(',').trim()}`);
      }
      return [...seen.values()].join(' | ');
    };
    if (!read()) {
      const b = $$('[role="main"] [aria-label]').find((e) => /open hours for the week|see more hours/i.test(lab(e)) && !/copy|suggest/i.test(lab(e)) && (e.tagName === 'BUTTON' || e.getAttribute('role') === 'button'));
      if (b) { b.click(); await sleep(1500); }
    }
    return read() || null;
  }
  const findTab = (name) => $$('[role="tab"]').find((x) => lab(x).toLowerCase().startsWith(name.toLowerCase()) || txt(x).toLowerCase() === name.toLowerCase());
  const clickTab = (name) => { const t = findTab(name); t?.click(); return !!t; };
  const REVIEW = '[data-review-id], button[aria-label^="Actions for "]';

  function collectReviews() {
    const groups = new Map();
    const pane = $('[role="main"][aria-label]') || document;
    for (const el of $$('[data-review-id]', pane)) { // keep the outermost element of every review
      const id = el.getAttribute('data-review-id'); const cur = groups.get(id);
      if (!cur || el.contains(cur)) groups.set(id, el);
    }
    const list = [...groups];
    if (!list.length) {
      for (const b of $$('button[aria-label^="Actions for "]')) {
        const m = /^Actions for (.+)'s review$/.exec(lab(b)); let el = b.parentElement;
        for (let k = 0; k < 6 && el && !$('[role="img"][aria-label*="star" i]', el); k++) el = el.parentElement;
        if (m && el) list.push([null, el, m[1]]);
      }
    }
    for (const [, el] of list) {
      for (const b of $$('button', el)) if (txt(b) === 'More' || (lab(b) === 'See more' && txt(b).length < 12) || b.classList.contains('w8nwRe')) b.click();
    }
    return list.map(([id, el, who]) => {
      const author = who || lab(el) || txt($('.d4r55', el));
      const star = $('[role="img"][aria-label*="star" i]', el);
      const m = /(\d+(?:[.,]\d+)?)/.exec(lab(star));
      const date = txt($('.rsqaWe', el)) || txt(star?.nextElementSibling);
      const owner = txt($('.CDe7pd', el)).replace(/^Response from the owner[^\n]*\n?/i, '').trim();
      let text = txt($('.wiI7pd', el) || $('div[lang] span', el) || $('div[lang]', el));
      text = text.replace(/\s*…?\s*More$/, '').trim();
      return { id: id || `${author}|${date}|${text.slice(0, 40)}`, author, rating: m ? parseFloat(m[1].replace(',', '.')) : null, date, text, owner_response: owner, reviewer_info: txt($('.RfnDt', el)) };
    });
  }
  function scrollReviews() {
    const all = $$(REVIEW); let el = all[all.length - 1]?.parentElement;
    while (el && el !== document.body) {
      if (el.scrollHeight > el.clientHeight + 20 && /(auto|scroll)/.test(getComputedStyle(el).overflowY)) { el.scrollTop = el.scrollHeight; return; }
      el = el.parentElement;
    }
  }

  /** Open a place by clicking it in the list: Maps shows it beside the list, without loading a new page. */
  async function openInList(task, run) {
    const a = $$('[role="feed"] a[href*="/maps/place/"]').find((x) => x.href.toLowerCase().includes(task.key));
    const label = () => lab($('[role="main"][aria-label]'));
    const name = lab(a); const before = label();
    if (!a || !name || name === before) return false; // same name as the open place: one could not tell them apart
    const open = (s) => s.place && label() !== before && label() === name && location.href.toLowerCase().includes(task.key);
    a.click();
    // The first place takes long once, while Maps loads its place panel. The next ones take a moment.
    return !!await waitFor(run, open, before ? 9000 : 40000, 120);
  }

  async function doPlace(task, run) {
    const t0 = Date.now();
    if (task.inline && !await openInList(task, run)) { await finish(run, { type: 'fail', taskId: task.id, reason: `not opened from the list: ${JSON.stringify([task.name, lab($('[role="main"][aria-label]')), location.href.toLowerCase().includes(task.key), $$('[role="tab"]').length])}` }); return; }
    if (!await waitFor(run, (x) => x.place, 30000)) { await finish(run, { type: 'fail', taskId: task.id, reason: 'the place page did not load' }); return; }
    const loadMs = Date.now() - t0;
    await sleep(task.inline ? rnd(200, 400) : rnd(700, 1200));
    const detail = readDetails();
    if (task.needHours) detail.hours = await readHours();
    const got = new Map(); let limited = false; let opened = false; let hidden = false;
    const total = detail.review_count ?? task.total;
    const target = total ? Math.min(task.max, total) : task.max;
    const take = () => { for (const r of collectReviews()) if (!got.has(r.id) || r.text.length > got.get(r.id).text.length) got.set(r.id, r); };
    const list = () => [...got.values()].slice(0, task.max);
    try {
      if (total !== 0) {
        await waitFor(run, () => !!findTab('Reviews') || ($$('[role="tab"]').length > 0 && isLimited()), isLimited() ? 2000 : 8000, 150); // some places have no tabs at all
        hidden = !findTab('Reviews') && isLimited(); // the limited view can leave the reviews out completely
        for (let i = 0; i < 4 && !opened; i++) { // a click before the page is ready is ignored: try again
          if (!clickTab('Reviews')) break;
          opened = !!await waitFor(run, () => !!$(REVIEW), 6000, 150);
        }
      }
      const deadline = Date.now() + 40000 + task.max * 500;
      let stable = 0; let clicked = false;
      while (opened && Date.now() < deadline) {
        await guard(run);
        const before = got.size;
        take();
        if (got.size >= target) break;
        stable = got.size === before ? stable + 1 : 0;
        if (stable >= (isLimited() ? 3 : 6)) break;
        if (stable >= 2 && !clicked) {
          clicked = true;
          const b = $$('button').find((x) => /^(see )?more reviews/i.test(txt(x) || lab(x)));
          if (b) { b.click(); await sleep(1800); }
        }
        if (dismissSignIn()) { limited = true; break; }
        scrollReviews();
        await send({ type: 'ping', note: `${got.size} reviews read` });
        const n = $$(REVIEW).length; const until = Date.now() + rnd(1000, 1600) * Math.min(task.pace || 1, 2.5);
        await sleep(250);
        while (Date.now() < until && $$(REVIEW).length === n) await sleep(120); // go on as soon as more reviews are there
      }
      if (opened) { await sleep(300); take(); }
    } catch (e) {
      if (got.size) await chrome.runtime.sendMessage({ type: 'reviews', taskId: task.id, key: task.key, reviews: list() }).catch(() => {});
      throw e;
    }
    limited = limited || hidden || (got.size < target && isLimited());
    const expected = total > 0 || (total == null && detail.rating != null);
    await finish(run, { type: 'placeDone', taskId: task.id, key: task.key, detail, reviews: list(), limited, loadMs, hidden: hidden && expected, failed: !hidden && !got.size && expected ? 'no reviews could be read' : '' });
  }

  // ---- between two pages ---------------------------------------------------------------
  /** Report the result, wait politely, then ask background.js to open the next page. */
  async function finish(run, msg) {
    const r = await send(msg);
    if (r.task) { // the next place is in the list that is open now
      await sleep(r.wait);
      if (run === current) start(r.task);
      return;
    }
    if (!r.nav) return;
    const until = Date.now() + r.wait;
    while (Date.now() < until) {
      await sleep(Math.min(until - Date.now(), 5000));
      if (run !== current) throw new Halt('replaced');
      await send({ type: 'ping', waiting: true });
    }
    await send({ type: 'go', nav: r.nav });
  }

  function start(task) {
    const run = ++current;
    ({ place: doPlace, area: doArea, list: doList })[task.kind](task, run).catch(async (e) => {
      if (e instanceof Halt) return;
      console.warn('[Maps Results Collector]', e);
      await finish(run, { type: 'fail', taskId: task.id, reason: String(e.message || e) }).catch(() => {});
    });
  }

  chrome.runtime.onMessage.addListener((m, sender, reply) => {
    if (m.type === 'view') reply(view());
    else if (m.type === 'task') { start(m.task); reply({ ok: true }); } else if (m.type === 'halt') { current++; reply({ ok: true }); }
  });

  const hello = async () => {
    try {
      if (location.pathname.startsWith('/sorry/') || location.hostname.startsWith('consent.')) {
        await send({ type: 'blocked', kind: location.pathname.startsWith('/sorry/') ? 'captcha' : 'consent' }); return;
      }
      const r = await send({ type: 'hello', url: startUrl });
      if (r.task) start(r.task);
    } catch { /* no scrape is running */ }
  };
  if (window.top !== window) return;
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', hello); else hello();
})();
