// Runs inside the Google Maps page. It only listens: it copies the search answers that the page
// itself asks for and hands them to content.js. It makes no requests and changes nothing.
(() => {
  const EVENT = 'mrc:payload';
  const wanted = (u) => /\/search\?/.test(u) && /[?&]tbm=map/.test(u);
  const send = (url, text) => {
    try {
      if (typeof text === 'string' && text.length > 200) document.dispatchEvent(new CustomEvent(EVENT, { detail: JSON.stringify({ url, text }) }));
    } catch { /* never disturb the page */ }
  };

  const open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    try {
      const u = String(url);
      if (wanted(u)) {
        this.addEventListener('load', () => {
          try {
            const t = this.responseType;
            if (t === '' || t === 'text') send(u, this.responseText);
            else if (t === 'json') send(u, JSON.stringify(this.response));
            else if (t === 'arraybuffer') send(u, new TextDecoder().decode(this.response));
          } catch { /* ignore */ }
        });
      }
    } catch { /* ignore */ }
    return open.call(this, method, url, ...rest);
  };

  const fetch0 = window.fetch;
  window.fetch = function (...args) {
    const p = fetch0.apply(this, args);
    try {
      const u = String(args[0]?.url || args[0]);
      if (wanted(u)) p.then((r) => r.clone().text()).then((t) => send(u, t)).catch(() => {});
    } catch { /* ignore */ }
    return p;
  };

  // After a direct load or reload the first results are inside the page itself.
  const sendInitial = () => {
    let left = 20000;
    const walk = (v, depth) => {
      if (left-- < 0 || depth > 6) return;
      if (typeof v === 'string') { if (v.startsWith(")]}'") && /"0x[0-9a-f]+:0x[0-9a-f]+/i.test(v)) send('initial', v); } else if (Array.isArray(v)) v.forEach((x) => walk(x, depth + 1));
      else if (v && typeof v === 'object') Object.values(v).forEach((x) => walk(x, depth + 1));
    };
    try { walk(window.APP_INITIALIZATION_STATE, 0); } catch { /* ignore */ }
  };
  document.addEventListener('mrc:initial', sendInitial);
  document.addEventListener('DOMContentLoaded', sendInitial);
})();
