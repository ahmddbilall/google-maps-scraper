#!/usr/bin/env python3
"""
Google Maps business scraper
============================

Give it a category and an area ("restaurants in Lahore") and it will:

1. search the area on Google Maps and read the boundary Google draws around it,
2. split the area into small sectors and search Google Maps inside each one, zoomed in,
   splitting any sector again into 4 when Google's result list is full,
3. read each place's details (name, category, rating, review count, address, phone,
   website, opening hours, plus code, coordinates) straight from the search answers
   Google sends to the page, so most places need no page of their own. Reviews are
   read by clicking the places in the result list,
4. at the same time, visit each business website (home + contact/about pages) to collect
   emails and social links,
5. export everything to CSV and Excel (duplicates removed by Google's place id).

Several headless Chrome browsers work in parallel. Progress is saved in a small SQLite
database after every sector and every place, so if the run stops (crash, block,
Ctrl+C, power cut) you just run the same command again and it continues.

Proxies are read from a text file (one per line) and rotated when Google blocks a
browser. Without proxies it still works, with slower, polite delays. The pauses get longer
by themselves when Google answers slowly or with errors, and shorter again when it recovers.

When Google shows a "unusual traffic" / CAPTCHA page, the scraper does NOT try to
solve it. It saves progress, waits, switches proxy (if you have any) and retries
later; if blocks keep coming it stops cleanly so you can resume later.

Run `python gmaps_scraper.py --help` for all options. See README.md for setup.
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import logging
import math
import os
import queue
import random
import re
import select
import shutil
import socket
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable

try:
    import requests
except ImportError:  # pragma: no cover
    print("Missing package 'requests'. Run: pip install -r requirements.txt")
    raise

__version__ = "1.3.0"

os.environ.setdefault("SE_AVOID_STATS", "true")  # no Selenium usage statistics (slow when the site is unreachable)

log = logging.getLogger("gmaps")

# ----------------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------------

WINDOW_W, WINDOW_H = 1366, 900
MAPS_BASE = os.environ.get("GMAPS_BASE_URL", "https://www.google.com/maps")  # only changed by the self-test
SIDE_PANEL_PX = 430  # results panel covers this much of the map on the left
EARTH_MPP_Z0 = 156543.03392  # metres per pixel at zoom 0 on the equator


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def slugify(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", text.strip().lower()).strip("_")
    return s[:80] or "job"


class Blocked(Exception):
    """Google showed a CAPTCHA / unusual-traffic page."""


class StopRun(Exception):
    """The run should stop (Ctrl+C or too many blocks)."""


class NotLoaded(RuntimeError):
    """Google Maps opened but did not show what was asked for in time."""


# ----------------------------------------------------------------------------------
# Geometry: area boundary, sectors, zoom
# ----------------------------------------------------------------------------------


@dataclass
class BBox:
    south: float
    west: float
    north: float
    east: float

    @property
    def center(self) -> tuple[float, float]:
        return (self.south + self.north) / 2, (self.west + self.east) / 2

    def width_m(self) -> float:
        lat = math.radians(self.center[0])
        return (self.east - self.west) * 111_320 * math.cos(lat)

    def height_m(self) -> float:
        return (self.north - self.south) * 110_574

    def contains(self, lat: float, lng: float, margin_deg: float = 0.0) -> bool:
        return (self.south - margin_deg <= lat <= self.north + margin_deg
                and self.west - margin_deg <= lng <= self.east + margin_deg)

    def split4(self) -> list["BBox"]:
        mlat, mlng = self.center
        return [
            BBox(self.south, self.west, mlat, mlng),
            BBox(self.south, mlng, mlat, self.east),
            BBox(mlat, self.west, self.north, mlng),
            BBox(mlat, mlng, self.north, self.east),
        ]


def _point_in_ring(lat: float, lng: float, ring: list) -> bool:
    """Ray casting. ring is a list of [lng, lat] pairs (GeoJSON order)."""
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > lat) != (yj > lat):
            x_cross = (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi
            if lng < x_cross:
                inside = not inside
        j = i
    return inside


def point_in_geojson(lat: float, lng: float, geom: dict | None) -> bool:
    if not geom:
        return True
    gtype = geom.get("type")
    polys: list = []
    if gtype == "Polygon":
        polys = [geom["coordinates"]]
    elif gtype == "MultiPolygon":
        polys = geom["coordinates"]
    else:
        return True  # point / line: no usable boundary
    for poly in polys:
        if not poly:
            continue
        if _point_in_ring(lat, lng, poly[0]) and not any(_point_in_ring(lat, lng, h) for h in poly[1:]):
            return True
    return False


def bbox_touches_geojson(b: BBox, geom: dict | None) -> bool:
    """True if the sector overlaps the area polygon (approximate but safe)."""
    if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
        return True
    mlat, mlng = b.center
    pts = [(b.south, b.west), (b.south, b.east), (b.north, b.west), (b.north, b.east), (mlat, mlng),
           (b.south, mlng), (b.north, mlng), (mlat, b.west), (mlat, b.east)]
    if any(point_in_geojson(la, ln, geom) for la, ln in pts):
        return True
    polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
    for poly in polys:
        for ln, la in poly[0]:
            if b.contains(la, ln):
                return True
    return False


def make_grid(area: BBox, cell_km: float, geom: dict | None = None) -> list[BBox]:
    lat_mid = math.radians(area.center[0])
    dlat = cell_km * 1000 / 110_574
    dlng = cell_km * 1000 / (111_320 * max(math.cos(lat_mid), 0.01))
    rows = max(1, math.ceil((area.north - area.south) / dlat))
    cols = max(1, math.ceil((area.east - area.west) / dlng))
    cells = []
    for r in range(rows):
        for c in range(cols):
            b = BBox(area.south + r * dlat, area.west + c * dlng,
                     min(area.south + (r + 1) * dlat, area.north), min(area.west + (c + 1) * dlng, area.east))
            if bbox_touches_geojson(b, geom):
                cells.append(b)
    return cells


def zoom_for_bbox(b: BBox) -> int:
    """Google Maps zoom level at which the sector fills the visible map."""
    lat = math.radians(b.center[0])
    map_w = WINDOW_W - SIDE_PANEL_PX
    map_h = WINDOW_H - 60
    mpp = max(b.width_m() / map_w, b.height_m() / map_h, 0.05)
    z = math.log2(EARTH_MPP_Z0 * math.cos(lat) / mpp)
    return int(max(10, min(21, math.floor(z))))


def bbox_from_center_zoom(lat: float, lng: float, zoom: float, view_w: int = WINDOW_W - SIDE_PANEL_PX,
                          view_h: int = WINDOW_H) -> BBox:
    mpp = EARTH_MPP_Z0 * math.cos(math.radians(lat)) / (2 ** zoom)
    half_w = mpp * view_w / 2
    half_h = mpp * view_h / 2
    dlat = half_h / 110_574
    dlng = half_w / (111_320 * max(math.cos(math.radians(lat)), 0.01))
    return BBox(lat - dlat, lng - dlng, lat + dlat, lng + dlng)


def _is_area_hit(hit: dict) -> bool:
    """True for cities, suburbs, neighbourhoods...; False for shops, buildings and streets."""
    kind = (hit.get("category"), hit.get("type"))
    if kind[0] not in ("place", "boundary") and kind != ("landuse", "residential"):
        return False
    if int(hit.get("place_rank") or 30) > 25:  # 26+ = streets, houses, single businesses
        return False
    s, n, w, e = (float(x) for x in hit["boundingbox"])
    b = BBox(s, w, n, e)
    return max(b.width_m(), b.height_m()) >= 200


def geocode_area_nominatim(area: str, timeout: int = 30) -> tuple[BBox, dict | None, str]:
    """Look up an area with OpenStreetMap Nominatim. Returns (bbox, geojson polygon, display name).

    OpenStreetMap also returns shops, buildings and streets that merely have the area's name in
    their address, so only real areas are accepted. Raises ValueError if there is none.
    """
    r = requests.get(
        "https://nominatim.openstreetmap.org/search",
        params={"q": area, "format": "jsonv2", "limit": 20, "polygon_geojson": 1, "polygon_threshold": 0.0005},
        headers={"User-Agent": "gmaps-sector-scraper/1.0 (personal research script)"},
        timeout=timeout,
    )
    r.raise_for_status()
    hit = next((h for h in r.json() if _is_area_hit(h)), None)
    if hit is None:
        raise ValueError(f"no neighbourhood, town or city called {area!r} there")
    s, n, w, e = (float(x) for x in hit["boundingbox"])
    geom = hit.get("geojson")
    if geom and geom.get("type") not in ("Polygon", "MultiPolygon"):
        geom = None
    return BBox(s, w, n, e), geom, hit.get("display_name", area)


# ----------------------------------------------------------------------------------
# Parsing Google Maps place links
# ----------------------------------------------------------------------------------

RE_FEATURE = re.compile(r"!1s(0x[0-9a-fA-F]+:0x[0-9a-fA-F]+)")
RE_LATLNG = re.compile(r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)")
RE_PLACE_ID = re.compile(r"!19s([^!?&/#]+)")
RE_AT = re.compile(r"/@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(\d+(?:\.\d+)?)z")


def parse_place_href(href: str) -> dict:
    """Pull the stable id, coordinates and place id out of a /maps/place/ link."""
    out: dict[str, Any] = {"href": href}
    m = RE_FEATURE.search(href)
    out["feature_id"] = m.group(1).lower() if m else None
    m = RE_LATLNG.search(href)
    out["lat"], out["lng"] = (float(m.group(1)), float(m.group(2))) if m else (None, None)
    m = RE_PLACE_ID.search(href)
    out["place_id"] = urllib.parse.unquote(m.group(1)) if m else None
    cid = None
    if out["feature_id"]:
        try:
            cid = str(int(out["feature_id"].split(":")[1], 16))
        except ValueError:
            cid = None
    out["cid"] = cid
    base = href.split("?")[0]
    out["url"] = base + "?hl=en"
    out["key"] = out["feature_id"] or out["place_id"] or base
    return out


def maps_link(place_id: str | None, cid: str | None, url: str) -> str:
    if cid:
        return f"https://maps.google.com/?cid={cid}"
    if place_id:
        return f"https://www.google.com/maps/place/?q=place_id:{place_id}"
    return url


# ----------------------------------------------------------------------------------
# Reading place details from Google's search answers
# (the positions below were checked against live answers on 22 Dec 2026. Anything that is
# missing or looks different is left blank, and the place's own page is the fallback)
# ----------------------------------------------------------------------------------

FEATURE_ID = re.compile(r"0x[0-9a-fA-F]+:0x[0-9a-fA-F]+")
PLUS_ALPHABET = "23456789CFGHJMPQRVWX"


def dig(obj: Any, *path: int) -> Any:
    """obj[a][b][c]... or None if any step is missing."""
    for i in path:
        if not isinstance(obj, list) or i >= len(obj):
            return None
        obj = obj[i]
    return obj


def _text(v: Any) -> str | None:
    return v.strip() or None if isinstance(v, str) else None


def _number(v: Any) -> float | int | None:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def plus_code(lat: float, lng: float) -> str:
    """Full plus code (Open Location Code, 10 digits). It is calculated from the coordinates."""
    a = min(int((lat + 90) * 8000 + 1e-6), 180 * 8000 - 1)
    b = int((lng + 180) * 8000 + 1e-6) % (360 * 8000)
    code = ""
    for _ in range(5):
        code = PLUS_ALPHABET[a % 20] + PLUS_ALPHABET[b % 20] + code
        a, b = a // 20, b // 20
    return code[:8] + "+" + code[8:]


def clean_website(url: str | None) -> str | None:
    """Unpack Google's redirect links (google.com/url?q=...)."""
    if url and (url.startswith("/url?") or "google.com/url" in url):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        return (q.get("q") or q.get("url") or [url])[0]
    return url


def _payload_hours(week: Any) -> str:
    """Weekly hours in the same form as format_hours() gives for a place page."""
    days = []
    for d in week if isinstance(week, list) else []:
        day = _text(dig(d, 0))
        times = [t for t in (_text(dig(x, 0)) for x in dig(d, 3) or []) if t]
        if not day or not times:
            continue
        holiday = _text(dig(d, 6, 1))
        line = (f"{day} ({holiday})" if holiday else day) + ": " + ", ".join(t.replace("\u2013", " to ") for t in times)
        if "might" in (_text(dig(d, 6, 0)) or ""):
            line += ", Hours might differ"
        days.append(line)
    return " | ".join(days)


def _payload_status(p: list, summary: str | None) -> str | None:
    """Open for business or not. None when Google's answer doesn't say."""
    flag = _text(dig(p, 88, 0)) or ""
    text = f"{flag if flag.isupper() else ''} {summary or ''}".lower()
    if "temporar" in text or (dig(p, 160, 0) == 1 and not summary):
        return "Temporarily closed"
    if flag == "CLOSED" or dig(p, 23) == 1 or "permanently" in text:
        return "Permanently closed"
    if re.match(r"(open|closed|closes|opens)\b", (summary or "").lower()):
        return "Operational"  # it has live opening times ("Closed · Opens 5 PM" is a working business too)
    return None


def _is_place(p: Any) -> bool:
    return (isinstance(p, list) and isinstance(dig(p, 10), str) and bool(FEATURE_ID.fullmatch(p[10]))
            and bool(_text(dig(p, 11))))


def parse_payload_place(p: list) -> dict | None:
    """One place of a search answer: link fields like parse_place_href(), plus its details in "data"."""
    lat, lng = _number(dig(p, 9, 2)), _number(dig(p, 9, 3))
    if lat is None or lng is None:
        return None
    lat, lng = round(lat, 7), round(lng, 7)
    name, fid, pid, gid = p[11].strip(), p[10].lower(), _text(dig(p, 78)), _text(dig(p, 89))
    href = (f"{MAPS_BASE}/place/{urllib.parse.quote_plus(name)}/data=!4m7!3m6!1s{fid}!8m2!3d{lat}!4d{lng}"
            + (f"!16s{urllib.parse.quote(gid, safe='')}" if gid else "") + (f"!19s{pid}" if pid else ""))
    out = parse_place_href(href)
    lines = [x for x in (_text(v) for v in dig(p, 2) or []) if x]
    located = next((m.group(1) for m in (re.match(r"Located (?:with)?in\s+(.+)", x) for x in lines) if m), None)
    summary = _text(dig(p, 203, 1, 4, 0))
    summary = re.sub(r"\s+", " ", summary) if summary else None
    rating, count = _number(dig(p, 4, 7)), _number(dig(p, 4, 8))
    code, town = plus_code(lat, lng), _text(dig(p, 166))
    out["name"] = name
    out["data"] = {
        "name": name,
        "alt_name": _text(dig(p, 101)),
        "category": _text(dig(p, 13, 0)),
        "rating": rating,
        "review_count": int(count) if count is not None else None,
        "address": _text(dig(p, 39)) or ", ".join(lines) or None,
        "phone": _text(dig(p, 178, 0, 0)),
        "website": clean_website(_text(dig(p, 7, 0))),
        "plus_code": f"{code[4:]} {town}" if town else code,  # Google shows the short form with the town
        "located_in": located,
        "price": None,  # not found in Google's search answers
        "business_status": _payload_status(p, summary),
        "hours_summary": summary,
        "hours": _payload_hours(dig(p, 203, 0)),
        "latitude": lat,
        "longitude": lng,
    }
    names = [_text(dig(x, 2, 0, 0)) for x in dig(p, 245, 0) or []]
    out["area_names"] = list(dict.fromkeys(n for n in names if n))
    out["neighbourhood"] = _text(dig(p, 14))
    return out


def _load_payload(text: str) -> Any:
    """Google's answers start with )]}' and are sometimes wrapped in {"c":..,"d":"..."}/*""*/."""
    dec = json.JSONDecoder()
    text = text.lstrip()
    if text.startswith("{"):
        obj = dec.raw_decode(text)[0]
        if not isinstance(obj.get("d"), str):
            return obj
        text = obj["d"].lstrip()
    if text.startswith(")]}'"):
        text = text[4:].lstrip()
    return dec.raw_decode(text)[0]


