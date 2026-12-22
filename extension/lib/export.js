// Builds the rows, the CSV text and the XLSX file. Pure functions, no libraries.
import { placeUrl } from './parser.js';
import { inNeighbourhood, mayHaveReviews } from './planner.js';

export const COLUMNS = ['name', 'alt_name', 'category', 'rating', 'review_count', 'address', 'phone', 'website', 'emails',
  'social_links', 'hours', 'hours_summary', 'business_status', 'price', 'located_in', 'plus_code', 'latitude', 'longitude',
  'place_id', 'cid', 'maps_url', 'maps_link_full', 'reviews_scraped', 'reviews_limited_by_google', 'reviews',
  'scrape_status', 'scraped_at', 'all_categories', 'area_names']; // the last two exist only in the extension
export const REVIEW_COLUMNS = ['place_name', 'place_id', 'author', 'rating', 'date', 'text', 'owner_response', 'reviewer_info'];
const CELL_MAX = 32000;

export function localTime(ms) {
  const d = new Date(ms); const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

export function statusOf(p, options = {}) {
  const notes = [];
  if (p.source !== 'payload') notes.push('basic data only');
  if (options.reviews && mayHaveReviews(p) && p.reviewState !== 'done') notes.push(p.reviewState === 'failed' ? `reviews failed: ${p.reviewError || 'unknown'}` : 'reviews waiting');
  if (options.emails && p.website && p.emailState !== 'done') notes.push(p.emailState === 'failed' ? `website failed: ${p.emailError || 'unknown'}` : 'website waiting');
  if (inNeighbourhood(p, options.neighbourhood) === null) notes.push('area unknown');
  return notes.length ? `partial (${notes.join('; ')})` : 'done';
}

export function buildRows(places, reviewsByPlace, options = {}) {
  const rows = []; const reviewRows = [];
  for (const p of places) {
    const revs = (reviewsByPlace.get(p.key) || []).map((r) => Object.fromEntries(REVIEW_COLUMNS.slice(2).map((k) => [k, r[k] ?? ''])));
    let n = revs.length; let json = n ? JSON.stringify(revs) : '';
    while (json.length > CELL_MAX) { n = Math.min(n - 1, Math.floor((n * CELL_MAX) / json.length)); json = JSON.stringify(revs.slice(0, n)); }
    rows.push({
      ...p,
      emails: (p.emails || []).join(', '),
      social_links: (p.socials || []).join(', '),
      maps_url: p.cid ? `https://maps.google.com/?cid=${p.cid}` : p.href,
      maps_link_full: p.href || placeUrl(p.key, p.name),
      reviews_scraped: revs.length,
      reviews_limited_by_google: p.reviewsLimited ? 'yes' : '',
      reviews: json,
      scrape_status: statusOf(p, options),
      scraped_at: localTime(p.updated || Date.now()),
      all_categories: (p.categories || []).join(', '),
      area_names: (p.area_names || []).join(', '),
    });
    for (const r of revs) reviewRows.push({ place_name: p.name, place_id: p.place_id, ...r });
  }
  return { rows, reviewRows };
}

// ---- CSV ----------------------------------------------------------------------------
/** A text starting with = + - @ would run as a formula in Excel, so it gets a leading apostrophe.
 *  Plain numbers and phone numbers (+92 42 111 100 678) cannot do harm and stay as they are. */
export function csvSafe(v) {
  if (v == null) return '';
  if (typeof v === 'number') return String(v);
  let s = String(v).replace(/\0/g, '');
  if (/^[\s]*[=+\-@]/.test(s) || /^[\t\r]/.test(s)) {
    if (!/^[+-]?[\d ().-]+$/.test(s) || !/^[+-]?[ (]*\d/.test(s)) s = `'${s}`;
  }
  return s;
}
const csvCell = (v) => { const s = csvSafe(v); return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
export function toCsv(columns, rows) {
  return `\ufeff${[columns, ...rows.map((r) => columns.map((c) => r[c]))].map((r) => r.map(csvCell).join(',')).join('\r\n')}\r\n`;
}

// ---- XLSX ---------------------------------------------------------------------------
const NUMERIC = new Set(['rating', 'review_count', 'latitude', 'longitude', 'reviews_scraped']);
export function xmlText(v) {
  return String(v).slice(0, 32767).toWellFormed()
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\ufffe\uffff]/g, '')
    .replace(/_x([0-9a-f]{4})_/gi, '_x005F_x$1_')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/\r/g, '');
}
const colName = (i) => { let s = ''; for (i++; i; i = Math.floor((i - 1) / 26)) s = String.fromCharCode(65 + ((i - 1) % 26)) + s; return s; };
const WIDTHS = { name: 30, address: 45, website: 32, emails: 30, social_links: 30, hours: 40, text: 70, owner_response: 45, maps_url: 34, area_names: 30 };

