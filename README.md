# Google Maps business scraper

You give it a category and an area, for example `restaurants in Lahore`. It returns every
business it can find there, with its details, in **CSV and Excel**.

For each place you get: name, other-language name, category, rating, review count,
address, phone, website, **emails** (from the business website), social links, weekly
opening hours, open/closed status, price level, "located in", plus code, latitude,
longitude, Google place id and CID, a Google Maps link, and, if you ask for them, **reviews**
(author, stars, date, text, owner's reply).

No Google API key is needed. It drives real Chrome browsers (Selenium), 3 at a time by default (4 with proxies).

There are two tools in this folder:

- **The Python scraper** (`gmaps_scraper.py`), for whole neighbourhoods and cities. Sections 1 to 8.
- **A Chrome extension** (`extension` folder), for smaller searches in your own Chrome, with
  buttons instead of commands. Section 9.

---

## 1. How it works

1. **Area boundary.** It searches the area on Google Maps and reads the boundary Google draws
   around it (the red dotted line). Only places inside that line are kept. If Google draws none,
   OpenStreetMap is tried. You can also give a box yourself with `--bbox`.
2. **Sectors.** The area is cut into a grid of small squares (2 km by default). Squares
   outside the city boundary are skipped.
3. **Search per sector.** Each square is searched on Google Maps, zoomed in, and the result
   list is scrolled to the end. If Google's list is full (it stops without saying "You've
   reached the end of the list"), that square is split into 4 smaller ones and searched
   again, down to 250 m. This is how you get far more places than one city-wide search.
4. **Duplicates** are removed using Google's own place id.
5. **Details and reviews.** Most details come straight from Google's search answers. For reviews,
   each place is clicked in the result list, which is much faster than opening its page.
6. **Emails.** Google doesn't show emails, so each business website is visited (home page
   plus its contact/about page) and emails and social links are collected.
7. **Export** to `results.csv`, `results.xlsx` and `reviews.csv`.

Everything is saved to a small database (`progress.db`) as it goes. If the run stops for
any reason (Ctrl+C, crash, block, power cut), **run the same command again** and it
continues where it stopped. Nothing is searched twice.

---

## 2. Important: what Google shows without signing in

I checked Google Maps live on 22 Dec 2026. When you're **not signed in**, Google now shows
a "limited view":

- each search list stops at about **20 places** (instead of ~120), and
- each place shows only about **5 reviews**, and in some sessions **none at all**: the review
  count and the Reviews tab are simply missing.

The scraper handles the first point automatically (it just uses smaller sectors, so you
still get all the places, it only takes more searches). For the second point you have two
choices:

- **Normal mode (default):** you get the places, their details and the few reviews Google shows. The column `reviews_limited_by_google` says "yes" for places
  where Google held some back. If Google hides the reviews of 5 places in a row, the scraper stops
  opening pages for reviews and says so. Run the same command later to try those places again.
- **Signed-in mode:** you get the full review list, up to `--max-reviews`. See section 6.

---

## 3. Setup on Windows (one time)

1. **Python.** Open Command Prompt and type `python --version`. If you see 3.10 to 3.13,
   you're fine. If not, install Python from https://www.python.org/downloads/ and tick
   **"Add python.exe to PATH"** during setup.
2. **Chrome** must be installed (you have it). The matching ChromeDriver is downloaded
   automatically by Selenium the first time.
3. Unzip this folder, for example to `C:\maps-scraper`. Open the folder in File Explorer,
   click the address bar, type `cmd` and press Enter. A Command Prompt opens in that folder.
4. Install the packages:

   ```
   python -m pip install -r requirements.txt
   ```

---

## 4. Running it

A small first test (10 places). Chrome runs hidden; no window opens:

```
python gmaps_scraper.py "restaurants in Gulberg III, Lahore" --max-places 10
```

Only add `--no-headless` if you want to watch the Chrome windows.

If you start it with just `python gmaps_scraper.py`, it asks what to find and in which area.

A full run:

```
python gmaps_scraper.py "restaurants in Lahore"
```

More examples:

```
python gmaps_scraper.py "hospitals in Lahore" --workers 4
python gmaps_scraper.py --category "gyms" --area "DHA, Lahore" --max-reviews 20
python gmaps_scraper.py "pharmacies in Lahore" --proxies proxies.txt
python gmaps_scraper.py "cafes" --bbox 31.50,74.33,31.53,74.36
```