def parse_search_payload(text: str) -> list[dict]:
    """All places in one search answer ([] if it can't be read)."""
    try:
        obj = _load_payload(text)
    except (ValueError, AttributeError, TypeError) as e:
        log.debug("search answer could not be read: %s", e)
        return []
    out: dict[str, dict] = {}
    top = obj if isinstance(obj, list) else []
    lists = [x for x in top if isinstance(x, list)]
    lists += [y for x in lists for y in x if isinstance(y, list)]
    for lst in lists:
        for item in lst:
            for p in (dig(item, 1), dig(item, 14)):  # adverts have nothing there
                if not _is_place(p):
                    continue
                try:
                    place = parse_payload_place(p)
                except Exception as e:  # noqa: BLE001
                    log.debug("place %r in a search answer could not be read: %s", p[11], e)
                    continue
                if place:
                    out.setdefault(place["key"], place)
    return list(out.values())


# ----------------------------------------------------------------------------------
# Matching neighbourhood names ("Gulberg III" = "Gulberg 3", but not "Gulberg II")
# ----------------------------------------------------------------------------------

ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9",
         "x": "10", "xi": "11", "xii": "12"}
SUB_AREA_WORDS = {"block", "phase", "sector", "extension", "ext", "scheme", "part"}
STREET_WORDS = {"road", "rd", "street", "st", "link", "boulevard", "blvd", "avenue", "ave", "highway", "hwy", "chowk"}


def area_tokens(name: str) -> list[str]:
    s = unicodedata.normalize("NFKD", name.casefold())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"(?<=[^\W\d_])(?=\d)", " ", s)  # c2 -> c 2
    words = re.findall(r"[^\W_]+", s)
    return [ROMAN[w] if w in ROMAN and i and words[i - 1] not in ("block", "sector") else w for i, w in enumerate(words)]


def match_area(want: str, names: list[str], neighbourhood: str | None, address: str | None) -> int | None:
    """1 = the place is in the wanted neighbourhood, 0 = it is somewhere else, None = can't tell."""
    w = area_tokens(want)
    n = len(w)
    if not n:
        return None

    def inside(text: str | None) -> bool:  # the wanted words, together, and not as part of a street name
        t = area_tokens(text or "")
        return any(t[i:i + n] == w and not (t[i + n:i + n + 1] and t[i + n] in STREET_WORDS)
                   for i in range(len(t) - n + 1))

    for name in names:
        t = area_tokens(name)
        if t == w or (t[:n] == w and (t[n].isdigit() or t[n] in SUB_AREA_WORDS)):
            return 1
    if inside(neighbourhood):
        return 1
    if names:
        return 0
    return 1 if inside(address) else None


# ----------------------------------------------------------------------------------
# JavaScript run inside the Google Maps page
# (kept in one place so a Google layout change is fixed here only)
# ----------------------------------------------------------------------------------

# Installed before the page loads: keeps a copy of the search answers the page receives.
JS_CAPTURE_HOOK = r"""(() => {
  window.__searchAnswers = [];
  const wanted = u => /\/search\?(?:.*&)?tbm=map/.test(String(u));
  const keep = t => { if (typeof t === 'string' && window.__searchAnswers.length < 60) window.__searchAnswers.push(t); };
  const open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(method, url) {
    if (wanted(url)) this.addEventListener('load', () => { try { keep(this.responseText); } catch (e) {} });
    return open.apply(this, arguments);
  };
  const fetch0 = window.fetch;
  window.fetch = function(...args) {
    const p = fetch0.apply(this, args);
    try { if (wanted((args[0] && args[0].url) || args[0])) p.then(r => r.clone().text()).then(keep).catch(() => {}); } catch (e) {}
    return p;
  };
})()"""

JS_CAPTURE_TAKE = "return (window.__searchAnswers || []).splice(0);"

# The first answer is sometimes built into the page itself.
JS_INITIAL_ANSWERS = r"""
const out = [];
const walk = (x, depth) => {
  if (typeof x === 'string') { if (x.length > 500 && x.startsWith(")]}'")) out.push(x); }
  else if (Array.isArray(x) && depth < 4) x.forEach(y => walk(y, depth + 1));
};
walk(window.APP_INITIALIZATION_STATE, 0);
return out;
"""

JS_PAGE_STATE = r"""
const body = document.body ? (document.body.innerText || document.body.textContent || '') : '';
const url = location.href;
const blocked = url.includes('/sorry/') || /unusual traffic|not a robot|automated queries/i.test(body.slice(0, 3000))
   || !!document.querySelector('iframe[src*="recaptcha"], #captcha-form, form[action*="sorry"]');
const consent = url.includes('consent.google.') || !!document.querySelector('form[action*="consent.google"]');
const feed = document.querySelector('[role="feed"]');
const main = document.querySelector('[role="main"][aria-label]');
const h1 = main ? main.querySelector('h1') : null;
const noResults = /Google Maps can't find|No results found|did not match any/i.test(body.slice(0, 5000));
const signinDialog = Array.from(document.querySelectorAll('[role="dialog"]')).some(d => /sign.?in/i.test(d.innerText||d.textContent||''));
return {url, blocked, consent, feed: !!feed, place: !!h1, noResults, signinDialog,
        limited: /limited view of Google Maps/i.test(body)};
"""

# Reads the outline Google Maps draws around an area. Google sends it only as map images, so the same images
# are loaded with and without the highlight: outside the area they differ, inside they are equal.
# The same code is in extension/lib/boundary.js.
JS_BOUNDARY = r"""
const done = arguments[arguments.length - 1], args = Array.from(arguments).slice(0, 4);
// [boundary-code
const BOUNDARY_BLOCK = 4; // pixels per grid step
function tileUrl(z, x, y, fid) {
  const id = fid ? fid.split(':').map((h) => BigInt(h).toString()) : null;
  return `https://www.google.com/maps/vt/pb=!1m4!1m3!1i${z}!2i${x}!3i${y}!2m2!1e0!2sm${id ? '!2m2!1e2!2sspotlit' : ''}`
    + '!3m8!2sen!3s!5e1105!12m4!1e68!2m2!1sset!2sRoadmap!4e0!5m1!1e0'
    + (id ? `!27m11!299174093m10!14m9!1m4!1m2!1y${id[0]}!2y${id[1]}!8b1!2b0!6b0!8b0!9b0` : '');
}
async function loadPixels(url) {
  const r = await fetch(url, { signal: AbortSignal.timeout(15000) });
  if (!r.ok) throw new Error(`map image: HTTP ${r.status}`);
  const img = await createImageBitmap(await r.blob());
  const c = new OffscreenCanvas(256, 256).getContext('2d', { willReadFrequently: true });
  c.drawImage(img, 0, 0, 256, 256);
  return c.getImageData(0, 0, 256, 256).data;
}
/** Marks the connected parts of `value` cells in `grid`. Returns {label, parts: [{id, size, edge}]}. */
function findParts(grid, w, h, value) {
  const label = new Int32Array(w * h); const parts = [];
  for (let s = 0; s < w * h; s++) {
    if (label[s] || grid[s] !== value) continue;
    const part = { id: parts.length + 1, size: 0, edge: false }; const stack = [s]; label[s] = part.id; parts.push(part);
    while (stack.length) {
      const i = stack.pop(); part.size++; const x = i % w; const y = (i - x) / w;
      if (x === 0 || y === 0 || x === w - 1 || y === h - 1) part.edge = true;
      for (const j of [x > 0 ? i - 1 : -1, x < w - 1 ? i + 1 : -1, y > 0 ? i - w : -1, y < h - 1 ? i + w : -1]) {
        if (j >= 0 && !label[j] && grid[j] === value) { label[j] = part.id; stack.push(j); }
      }
    }
  }
  return { label, parts };
}
function fillHoles(grid, w, h, maxSize) {
  const { label, parts } = findParts(grid, w, h, 0);
  for (let i = 0; i < w * h; i++) if (label[i]) { const p = parts[label[i] - 1]; if (!p.edge && p.size <= maxSize) grid[i] = 1; }
}
/** Shrink (value 0) or grow (value 1) by r cells. */
function spread(grid, w, h, r, value) {
  for (const [dx, dy] of [[1, 0], [0, 1]]) {
    const old = grid.slice();
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        for (let k = -r; k <= r; k++) {
          const X = x + k * dx; const Y = y + k * dy;
          if (X >= 0 && Y >= 0 && X < w && Y < h && old[Y * w + X] === value) { grid[y * w + x] = value; break; }
        }
      }
    }
  }
}
/** Grid of 1 (inside) / 0 (outside) -> outer rings of the parts, as [column, row] corners. */
function gridToRings(inside, w, h) {
  fillHoles(inside, w, h, 60); // labels and icons drawn inside the area
  spread(inside, w, h, 2, 0); spread(inside, w, h, 2, 1); // main roads and labels outside are not shaded: drop thin things
  fillHoles(inside, w, h, w * h);
  const { label, parts } = findParts(inside, w, h, 1);
  const biggest = Math.max(0, ...parts.map((p) => p.size));
  return parts.filter((p) => p.size >= Math.max(25, biggest * 0.1)).map((p) => {
    const is = (x, y) => x >= 0 && y >= 0 && x < w && y < h && label[y * w + x] === p.id;
    const next = new Map(); const add = (a, b) => { const k = a.join(); if (!next.has(k)) next.set(k, []); next.get(k).push(b); };
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        if (!is(x, y)) continue;
        if (!is(x, y - 1)) add([x, y], [x + 1, y]);
        if (!is(x + 1, y)) add([x + 1, y], [x + 1, y + 1]);
        if (!is(x, y + 1)) add([x + 1, y + 1], [x, y + 1]);
        if (!is(x - 1, y)) add([x, y + 1], [x, y]);
      }
    }
    let best = [];
    while (next.size) {
      const start = next.keys().next().value; let k = start; const ring = [];
      do { const l = next.get(k); const b = l.pop(); if (!l.length) next.delete(k); ring.push(b); k = b.join(); } while (k !== start && next.has(k));
      if (ring.length > best.length) best = ring;
    }
    return simplifyRing(best, 0.8);
  });
}
function simplifyRing(ring, tol) { // Douglas-Peucker
  const keep = new Uint8Array(ring.length); keep[0] = keep[ring.length - 1] = 1; const todo = [[0, ring.length - 1]];
  while (todo.length) {
    const [a, b] = todo.pop(); const [ax, ay] = ring[a]; const dx = ring[b][0] - ax; const dy = ring[b][1] - ay; const len = Math.hypot(dx, dy) || 1;
    let far = 0; let at = -1;
    for (let i = a + 1; i < b; i++) {
      const d = Math.abs((ring[i][0] - ax) * dy - (ring[i][1] - ay) * dx) / len;
      if (d > far) { far = d; at = i; }
    }
    if (far > tol) { keep[at] = 1; todo.push([a, at], [at, b]); }
  }
  return ring.filter((_, i) => keep[i]);
}
/** Returns rings of [lng, lat] points, or null when Google draws no outline for this area. */
async function traceBoundary(fid, lat, lng, zoom, load = loadPixels) {
  const B = BOUNDARY_BLOCK; const N = 256 / B; const T = 5; // T x T map images
  let z = Math.max(3, Math.min(18, Math.floor(zoom)));
  for (let turn = 0; turn < 5 && z >= 3; turn++, z--) {
    const n = 2 ** z; const s = Math.sin((lat * Math.PI) / 180);
    const x0 = Math.floor(((lng + 180) / 360) * n) - 2; const y0 = Math.floor((0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI)) * n) - 2;
    const w = T * N; const inside = new Uint8Array(w * w); let differs = 0;
    const jobs = [];
    for (let ty = 0; ty < T; ty++) for (let tx = 0; tx < T; tx++) jobs.push([tx, ty]);
    const worker = async () => {
      for (let j = jobs.pop(); j; j = jobs.pop()) {
        const [tx, ty] = j; const x = ((x0 + tx) % n + n) % n; const y = y0 + ty;
        if (y < 0 || y >= n) continue;
        const [a, b] = await Promise.all([load(tileUrl(z, x, y, fid)), load(tileUrl(z, x, y, null))]);
        for (let by = 0; by < N; by++) {
          for (let bx = 0; bx < N; bx++) {
            let same = 0;
            for (let py = 0; py < B; py++) {
              for (let px = 0; px < B; px++) {
                const i = ((by * B + py) * 256 + bx * B + px) * 4;
                if (Math.abs(a[i] - b[i]) + Math.abs(a[i + 1] - b[i + 1]) + Math.abs(a[i + 2] - b[i + 2]) <= 6) same++;
              }
            }
            if (same * 2 >= B * B) inside[(ty * N + by) * w + tx * N + bx] = 1; else differs++;
          }
        }
      }
    };
    await Promise.all(Array.from({ length: 8 }, worker));
    if (!differs) { if (turn < 2) continue; return null; } // no highlight, or too close to see its edge
    const rings = gridToRings(inside, w, w);
    const cut = rings.some((r) => r.some(([x, y]) => x <= 0 || y <= 0 || x >= w || y >= w));
    if (cut) continue; // the area is larger than the images: look from further away
    if (!rings.length) return null;
    return rings.map((r) => r.map(([x, y]) => [((x0 + x / N) / n) * 360 - 180,
      (Math.atan(Math.sinh(Math.PI * (1 - (2 * (y0 + y / N)) / n))) * 180) / Math.PI]));
  }
  return null;
}
// boundary-code]
traceBoundary(...args).then(r => done({rings: r}), e => done({error: String(e && e.message || e)}));
"""

# Open a place by clicking it in the result list: no new page has to load.
JS_LIST_CLICK = r"""
const key = arguments[0];
const a = Array.from(document.querySelectorAll('[role="feed"] a[href*="/maps/place/"]')).find(x => x.href.toLowerCase().includes(key));
const main = document.querySelector('[role="main"][aria-label]');
if (!a) return null;
const res = {name: (a.getAttribute('aria-label') || '').trim(), before: main ? main.getAttribute('aria-label').trim() : ''};
if (res.name && res.name !== res.before) a.click();
return res;
"""

JS_LIST_OPENED = r"""
const main = document.querySelector('[role="main"][aria-label]');
return !!main && main.getAttribute('aria-label').trim() === arguments[1] && !!main.querySelector('h1')
  && location.href.toLowerCase().includes(arguments[0]);
"""

JS_COUNT_REVIEWS = "return document.querySelectorAll('[data-review-id], button[aria-label^=\"Actions for \"]').length"

JS_CONSENT_REJECT = r"""
const btns = Array.from(document.querySelectorAll('button, input[type="submit"]'));
const b = btns.find(x => /^(reject all|alle ablehnen|tout refuser|rechazar todo)$/i.test((x.innerText || x.value || '').trim()))
       || btns.find(x => /reject/i.test(x.getAttribute('aria-label') || ''));
if (b) { b.click(); return true; } return false;
"""

JS_DISMISS_DIALOG = r"""
let done = false;
document.querySelectorAll('[role="dialog"]').forEach(d => {
  const b = Array.from(d.querySelectorAll('button')).find(x => /^(dismiss|not now|no thanks|close)$/i.test((x.innerText||x.textContent||x.getAttribute('aria-label')||'').trim()));
  if (b) { b.click(); done = true; }
});
return done;
"""

JS_SCROLL_FEED = r"""
const feed = document.querySelector('[role="feed"]');
if (!feed) return {count: 0, end: false, feed: false};
feed.scrollTop = feed.scrollHeight;
const links = feed.querySelectorAll('a[href*="/maps/place/"]');
const txt = feed.innerText || feed.textContent || '';
return {count: links.length, feed: true,
        end: /reached the end of the list/i.test(txt),
        limited: /limited view of Google Maps/i.test(txt)};
"""

JS_RESULT_LINKS = r"""
const feed = document.querySelector('[role="feed"]') || document;
const seen = new Set(); const out = [];
feed.querySelectorAll('a[href*="/maps/place/"]').forEach(a => {
  if (seen.has(a.href)) return; seen.add(a.href);
  out.push({href: a.href, name: (a.getAttribute('aria-label') || a.innerText || '').trim()});
});
return out;
"""