function sheetXml(columns, rows) {
  // Text is always written as an inline string, so Excel never treats it as a formula or a number.
  const cell = (v, r, c, style) => {
    if (v == null || v === '') return '';
    const ref = colName(c) + r;
    if (typeof v === 'number' && Number.isFinite(v) && NUMERIC.has(columns[c])) return `<c r="${ref}"><v>${v}</v></c>`;
    return `<c r="${ref}" t="inlineStr"${style}><is><t xml:space="preserve">${xmlText(v)}</t></is></c>`;
  };
  const out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
    '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols>',
    ...columns.map((c, i) => `<col min="${i + 1}" max="${i + 1}" width="${WIDTHS[c] || 16}" customWidth="1"/>`), '</cols><sheetData>'];
  [Object.fromEntries(columns.map((c) => [c, c])), ...rows].forEach((row, i) => {
    out.push(`<row r="${i + 1}">${columns.map((c, j) => cell(row[c], i + 1, j, i ? '' : ' s="1"')).join('')}</row>`);
  });
  out.push(`</sheetData><autoFilter ref="A1:${colName(columns.length - 1)}${rows.length + 1}"/></worksheet>`);
  return out.join('');
}

const CRC = new Uint32Array(256).map((_, n) => { for (let k = 0; k < 8; k++) n = n & 1 ? 0xedb88320 ^ (n >>> 1) : n >>> 1; return n; });
function crc32(data) { let c = ~0; for (const b of data) c = CRC[(c ^ b) & 255] ^ (c >>> 8); return ~c >>> 0; }

async function zip(files) {
  const enc = new TextEncoder(); const parts = []; const dir = []; let offset = 0;
  const d = new Date(); const time = (d.getHours() << 11) | (d.getMinutes() << 5) | (d.getSeconds() >> 1);
  const date = ((d.getFullYear() - 1980) << 9) | ((d.getMonth() + 1) << 5) | d.getDate();
  for (const [name, content] of files) {
    const raw = enc.encode(content); const fn = enc.encode(name);
    const packed = new Uint8Array(await new Response(new Blob([raw]).stream().pipeThrough(new CompressionStream('deflate-raw'))).arrayBuffer());
    const head = (central) => {
      const v = new DataView(new ArrayBuffer(central ? 46 : 30)); let o = 0;
      const u16 = (x) => { v.setUint16(o, x, true); o += 2; }; const u32 = (x) => { v.setUint32(o, x, true); o += 4; };
      u32(central ? 0x02014b50 : 0x04034b50); if (central) u16(20);
      u16(20); u16(0x0800); u16(8); u16(time); u16(date); u32(crc32(raw)); u32(packed.length); u32(raw.length); u16(fn.length); u16(0);
      if (central) { u16(0); u16(0); u16(0); u32(0); u32(offset); }
      return new Uint8Array(v.buffer);
    };
    dir.push(head(true), fn);
    const local = head(false);
    parts.push(local, fn, packed);
    offset += local.length + fn.length + packed.length;
  }
  const size = dir.reduce((a, x) => a + x.length, 0);
  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0, 0x06054b50, true); end.setUint16(8, files.length, true); end.setUint16(10, files.length, true);
  end.setUint32(12, size, true); end.setUint32(16, offset, true);
  return new Blob([...parts, ...dir, new Uint8Array(end.buffer)], { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' });
}

export function toXlsx(sheets) { // [{name, columns, rows}]
  const head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n';
  const ct = 'application/vnd.openxmlformats-officedocument.spreadsheetml';
  const rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships';
  return zip([
    ['[Content_Types].xml', `${head}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="${ct}.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="${ct}.styles+xml"/>${sheets.map((_, i) => `<Override PartName="/xl/worksheets/sheet${i + 1}.xml" ContentType="${ct}.worksheet+xml"/>`).join('')}</Types>`],
    ['_rels/.rels', `${head}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="${rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>`],
    ['xl/workbook.xml', `${head}<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="${rel}"><sheets>${sheets.map((s, i) => `<sheet name="${xmlText(s.name)}" sheetId="${i + 1}" r:id="rId${i + 1}"/>`).join('')}</sheets></workbook>`],
    ['xl/_rels/workbook.xml.rels', `${head}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">${sheets.map((_, i) => `<Relationship Id="rId${i + 1}" Type="${rel}/worksheet" Target="worksheets/sheet${i + 1}.xml"/>`).join('')}<Relationship Id="rId${sheets.length + 1}" Type="${rel}/styles" Target="styles.xml"/></Relationships>`],
    ['xl/styles.xml', `${head}<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs></styleSheet>`],
    ...sheets.map((s, i) => [`xl/worksheets/sheet${i + 1}.xml`, sheetXml(s.columns, s.rows)]),
  ]);
}

export const slug = (t) => (String(t || '').toLowerCase().normalize('NFKC').replace(/[^\p{L}\p{N}]+/gu, '_').replace(/^_+|_+$/g, '').slice(0, 60) || 'places');
