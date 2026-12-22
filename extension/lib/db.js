// Small wrapper around IndexedDB. Everything the scraper knows is kept here, so nothing is lost
// when Chrome stops the background worker, the tab reloads or the browser restarts.
let opening;
function open() {
  opening ??= new Promise((ok, fail) => {
    const r = indexedDB.open('maps-collector', 1);
    r.onupgradeneeded = () => {
      const d = r.result;
      d.createObjectStore('kv');
      d.createObjectStore('places', { keyPath: 'key' });
      d.createObjectStore('cells', { keyPath: 'id' });
      d.createObjectStore('reviews', { keyPath: 'id' }).createIndex('place', 'place');
    };
    r.onsuccess = () => { r.result.onclose = () => { opening = null; }; ok(r.result); };
    r.onerror = () => { opening = null; fail(r.error); };
  });
  return opening;
}
/** Run fn(tx) in one transaction. fn may call requests; the promise resolves when all is safely written. */
export async function tx(stores, mode, fn) {
  const d = await open();
  return new Promise((ok, fail) => {
    const t = d.transaction(stores, mode); let out;
    t.oncomplete = () => ok(out && 'result' in out ? out.result : out);
    t.onerror = t.onabort = () => fail(t.error || new Error('storage error'));
    out = fn(t);
  });
}
export const get = (s, k) => tx([s], 'readonly', (t) => t.objectStore(s).get(k));
export const all = (s) => tx([s], 'readonly', (t) => t.objectStore(s).getAll());
export const put = (s, v, k) => tx([s], 'readwrite', (t) => { t.objectStore(s).put(v, k); });
export const getJob = () => get('kv', 'job');
export const putJob = (job) => { job.rev = (job.rev || 0) + 1; return put('kv', job, 'job'); };
export const clearAll = () => tx(['kv', 'places', 'cells', 'reviews'], 'readwrite', (t) => {
  for (const s of ['kv', 'places', 'cells', 'reviews']) t.objectStore(s).clear();
});
/** Read-change-write of records in one transaction: fn(old, key) -> new record. */
export const update = (store, keys, fn) => tx([store], 'readwrite', (t) => {
  const s = t.objectStore(store);
  for (const k of keys) { const r = s.get(k); r.onsuccess = () => { const v = fn(r.result, k); if (v) s.put(v); }; }
});