JS_PLACE_DETAILS = r"""
const main = document.querySelector('[role="main"][aria-label]') || document;
const all = Array.from(main.querySelectorAll('[aria-label]'));
const lab = el => (el && el.getAttribute('aria-label') || '').trim();
const byPrefix = p => all.find(e => lab(e).toLowerCase().startsWith(p.toLowerCase()));
const strip = (s, p) => s ? s.replace(new RegExp('^' + p + '\\s*', 'i'), '').trim() : null;
const txt = el => el ? (el.innerText || el.textContent || '').trim() : null;
const r = {};
const h1 = main.querySelector('h1');
r.name = txt(h1) || lab(main);
// header block = nearest ancestor of h1 that also holds the rating / category
let header = h1 ? h1.parentElement : null;
for (let i = 0; header && i < 3 && !header.querySelector('button'); i++) header = header.parentElement;
const h2 = header ? header.querySelector('h2') : null;
r.alt_name = h2 ? txt(h2) : null;
// rating and review count (first ones in DOM order belong to the header)
const ratingEl = all.find(e => /^\d+(?:[.,]\d+)?\s+stars?$/i.test(lab(e)));
r.rating = ratingEl ? parseFloat(lab(ratingEl).replace(',', '.')) : null;
const rcEl = all.find(e => /^[\d,.]+\s+reviews?$/i.test(lab(e)));
r.review_count = rcEl ? parseInt(lab(rcEl).replace(/[^\d]/g, ''), 10) : null;
// category
let cat = main.querySelector('button.DkEaL') || main.querySelector('button[jsaction*="category"]');
if (!cat && header) cat = Array.from(header.querySelectorAll('button')).find(b => {
  const t = txt(b) || ''; return t && !/review|photo|star|\d/i.test(t + lab(b)); });
r.category = txt(cat);
// contact fields
const addr = main.querySelector('[data-item-id="address"]') || byPrefix('Address:');
r.address = addr ? (strip(lab(addr), 'Address:') || txt(addr)) : null;
const phone = main.querySelector('[data-item-id^="phone:tel:"]') || byPrefix('Phone:');
r.phone = phone ? (strip(lab(phone), 'Phone:') || txt(phone)) : null;
const web = main.querySelector('a[data-item-id="authority"]') || all.find(e => e.tagName === 'A' && /^website:/i.test(lab(e)));
r.website = web ? web.href : null;
const plus = main.querySelector('[data-item-id="oloc"]') || byPrefix('Plus code:');
r.plus_code = plus ? (strip(lab(plus), 'Plus code:') || txt(plus)) : null;
const loc = byPrefix('Located in:');
r.located_in = loc ? strip(lab(loc), 'Located in:') : null;
const price = byPrefix('Price:');
r.price = price ? strip(lab(price), 'Price:') : null;
const body = main.innerText || main.textContent || '';
r.business_status = /Permanently closed/i.test(body) ? 'Permanently closed'
                 : /Temporarily closed/i.test(body) ? 'Temporarily closed' : 'Operational';
const hoursBtn = all.find(e => /open hours|see more hours/i.test(lab(e)) && !/copy|suggest/i.test(lab(e)));
r.hours_summary = hoursBtn ? lab(hoursBtn).replace(/^Hours\s+/i, '').replace(/\s*·?\s*(See more hours|Show open hours for the week)\.?\s*$/i, '').trim() : null;
if (hoursBtn && !r.hours_summary) {  // the label can be only "Show open hours for the week"; the text is next to it
  const box = hoursBtn.closest('[role="button"], button') || hoursBtn.parentElement;
  r.hours_summary = (txt(box) || '').replace(/[\ue000-\uf8ff]/g, '').replace(/\s+/g, ' ').trim() || null;
}
r.limited = /limited view of Google Maps/i.test(document.body.innerText || document.body.textContent || '');
return r;
"""

JS_HOURS_READ = r"""
const out = []; const seen = {};
document.querySelectorAll('[aria-label$="Copy open hours"]').forEach(b => {
  const l = b.getAttribute('aria-label').replace(/,\s*Copy open hours$/i, '').trim();
  const day = l.split(',')[0].replace(/\s*\(.*\)\s*$/, '').trim();
  if (!day || seen[day]) return; seen[day] = 1; out.push(l);
});
if (!out.length) {
  const t = document.querySelector('[aria-label*="Monday"][aria-label*="Sunday"]');
  if (t) t.getAttribute('aria-label').replace(/\.?\s*Hide open hours for the week\.?/i, '')
          .split(';').map(s => s.trim()).filter(Boolean).forEach(s => out.push(s));
}
return out;
"""

JS_HOURS_OPEN = r"""
const main = document.querySelector('[role="main"][aria-label]') || document;
const b = Array.from(main.querySelectorAll('[aria-label]')).find(e => {
  const l = e.getAttribute('aria-label') || '';
  return /open hours for the week|see more hours/i.test(l) && !/copy|suggest/i.test(l) && (e.tagName === 'BUTTON' || e.getAttribute('role') === 'button');
});
if (b) { b.click(); return true; } return false;
"""

JS_TAB_CLICK = r"""
const want = arguments[0];
const tab = Array.from(document.querySelectorAll('[role="tab"]')).find(t =>
   (t.getAttribute('aria-label') || '').toLowerCase().startsWith(want.toLowerCase()) ||
   (t.innerText || '').trim().toLowerCase() === want.toLowerCase());
if (tab) { tab.click(); return true; } return false;
"""

JS_REVIEWS_SORT_MENU = r"""
const b = document.querySelector('button[aria-label="Sort reviews"], button[aria-label*="Sort"]');
if (b) { b.click(); return true; } return false;
"""

JS_REVIEWS_SORT_PICK = r"""
const want = arguments[0];
const items = Array.from(document.querySelectorAll('[role="menuitemradio"], [role="menuitem"]'));
const it = items.find(x => (x.innerText || '').trim().toLowerCase().startsWith(want.toLowerCase()));
if (it) { it.click(); return true; } return false;
"""

JS_REVIEWS_COLLECT = r"""
const txt = el => el ? (el.innerText || el.textContent || '').trim() : '';
// 1) find review containers: by data-review-id, else by the "Actions for X's review" button
let conts = [];
const groups = new Map();
document.querySelectorAll('[data-review-id]').forEach(el => {
  const id = el.getAttribute('data-review-id');
  const cur = groups.get(id);
  if (!cur || el.contains(cur)) groups.set(id, el);  // keep the outermost element for this id
});
groups.forEach((el, id) => conts.push([id, el]));
if (!conts.length) {
  document.querySelectorAll('button[aria-label^="Actions for "]').forEach(b => {
    const m = (b.getAttribute('aria-label') || '').match(/^Actions for (.+)'s review$/);
    if (!m) return;
    let el = b.parentElement;
    while (el && el.getAttribute('aria-label') !== m[1]) el = el.parentElement;
    if (!el) { el = b.parentElement; for (let k = 0; k < 5 && el && !el.querySelector('[role="img"][aria-label*="star" i]'); k++) el = el.parentElement; }
    if (el) conts.push([null, el]);
  });
}
// 2) expand truncated texts ("More" buttons inside reviews only)
conts.forEach(([id, el]) => el.querySelectorAll('button').forEach(b => {
  const t = txt(b), l = b.getAttribute('aria-label') || '';
  if (t === 'More' || (l === 'See more' && t.length < 12) || b.classList.contains('w8nwRe')) { try { b.click(); } catch (e) {} }
}));
// 3) read each review
const out = [];
conts.forEach(([id, el]) => {
  const author = (el.getAttribute('aria-label') || txt(el.querySelector('.d4r55')) || '').trim();
  const star = el.querySelector('[role="img"][aria-label*="star" i]');
  let rating = null;
  if (star) { const m = (star.getAttribute('aria-label') || '').match(/(\d+(?:[.,]\d+)?)/); if (m) rating = parseFloat(m[1].replace(',', '.')); }
  let date = txt(el.querySelector('.rsqaWe'));
  if (!date && star && star.nextElementSibling) date = txt(star.nextElementSibling);
  let owner = txt(el.querySelector('.CDe7pd'));
  if (!owner) {
    const m = (el.innerText || el.textContent || '').match(/Response from the owner[^\n]*\n([\s\S]+)$/);
    if (m) owner = m[1].trim();
  }
  let text = txt(el.querySelector('.wiI7pd') || el.querySelector('div[lang] span') || el.querySelector('div[lang]'));
  if (!text) {
    let best = '';
    el.querySelectorAll('span, div').forEach(n => {
      if (n.closest('button')) return;
      const own = Array.from(n.childNodes).filter(c => c.nodeType === 3).map(c => c.textContent).join(' ').trim();
      if (own.length > best.length && own !== author && own !== date && !(owner && owner.includes(own))
          && !/^Response from the owner/i.test(own)) best = own;
    });
    text = best;
  }
  text = text.replace(/\s*…?\s*More$/, '').trim();
  const reviewer = txt(el.querySelector('.RfnDt'));
  out.push({id: id || (author + '|' + date + '|' + text.slice(0, 60)), author, rating, date, text,
            owner_response: owner || '', reviewer_info: reviewer || ''});
});
return out;
"""

JS_REVIEWS_SCROLL = r"""
const first = document.querySelector('[data-review-id]') || document.querySelector('button[aria-label^="Actions for "]');
if (!first) return false;
let el = first.parentElement;
while (el && el !== document.body) {
  const st = getComputedStyle(el);
  if (el.scrollHeight > el.clientHeight + 20 && /(auto|scroll)/.test(st.overflowY)) { el.scrollTop = el.scrollHeight; return true; }
  el = el.parentElement;
}
window.scrollTo(0, document.body.scrollHeight);
return false;
"""

JS_REVIEWS_MORE_BUTTON = r"""
const b = Array.from(document.querySelectorAll('button')).find(x => /^(see )?more reviews/i.test((x.innerText || x.textContent || x.getAttribute('aria-label') || '').trim()));
if (b) { b.click(); return true; } return false;
"""


# ----------------------------------------------------------------------------------
# Proxies
# ----------------------------------------------------------------------------------