Results go to `output\<search name>\`:

| File | What's in it |
|---|---|
| `results.xlsx` | Sheet **Places** (one row per business), sheet **Reviews** (one row per review), sheet **Run info** |
| `results.csv` | Same as the Places sheet. The `reviews` column holds the reviews as a JSON list |
| `reviews.csv` | One row per review, with the place name and place id |
| `scraper.log` | Full log of the run |
| `progress.db` | Saved progress (used to resume) |

To rebuild the CSV/Excel from saved progress without scraping: add `--export-only`.
To throw away saved progress and start again: add `--fresh`.

### How long it takes

Rough numbers for one computer without proxies:

- each sector search: 10 to 20 seconds
- reviews: a few seconds per place for up to 20, much longer for 150. The first place of each list
  can take 20 seconds. `--max-reviews 0` skips reviews
- places outside the boundary cost no extra time
- a neighbourhood like Gulberg: tens of minutes
- all of Lahore for restaurants (thousands of places): many hours, best left running
  overnight. You can stop with Ctrl+C at any time and continue later.

### All options

| Option | Default | Meaning |
|---|---|---|
| `"restaurants in Lahore"` | | category + area in one phrase (`in`, `near` or `around`) |
| `--category`, `--area` | | the same, given separately |
| `--bbox S,W,N,E` | | search this box instead of looking the area up |
| `--workers` | 4 with proxies, 3 without | parallel Chrome browsers |
| `--max-reviews` | 20 | reviews per place (0 = none, which is faster) |
| `--review-sort` | relevant | `relevant` (Google's order) or `newest` |
| `--cell-km` | 2.0 | starting sector size |
| `--min-cell-km` | 0.25 | smallest sector size when splitting |
| `--split-at` | 18 | split a sector when its list has this many places and no "end of list" |
| `--proxies FILE` | | proxy list (section 5) |
| `--delay` | 1 with proxies, 2.5 without | pause in seconds between pages, per browser |
| `--no-headless` | | show the Chrome windows |
| `--profile-dir`, `--login` | | signed-in mode (section 6) |
| `--skip-emails` | | don't visit websites for emails |
| `--keep-outside` | | also keep places outside the area boundary or in another neighbourhood |
| `--max-places` | 0 | collect at most this many places (0 = all in the area) |
| `--max-sectors` | | limit for quick tests |
| `--out-dir` | output | where results go |
| `--chrome-binary`, `--chromedriver` | auto | only if Chrome or ChromeDriver isn't found |

**Language.** The script opens Google Maps with English labels, because it reads labels
such as "Address:" and "Phone:". Business names, addresses and reviews stay exactly as
Google lists them (English, Urdu or anything else).

---

## 5. Proxies (to avoid being blocked)

### Why

Every page the scraper opens comes from your internet connection's IP address. After many
pages from one IP, Google may show an "unusual traffic" page. When that happens the
scraper **does not try to solve it**. It saves progress, waits, restarts that browser
(on another proxy if you have them) and retries the sector or place later. If blocks keep
coming, it stops cleanly and you can run it again later.

With proxies, each browser goes out through a different IP, so blocks are rarer and the
scraper can go faster.

### What kind to buy

Use **residential proxies** (IP addresses of real home connections). Datacenter proxies
are cheap but Google recognises and blocks them quickly.

Look for "**rotating residential**" with **sticky sessions**. Sticky means one IP stays
the same for a few minutes, which is what a browser needs; the IP still changes between
sessions.

Providers people commonly use (check their current prices and plans yourself):

- **Webshare** and **IPRoyal**: cheapest to start with, pay-as-you-go residential plans.
- **Decodo** (formerly Smartproxy): mid-range, reliable.
- **Bright Data** and **Oxylabs**: most reliable, most expensive.

Residential proxies are usually paid **per GB of traffic**. The scraper blocks images by
default, which saves a lot of traffic, but Google Maps pages are still heavy. Start with
the smallest plan, run a test area, and look at the usage in your provider's dashboard
before a city-wide run.

### No API needed

You don't need an API key. After buying, the provider's dashboard shows you:

- a **host** (gateway address), for example `gate.provider.com`
- a **port**, for example `7000`
- a **username** and **password**

Many providers let you add a session name to the username to get sticky sessions, for
example `myuser-session-abc123`. The exact format is shown in their dashboard, usually
under "proxy setup" or "endpoint generator". Choose **HTTP/HTTPS** as protocol (SOCKS5
also works).

### Plug them in

1. Rename `proxies.example.txt` to `proxies.txt`.
2. Put one proxy per line. Best: at least one line per browser (4 lines for 4 workers),
   each with a different session name:

   ```
   gate.provider.com:7000:myuser-session-a1:mypassword
   gate.provider.com:7000:myuser-session-a2:mypassword
   gate.provider.com:7000:myuser-session-a3:mypassword
   gate.provider.com:7000:myuser-session-a4:mypassword
   ```

   Also accepted: `host:port`, `user:pass@host:port`, `http://user:pass@host:port`,
   `socks5://user:pass@host:port`.
3. Run with `--proxies proxies.txt`.

Each browser takes the next proxy from the list. When Google blocks a browser, it moves to
another proxy. The website email step uses the proxies too.

Chrome itself can't log in to a proxy from the command line, so the script starts a tiny
local helper on `127.0.0.1` that adds your username and password for Chrome. You don't
need to do anything for this.

If your provider gives you one rotating address that changes IP on every request (no
sessions), it still works, just put that one line in the file.

### Without proxies

