// Finds email addresses and social links in the HTML of a business website. Pure functions.
const EMAIL = /[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}/g;
const EMAIL_FULL = new RegExp(`^(?:${EMAIL.source})$`);
const BAD_DOMAINS = ['example.com', 'example.org', 'domain.com', 'email.com', 'yourdomain', 'sentry.io', 'wixpress.com',
  'godaddy.com', 'yoursite', 'company.com', 'mysite.com', 'test.com', 'sentry-next'];
const BAD_SUFFIX = /\.(png|jpe?g|gif|svg|webp|css|js|ico|avif)$/;
const SOCIAL_HOSTS = /(^|\.)(facebook\.com|instagram\.com|twitter\.com|x\.com|linkedin\.com|tiktok\.com|youtube\.com|wa\.me|whatsapp\.com)$/;
const SKIP_HOSTS = /(^|\.)(foodpanda\.[a-z.]+|google\.com|goo\.gl|linktr\.ee|careem\.com|ubereats\.com|doordash\.com|tripadvisor\.[a-z.]+|zomato\.com|pinterest\.com)$/;
const SOCIAL = /https?:\/\/(?:www\.|m\.)?(?:facebook\.com|instagram\.com|twitter\.com|x\.com|linkedin\.com|tiktok\.com|youtube\.com|wa\.me|api\.whatsapp\.com)\/[^\s"'<>#\\]+/gi;
const CONTACT = /contact|about|reach|get-?in-?touch|support|impressum|team|location/i;

const decodeEntities = (s) => s.replace(/&#(\d+);/g, (m, d) => (d < 0x110000 ? String.fromCodePoint(+d) : m))
  .replace(/&#x([0-9a-f]{1,6});/gi, (m, h) => (parseInt(h, 16) < 0x110000 ? String.fromCodePoint(parseInt(h, 16)) : m))
  .replace(/&amp;/g, '&').replace(/&commat;/g, '@').replace(/&period;/g, '.');
const unquote = (s) => { try { return decodeURIComponent(s); } catch { return s; } };

export function decodeCfEmail(hex) {
  if (!/^([0-9a-f]{2}){3,}$/i.test(hex)) return '';
  const key = parseInt(hex.slice(0, 2), 16); let out = '';
  for (let i = 2; i < hex.length; i += 2) out += String.fromCharCode(parseInt(hex.slice(i, i + 2), 16) ^ key);
  return out;
}

export function cleanEmails(list) {
  const out = new Set();
  for (let e of list) {
    e = unquote(e).trim().toLowerCase().replace(/^mailto:/, '').split('?')[0].trim().replace(/^\.+|\.+$/g, '');
    if (!EMAIL_FULL.test(e) || BAD_SUFFIX.test(e)) continue;
    const [local, domain] = e.split('@');
    if (BAD_DOMAINS.some((b) => domain.includes(b)) || /^[0-9a-f]{16,}$/.test(local)) continue;
    out.add(e);
  }
  return [...out];
}

export function extractContacts(html, baseUrl) {
  const text = decodeEntities(html).replace(/\\u00(?:3[ce]|22|27)/gi, ' ').replace(/\\\//g, '/').replace(/%40/g, '@');
  const emails = []; const links = [];
  for (const m of text.matchAll(/<a\b[^>]*?href\s*=\s*["']([^"']+)["'][^>]*>([\s\S]{0,200}?)<\/a>/gi)) {
    const href = m[1].trim();
    if (/^mailto:/i.test(href)) { emails.push(href); continue; }
    const cf = /\/cdn-cgi\/l\/email-protection#([0-9a-f]+)/i.exec(href);
    if (cf) { emails.push(decodeCfEmail(cf[1])); continue; }
    if (CONTACT.test(`${href} ${m[2].replace(/<[^>]+>/g, ' ')}`)) {
      try { links.push(new URL(href, baseUrl).href); } catch { /* broken link */ }
    }
  }
  for (const m of text.matchAll(/data-cfemail=["']([0-9a-f]+)["']/gi)) emails.push(decodeCfEmail(m[1]));
  emails.push(...(text.match(EMAIL) || []));
  const socials = [];
  for (const m of text.matchAll(SOCIAL)) {
    const s = m[0].replace(/[/.,;)]+$/, '');
    if (!socials.includes(s) && !/\/(sharer|share|plugins|dialog|intent|tr)\b/.test(s)) socials.push(s);
  }
  return { emails: cleanEmails(emails), socials: socials.slice(0, 10), links };
}

const host = (u) => { try { return new URL(u).hostname.toLowerCase(); } catch { return ''; } };
export const isPrivateHost = (h) => !h || !h.includes('.') || /^(\d+\.){3}\d+$/.test(h) || h.startsWith('[') || /\.(local|localhost|internal|lan|home)$/.test(h);
const sameSite = (a, b) => {
  const x = host(a).replace(/^www\./, ''); const y = host(b).replace(/^www\./, '');
  return !!x && (x === y || x.endsWith(`.${y}`) || y.endsWith(`.${x}`));
};

/** Visit home and contact pages. fetchPage(url) -> {html, url} or throws. Returns {emails, socials, ok, error}. */
export async function findContacts(website, fetchPage, maxPages = 4) {
  const h = host(website);
  if (SOCIAL_HOSTS.test(h)) return { emails: [], socials: [website], ok: true };
  if (SKIP_HOSTS.test(h)) return { emails: [], socials: [], ok: true };
  if (isPrivateHost(h)) return { emails: [], socials: [], ok: false, error: 'not a public website' };
  const emails = new Set(); const socials = new Set(); const seen = new Set();
  let todo = [website]; let pages = 0; let ok = false; let error = '';
  while (todo.length && pages < maxPages) {
    const url = todo.shift();
    const id = url.split('#')[0].replace(/\/+$/, '');
    if (seen.has(id)) continue;
    seen.add(id); pages++;
    let res;
    try { res = await fetchPage(url); ok = true; } catch (e) {
      if (pages === 1) { error = String(e.message || e); break; }
      continue;
    }
    const found = extractContacts(res.html, res.url);
    found.emails.forEach((e) => emails.add(e)); found.socials.forEach((s) => socials.add(s));
    if (pages === 1) {
      seen.add(res.url.split('#')[0].replace(/\/+$/, ''));
      todo = [...new Set(found.links.map((l) => l.split('#')[0]))]
        .filter((l) => sameSite(l, res.url) && !/\.(pdf|jpe?g|png|zip|docx?)$/i.test(l))
        .sort((a, b) => /contact/i.test(b) - /contact/i.test(a)).slice(0, maxPages - 1);
      if (!todo.length && !emails.size) { const o = new URL(res.url).origin; todo = [`${o}/contact`, `${o}/contact-us`]; }
    }
    if (emails.size && pages >= 2) break;
  }
  return { emails: [...emails], socials: [...socials].slice(0, 10), ok, error };
}