@dataclass
class Proxy:
    scheme: str
    host: str
    port: int
    user: str | None = None
    password: str | None = None
    bad: int = 0

    @classmethod
    def parse(cls, line: str) -> "Proxy | None":
        line = line.strip()
        if not line or line.startswith("#"):
            return None
        if "://" in line:
            u = urllib.parse.urlsplit(line)
            return cls(u.scheme.lower(), u.hostname or "", u.port or 80,
                       urllib.parse.unquote(u.username) if u.username else None,
                       urllib.parse.unquote(u.password) if u.password else None)
        parts = line.split(":")
        if len(parts) == 2:
            return cls("http", parts[0], int(parts[1]))
        if len(parts) >= 4:
            # host:port:user:pass  (password may contain ':')
            return cls("http", parts[0], int(parts[1]), parts[2], ":".join(parts[3:]))
        if "@" in line:  # user:pass@host:port
            return cls.parse("http://" + line)
        raise ValueError(f"Can't read proxy line: {line}")

    @property
    def needs_auth(self) -> bool:
        return bool(self.user)

    def requests_url(self) -> str:
        scheme = "socks5h" if self.scheme.startswith("socks") else "http"
        auth = ""
        if self.user:
            auth = urllib.parse.quote(self.user, safe="") + ":" + urllib.parse.quote(self.password or "", safe="") + "@"
        return f"{scheme}://{auth}{self.host}:{self.port}"

    def label(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"


class LocalForwarder:
    """
    Chrome can't use a proxy that needs a username and password from the command line.
    This tiny local proxy listens on 127.0.0.1 without a password and forwards every
    connection to the real proxy, adding the login. One forwarder per upstream proxy.
    """

    def __init__(self, upstream: Proxy):
        self.up = upstream
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(128)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass

    def _accept_loop(self) -> None:
        while not self._stop:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    @staticmethod
    def _read_head(s: socket.socket) -> tuple[bytes, bytes]:
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 262144:
                break
        head, _, rest = buf.partition(b"\r\n\r\n")
        return head, rest

    def _auth_header(self) -> bytes:
        token = base64.b64encode(f"{self.up.user}:{self.up.password or ''}".encode()).decode()
        return f"Proxy-Authorization: Basic {token}\r\n".encode()

    def _open_upstream(self, host: str, port: int) -> tuple[socket.socket, bytes]:
        if self.up.scheme.startswith("socks"):
            try:
                import socks  # PySocks
            except ImportError as e:
                raise RuntimeError("SOCKS proxies need: pip install pysocks") from e
            s = socks.create_connection((host, port), timeout=30, proxy_type=socks.SOCKS5,
                                        proxy_addr=self.up.host, proxy_port=self.up.port, proxy_rdns=True,
                                        proxy_username=self.up.user, proxy_password=self.up.password)
            return s, b""
        s = socket.create_connection((self.up.host, self.up.port), timeout=30)
        req = (f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n").encode() + \
            (self._auth_header() if self.up.user else b"") + b"Proxy-Connection: keep-alive\r\n\r\n"
        s.sendall(req)
        head, rest = self._read_head(s)
        status = head.split(b"\r\n", 1)[0]
        if b" 200" not in status:
            s.close()
            raise ConnectionError(f"proxy refused CONNECT: {status.decode(errors='replace')}")
        return s, rest

    @staticmethod
    def _pipe(a: socket.socket, b: socket.socket) -> None:
        a.settimeout(None)
        b.settimeout(None)
        socks_ = [a, b]
        try:
            while True:
                r, _, x = select.select(socks_, [], socks_, 120)
                if x or not r:
                    return
                for s in r:
                    data = s.recv(65536)
                    if not data:
                        return
                    (b if s is a else a).sendall(data)
        except OSError:
            return
        finally:
            for s in socks_:
                try:
                    s.close()
                except OSError:
                    pass

    def _handle(self, client: socket.socket) -> None:
        try:
            client.settimeout(60)
            head, rest = self._read_head(client)
            if not head:
                client.close()
                return
            first = head.split(b"\r\n", 1)[0].decode(errors="replace")
            parts = first.split(" ")
            if len(parts) < 3:
                client.close()
                return
            method, target = parts[0].upper(), parts[1]
            if method == "CONNECT":
                host, _, port = target.rpartition(":")
                try:
                    up, extra = self._open_upstream(host.strip("[]"), int(port or 443))
                except Exception as e:  # noqa: BLE001
                    log.debug("forwarder CONNECT failed: %s", e)
                    client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                    client.close()
                    return
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                if extra:
                    client.sendall(extra)
                if rest:
                    up.sendall(rest)
                self._pipe(client, up)
                return
            # plain http://... request
            u = urllib.parse.urlsplit(target)
            if self.up.scheme.startswith("socks"):
                up, _ = self._open_upstream(u.hostname or "", u.port or 80)
                path = urllib.parse.urlunsplit(("", "", u.path or "/", u.query, ""))
                lines = head.split(b"\r\n")
                lines[0] = f"{method} {path} {parts[2]}".encode()
                up.sendall(b"\r\n".join(lines) + b"\r\n\r\n" + rest)
            else:
                up = socket.create_connection((self.up.host, self.up.port), timeout=30)
                lines = head.split(b"\r\n")
                lines = [ln for ln in lines if not ln.lower().startswith(b"proxy-authorization")]
                out = b"\r\n".join(lines) + b"\r\n"
                if self.up.user:
                    out += self._auth_header()
                up.sendall(out + b"\r\n" + rest)
            self._pipe(client, up)
        except Exception as e:  # noqa: BLE001
            log.debug("forwarder error: %s", e)
            try:
                client.close()
            except OSError:
                pass


class ProxyPool:
    def __init__(self, proxies: list[Proxy]):
        self.proxies = proxies
        self._i = 0
        self._lock = threading.Lock()
        self._forwarders: dict[int, LocalForwarder] = {}

    @classmethod
    def from_file(cls, path: str | None) -> "ProxyPool":
        items: list[Proxy] = []
        if path:
            if not os.path.exists(path):
                raise SystemExit(f"Proxy file not found: {path}")
            with open(path, encoding="utf-8") as f:
                for line in f:
                    p = Proxy.parse(line)
                    if p:
                        items.append(p)
            random.shuffle(items)
        return cls(items)

    def __len__(self) -> int:
        return len(self.proxies)

    def next(self) -> Proxy | None:
        if not self.proxies:
            return None
        with self._lock:
            for _ in range(len(self.proxies)):
                p = self.proxies[self._i % len(self.proxies)]
                self._i += 1
                if p.bad < 3:
                    return p
            # all marked bad: reset and keep going
            for p in self.proxies:
                p.bad = 0
            p = self.proxies[self._i % len(self.proxies)]
            self._i += 1
            return p

    def chrome_arg(self, p: Proxy) -> str:
        if not p.needs_auth:
            scheme = "socks5" if p.scheme.startswith("socks") else "http"
            return f"{scheme}://{p.host}:{p.port}"
        with self._lock:
            fw = self._forwarders.get(id(p))
            if fw is None:
                fw = LocalForwarder(p)
                self._forwarders[id(p)] = fw
        return f"http://127.0.0.1:{fw.port}"

    def close(self) -> None:
        for fw in self._forwarders.values():
            fw.close()


# ----------------------------------------------------------------------------------
# Progress database (resume support)
# ----------------------------------------------------------------------------------


class Store:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=60)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS sectors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, parent INTEGER, depth INTEGER,
                    south REAL, west REAL, north REAL, east REAL,
                    status TEXT DEFAULT 'pending', results INTEGER, new_places INTEGER,
                    attempts INTEGER DEFAULT 0, note TEXT, updated TEXT);
                CREATE TABLE IF NOT EXISTS places (
                    key TEXT PRIMARY KEY, place_id TEXT, cid TEXT, name TEXT, url TEXT,
                    lat REAL, lng REAL, sector_id INTEGER, found_at TEXT,
                    status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0, error TEXT,
                    data TEXT, reviews TEXT,
                    email_status TEXT DEFAULT 'pending', emails TEXT, socials TEXT, updated TEXT);
                CREATE INDEX IF NOT EXISTS ix_sec_status ON sectors(status);
                CREATE INDEX IF NOT EXISTS ix_pl_status ON places(status);
                """
            )
            self._add_new_columns()
            # anything that was "running" when the last run died goes back to pending
            self.conn.execute("UPDATE sectors SET status='pending' WHERE status='running'")
            self.conn.execute("UPDATE places SET status='pending' WHERE status='running'")
            # each new run gives failed / used-up items a fresh set of attempts
            self.conn.execute("UPDATE sectors SET status='pending', attempts=0 WHERE status IN ('failed', 'pending')")
            self.conn.execute("UPDATE places SET status='pending', attempts=0 WHERE status IN ('failed', 'pending')")
            self.conn.execute("UPDATE places SET reviews_status=NULL, review_attempts=0 "
                              "WHERE reviews_status IS NULL OR reviews_status IN ('failed', 'empty')")
            self.conn.commit()

    def _add_new_columns(self) -> None:
        """Bring a progress.db made by version 1.0 / 1.1 up to date. Nothing in it is changed or lost."""
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(places)")}
        for name, kind in (("source", "TEXT"),            # 'search' or 'page': where the details came from
                           ("area_names", "TEXT"),        # JSON list: every area Google says the place is in
                           ("neighbourhood", "TEXT"),
                           ("area_match", "INTEGER"),     # see match_area()
                           ("review_attempts", "INTEGER DEFAULT 0"),
                           ("reviews_status", "TEXT")):   # NULL = not asked yet, done, empty, failed
            if name in have:
                continue
            self.conn.execute(f"ALTER TABLE places ADD COLUMN {name} {kind}")
            if name == "reviews_status":
                self.conn.execute("UPDATE places SET reviews_status='done' WHERE reviews IS NOT NULL AND reviews != '[]'")

    def q(self, sql: str, args: Iterable = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, tuple(args)).fetchall()

    def x(self, sql: str, args: Iterable = ()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, tuple(args))
            self.conn.commit()
            return cur.rowcount

    def get_meta(self, key: str, default: Any = None) -> Any:
        rows = self.q("SELECT value FROM meta WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set_meta(self, key: str, value: Any) -> None:
        self.x("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, json.dumps(value)))

    def add_sector(self, b: BBox, depth: int, parent: int | None) -> None:
        self.x("INSERT INTO sectors(parent, depth, south, west, north, east, updated) VALUES (?,?,?,?,?,?,?)",
               (parent, depth, b.south, b.west, b.north, b.east, now_iso()))

    def add_places(self, places: list[dict], sector_id: int | None) -> int:
        """Save the places of one search. Those that came with details are finished ('done') right away.
        Returns how many were new."""
        new = 0
        with self.lock:
            for p in places:
                data = json.dumps(p["data"], ensure_ascii=False) if p.get("data") else None
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO places(key, place_id, cid, name, url, lat, lng, sector_id, found_at, updated)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (p["key"], p.get("place_id"), p.get("cid"), p.get("name"), p["url"], p.get("lat"), p.get("lng"),
                     sector_id, now_iso(), now_iso()))
                new += cur.rowcount > 0
                if not data:
                    continue
                self.conn.execute(
                    "UPDATE places SET area_names=?, neighbourhood=?, area_match=COALESCE(?, area_match),"
                    " place_id=COALESCE(place_id, ?) WHERE key=?",
                    (json.dumps(p.get("area_names") or [], ensure_ascii=False), p.get("neighbourhood"),
                     p.get("area_match"), p.get("place_id"), p["key"]))
                self.conn.execute(
                    "UPDATE places SET status='done', source='search', error=NULL, data=?, name=?, lat=?, lng=?, updated=?"
                    " WHERE key=? AND status != 'done'",
                    (data, p["name"], p["lat"], p["lng"], now_iso(), p["key"]))
            self.conn.commit()
        return new

    def counts(self) -> dict:
        def c(sql: str) -> int:
            return self.q(sql)[0][0]
        return {
            "sectors_done": c("SELECT COUNT(*) FROM sectors WHERE status IN ('done','split')"),
            "sectors_pending": c("SELECT COUNT(*) FROM sectors WHERE status='pending'"),
            "sectors_failed": c("SELECT COUNT(*) FROM sectors WHERE status='failed'"),
            "sectors_outside": c("SELECT COUNT(*) FROM sectors WHERE status='outside'"),
            "places": c("SELECT COUNT(*) FROM places"),
            "places_done": c("SELECT COUNT(*) FROM places WHERE status='done'"),
            "places_failed": c("SELECT COUNT(*) FROM places WHERE status='failed'"),
            "emails_done": c("SELECT COUNT(*) FROM places WHERE email_status IN ('done','none')"),
        }


# ----------------------------------------------------------------------------------
# Browser (Selenium + Chrome)
# ----------------------------------------------------------------------------------


def find_chrome(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    cands = []
    if sys.platform.startswith("win"):
        for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base:
                cands.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
    elif sys.platform == "darwin":
        cands.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            p = shutil.which(name)
            if p:
                cands.append(p)
    for c in cands:
        if os.path.exists(c):
            return c
    return None


class Browser:
    """One Chrome window driven by Selenium. Restarted on crashes or proxy change."""

    def __init__(self, cfg: "Config", worker_id: int, proxies: ProxyPool):
        self.cfg = cfg
        self.worker_id = worker_id
        self.proxies = proxies
        self.proxy: Proxy | None = None
        self.driver = None
        self.pages = 0
        self.load_secs = 0.0  # how long the last page took to be ready

    # -- lifecycle --------------------------------------------------------------
    def start(self) -> None:
        self.quit()
        self.proxy = self.proxies.next()
        self.driver = self._make_driver()
        self.pages = 0
        log.info("[w%d] browser started%s", self.worker_id,
                 f" via proxy {self.proxy.label()}" if self.proxy else " (no proxy)")

    def _make_driver(self):
        from selenium import webdriver
        from selenium.webdriver.chrome.service import Service

        opts = webdriver.ChromeOptions()
        if self.cfg.headless:
            opts.add_argument("--headless=new")
        opts.add_argument(f"--window-size={WINDOW_W},{WINDOW_H}")
        opts.add_argument("--lang=en-US")
        opts.add_argument("--disable-blink-features=AutomationControlled")
        opts.add_argument("--no-first-run")
        opts.add_argument("--no-default-browser-check")
        opts.add_argument("--disable-notifications")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--log-level=3")
        opts.add_experimental_option("excludeSwitches", ["enable-automation", "enable-logging"])
        prefs = {"intl.accept_languages": "en-US,en"}
        if not self.cfg.load_images:
            prefs["profile.managed_default_content_settings.images"] = 2
        opts.add_experimental_option("prefs", prefs)
        for a in self.cfg.extra_chrome_args:
            opts.add_argument(a)
        if self.proxy:
            opts.add_argument(f"--proxy-server={self.proxies.chrome_arg(self.proxy)}")
        if self.cfg.profile_dir:
            d = os.path.abspath(os.path.join(self.cfg.profile_dir, f"worker{self.worker_id}"))
            os.makedirs(d, exist_ok=True)
            opts.add_argument(f"--user-data-dir={d}")
        chrome = self.cfg.chrome_binary
        if chrome:
            opts.binary_location = chrome
        service = Service(self.cfg.chromedriver) if self.cfg.chromedriver else Service()
        driver = webdriver.Chrome(options=opts, service=service)
        driver.set_page_load_timeout(60)
        try:
            ua = driver.execute_script("return navigator.userAgent").replace("HeadlessChrome", "Chrome")
            driver.execute_cdp_cmd("Network.setUserAgentOverride", {"userAgent": ua, "acceptLanguage": "en-US,en"})
            driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
                "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"})
        except Exception:  # noqa: BLE001
            pass
        try:
            driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": JS_CAPTURE_HOOK})
        except Exception as e:  # noqa: BLE001
            log.debug("search answers can't be captured: %s", e)
        return driver

    def quit(self) -> None:
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception:  # noqa: BLE001
                pass
        self.driver = None

    def rotate(self) -> None:
        if self.proxy:
            self.proxy.bad += 1
        self.start()

    # -- page helpers -----------------------------------------------------------
    def get(self, url: str) -> None:
        if self.driver is None:
            self.start()
        self.pages += 1
        try:
            self.driver.get(url)
        except Exception as e:  # noqa: BLE001
            if "timeout" in str(e).lower():
                log.debug("[w%d] page load timeout, continuing", self.worker_id)
            else:
                raise

    def js(self, script: str, *args):
        return self.driver.execute_script(script, *args)

    @property
    def current_url(self) -> str:
        return self.driver.current_url

    def state(self) -> dict:
        return self.js(JS_PAGE_STATE) or {}

    def wait_ready(self, want: Callable[[dict], bool], timeout: float = 20) -> dict:
        """Poll the page until `want(state)` is true, handling consent / blocks / dialogs."""
        end = time.time() + timeout
        st: dict = {}
        consent_tries = 0
        while time.time() < end and not self.cfg.stop.is_set():
            try:
                st = self.state()
            except Exception:  # noqa: BLE001
                st = {}
            if st.get("blocked"):
                raise Blocked(st.get("url", ""))
            if st.get("consent") and consent_tries < 3:
                consent_tries += 1
                self.js(JS_CONSENT_REJECT)
                time.sleep(2)
                continue
            if st.get("signinDialog"):
                self.js(JS_DISMISS_DIALOG)
            if want(st):
                return st
            time.sleep(0.5)
        return st


# ----------------------------------------------------------------------------------
# Scraping steps
# ----------------------------------------------------------------------------------


def open_page(br: Browser, url: str, want: Callable[[dict], bool], timeout: float = 25) -> dict:
    """Open a page, wait until it shows what we want, and remember how long that took."""
    started = time.time()
    br.get(url)
    st = br.wait_ready(want, timeout=timeout)
    br.load_secs = time.time() - started
    return st


def take_answers(br: Browser, found: dict[str, dict], script: str = JS_CAPTURE_TAKE) -> None:
    """Add the places of the search answers received since the last call to `found`."""
    for text in br.js(script) or []:
        for p in parse_search_payload(text):
            found.setdefault(p["key"], p)


def search_sector(br: Browser, cfg: "Config", b: BBox, geom: dict | None = None,
                  enough: Callable[[dict], bool] | None = None) -> tuple[list[dict], bool, bool]:
    """Search the category inside one sector. Returns (places, saturated, limited_view).

    Places whose details were in Google's search answer have them in place["data"]; the others
    (only seen as a link in the list) don't, and need their own page.
    """
    lat, lng = b.center
    z = zoom_for_bbox(b)
    url = (f"{MAPS_BASE}/search/{urllib.parse.quote(cfg.category)}"
           f"/@{lat:.6f},{lng:.6f},{z}z?hl=en")
    found: dict[str, dict] = {}
    if br.driver is not None:
        br.js(JS_CAPTURE_TAKE)  # drop anything left over from the page before
    st = open_page(br, url, lambda s: s.get("feed") or s.get("place") or s.get("noResults"))
    if st.get("place") and not st.get("feed"):
        # Google jumped straight to a single place
        end = time.time() + 5
        while "/maps/place/" not in br.current_url and time.time() < end:
            time.sleep(0.5)
        p = parse_place_href(br.current_url)
        take_answers(br, found)
        if not p["feature_id"]:
            if not found:
                raise NotLoaded("a single place opened, but its link could not be read")
            return list(found.values()), False, bool(st.get("limited"))
        if p["key"] in found:
            return [found[p["key"]]], False, bool(st.get("limited"))
        p["name"] = br.js("const h=document.querySelector('[role=main] h1');return h?h.innerText:''") or ""
        return [p], False, bool(st.get("limited"))
    if not st.get("feed"):
        if st.get("noResults"):
            return [], False, bool(st.get("limited"))
        raise NotLoaded("search page did not load")
    prev, stable, end, limited = (-1, -1), 0, False, bool(st.get("limited"))
    checked, left_area = 0, False
    for _ in range(cfg.max_scrolls):
        if cfg.stop.is_set():
            raise StopRun("stopped during a search")  # an unfinished list must not count as searched
        info = br.js(JS_SCROLL_FEED) or {}
        take_answers(br, found)
        count, end = (info.get("count", 0), len(found)), info.get("end", False)
        limited = limited or info.get("limited", False)
        if end:
            break
        # Google continues a list with places further and further away: stop when none is inside any more
        batch = [p for p in list(found.values())[checked:] if p.get("lat") is not None]
        if geom and len(batch) >= 10:
            checked = len(found)
            if not any(point_in_geojson(p["lat"], p["lng"], geom) for p in batch):
                left_area = True
                break
        if enough and enough(found):
            break
        if count == prev:
            stable += 1
            if stable >= cfg.scroll_patience:
                break
        else:
            stable = 0
        prev = count
        until = time.time() + random.uniform(0.9, 1.5)
        time.sleep(0.3)
        while time.time() < until and len(br.js(JS_RESULT_LINKS) or []) == count:
            time.sleep(0.15)
        st = br.state()
        if st.get("blocked"):
            raise Blocked(st.get("url", ""))
        if st.get("signinDialog"):
            br.js(JS_DISMISS_DIALOG)
    links = []
    for item in br.js(JS_RESULT_LINKS) or []:
        p = parse_place_href(item["href"])
        p["name"] = item.get("name") or ""
        if p["key"]:
            links.append(p)
    take_answers(br, found)
    if any(p["key"] not in found for p in links):
        take_answers(br, found, JS_INITIAL_ANSWERS)
    for p in links:
        if p["key"] in found:
            found[p["key"]]["url"] = p["url"]  # Google's own link
        else:
            found[p["key"]] = p
    places = list(found.values())
    # a list that already continues outside this sector holds everything inside it
    located = [p for p in places if p.get("lat") is not None]
    margin = max(b.north - b.south, b.east - b.west) * 0.1
    mostly_inside = 2 * sum(b.contains(p["lat"], p["lng"], margin) for p in located) >= len(located)
    saturated = (not end) and (not left_area) and mostly_inside and len(places) >= cfg.split_at
    return places, saturated, limited


def format_hours(items: list[str]) -> str:
    out = []
    for s in items:
        day, _, rest = s.partition(",")
        out.append(f"{day.strip()}: {rest.strip()}" if rest else s.strip())
    return " | ".join(out)


MAX_HIDDEN_REVIEWS = 5  # after this many places in a row without a Reviews tab, stop opening pages for reviews


def may_have_reviews(d: dict) -> bool:
    """Google's limited view leaves out the review count, but a place with a rating does have reviews."""
    count = d.get("review_count")
    return count > 0 if count is not None else bool(d.get("rating"))