It works, just slower: the default pause is longer and, after a block, it waits 1, 2, 4,
8... minutes (up to 15) before trying again. For a neighbourhood this is usually fine.
For a whole city, proxies help a lot.

---

## 6. Signed-in mode (for full reviews)

Google shows the full review list only to signed-in users. The scraper can use Chrome
profiles that you have signed in to yourself:

```
python gmaps_scraper.py --login --profile-dir chrome_profiles --workers 4
```

A normal Chrome window opens 4 times (one per browser). Each time, sign in to Google
yourself, open Google Maps once, close the window and press Enter in the Command Prompt.
Your password is typed only into Google's own page; the script never sees it.

Then add the same `--profile-dir` to every run, with the number of reviews you want:

```
python gmaps_scraper.py "restaurants in Gulberg III, Lahore" --profile-dir chrome_profiles --max-reviews 150
```

Please read before using it:

- **Use a spare Google account, not your main one.** Google's terms don't allow automated
  scraping, and an account used for it can be restricted.
- Use one account for all 4 profiles or separate ones, your choice.
- If the log still says "limited view", that profile isn't signed in. Run `--login` again.
- Don't open those profiles in your normal Chrome while the scraper runs.

---

## 7. Troubleshooting

- **"Chrome not found" / driver errors:** update Chrome, then run again. Selenium downloads
  the matching driver. You can also pass `--chrome-binary "C:\Program Files\Google\Chrome\Application\chrome.exe"`.
- **Wrong area:** the log says which area Google Maps showed, for example `Google Maps shows
  'Thokar Niaz Baig'`. If it's another one, write the name as Google Maps does. For example,
  "DHA raya, Lahore" opens a golf resort in DHA Phase 6.
- **"Neither Google Maps nor OpenStreetMap has a boundary":** a box around the map view is searched,
  which includes nearby places. Check the spelling, or pass `--bbox` (next point).
- **Area not found or too big:** be more specific ("Gulberg III, Lahore, Pakistan") or pass `--bbox`.
  To get the corners, right-click the bottom-left and top-right corners of the area on
  Google Maps; the first line of the menu is "latitude, longitude". Then pass
  `--bbox south_lat,west_lng,north_lat,east_lng`.
- **Many blocks:** lower `--workers` to 2, raise `--delay` to 4, or add proxies.
- **"open in another program":** the results file was open in Excel, so the results were saved
  under a new name with the date and time.
- **Some places say `failed`:** they are retried 3 times. Run the command again later to
  retry the rest.
- **Very dense areas:** if the log says "list full but sector already at minimum size",
  lower `--min-cell-km` to 0.1.
- **Google changed its page layout:** all the page-reading code is in the `JS_...` blocks
  near the top of `gmaps_scraper.py`, so a fix only touches that part.

---

## 8. Good to know

- Only public information shown on Google Maps and on businesses' own websites is
  collected. Please use it responsibly: scraping is against Google's terms of service,
  and if you plan to email the businesses, follow anti-spam rules (only relevant, opt-out
  respected).
- Emails come from business websites, so places without a website (or with only a
  Facebook page) won't have one.

---

## 9. The Chrome extension

It does the same job inside your own Chrome: you search on Google Maps, it scrolls the list,
collects the places and saves them as Excel or CSV.

### Install (one time)

1. Open `chrome://extensions` and switch on **Developer mode** (top right).
2. Click **Load unpacked** and choose the `extension` folder. Keep that folder where it is.
3. If Google Maps was already open, reload that tab.

### Use

1. Open Google Maps and click the extension's icon. A panel opens at the side.
2. Fill in **Search for** (`hospitals`) and **Area** (`Thokar Niaz Baig, Lahore`).
3. Choose what to collect and press **Start scraping**. It opens the area, reads its boundary, and
   keeps only places inside it. The panel shows which area Google Maps found.
4. **Keep the Maps tab in front.** Chrome doesn't load maps in hidden tabs, so the scrape waits
   while you're in another tab. A separate window for Maps works well.
5. Save with the **Excel** or **CSV** buttons, also while it's still running. Files go to Downloads.

| Option | Meaning |
|---|---|
| At most, places | stops at this many places (0 = all in the area) |
| Scan the whole visible map | only when Area is empty: searches the map you see, part by part |
| Reviews, At most, reviews per place | clicks every place in the list, usually a few seconds each |
| Emails and social links | reads the businesses' websites; Chrome asks for permission the first time |

Everything is saved as it goes. After **Stop**, a closed tab or a restart, press **Resume**.
If Google asks whether you're a robot, the extension pauses. Answer it yourself, wait a while,
then press Resume.

**About signing in.** The extension uses your Chrome as it is. If you're signed in to Google, you
get longer lists and more reviews, but Google can link the scraping to that account, and its terms
don't allow automated scraping. Safer: make a separate Chrome profile and use a spare account, or none.

### For developers

`node extension/tests/unit.test.mjs` runs the unit tests (Node 20 or newer).