def scrape_reviews(br: Browser, cfg: "Config", total: int = 0) -> tuple[list[dict], bool]:
    """Open the Reviews tab and read up to cfg.max_reviews reviews. Returns (reviews, limited)."""
    end = time.time() + (2 if br.state().get("limited") else 5)
    while not br.js(JS_TAB_CLICK, "Reviews"):  # the tabs can appear a moment later; some places have none
        if time.time() > end:
            return [], False
        time.sleep(0.2)
    has_reviews = "return !!document.querySelector('[data-review-id], button[aria-label^=\"Actions for \"]')"
    end, next_click = time.time() + 25, time.time() + 6
    while time.time() < end and not br.js(has_reviews):
        if time.time() > next_click:  # a click before the page is fully ready is ignored: click again
            br.js(JS_TAB_CLICK, "Reviews")
            next_click = time.time() + 6
        time.sleep(0.15)
    target = min(cfg.max_reviews, total) if total else cfg.max_reviews
    if cfg.review_sort == "newest":
        if br.js(JS_REVIEWS_SORT_MENU):
            time.sleep(1.0)
            br.js(JS_REVIEWS_SORT_PICK, "Newest")
            time.sleep(2.0)
    got: dict[str, dict] = {}
    stable, limited, more_clicked = 0, False, False
    deadline = time.time() + cfg.review_timeout
    patience = 3 if br.state().get("limited") else 7  # the limited view shows a few reviews and never more
    while len(got) < target and time.time() < deadline and not cfg.stop.is_set():
        before = len(got)
        for r in br.js(JS_REVIEWS_COLLECT) or []:
            if r.get("id") and (r["id"] not in got or len(r.get("text", "")) > len(got[r["id"]].get("text", ""))):
                got[r["id"]] = r
        if len(got) >= target:
            break
        if len(got) == before:
            stable += 1
        else:
            stable = 0
        if stable >= patience:  # slow connections need some patience
            break
        if stable >= 2 and not more_clicked:
            if br.js(JS_REVIEWS_MORE_BUTTON):
                more_clicked = True
                time.sleep(2.0)
                st = br.state()
                if st.get("signinDialog"):
                    limited = True  # Google wants a signed-in account for more reviews
                    br.js(JS_DISMISS_DIALOG)
                    break
                stable = 0
                continue
        shown = br.js(JS_COUNT_REVIEWS)
        br.js(JS_REVIEWS_SCROLL)
        until = time.time() + random.uniform(1.0, 1.6)
        time.sleep(0.25)
        while time.time() < until and br.js(JS_COUNT_REVIEWS) == shown:
            time.sleep(0.12)
        st = br.state()
        if st.get("blocked"):
            raise Blocked(st.get("url", ""))
        if st.get("signinDialog"):
            limited = True
            br.js(JS_DISMISS_DIALOG)
            break
    # final pass to pick up expanded texts
    for r in br.js(JS_REVIEWS_COLLECT) or []:
        if r.get("id") and (r["id"] not in got or len(r.get("text", "")) > len(got[r["id"]].get("text", ""))):
            got[r["id"]] = r
    keys = ("author", "rating", "date", "text", "owner_response", "reviewer_info")
    reviews = [{k: r.get(k, "") for k in keys} for r in list(got.values())[: cfg.max_reviews]]
    return reviews, limited


def open_in_list(br: Browser, key: str) -> bool:
    """Open a place by clicking it in the result list that is on screen. False if that is not possible."""
    c = br.js(JS_LIST_CLICK, key)
    if not c or not c["name"] or c["name"] == c["before"]:  # same name as the open place: can't tell them apart
        return False
    # The first place takes long once, while Maps loads its place panel. The next ones take a moment.
    end = time.time() + (9 if c["before"] else 40)
    while time.time() < end:
        if br.js(JS_LIST_OPENED, key, c["name"]):
            return True
        time.sleep(0.12)
    if br.state().get("blocked"):
        raise Blocked(br.current_url)
    return False


def scrape_place(br: Browser, cfg: "Config", row: sqlite3.Row, opened: bool = False) -> dict:
    """Read one place. opened=True: it is on screen already (clicked in the list), else its page is loaded."""
    if opened:
        time.sleep(random.uniform(0.2, 0.4))
    else:
        st = open_page(br, row["url"], lambda s: s.get("place"))
        if not st.get("place"):
            raise NotLoaded("place page did not load")
        time.sleep(random.uniform(0.6, 1.2))
    d = br.js(JS_PLACE_DETAILS) or {}
    d["hours"] = ""
    reviews: list[dict] = []
    reviews_limited = reviews_hidden = False
    if cfg.max_reviews > 0 and may_have_reviews({**(json.loads(row["data"]) if row["data"] else {}),
                                                 **{k: v for k, v in d.items() if v is not None}}):
        try:
            reviews, reviews_limited = scrape_reviews(br, cfg, d.get("review_count") or 0)
        except Blocked:
            raise
        except Exception as e:  # noqa: BLE001
            log.debug("reviews failed for %s: %s", row["name"], e)
        if not reviews:
            reviews_hidden = bool(br.state().get("limited")) and not br.js(JS_TAB_CLICK, "Reviews")
            reviews_limited = reviews_limited or reviews_hidden
            log.warning("[w%d] %s has reviews on Google but %s", br.worker_id, row["name"],
                        "Google hides them (not signed in)" if reviews_hidden else "none could be read")
        br.js(JS_TAB_CLICK, "Overview")
        time.sleep(0.8)
    # opening hours
    try:
        known = row["data"] and json.loads(row["data"]).get("hours")
        hours = [] if known else br.js(JS_HOURS_READ) or []
        if not known and not hours and br.js(JS_HOURS_OPEN):
            time.sleep(1.5)
            hours = br.js(JS_HOURS_READ) or []
        d["hours"] = format_hours(hours)
    except Exception as e:  # noqa: BLE001
        log.debug("hours failed for %s: %s", row["name"], e)
    # coordinates: from the search link, else from the page URL
    lat, lng = row["lat"], row["lng"]
    if lat is None:
        url = br.current_url
        m = RE_LATLNG.search(url) or RE_AT.search(url)
        if m:
            lat, lng = float(m.group(1)), float(m.group(2))
    d["latitude"], d["longitude"] = lat, lng
    d["reviews_limited"] = reviews_limited
    d["website"] = clean_website(d.get("website"))
    return {"data": d, "reviews": reviews, "reviews_hidden": reviews_hidden}


# ----------------------------------------------------------------------------------
# Emails from business websites
# ----------------------------------------------------------------------------------

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,190}\.[A-Za-z]{2,24}")
BAD_EMAIL_DOMAINS = ("example.com", "example.org", "domain.com", "email.com", "yourdomain", "sentry.io",
                     "wixpress.com", "sentry-next.wixpress.com", "godaddy.com", "yoursite", "company.com",
                     "mysite.com", "test.com", "sentry.wixpress.com")
BAD_EMAIL_SUFFIX = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".ico", ".avif")
SKIP_SITES = ("facebook.com", "instagram.com", "twitter.com", "x.com", "tiktok.com", "youtube.com",
              "linkedin.com", "wa.me", "whatsapp.com", "foodpanda", "google.com", "goo.gl", "linktr.ee",
              "careem.com", "ubereats.com", "doordash.com", "tripadvisor.", "zomato.com", "pinterest.com")
SOCIAL_RE = re.compile(r"https?://(?:www\.|m\.)?(facebook\.com|instagram\.com|twitter\.com|x\.com|linkedin\.com|"
                       r"tiktok\.com|youtube\.com|wa\.me|api\.whatsapp\.com)/[^\s\"'<>#]+", re.I)
# companies that build or host websites for restaurants: their address on a client's site is not the client's
VENDOR_EMAIL_DOMAINS = ("foodbooking.com", "tossdown.com", "meadow.restaurant")
CONTACT_HINT = re.compile(r"contact|about|reach|get-in-touch|getintouch|support|impressum|team|location", re.I)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")


def _domain_in(domain: str, names: Iterable[str]) -> bool:
    """True if the domain is one of `names` or below it. Names that aren't full domains match anywhere."""
    return any((domain == n or domain.endswith("." + n)) if "." in n.strip(".") else n in domain for n in names)


def sort_emails(emails: list[str], website: str | None) -> list[str]:
    """Addresses on the website's own domain first, known website companies last. None is removed."""
    host = (urllib.parse.urlsplit(website or "").hostname or "").lower().removeprefix("www.")

    def rank(e: str) -> int:
        dom = e.rsplit("@", 1)[-1]
        if host and (dom == host or host.endswith("." + dom) or dom.endswith("." + host)):
            return 0
        return 2 if _domain_in(dom, VENDOR_EMAIL_DOMAINS) else 1

    return sorted(emails, key=rank)  # keeps the order within each group


def _decode_cfemail(hexstr: str) -> str:
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


def _clean_emails(found: Iterable[str]) -> list[str]:
    out = []
    for e in found:
        e = urllib.parse.unquote(e).strip().strip(".").lower()
        if e.startswith("mailto:"):
            e = e[7:]
        e = e.split("?")[0]
        if not EMAIL_RE.fullmatch(e):
            continue
        if e.endswith(BAD_EMAIL_SUFFIX) or _domain_in(e.split("@")[1], BAD_EMAIL_DOMAINS):
            continue
        local = e.split("@")[0]
        if re.fullmatch(r"[0-9a-f]{16,}", local):  # tracking ids
            continue
        if e not in out:
            out.append(e)
    return out


def extract_contacts(html: str, base_url: str) -> tuple[list[str], list[str], list[str]]:
    """Return (emails, social links, candidate contact-page urls) from one HTML page."""
    emails: list[str] = []
    socials: list[str] = []
    links: list[str] = []
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.lower().startswith("mailto:"):
                emails.append(href[7:])
                continue
            full = urllib.parse.urljoin(base_url, href)
            label = (a.get_text(" ", strip=True) or "") + " " + href
            if CONTACT_HINT.search(label):
                links.append(full)
        for el in soup.select("[data-cfemail]"):
            emails.append(_decode_cfemail(el["data-cfemail"]))
        for a in soup.select('a[href*="/cdn-cgi/l/email-protection#"]'):
            emails.append(_decode_cfemail(a["href"].split("#", 1)[1]))
        text = soup.get_text(" ")
    except ImportError:
        text = re.sub(r"<[^>]+>", " ", html)
        for m in re.finditer(r'href=["\']([^"\']+)["\']', html, re.I):
            href = m.group(1)
            if href.lower().startswith("mailto:"):
                emails.append(href[7:])
            elif CONTACT_HINT.search(href):
                links.append(urllib.parse.urljoin(base_url, href))
    emails += EMAIL_RE.findall(text)
    emails += EMAIL_RE.findall(html.replace("&#64;", "@").replace("%40", "@"))
    for m in SOCIAL_RE.finditer(html):
        s = m.group(0).rstrip("/\\.,;)")
        if s not in socials and not re.search(r"/(sharer|share|plugins|dialog|intent)\b", s):
            socials.append(s)
    return _clean_emails(emails), socials[:10], links


def _same_site(a: str, b: str) -> bool:
    ha = (urllib.parse.urlsplit(a).hostname or "").lower().removeprefix("www.")
    hb = (urllib.parse.urlsplit(b).hostname or "").lower().removeprefix("www.")
    return bool(ha) and (ha == hb or ha.endswith("." + hb) or hb.endswith("." + ha))


def find_emails(website: str, proxies: ProxyPool | None, timeout: int = 15, max_pages: int = 4,
                cancel: threading.Event | None = None) -> tuple[list[str], list[str]]:
    if not website:
        return [], []
    if not website.startswith("http"):
        website = "http://" + website
    host = (urllib.parse.urlsplit(website).hostname or "").lower()
    if _domain_in(host, SKIP_SITES):
        return [], [website] if any(x in host for x in ("facebook", "instagram")) else []
    sess = requests.Session()
    sess.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
                         "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"})
    if proxies is not None and len(proxies):
        p = proxies.next()
        if p:
            sess.trust_env = False  # always use the proxy, even if Windows proxy settings say otherwise
            sess.proxies = {"http": p.requests_url(), "https": p.requests_url()}

    def fetch(url: str) -> tuple[str, str] | None:
        tried = [url]
        if url.startswith("https://"):
            tried.append("http://" + url[8:])
        for u in tried:
            try:
                with sess.get(u, timeout=timeout, allow_redirects=True, stream=True) as r:
                    ctype = r.headers.get("content-type", "")
                    if r.status_code >= 400 or (ctype and "html" not in ctype):
                        return None
                    body, end = b"", time.time() + 2 * timeout
                    for chunk in r.iter_content(65536):
                        body += chunk
                        if len(body) > 2_000_000 or time.time() > end:
                            break
                    try:
                        return body.decode(r.encoding or "utf-8", "replace"), r.url
                    except LookupError:  # unknown encoding name
                        return body.decode("utf-8", "replace"), r.url
            except requests.exceptions.SSLError:
                continue
            except requests.RequestException:
                return None
        return None

    emails: list[str] = []
    socials: list[str] = []
    seen: set[str] = set()
    todo = [website]
    pages = 0
    guessed = False
    while todo and pages < max_pages and not (cancel and cancel.is_set()):
        url = todo.pop(0)
        norm = url.split("#")[0].rstrip("/")
        if norm in seen:
            continue
        seen.add(norm)
        res = fetch(url)
        pages += 1
        if not res:
            continue
        html, final_url = res
        e, s, links = extract_contacts(html, final_url)
        emails += [x for x in e if x not in emails]
        socials += [x for x in s if x not in socials]
        if pages == 1:
            for ln in links:
                if _same_site(ln, final_url) and ln.split("#")[0].rstrip("/") not in seen and ln not in todo:
                    todo.append(ln)
            todo = sorted(todo, key=lambda u: 0 if "contact" in u.lower() else 1)[: max_pages - 1]
            if not todo and not emails and not guessed:
                guessed = True
                root = f"{urllib.parse.urlsplit(final_url).scheme}://{urllib.parse.urlsplit(final_url).netloc}"
                todo += [root + "/contact", root + "/contact-us"]
        if emails and pages >= 2:
            break
    return sort_emails(emails, website), socials


# ----------------------------------------------------------------------------------
# Export
# ----------------------------------------------------------------------------------

COLUMNS = [
    "name", "alt_name", "category", "rating", "review_count", "address", "neighbourhood", "phone", "website", "emails",
    "social_links", "hours", "hours_summary", "business_status", "price", "located_in", "plus_code",
    "latitude", "longitude", "place_id", "cid", "maps_url", "maps_link_full", "reviews_scraped",
    "reviews_limited_by_google", "reviews", "scrape_status", "scraped_at",
]
REVIEW_COLUMNS = ["place_name", "place_id", "author", "rating", "date", "text", "owner_response", "reviewer_info"]
EXCEL_CELL_MAX = 32000


def load_area(saved: dict | None) -> tuple[BBox | None, dict | None, bool]:
    """(box, exact boundary, True if the box is only Google's approximate view) from the saved area."""
    if not saved:
        return None, None, False
    approx = saved.get("approx", str(saved.get("name")).startswith("Google Maps view of"))  # not saved before 1.2
    return BBox(*saved["bbox"]), saved.get("geom"), bool(approx)


def update_area_matches(store: Store, want: str) -> None:
    """Fill in area_match for places saved without it (older versions, or places read from their page)."""
    for r in store.q("SELECT key, area_names, neighbourhood, data FROM places WHERE area_match IS NULL"):
        address = json.loads(r["data"]).get("address") if r["data"] else None
        m = match_area(want, json.loads(r["area_names"] or "[]"), r["neighbourhood"], address)
        if m is not None:
            store.x("UPDATE places SET area_match=? WHERE key=?", (m, r["key"]))


def names_usable(store: Store) -> bool:
    """The neighbourhood filter works only if at least one place matched the name."""
    return bool(store.q("SELECT 1 FROM places WHERE area_match=1 LIMIT 1"))


def inside_area(lat: float | None, lng: float | None, area_match: int | None, bbox: BBox | None, geom: dict | None,
                by_name: bool) -> bool:
    if by_name and area_match is not None:
        return area_match == 1
    if lat is None or bbox is None:
        return True
    if geom:
        return point_in_geojson(lat, lng, geom)
    return bbox.contains(lat, lng, 0.002)


def build_rows(store: Store, area_bbox: BBox | None, geom: dict | None, keep_outside: bool, by_name: bool = False,
               limit: int = 0) -> tuple[list[dict], list[dict]]:
    rows, review_rows = [], []
    for r in store.q("SELECT * FROM places ORDER BY status != 'done', rowid"):  # same order as Runner._selected
        if limit and len(rows) >= limit:
            break
        data = json.loads(r["data"]) if r["data"] else {}
        lat = data.get("latitude", r["lat"])
        lng = data.get("longitude", r["lng"])
        if not keep_outside and not inside_area(lat, lng, r["area_match"], area_bbox, geom, by_name):
            continue
        reviews = json.loads(r["reviews"]) if r["reviews"] else []
        emails = json.loads(r["emails"]) if r["emails"] else []
        socials = json.loads(r["socials"]) if r["socials"] else []
        row = {
            "name": data.get("name") or r["name"],
            "alt_name": data.get("alt_name"),
            "category": data.get("category"),
            "rating": data.get("rating"),
            "review_count": data.get("review_count"),
            "address": data.get("address"),
            "neighbourhood": r["neighbourhood"],
            "phone": data.get("phone"),
            "website": data.get("website"),
            "emails": ", ".join(sort_emails(emails, data.get("website"))),
            "social_links": ", ".join(socials),
            "hours": data.get("hours"),
            "hours_summary": data.get("hours_summary"),
            "business_status": data.get("business_status"),
            "price": data.get("price"),
            "located_in": data.get("located_in"),
            "plus_code": data.get("plus_code"),
            "latitude": lat,
            "longitude": lng,
            "place_id": r["place_id"],
            "cid": r["cid"],
            "maps_url": maps_link(r["place_id"], r["cid"], r["url"]),
            "maps_link_full": r["url"],
            "reviews_scraped": len(reviews),
            "reviews_limited_by_google": "yes" if data.get("reviews_limited") else "",
            "reviews": json.dumps(reviews, ensure_ascii=False) if reviews else "",
            "scrape_status": r["status"] + (f" ({r['error']})" if r["error"] and r["status"] != "done" else ""),
            "scraped_at": r["updated"],
        }
        rows.append(row)
        for rv in reviews:
            review_rows.append({"place_name": row["name"], "place_id": r["place_id"], **{k: rv.get(k, "") for k in REVIEW_COLUMNS[2:]}})
    return rows, review_rows


def writable_path(path: str) -> str:
    """The path itself, or a time-stamped name if the file is locked (e.g. open in Excel)."""
    try:
        with open(path, "ab"):
            return path
    except PermissionError:
        base, ext = os.path.splitext(path)
        alt = f"{base}_{datetime.now():%Y%m%d_%H%M%S}{ext}"
        log.warning("%s is open in another program; saving to %s instead.", path, os.path.basename(alt))
        return alt


def export(store: Store, out_dir: str, area_bbox: BBox | None, geom: dict | None, keep_outside: bool, info: dict,
           by_name: bool = False, limit: int = 0) -> dict:
    rows, review_rows = build_rows(store, area_bbox, geom, keep_outside, by_name, limit)
    csv_path = writable_path(os.path.join(out_dir, "results.csv"))
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)
    rev_path = writable_path(os.path.join(out_dir, "reviews.csv"))
    with open(rev_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=REVIEW_COLUMNS)
        w.writeheader()
        w.writerows(review_rows)
    xlsx_path = writable_path(os.path.join(out_dir, "results.xlsx"))
    try:
        from openpyxl import Workbook
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
        from openpyxl.utils import get_column_letter

        def clean(v: Any) -> Any:
            if isinstance(v, str):
                v = ILLEGAL_CHARACTERS_RE.sub("", v)
                if len(v) > EXCEL_CELL_MAX:
                    v = v[:EXCEL_CELL_MAX] + " …[cut: full text in reviews sheet / reviews.csv]"
            return v

        wb = Workbook()
        ws = wb.active
        ws.title = "Places"
        ws.append(COLUMNS)
        for r in rows:
            ws.append([clean(r.get(c)) for c in COLUMNS])
        widths = {"name": 32, "address": 45, "website": 30, "emails": 30, "hours": 50, "reviews": 60, "maps_url": 40}
        for i, c in enumerate(COLUMNS, start=1):
            ws.column_dimensions[get_column_letter(i)].width = widths.get(c, 16)
        ws.freeze_panes = "B2"
        ws.auto_filter.ref = ws.dimensions
        ws2 = wb.create_sheet("Reviews")
        ws2.append(REVIEW_COLUMNS)
        for r in review_rows:
            ws2.append([clean(r.get(c)) for c in REVIEW_COLUMNS])
        ws2.column_dimensions["A"].width = 30
        ws2.column_dimensions["F"].width = 80
        ws3 = wb.create_sheet("Run info")
        for k, v in info.items():
            ws3.append([k, clean(str(v))])
        ws3.column_dimensions["A"].width = 28
        ws3.column_dimensions["B"].width = 90
        wb.save(xlsx_path)
    except ImportError:
        log.warning("openpyxl not installed: skipped Excel export")
        xlsx_path = ""
    return {"csv": csv_path, "xlsx": xlsx_path, "reviews_csv": rev_path, "rows": len(rows),
            "rows_read": sum(1 for r in rows if r["scrape_status"] == "done"), "reviews": len(review_rows)}


# ----------------------------------------------------------------------------------
# Orchestration
# ----------------------------------------------------------------------------------


@dataclass
class Config:
    category: str
    area: str
    out_dir: str
    workers: int = 4
    headless: bool = True
    max_reviews: int = 0
    review_sort: str = "relevant"
    review_timeout: float = 240
    cell_km: float = 2.0
    min_cell_km: float = 0.25
    split_at: int = 18
    max_scrolls: int = 80
    scroll_patience: int = 4
    delay: float = 1.0
    max_sectors: int = 0
    max_places: int = 0
    skip_emails: bool = False
    email_workers: int = 8
    keep_outside: bool = False
    bbox: BBox | None = None
    profile_dir: str | None = None
    chrome_binary: str | None = None
    chromedriver: str | None = None
    load_images: bool = False
    max_blocks: int = 6
    restart_every: int = 150
    extra_chrome_args: list[str] = field(default_factory=list)
    stop: threading.Event = field(default_factory=threading.Event)


class Pace:
    """How long to wait between Google pages. Shared by all browsers, because they share your connection.

    The wait grows when Google is slow, fails or blocks, and shrinks back step by step when pages
    load normally again. Long runs also get a short break now and then.
    """

    MAX_FACTOR = 6.0

    def __init__(self, base: float, stop: threading.Event):
        self.base = base
        self.stop = stop
        self.factor = 1.0
        self.hold_until = 0.0
        self.lock = threading.Lock()
        self.load_times: deque = deque(maxlen=30)
        self.last_page: dict[int, float] = {}
        self.pages = 0
        self.next_break = random.randint(50, 80)

    def _set(self, factor: float) -> None:
        old, self.factor = self.factor, max(1.0, min(self.MAX_FACTOR, factor))
        for limit in (2.0, 4.0):
            if old < limit <= self.factor:
                log.info("Google is slow or refusing pages; pausing longer between pages for now.")
        if old > 1.0 and self.factor == 1.0:
            log.debug("Pages load normally again; back to the usual pause.")

    def loaded(self, wid: int, secs: float) -> None:
        """A page worked and took `secs` to load."""
        with self.lock:
            now = time.time()
            self.last_page[wid] = now
            usual = statistics.median(self.load_times) if len(self.load_times) >= 5 else 10.0
            self.load_times.append(secs)
            self._set(self.factor * 1.3 if secs > max(8.0, 2 * usual) else self.factor * 0.9)
            self.pages += 1
            if self.pages >= self.next_break:
                self.next_break = self.pages + random.randint(50, 80)
                rest = random.uniform(15, 40)
                self.hold_until = max(self.hold_until, now + rest)
                log.info("Short break of %.0fs after %d pages.", rest, self.pages)

    def trouble(self, wid: int, factor: float) -> None:
        """A page failed (or Google blocked it)."""
        with self.lock:
            self.last_page[wid] = time.time()
            self._set(self.factor * factor)

    def hold(self, secs: float) -> None:
        """Nobody opens a page for this long."""
        with self.lock:
            self.hold_until = max(self.hold_until, time.time() + secs)

    def wait(self, wid: int) -> None:
        last = self.last_page.get(wid)
        roll = random.uniform(1, 2)
        while not self.stop.is_set():
            gap = roll * (self.base * self.factor + (self.factor - 1))
            left = max((last + gap) if last else 0.0, self.hold_until) - time.time()
            if left <= 0:
                return
            self.stop.wait(min(left, 1.0))


class EmailFinder:
    """Looks for emails on the business websites in the background, while the browsers work on Google."""

    def __init__(self, runner: "Runner"):
        self.runner = runner
        self.store = runner.store
        self.cancel = threading.Event()   # stop as soon as possible
        self.closing = threading.Event()  # no more places are coming: finish the list
        self.todo: queue.Queue = queue.Queue()
        self.taken: set[str] = set()
        self.left = 0
        self.threads = [threading.Thread(target=self._feed, daemon=True)]
        self.threads += [threading.Thread(target=self._work, daemon=True) for _ in range(runner.cfg.email_workers)]

    def start(self) -> None:
        for t in self.threads:
            t.start()

    def finish(self) -> None:
        """Wait until every website was visited."""
        self.closing.set()
        told = False
        while any(t.is_alive() for t in self.threads):
            if not told and self.left > 1:
                told = True
                log.info("Finishing the email search (about %d websites left) ...", self.left)
            time.sleep(0.2)

    def stop(self) -> None:
        self.cancel.set()
        end = time.time() + 5
        for t in self.threads:
            if t.is_alive():
                t.join(max(0.0, end - time.time()))

    def _feed(self) -> None:
        try:
            while not self.cancel.is_set():
                last_round = self.closing.is_set()
                rows = [r for r in self.runner.places_for_emails(last_round) if r["key"] not in self.taken]
                for r in rows:
                    self.taken.add(r["key"])
                    site = (json.loads(r["data"]) if r["data"] else {}).get("website")
                    if site:
                        self.left += 1
                        self.todo.put((r["key"], r["name"], site))
                    else:
                        self._save(r["key"], "none", [], [])
                if last_round:
                    return
                self.closing.wait(2)
        except Exception as e:  # noqa: BLE001
            log.warning("The email search stopped early (%s). Run the same command again to continue it.", e)
        finally:
            for _ in range(self.runner.cfg.email_workers):
                self.todo.put(None)

    def _save(self, key: str, status: str, emails: list[str], socials: list[str]) -> None:
        self.store.x("UPDATE places SET email_status=?, emails=?, socials=? WHERE key=?",
                     (status, json.dumps(emails), json.dumps(socials), key))

    def _work(self) -> None:
        while not self.cancel.is_set():
            job = self.todo.get()
            if job is None:
                return
            key, name, site = job
            emails: list[str] = []
            socials: list[str] = []
            try:
                emails, socials = find_emails(site, self.runner.proxies, cancel=self.cancel)
            except Exception as e:  # noqa: BLE001
                log.debug("email lookup failed for %s: %s", site, e)
            if self.cancel.is_set():
                return  # maybe only half done: stays 'pending' for the next run
            try:
                self._save(key, "done", emails, socials)
            except sqlite3.Error as e:
                log.warning("emails for %s could not be saved: %s", name, e)
            self.left -= 1
            if emails:
                log.info("emails for %s: %s", name, ", ".join(emails))


class Runner:
    def __init__(self, cfg: Config, store: Store, proxies: ProxyPool, browser_factory: Callable[[int], Browser] | None = None):
        self.cfg = cfg
        self.store = store
        self.proxies = proxies
        self.browser_factory = browser_factory or (lambda i: Browser(cfg, i, proxies))
        self.browsers: dict[int, Browser] = {}
        self.blocks_in_row = 0
        self.block_lock = threading.Lock()
        self.limited_seen = False
        self.claimed: set[str] = set()  # places a browser is reading, or has read, from a list
        self.hidden_reviews = 0  # places in a row whose reviews Google did not show
        self.no_details_warned = False
        self.area_bbox: BBox | None = None
        self.geom: dict | None = None
        self.want_area = ""  # neighbourhood name to filter by; only when there is no exact boundary
        self.pace = Pace(cfg.delay, cfg.stop)
        self.sectors_searched = 0

    # -- worker pool ------------------------------------------------------------
    def _browser(self, wid: int) -> Browser:
        if self.cfg.stop.is_set():
            raise StopRun("stopping")
        br = self.browsers.get(wid)
        if br is None:
            br = self.browser_factory(wid)
            self.browsers[wid] = br
        if br.driver is None:
            br.start()
        return br

    def close(self) -> None:
        for br in list(self.browsers.values()):
            br.quit()
        self.browsers.clear()

    def _on_block(self, br: Browser, what: str) -> None:
        with self.block_lock:
            self.blocks_in_row += 1
            n = self.blocks_in_row
        log.warning("[w%d] Google blocked this browser (%s). Block #%d in a row.", br.worker_id, what, n)
        if n >= self.cfg.max_blocks * max(1, len(self.proxies) or 1):
            log.error("Too many blocks in a row. Stopping now; progress is saved. "
                      "Run the same command later (or add proxies) to continue.")
            self.cfg.stop.set()
            return
        wait = random.uniform(8, 20) if len(self.proxies) else min(60 * (2 ** (n - 1)), 900)
        log.info("[w%d] waiting %.0fs, then restarting the browser%s", br.worker_id, wait,
                 " on another proxy" if len(self.proxies) else "")
        self.pace.trouble(br.worker_id, 2.0)
        if not len(self.proxies):
            self.pace.hold(wait)  # the other browsers use the same connection, so they wait too
        self._sleep(wait)
        if self.cfg.stop.is_set():
            return
        try:
            br.rotate()
        except Exception as e:  # noqa: BLE001
            log.warning("[w%d] Chrome did not restart: %s", br.worker_id, str(e)[:200])
            br.quit()  # it is started again for the next item

    def _sleep(self, secs: float) -> None:
        end = time.time() + secs
        while time.time() < end and not self.cfg.stop.is_set():
            time.sleep(0.5)

    def _ok(self) -> None:
        with self.block_lock:
            self.blocks_in_row = 0

    def run_pool(self, items: list, fn: Callable[[Browser, Any], None], n_workers: int) -> None:
        q: queue.Queue = queue.Queue()
        for it in items:
            q.put(it)

        started: set[int] = set()

        def loop(wid: int) -> None:
            start_failures = 0
            while not self.cfg.stop.is_set():
                try:
                    it = q.get_nowait()
                except queue.Empty:
                    return
                try:
                    br = self._browser(wid)
                except StopRun:
                    return
                except Exception as e:  # noqa: BLE001
                    q.put(it)  # not this item's fault: leave it for the next try / another browser
                    start_failures += 1
                    log.warning("[w%d] Chrome did not start (try %d of 3): %s", wid, start_failures, str(e)[:300])
                    if start_failures >= 3:
                        return
                    self._sleep(3)
                    continue
                start_failures = 0
                started.add(wid)
                try:
                    if self.cfg.restart_every and br.pages >= self.cfg.restart_every:
                        br.start()  # fresh browser every N pages keeps memory low
                    fn(br, it)
                except StopRun:
                    self.cfg.stop.set()
                    return
                except Exception as e:  # noqa: BLE001
                    log.exception("[w%d] unexpected error: %s", wid, e)
                    br = self.browsers.get(wid)
                    if br:
                        br.quit()

        threads = []
        for i in range(min(n_workers, max(1, len(items)))):
            t = threading.Thread(target=loop, args=(i,), daemon=True)
            t.start()
            threads.append(t)
            time.sleep(0.7)  # stagger browser start-up
        try:
            for t in threads:
                while t.is_alive():
                    t.join(0.5)
        except KeyboardInterrupt:
            log.warning("Stopping ... (a few seconds)")
            self.cfg.stop.set()
            end = time.time() + 10
            for t in threads:
                t.join(max(0.0, end - time.time()))
            raise
        if items and not started and not self.cfg.stop.is_set():
            log.error("Chrome could not be started, so nothing can be scraped. Update Chrome, or pass "
                      "--chrome-binary with the path to chrome.exe. If you use --profile-dir, close Chrome windows "
                      "that use those profiles.")
            self.cfg.stop.set()

    # -- phase 0: area ------------------------------------------------------------
    def prepare_area(self) -> None:
        st = self.store
        saved = st.get_meta("area")
        old_bbox = BBox(*saved["bbox"]) if saved else None
        if saved and self.cfg.bbox and self.cfg.bbox != old_bbox:
            log.info("Using the new --bbox instead of the saved area.")
            saved = None
        elif saved and not self.cfg.bbox and not saved.get("checked") and not str(saved.get("name")).startswith("bbox") \
                and max(old_bbox.width_m(), old_bbox.height_m()) < 1000:
            # version 1.0.0 could save a single shop or street as "the area"
            log.warning("The saved area is wrong (a single shop, building or street: %s). Looking it up again.",
                        str(saved.get("name"))[:80])
            saved = None
        elif saved and not self.cfg.bbox and saved.get("source") is None and not str(saved.get("name")).startswith("bbox"):
            log.info("The saved area comes from an older version. Looking up the exact boundary on Google Maps.")
            saved = None
        if saved:
            self.area_bbox, self.geom, approx = load_area(saved)
            log.info("Area (from saved progress): %s", saved.get("name"))
        else:
            name, approx = self.cfg.area, False
            if self.cfg.bbox:
                self.area_bbox, self.geom = self.cfg.bbox, None
                name = f"bbox {self.cfg.bbox}"
            else:
                self.area_bbox, self.geom, name = self._geocode_with_google()
                if not self.geom:
                    approx = True
                    try:
                        box, geom, osm_name = geocode_area_nominatim(self.cfg.area)
                        if geom:
                            self.area_bbox, self.geom, name, approx = box, geom, osm_name, False
                            log.info("Google draws no boundary for it, but OpenStreetMap has one: %s", name)
                    except Exception as e:  # noqa: BLE001
                        log.debug("OpenStreetMap: %s", e)
                if approx:
                    log.warning("Neither Google Maps nor OpenStreetMap has a boundary for %r, so a box of %.1f x %.1f km "
                                "around it is searched. Check the spelling, or give the limits with --bbox (see README).",
                                self.cfg.area, self.area_bbox.width_m() / 1000, self.area_bbox.height_m() / 1000)
            b = self.area_bbox
            st.set_meta("area", {"bbox": [b.south, b.west, b.north, b.east], "geom": self.geom, "name": name,
                                 "checked": True, "approx": approx, "source": "bbox" if self.cfg.bbox else "lookup"})
            if old_bbox and (old_bbox != b or self.geom):
                st.x("DELETE FROM sectors")  # they belong to the old area; places already found are kept
        if approx:
            self.want_area = self.cfg.area.split(",")[0].strip()
            update_area_matches(st, self.want_area)
            if not self.cfg.keep_outside:
                log.info("Only places that Google lists under %r are kept (--keep-outside keeps all).", self.want_area)
        if not st.q("SELECT 1 FROM sectors LIMIT 1"):
            cells = make_grid(self.area_bbox, self.cfg.cell_km, self.geom)
            for c in cells:
                st.add_sector(c, 0, None)
            log.info("Area is about %.1f x %.1f km -> %d starting sectors of %.2f km",
                     self.area_bbox.width_m() / 1000, self.area_bbox.height_m() / 1000, len(cells), self.cfg.cell_km)

    def _geocode_with_google(self) -> tuple[BBox, dict | None, str]:
        """Search the area on Google Maps and read the boundary Google draws around it."""
        br = self._browser(0)
        br.get(f"{MAPS_BASE}/search/{urllib.parse.quote(self.cfg.area)}?hl=en")
        def settled(st: dict) -> bool:  # the URL gets its @lat,lng,zoom once the map settles
            url = st.get("url", "")
            return bool(RE_AT.search(url)) and ("/maps/place/" in url or bool(st.get("feed")))
        try:
            br.wait_ready(settled, timeout=30)
            time.sleep(1.5)
        except Blocked:
            raise SystemExit("Google blocked the area lookup. Try again later, use proxies, or pass --bbox.")
        m = RE_AT.search(br.current_url)
        if m:
            lat, lng, z = float(m.group(1)), float(m.group(2)), min(float(m.group(3)), 15.0)
            # Google picks the zoom at which the whole area fits a 1024 x 768 map
            box = bbox_from_center_zoom(lat, lng, z, 1024, 768)
            fid = RE_FEATURE.search(br.current_url) if "/maps/place/" in br.current_url else None
            if fid:
                shown = br.js("const h=document.querySelector('[role=main] h1');return h?h.innerText:''") or self.cfg.area
                rings = self._trace_boundary(br, fid.group(1), lat, lng, float(m.group(3)))
                if rings:
                    xs, ys = [p[0] for r in rings for p in r], [p[1] for r in rings for p in r]
                    log.info("Google Maps shows %r. Its boundary was read; only places inside it are kept.", shown)
                    return (BBox(min(ys), min(xs), max(ys), max(xs)),
                            {"type": "MultiPolygon", "coordinates": [[r] for r in rings]}, f"Google Maps boundary of {shown}")
            return box, None, f"Google Maps view of {self.cfg.area} (zoom {z:g})"
        raise SystemExit("Could not find the area. Pass it as --bbox south,west,north,east")

    def _trace_boundary(self, br: Browser, fid: str, lat: float, lng: float, zoom: float) -> list | None:
        br.driver.set_script_timeout(90)
        for _ in range(2):
            try:
                res = br.driver.execute_async_script(JS_BOUNDARY, fid, lat, lng, zoom) or {}
            except Exception as e:  # noqa: BLE001
                res = {"error": str(e)[:200]}
            if not res.get("error"):
                return res.get("rings")
            log.warning("The boundary could not be loaded: %s", res["error"])
            time.sleep(3)
        raise SystemExit("The boundary of the area could not be loaded. Check your internet connection and run it again.")

    def _filter_by_name(self) -> bool:
        return bool(self.want_area) and not self.cfg.keep_outside and names_usable(self.store)

    def _in_area(self, r: sqlite3.Row, by_name: bool) -> bool:
        return self.cfg.keep_outside or inside_area(r["lat"], r["lng"], r["area_match"], self.area_bbox, self.geom, by_name)

    def _selected(self, cols: str = "*") -> list[sqlite3.Row]:
        """The places this run is about: inside the area, at most --max-places, finished ones first."""
        by_name = self._filter_by_name()
        rows = self.store.q(f"SELECT {cols} FROM places WHERE status != 'failed' ORDER BY status != 'done', rowid")
        rows = [r for r in rows if self._in_area(r, by_name)]
        return rows[: self.cfg.max_places] if self.cfg.max_places else rows

    def _enough_places(self) -> bool:
        """With --max-places, no need to search more sectors than that many places require."""
        return bool(self.cfg.max_places) and len(self._selected("lat, lng, area_match")) >= self.cfg.max_places

    def _enough_with(self, found: dict[str, dict]) -> bool:
        """The list on screen has all the places --max-places still allows (only with an exact boundary)."""
        if not self.cfg.max_places or not self.geom:
            return False
        have = {r["key"] for r in self._selected("key, lat, lng, area_match")}
        return len(have | {k for k, p in found.items() if p.get("lat") is not None
                           and point_in_geojson(p["lat"], p["lng"], self.geom)}) >= self.cfg.max_places

    def _worth_searching(self, row: sqlite3.Row) -> bool:
        """False for a sector with no place of the wanted neighbourhood in or near it.

        Only used when the area is just Google's approximate box. The answer can change while more
        places are found, so such sectors are skipped for now and looked at again later.
        """
        if not self._filter_by_name():
            return True
        b = BBox(row["south"], row["west"], row["north"], row["east"])
        known = self.store.q("SELECT lat, lng, area_match FROM places WHERE lat IS NOT NULL AND area_match IS NOT NULL")
        margin_m = max(400.0, max(b.width_m(), b.height_m()) / 2)
        if sum(1 for r in known if b.contains(r["lat"], r["lng"])) >= 8:
            margin_m = 150.0  # well known already: a match inside or right at its edge is needed
        dlat = margin_m / 110_574
        dlng = margin_m / (111_320 * max(math.cos(math.radians(b.center[0])), 0.01))
        wide = BBox(b.south - dlat, b.west - dlng, b.north + dlat, b.east + dlng)
        return any(r["area_match"] == 1 and wide.contains(r["lat"], r["lng"]) for r in known)

    # -- phase 1: sectors -------------------------------------------------------
    def process_sector(self, br: Browser, row: sqlite3.Row) -> None:
        # a sector that isn't needed (now) stays 'pending'
        if self._enough_places() or not self._worth_searching(row):
            return
        self.pace.wait(br.worker_id)
        if self.cfg.stop.is_set() or self._enough_places() or not self._worth_searching(row):
            return
        st = self.store
        sid = row["id"]
        st.x("UPDATE sectors SET status='running', attempts=attempts+1, updated=? WHERE id=?", (now_iso(), sid))
        b = BBox(row["south"], row["west"], row["north"], row["east"])
        try:
            places, saturated, limited = search_sector(br, self.cfg, b, self.geom, self._enough_with)
        except Blocked as e:
            st.x("UPDATE sectors SET status='pending', attempts=attempts-1, note=? WHERE id=?", ("blocked", sid))
            self._on_block(br, f"sector {sid}: {e}")
            return
        except Exception as e:  # noqa: BLE001
            if self.cfg.stop.is_set():
                st.x("UPDATE sectors SET status='pending', attempts=attempts-1 WHERE id=?", (sid,))
                return
            status = "failed" if row["attempts"] + 1 >= 3 else "pending"
            st.x("UPDATE sectors SET status=?, note=? WHERE id=?", (status, str(e)[:300], sid))
            log.warning("[w%d] sector %d error: %s", br.worker_id, sid, str(e)[:200])
            self.pace.trouble(br.worker_id, 1.5)
            if not isinstance(e, NotLoaded) or row["attempts"]:
                br.quit()
            return
        self._ok()
        self.pace.loaded(br.worker_id, br.load_secs)
        with self.block_lock:
            self.sectors_searched += 1
        if limited and not self.limited_seen:
            self.limited_seen = True
            log.warning("Google is showing its 'limited view' (not signed in): about 20 results per search "
                        "and only a few reviews per place. Smaller sectors are used automatically. "
                        "See README: 'Signed-in mode' for full reviews.")
        full = sum(1 for p in places if p.get("data"))
        if places and not full and not self.no_details_warned:
            self.no_details_warned = True
            log.warning("Place details could not be read from Google's search answer (Google may have changed it). "
                        "Every place page is opened instead, which is slower.")
        if self.want_area:
            for p in places:
                if p.get("data"):
                    p["area_match"] = match_area(self.want_area, p["area_names"], p["neighbourhood"], p["data"]["address"])
        new = st.add_places(places, sid)
        stopped_early = self._enough_places() and saturated  # not the whole list was read
        size_km = max(b.width_m(), b.height_m()) / 1000
        if stopped_early:
            st.x("UPDATE sectors SET status='pending', attempts=0 WHERE id=?", (sid,))
            log.info("[w%d] sector %d: %d results, --max-places reached", br.worker_id, sid, len(places))
        elif saturated and size_km / 2 >= self.cfg.min_cell_km:
            for child in b.split4():
                if bbox_touches_geojson(child, self.geom):
                    st.add_sector(child, row["depth"] + 1, sid)
            st.x("UPDATE sectors SET status='split', results=?, new_places=?, updated=? WHERE id=?",
                 (len(places), new, now_iso(), sid))
            log.info("[w%d] sector %d: %d results (list full) -> split into 4 | %d with details | %d new places",
                     br.worker_id, sid, len(places), full, new)
        else:
            note = "list full but sector already at minimum size" if saturated else None
            st.x("UPDATE sectors SET status='done', results=?, new_places=?, note=?, updated=? WHERE id=?",
                 (len(places), new, note, now_iso(), sid))
            log.info("[w%d] sector %d: %d results | %d with details | %d new places",
                     br.worker_id, sid, len(places), full, new)

        self._reviews_from_list(br, {p["key"] for p in places})

    def _reviews_from_list(self, br: Browser, keys: set[str]) -> None:
        """Read the reviews (and missing details) of the places in the list on screen by clicking them. Much
        faster than loading a page for each. What does not work here is left for phase_places."""
        for row in self._selected():
            if self.cfg.stop.is_set():
                return
            if row["key"] not in keys or not self._needs_page(row):
                continue
            with self.block_lock:
                if row["key"] in self.claimed:
                    continue
                self.claimed.add(row["key"])
            try:
                if not open_in_list(br, row["key"]):
                    continue
                res = scrape_place(br, self.cfg, row, opened=True)
            except Blocked as e:
                self._on_block(br, f"place {row['name']}: {e}")
                return
            except Exception as e:  # noqa: BLE001
                log.debug("[w%d] %s could not be read from the list: %s", br.worker_id, row["name"], str(e)[:200])
                if "crash" in str(e).lower() or "disconnected" in str(e).lower() or "invalid session" in str(e).lower():
                    br.quit()
                    return
                continue
            self._place_read(br, row, res)
            self._sleep(random.uniform(0.25, 0.75) * self.pace.factor)

    def phase_sectors(self) -> None:
        self.store.x("UPDATE sectors SET status='pending', attempts=0 WHERE status='outside'")
        while not self.cfg.stop.is_set():
            pending = self.store.q("SELECT * FROM sectors WHERE status='pending' AND attempts < 6 ORDER BY depth, id")
            rows = [r for r in pending if self._worth_searching(r)]
            if not rows:
                if pending:
                    log.info("Not searching %d sectors: no place in %s was found in or near them.",
                             len(pending), self.want_area)
                    self.store.x("UPDATE sectors SET status='outside' WHERE status='pending'")
                break
            if self._enough_places():
                log.info("Already found enough places for --max-places %d; not searching further.", self.cfg.max_places)
                break
            if self.area_bbox:  # start in the middle of the area
                clat, clng = self.area_bbox.center
                rows.sort(key=lambda r: (r["depth"], ((r["south"] + r["north"]) / 2 - clat) ** 2
                                         + ((r["west"] + r["east"]) / 2 - clng) ** 2))
            if self.cfg.max_sectors:
                left = self.cfg.max_sectors - self.sectors_searched
                if left <= 0:
                    log.info("Reached --max-sectors %d", self.cfg.max_sectors)
                    break
                rows = rows[:left]
            log.info("Searching up to %d sectors with %d browsers ...", len(rows), min(len(rows), self.cfg.workers))
            self.run_pool(rows, self.process_sector, self.cfg.workers)
            c = self.store.counts()
            log.info("Progress: sectors done %d, waiting %d | places found %d",
                     c["sectors_done"], c["sectors_pending"], c["places"])

    # -- phase 2: place pages (details that are still missing, and reviews) --------
    def _needs_page(self, r: sqlite3.Row) -> bool:
        if r["status"] == "pending":
            return r["attempts"] < 3
        if r["status"] != "done" or not self.cfg.max_reviews or r["reviews_status"] or r["review_attempts"] >= 3:
            return False
        if self.hidden_reviews >= MAX_HIDDEN_REVIEWS:
            return False
        return may_have_reviews(json.loads(r["data"]) if r["data"] else {})

    def process_place(self, br: Browser, row: sqlite3.Row) -> None:
        if not self._needs_page(row):  # Google started hiding reviews since this round was planned
            return
        self.pace.wait(br.worker_id)
        if self.cfg.stop.is_set():
            return
        st = self.store
        key = row["key"]
        # a place whose details are already saved only needs reviews, and stays 'done' whatever happens
        done = row["status"] == "done"
        tries = "review_attempts" if done else "attempts"
        st.x(f"UPDATE places SET {tries}={tries}+1" + ("" if done else ", status='running'") + " WHERE key=?", (key,))
        try:
            res = scrape_place(br, self.cfg, row)
        except Exception as e:  # noqa: BLE001
            blocked = isinstance(e, Blocked)
            if blocked or self.cfg.stop.is_set():  # not this place's fault
                st.x(f"UPDATE places SET {tries}={tries}-1" + ("" if done else ", status='pending', error=?") + " WHERE key=?",
                     (key,) if done else ("blocked" if blocked else None, key))
                if blocked:
                    self._on_block(br, f"place {row['name']}: {e}")
                return
            last = row[tries] + 1 >= 3
            if done:
                st.x("UPDATE places SET reviews_status=? WHERE key=?", ("failed" if last else None, key))
            else:
                st.x("UPDATE places SET status=?, error=? WHERE key=?", ("failed" if last else "pending", str(e)[:300], key))
            log.warning("[w%d] place %r error: %s", br.worker_id, row["name"], str(e)[:200])
            self.pace.trouble(br.worker_id, 1.5)
            if not isinstance(e, NotLoaded) or row[tries]:
                br.quit()
            return
        self._ok()
        self.pace.loaded(br.worker_id, br.load_secs)
        self._place_read(br, row, res)

    def _place_read(self, br: Browser, row: sqlite3.Row, res: dict) -> None:
        self._save_place(row, res)
        if res.get("reviews_hidden"):
            self.hidden_reviews += 1
            if self.hidden_reviews == MAX_HIDDEN_REVIEWS:
                log.warning("Google hides the reviews of every place now (not signed in), so no more pages are opened for "
                            "reviews. Use signed-in mode (see README) or run the same command again later.")
        elif res["reviews"]:
            self.hidden_reviews = 0
        d = res["data"]
        log.info("[w%d] %s | %s | %s | %d reviews", br.worker_id, d.get("name"), d.get("phone") or "-",
                 d.get("website") or "-", len(res["reviews"]))

    def _save_place(self, row: sqlite3.Row, res: dict) -> None:
        old = json.loads(row["data"]) if row["data"] else {}
        d = {**old, **{k: v for k, v in res["data"].items() if v not in (None, "") or k not in old}}
        reviews_status = None
        if self.cfg.max_reviews:
            reviews_status = "done" if res["reviews"] or not may_have_reviews(d) else "empty"
        match = row["area_match"]
        if match is None and self.want_area:
            match = match_area(self.want_area, json.loads(row["area_names"] or "[]"), row["neighbourhood"], d.get("address"))
        self.store.x("UPDATE places SET status='done', error=NULL, data=?, reviews=?, reviews_status=?, area_match=?,"
                     " source=COALESCE(source, 'page'), name=?, updated=? WHERE key=?",
                     (json.dumps(d, ensure_ascii=False), json.dumps(res["reviews"], ensure_ascii=False), reviews_status,
                      match, d.get("name") or row["name"], now_iso(), row["key"]))
        if old and d.get("website") and not old.get("website"):
            self.store.x("UPDATE places SET email_status='pending' WHERE key=? AND email_status='none'", (row["key"],))

    def phase_places(self) -> None:
        for _ in range(6):  # places that failed are tried again in the next round
            if self.cfg.stop.is_set():
                break
            rows = [r for r in self._selected() if self._needs_page(r)]
            if not rows:
                break
            reviews = sum(1 for r in rows if r["status"] == "done")
            log.info("Opening %d place pages with %d browsers (%d for missing details%s) ...", len(rows),
                     min(len(rows), self.cfg.workers), len(rows) - reviews,
                     f", {reviews} only for reviews" if reviews else "")
            self.run_pool(rows, self.process_place, self.cfg.workers)

    # -- emails (in the background) -------------------------------------------------
    def places_for_emails(self, last_round: bool) -> list[sqlite3.Row]:
        if self.want_area and not self.cfg.keep_outside and not last_round and not names_usable(self.store):
            return []  # not known yet which places are in the area
        cols = "key, name, data, status, email_status, lat, lng, area_match"
        return [r for r in self._selected(cols) if r["status"] == "done" and r["email_status"] == "pending"]

    # -- all ------------------------------------------------------------------------
    def run(self) -> None:
        emails = None if self.cfg.skip_emails else EmailFinder(self)
        try:
            self.prepare_area()
            if emails:
                emails.start()
            self.phase_sectors()
            if not self.cfg.stop.is_set():
                self.phase_places()
            self.close()
            if emails:
                emails.finish()  # also after a Google block: business websites are not affected by it
        except BaseException:
            self.cfg.stop.set()
            raise
        finally:
            self.close()
            if emails:
                emails.stop()


# ----------------------------------------------------------------------------------
# Login helper (signed-in mode)
# ----------------------------------------------------------------------------------


def run_login(cfg: Config) -> None:
    chrome = find_chrome(cfg.chrome_binary)
    if not chrome:
        raise SystemExit("Chrome not found. Pass --chrome-binary with the path to chrome.exe")
    print("\nSigned-in mode setup")
    print("--------------------")
    print(f"A normal Chrome window opens {cfg.workers} time(s), one per parallel browser.")
    print("In each one, sign in to your Google account yourself, open Google Maps once,")
    print("then close that Chrome window and press Enter here. This is needed only once.\n")
    print("Tip: use a spare Google account. Google's terms don't allow automated scraping,")
    print("and an account used for it can be restricted.\n")
    for i in range(cfg.workers):
        d = os.path.abspath(os.path.join(cfg.profile_dir, f"worker{i}"))
        os.makedirs(d, exist_ok=True)
        print(f"[{i + 1}/{cfg.workers}] Opening Chrome with profile {d}")
        proc = subprocess.Popen([chrome, f"--user-data-dir={d}", "--no-first-run", "--no-default-browser-check",
                                 "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Fwww.google.com%2Fmaps"])
        input("    Signed in and closed the window? Press Enter to continue ... ")
        if proc.poll() is None:
            print("    (Chrome is still open; please close it so the scraper can use this profile.)")
            input("    Press Enter once it's closed ... ")
    print("\nDone. Now run the scraper with the same --profile-dir to use these signed-in browsers.")


# ----------------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Scrape Google Maps businesses for a category in an area (grid search, parallel, resumable).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("search", nargs="?", help='e.g. "restaurants in Lahore" (or use --category and --area)')
    p.add_argument("--category", help="what to search for, e.g. restaurants, hospitals, gyms")
    p.add_argument("--area", help="where, e.g. 'Lahore' or 'Gulberg, Lahore'")
    p.add_argument("--bbox", help="skip the area lookup: south,west,north,east in degrees")
    p.add_argument("--workers", type=int, default=None,
                   help="parallel Chrome browsers (default 4 with proxies, 3 without)")
    p.add_argument("--max-reviews", type=int, default=20, help="reviews per place. 0 = none, which is faster")
    p.add_argument("--review-sort", choices=["relevant", "newest"], default="relevant")
    p.add_argument("--cell-km", type=float, default=2.0, help="starting sector size in km")
    p.add_argument("--min-cell-km", type=float, default=0.25, help="smallest sector size in km")
    p.add_argument("--split-at", type=int, default=18,
                   help="split a sector into 4 when its result list has at least this many places and "
                        "Google did not say 'end of the list'")
    p.add_argument("--proxies", help="text file with one proxy per line (see README)")
    p.add_argument("--delay", type=float, default=None,
                   help="seconds to pause between pages per browser (default 1 with proxies, 2.5 without)")
    p.add_argument("--out-dir", default="output", help="folder for results and progress")
    p.add_argument("--no-headless", action="store_true", help="show the Chrome windows")
    p.add_argument("--load-images", action="store_true", help="load images (slower; off by default)")
    p.add_argument("--profile-dir", help="folder with signed-in Chrome profiles (see --login)")
    p.add_argument("--login", action="store_true", help="set up signed-in Chrome profiles, then exit")
    p.add_argument("--skip-emails", action="store_true", help="don't visit websites for emails")
    p.add_argument("--keep-outside", action="store_true", 
                   help="keep places found outside the area boundary or in another neighbourhood")
    p.add_argument("--max-sectors", type=int, default=0, help="stop after this many sector searches (testing)")
    p.add_argument("--max-places", type=int, default=0, 
                   help="collect at most this many places (0 = all places in the area)")
    p.add_argument("--fresh", action="store_true", help="delete saved progress for this search and start over")
    p.add_argument("--export-only", action="store_true", help="just write CSV/Excel from saved progress")
    p.add_argument("--chrome-binary", help="path to chrome.exe if it isn't found automatically")
    p.add_argument("--chromedriver", help="path to chromedriver (normally downloaded automatically)")
    p.add_argument("--chrome-arg", action="append", default=[], help="extra Chrome flag (repeatable)")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--version", action="version", version=__version__)
    a = p.parse_args(argv)
    if a.search and not (a.category and a.area):
        m = re.match(r"^(.*?)\s+(?:in|near|around)\s+(.+)$", a.search.strip(), re.I)
        if m:
            a.category = a.category or m.group(1).strip()
            a.area = a.area or m.group(2).strip()
        else:
            a.category = a.category or a.search.strip()
    if not a.login and sys.stdin and sys.stdin.isatty():  # started without a full search: ask for it
        if not a.category:
            a.category = input("What do you want to find (for example hospitals)? ").strip()
        if not (a.area or a.bbox):
            a.area = input("In which area (for example Thokar Niaz Baig, Lahore)? ").strip()
    if not a.login and not (a.category and (a.area or a.bbox)):
        p.error('give a search like "restaurants in Lahore", or --category and --area')
    return a


def setup_logging(path: str | None, verbose: bool) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.DEBUG)
    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    if path:
        fh = logging.FileHandler(path, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        root.addHandler(fh)
    for noisy in ("selenium", "urllib3", "WDM"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main(argv: list[str] | None = None, browser_factory: Callable | None = None) -> dict:
    a = parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows console + Urdu names
    except Exception:  # noqa: BLE001
        pass
    bbox = None
    if a.bbox:
        s, w, n, e = (float(x) for x in a.bbox.split(","))
        bbox = BBox(s, w, n, e)
    proxies = ProxyPool.from_file(a.proxies)
    delay = a.delay if a.delay is not None else (1.0 if len(proxies) else 2.5)
    job = slugify(f"{a.category or 'login'}_{a.area or a.bbox or ''}")
    out_dir = os.path.join(a.out_dir, job)
    cfg = Config(category=a.category or "", area=a.area or "", out_dir=out_dir, workers=max(1, a.workers or (4 if len(proxies) else 3)),
                 headless=not a.no_headless, max_reviews=max(0, a.max_reviews), review_sort=a.review_sort,
                 cell_km=a.cell_km, min_cell_km=a.min_cell_km, split_at=a.split_at, delay=delay,
                 max_sectors=a.max_sectors, max_places=a.max_places, skip_emails=a.skip_emails,
                 keep_outside=a.keep_outside, bbox=bbox, profile_dir=a.profile_dir,
                 chrome_binary=a.chrome_binary, chromedriver=a.chromedriver, load_images=a.load_images,
                 extra_chrome_args=a.chrome_arg)
    if a.login:
        cfg.profile_dir = cfg.profile_dir or "chrome_profiles"
        setup_logging(None, a.verbose)
        run_login(cfg)
        return {}
    if a.fresh and os.path.isdir(out_dir):
        for name in ("progress.db", "progress.db-wal", "progress.db-shm"):
            fp = os.path.join(out_dir, name)
            if os.path.exists(fp):
                os.remove(fp)
    os.makedirs(out_dir, exist_ok=True)
    setup_logging(os.path.join(out_dir, "scraper.log"), a.verbose)
    log.info("Google Maps scraper %s | %r in %r | %d browsers | %d proxies | %s",
             __version__, cfg.category, cfg.area or a.bbox, cfg.workers, len(proxies),
             f"max {cfg.max_reviews} reviews" if cfg.max_reviews else "no reviews (--max-reviews 0)")
    store = Store(os.path.join(out_dir, "progress.db"))
    saved_query = store.get_meta("query")
    if saved_query and saved_query != {"category": cfg.category, "area": cfg.area}:
        log.warning("This folder holds progress for %s; continuing it.", saved_query)
    store.set_meta("query", {"category": cfg.category, "area": cfg.area})
    runner = Runner(cfg, store, proxies, browser_factory=(lambda i: browser_factory(cfg, i, proxies)) if browser_factory else None)
    started = time.time()
    error = ""
    if not a.export_only:
        try:
            runner.run()
        except KeyboardInterrupt:
            cfg.stop.set()
            log.warning("Stopped by you (Ctrl+C). Progress is saved; run the same command to continue.")
            runner.close()
        except Exception as e:  # noqa: BLE001
            cfg.stop.set()
            error = str(e) or type(e).__name__
            log.exception("The run stopped because of an error. What was found so far is saved: %s", e)
    saved_area = store.get_meta("area") or {}
    area_bbox, geom, approx = load_area(saved_area)
    want = cfg.area.split(",")[0].strip() if approx else ""
    if want:
        update_area_matches(store, want)
    by_name = bool(want) and names_usable(store)
    c = store.counts()
    info = {"query": f"{cfg.category} in {cfg.area or a.bbox}", "area": saved_area.get("name"),
            "exported_at": now_iso(), **c,
            "note": ("Google showed its limited (signed-out) view: result lists and reviews were capped by Google."
                     if runner.limited_seen else "")}
    res = export(store, out_dir, area_bbox, geom, cfg.keep_outside, info, by_name, cfg.max_places)
    proxies.close()
    log.info("Done in %.1f min. Sectors %d done / %d waiting / %d failed. Places %d found, %d read, %d failed.",
             (time.time() - started) / 60, c["sectors_done"], c["sectors_pending"], c["sectors_failed"],
             c["places"], c["places_done"], c["places_failed"])
    log.info("Saved %d places (%d with full details, the rest only name and location) to:\n  %s\n  %s\n  %s (%d reviews)",
             res["rows"], res["rows_read"], res["csv"], res["xlsx"],
             res["reviews_csv"], res["reviews"])
    if res["rows"] < c["places"]:
        log.info("Left out %d places: outside %s%s. They stay in progress.db.", c["places"] - res["rows"],
                 want or "the boundary of the area", f", or more than --max-places {cfg.max_places}" if cfg.max_places else "")
    if want and c["places"] and not cfg.keep_outside:
        if not by_name:
            log.warning("No place is listed by Google under the name %r, so everything in the searched box was kept.", want)
        else:
            unknown = sum(1 for r in store.q("SELECT lat, lng FROM places WHERE area_match IS NULL")
                          if inside_area(r["lat"], r["lng"], None, area_bbox, geom, True))
            if unknown:
                log.info("Kept %d places in the searched box although Google gave no neighbourhood name for them.", unknown)
    unread = res["rows"] - res["rows_read"]  # places outside the area don't count
    if cfg.max_places and res["rows"] >= cfg.max_places:
        log.info("Reached --max-places %d. For more, run again with a higher number or without it.", cfg.max_places)
    elif c["sectors_pending"] or unread:
        log.info("Some work is still waiting. Run the same command again to continue where it stopped.")
    return {"counts": c, "export": res, "error": error}


if __name__ == "__main__":
    sys.exit(1 if main().get("error") else 0)
