# Web Scraper

A config-driven, CSS-selector-based HTTP scraper for marketplace and classifieds
sites. It ships with adapters for **Facebook Marketplace**, **eBay**, and
**Craigslist**, persists results incrementally to SQLite, and includes an
interactive CLI, saved queries, watch mode, cookie import, offline parsing, and
a local interactive web UI.

Version 2 uses **`curl_cffi`** for browser-like TLS/HTTP2 impersonation and
**BeautifulSoup/SoupSieve** for extraction. It does **not** use Playwright,
Selenium, Chromium, or any browser automation. No HTTP client can guarantee
that a site will never challenge it; this project tries to look like a normal
browser HTTP session, supports imported browser cookies and proxies, and fails
clearly when blocked instead of returning garbage.

## Supported Sites

| Site | Aliases | `--location` | Pagination | HTTP profile |
| --- | --- | --- | --- | --- |
| `facebook_marketplace` | `facebook`, `fb`, `fb_marketplace`, `marketplace` | Marketplace region slug (`toronto`, `nyc`) | `none` | `chrome` |
| `ebay` | `e_bay` | Optional postal code (`_stpos`) | `url` (`_pgn`, max 5 pages) | `firefox` + homepage warm-up |
| `craigslist` | `cl` | Region subdomain (`toronto`, `sfbay`, `newyork`) | `url` (`s`, step 120, max 5 pages) | `chrome` |

Live-site notes:

- **Facebook Marketplace:** the public first page is usually fetchable over
  plain HTTP (about 12-24 listings) without cookies. Marketplace pages do not
  expose a server-side next page to plain HTTP clients, so pagination is
  `none`. Some sessions or regions get a login wall or CAPTCHA; import browser
  cookies with `webscraper cookies import` if that happens.
- **eBay:** `https://www.ebay.ca` is the default because `www.ebay.com`
  frequently returns a JavaScript-only "Pardon Our Interruption" challenge.
  eBay can still challenge repeated requests from the same connection; wait,
  use `--proxy`, or try another regional domain via a custom config.
- **Craigslist:** search pages use regional subdomains. The current and legacy
  card layouts are both supported. Advancing the `s` offset can return an
  identical page, which the engine detects and stops on.

## Features

- **Declarative site configs (YAML):** card selectors, ordered field selector
  chains, pagination, blockers, throttling, HTTP impersonation, URL rules, and
  session setup.
- **Adapter architecture:** `BaseScraper` owns the HTTP engine; site classes
  only build search URLs, define listing-ID patterns, and apply small
  post-processing hooks.
- **Resilient extraction:** first non-empty CSS selector wins, with regex
  filtering/grouping, own-text extraction, `@self` card-root selectors, and
  exclusions.
- **HTTP transport:** `curl_cffi` impersonation profiles, optional warm-up
  requests, cookie persistence, custom headers, proxy support, retries with
  `Retry-After` handling, and pacing.
- **Blocker detection:** detects login redirects/dialogs, CAPTCHA elements,
  anti-bot challenge pages, and HTTP 401/403/429 responses, raising a clear
  `AccessBlockedError`.
- **SQLite persistence:** saved queries, listings, query/listing links, runs,
  and price history. Listings are committed as they arrive during a run.
- **Interactive mode:** type one or more item names and watch them get scraped,
  displayed, and saved immediately.
- **Watch mode:** re-run saved active queries on an interval while the database
  keeps updating.
- **Local interactive web UI:** browser-based search and scrape forms, listing
  browsing with filters, exports, saved-query management, run history, and
  cookie import/clear. Served entirely by the Python standard library with no
  frontend build step, CDN, or external assets.
- **Compatible exports:** JSON, JSONL, and CSV for live scrapes, DB queries, or
  the web UI listings view.
- **Offline tooling:** `parse` extracts listings from saved HTML and
  `validate-config` checks a YAML config without network access.

## Requirements

- Python 3.10+ (developed and tested on Python 3.12)
- `curl_cffi` (no browser binaries or Playwright install required)
- `uv` (recommended) or `pip`

## Installation

Using `uv`:

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
```

Using `pip`:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

After an editable install the `webscraper` command is available in the virtual
environment (or run `python -m webscraper`).

## Quick Start

### 1. Optional: import browser cookies

Crawling works without cookies in many cases, but sites may require a logged-in
or challenged browser session. Log in with your normal browser, export the
site's cookies in any of these formats, and import them:

- Netscape `cookies.txt` (browser extensions such as "Get cookies.txt LOCALLY")
- Playwright storage-state JSON (`{"cookies": [...], "origins": [...]}`)
- A JSON list of cookie objects
- A JSON object mapping cookie names to values
- A raw `Cookie: name=value; other=value` header

```bash
webscraper cookies import facebook cookies.txt
webscraper cookies import ebay --domain .ebay.ca cookies.txt
webscraper cookies show facebook       # metadata only; values are hidden
webscraper cookies clear facebook      # delete the saved session
```

The normalized session is written atomically with mode `0600` to the site's
`session.state_file` (default `sessions/<site>.json`). This file contains
authentication cookies and is git-ignored. Do not commit or share it. Re-import
fresh cookies when a session expires.

### 2. Dry-run a request

```bash
webscraper scrape facebook -q "road bike" -l toronto --dry-run
```

Prints the resolved start URL, pagination strategy, session path,
impersonation profile, limits, and database path as JSON without making network
requests or creating the database.

### 3. Scrape

Facebook Marketplace:

```bash
webscraper scrape facebook -q "road bike" -l toronto --max-items 50 -f json csv -o outputs
```

eBay (optional `-l` postal code is passed as `_stpos`):

```bash
webscraper scrape ebay -q "trek domane" --max-items 40 -f json csv
webscraper scrape ebay -q "trek domane" -l "M5V 2T6"
```

Craigslist (`-l` is the regional subdomain):

```bash
webscraper scrape craigslist -q "road bike" -l sfbay --max-pages 2 -f json jsonl
```

Direct search URL:

```bash
webscraper scrape ebay --url "https://www.ebay.ca/sch/i.html?_nkw=road+bike" --max-pages 1
```

Every scrape saves/updates the query, writes each listing to SQLite as it
arrives (linked to the query and recorded in price history when price changes),
records a run row, exports the requested files, and prints a JSON summary to
stdout.

### 4. Interactive item names

```bash
webscraper interactive -s craigslist -l sfbay --max-items 25
webscraper interactive          # prompts for site, location, and item names
```

Enter item names one at a time or comma-separated (`road bike, mountain bike`),
then leave a blank line (or press Ctrl-D) to finish. Each item is scraped,
printed, and saved to SQLite immediately.

### 5. Saved queries and watch mode

```bash
webscraper queries add ebay -q "road bike" --max-items 30 --max-pages 2
webscraper queries add facebook -q "road bike" -l toronto
webscraper queries list
webscraper queries run                 # run active saved queries once
webscraper watch --once                # one cycle over active queries
webscraper watch --interval 300        # keep running every 5 minutes
webscraper watch 1 3 --iterations 2    # specific query IDs, two cycles
webscraper queries disable 2
webscraper queries remove 2
```

### 6. Inspect stored data

```bash
webscraper items --site ebay --search "road bike" --min-price 100 --max-price 1500
webscraper items --query-id 1 --json
webscraper items --site craigslist --format csv --output outputs/items.csv
webscraper runs --limit 10
webscraper queries list --json
```

### 7. Open the interactive web UI

```bash
webscraper ui                          # http://127.0.0.1:8765/
webscraper ui --open                   # also open it in your default browser
webscraper ui --host 127.0.0.1 --port 8080 --db data/webscraper.db
webscraper ui --session-dir sessions   # where cookie sessions are read/written
```

`dashboard` is kept as an alias for `ui`:

```bash
webscraper dashboard --port 8080
```

The UI reads fresh SQLite snapshots, auto-refreshes every 5 seconds (toggleable),
and updates while `watch` is writing listings. It has six sections:

- **Overview** – database/query/run counts, the last run, and recent listings/runs.
- **New search** – scrape immediately or save a query without running it, with
  site/location hints, item/page limits, and optional impersonation/proxy/session
  settings. Facebook Marketplace and Craigslist still require a location or
  direct URL.
- **Listings** – filter by site, saved query, text, and price range; paginate;
  open listing URLs; and download the matching rows as CSV, JSON, or JSONL.
- **Saved queries** – run one query, enable/disable it, delete it, or run all
  active queries. Per-query failures are reported without stopping the rest.
- **Runs** – full run history with status, counts, pages, timestamps, warnings,
  and errors.
- **Sessions** – see whether each site has a saved cookie file and inspect cookie
  metadata (names/domains/paths/expiry only — values are never returned), import
  cookies by pasting or loading a local file, and clear a saved session.

The UI has **no authentication** and binds to `127.0.0.1` by default. Keep it on
localhost or put it behind your own authenticated reverse proxy before exposing
it. Starting a scrape or running active queries blocks that request until the
scrape finishes; auto-refresh pauses while an action is in progress.

### Web UI JSON API

The UI is a small static page backed by these same-origin JSON endpoints:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/overview` | Stats, active queries, recent runs/listings, site metadata, last run |
| `GET` | `/api/listings` | Paginated listings; query params `site`, `query_id`, `search`, `min_price`, `max_price`, `limit` (1–500, default 25), `offset` |
| `GET` | `/api/listings/export` | Download matching listings with the same filters plus `format=csv\|json\|jsonl` (default `json`) |
| `GET` | `/api/runs` | Run history; query params `query_id`, `limit` (1–200, default 50) |
| `GET` | `/api/queries` | Saved queries with listing counts and last status |
| `GET` | `/api/sites` | Supported site metadata |
| `GET` | `/api/sessions` | Per-site session status and cookie metadata only (no cookie values) |
| `POST` | `/api/scrape` | Validate/save a query and scrape it immediately |
| `POST` | `/api/queries` | Save or update a query without scraping |
| `POST` | `/api/queries/{id}/run` | Run one saved query |
| `POST` | `/api/queries/{id}/enable` | Enable a saved query |
| `POST` | `/api/queries/{id}/disable` | Pause a saved query |
| `POST` | `/api/queries/run-active` | Run every active saved query |
| `POST` | `/api/cookies/import` | Import cookies for a site from `text` (plus optional `domain`) |
| `POST` | `/api/cookies/clear` | Delete a site's saved session file |
| `DELETE` | `/api/queries/{id}` | Delete a saved query (stored listings are kept) |

All mutating requests (`POST`/`DELETE`) must include
`X-Requested-With: webscraper-ui`; POST bodies must use
`Content-Type: application/json`, be a JSON object, and stay under 4 MiB.
Errors are JSON (`{"error": "..."}`). Responses set `Cache-Control: no-store`,
`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
`Referrer-Policy: no-referrer`, a restrictive same-origin CSP, and a
`Permissions-Policy` disabling camera/microphone/geolocation. CSV/JSON exports
include database fields and `extra`; CSV `extra` is JSON-encoded.

## CLI Reference

```text
webscraper [--version] {scrape,interactive,watch,queries,items,runs,cookies,ui,dashboard,sites,parse,validate-config} ...
```

### `webscraper scrape SITE`

| Flag | Description |
| --- | --- |
| `site` | Site name or alias (see table above) |
| `-q, --query` | Search query |
| `-l, --location` | Facebook: region slug; Craigslist: region subdomain; eBay: optional postal code |
| `--url` | Direct search URL (alternative to `-q`/`-l`) |
| `--max-items` | Maximum listings to collect (default 50) |
| `--max-pages` | Override the site's page limit |
| `--config` | Custom site YAML config path |
| `--impersonate` | Override HTTP impersonation profile (`chrome`, `firefox`, `safari`, `edge`, ...) |
| `--proxy` | Optional proxy URL, e.g. `http://host:port` or `socks5://host:port` |
| `--session-dir` | Directory for session/cookie files (overrides config `state_file` path) |
| `--no-save-session` | Do not write cookies back to the session file after scraping |
| `--db` | SQLite database path (default `$WEBSCRAPER_DB` or `data/webscraper.db`) |
| `-f, --format` | One or more of `json`, `csv`, `jsonl` (default `json`) |
| `-o, --output-dir` | Output directory (default `outputs`) |
| `--dry-run` | Validate and print resolved request info as JSON without network or DB writes |
| `-v, --verbose` / `--quiet` | Logging level (logs go to stderr; results go to stdout) |

### `webscraper interactive`

Prompts for site, location, and item names if not supplied. Flags: `-s/--site`,
`-l/--location`, `--max-items`, `--max-pages`, `--show-results` (default 20;
all results are still stored), `--config`, `--impersonate`, `--proxy`,
`--session-dir`, `--db`, `-v/--verbose`, `--quiet`.

### `webscraper watch [IDS ...]`

Runs all active saved queries (or explicit IDs, or `--site` filtered active
queries) repeatedly. Flags: `--interval` seconds (default 300), `--iterations`
(0 = forever), `--once`, `--site`, `--config`, `--impersonate`, `--proxy`,
`--session-dir`, `--db`, `-v/--verbose`, `--quiet`. Per-query errors are
reported and do not stop the cycle.

### `webscraper queries`

- `queries list [--json] [--active] [--site SITE] [--db DB]`
- `queries add SITE [-q QUERY] [-l LOCATION] [--url URL] [--max-items N] [--max-pages N] [--config PATH] [--db DB]` — validates the site/config/URL and saves without scraping.
- `queries remove ID` / `queries enable ID` / `queries disable ID`
- `queries run [IDS ...] [--all] [--site SITE] [--config PATH] [--impersonate PROFILE] [--proxy URL] [--session-dir DIR] [--db DB]` — runs active queries by default, or explicit IDs, or all saved queries including inactive with `--all`.

### `webscraper items`

Filters and exports database listings: `--site`, `--query-id`, `-s/--search`
(title, location, price text), `--min-price`, `--max-price`, `--limit`
(default 50), `--offset`, `--json`, `-f/--format {json,csv,jsonl}`, `-o/--output`,
`--db`. `--output` is required for CSV/JSONL; JSON can go to stdout or a file.
CSV/JSON exports include database fields such as `id`, `first_seen_at`,
`last_seen_at`, and `domain`.

### `webscraper runs`

`--query-id`, `--limit` (default 20), `--json`, `--db`. Shows status, pages,
found/new/updated counts, timestamps, warnings, and errors.

### `webscraper cookies`

- `cookies import SITE FILE [--domain DOMAIN] [--config PATH] [--session-dir DIR]`
- `cookies show SITE [--config PATH] [--session-dir DIR]`
- `cookies clear SITE [--config PATH] [--session-dir DIR]`

### `webscraper ui` (alias: `dashboard`)

Starts the interactive local web UI and API. Flags: `--host` (default
`127.0.0.1`), `--port` (default `8765`), `--db`, `--session-dir`, `--open`
(open the URL in the default browser), `-v/--verbose`, `--quiet`. `dashboard`
is a backward-compatible alias for `ui`.

### `webscraper sites [--json]`

Lists adapters, aliases, login requirements, impersonation profile, base URL,
pagination strategy, and config path.

### `webscraper parse SITE --html FILE`

Parses saved HTML offline (or stdin with `--html -`) using a site config.
Flags: `--base-url` (defaults to config `base_url`), `--config`, `--max-items`,
`-f/--format {json,csv,jsonl}` and `-o/--output` (CSV/JSONL require `--output`;
stdout is JSON only).

### `webscraper validate-config PATH`

Validates a YAML config (unknown keys, selector syntax, pagination
requirements, HTTP settings, session rules, etc.) and prints a JSON summary.

## Database

The default database is `data/webscraper.db` (override with `--db` or the
`WEBSCRAPER_DB` environment variable). It is normal SQLite, opened in WAL mode
with foreign keys enabled so the web UI or external tools can read while a
scrape is writing.

| Table | Purpose |
| --- | --- |
| `queries` | Unique saved `(site, query, location, url)` searches, limits, active flag, last run status/error |
| `listings` | Unique `(site, dedupe_key)` listings with price, URL, location, `first_seen_at`, `last_seen_at`, `extra_json` |
| `query_listings` | Many-to-many links; a listing is stored once even if multiple queries find it |
| `price_history` | One row initially and another whenever price, currency, or price text changes |
| `runs` | Per-query run history: status, pages, found/new/updated counts, warnings, error, timestamps |

Listing dedupe strips URL fragments/query strings for the key (`url:...`) and
falls back to a content hash when no URL exists. Query identity is
case-insensitive for query/location.

## Output and Exports

`scrape` writes `outputs/<site>_<UTC timestamp>.{json,csv,jsonl}` atomically
for each requested format.

### JSON

A metadata envelope around normalized listing objects:

```json
{
  "metadata": {
    "site": "ebay",
    "query": "road bike",
    "location": null,
    "start_url": "https://www.ebay.ca/sch/i.html?_nkw=road+bike&_ipg=60",
    "final_url": "https://www.ebay.ca/sch/i.html?_nkw=road+bike&_ipg=60&_pgn=2",
    "pages_visited": 2,
    "count": 4,
    "warnings": [],
    "started_at": "2026-01-01T00:00:00Z",
    "finished_at": "2026-01-01T00:00:12Z",
    "duration_seconds": 12.345
  },
  "count": 4,
  "listings": [
    {
      "site": "ebay",
      "title": "Trek Domane SL5 Carbon Road Bike",
      "url": "https://www.ebay.ca/itm/234567890123",
      "price": 1250.0,
      "currency": "CAD",
      "price_raw": "C $1,250.00",
      "location": "from Canada",
      "image": "https://i.ebayimg.com/images/g/bbb/s-l225.jpg",
      "listed_at": "2d left",
      "listing_id": "234567890123",
      "scraped_at": "2026-01-01T00:00:08Z",
      "extra": {}
    }
  ]
}
```

### JSONL

One `Listing` JSON object per line (no metadata envelope).

### CSV

Stable column order:

```text
site,title,price,currency,price_raw,location,url,image,listed_at,listing_id,scraped_at,extra
```

`extra` is JSON-encoded. Prices are normalized to floats while `price_raw` keeps
the original text; `currency` is inferred from the price text or the config's
`default_currency` when a numeric price exists.

## Architecture

```text
src/webscraper/
  cli.py            argparse CLI commands and JSON summaries
  config.py         frozen dataclasses + YAML loader/validator
  http_client.py    curl_cffi session, impersonation, warm-up, retries, cookies
  cookies.py        cookie file formats and session persistence
  db.py             SQLite schema, incremental persistence, export fields
  webui.py          stdlib interactive web UI, JSON API, embedded HTML/CSS/JS
  dashboard.py      backward-compatible aliases for the web UI
  base.py           generic HTTP scraping engine and pagination
  selector.py       CSS/SoupSieve extraction and validation
  normalize.py      text cleanup, price/currency parsing, URL normalization
  models.py         Listing, ScrapeRequest, ScrapeResult, ListingCollector
  parser.py         HTML cards -> Listing objects
  exporters.py      atomic JSON/JSONL/CSV writers
  exceptions.py     typed error hierarchy (ScraperError subclasses)
  sites/
    facebook.py     URL building + listing ID pattern
    ebay.py         URL building, "Shop on eBay" filtering
    craigslist.py   region validation + URL building
    registry.py     adapter lookup by name/alias and factory
  site_configs/
    facebook_marketplace.yaml
    ebay.yaml
    craigslist.yaml
tests/              offline tests + HTML fixtures; test_live.py is opt-in
```

Scrape flow:

1. CLI loads the adapter and config, builds a `ScrapeRequest`, and resolves the
   start URL. In DB-backed commands the query is saved/updated first.
2. `BaseScraper.scrape` creates an `HttpClient` (loading saved cookies if the
   session file exists), checks login-session warnings, and begins fetching.
3. For each page, the engine retries transient errors, applies blockers,
   recognizes no-results markers, selects cards with SoupSieve, and parses
   fields. Each listing is passed to a callback that commits it to SQLite
   immediately.
4. Site `postprocess_listing` hooks add listing IDs and drop junk rows.
5. Pagination (`none`, `url`, or `next`) advances until `max_items`, page
   limits, no-results markers, repeated/empty pages, or a missing next link.
6. Cookies are saved back to the session file (unless disabled), exports are
   written, the run row is finished, and a JSON summary is printed.

## Site Configuration

Configs live in `src/webscraper/site_configs/`. A config is validated strictly:
unknown keys are errors. See the three built-in files for complete examples.

```yaml
site: example                         # lowercase letters, digits, underscores
display_name: Example Site
base_url: https://www.example.com
search_url_template: "https://www.example.com/search?q={query}&region={region}&limit={per_page}"
default_currency: USD                 # optional 3-letter ISO code
per_page: 60                          # optional template helper

notes: >
  Free-form documentation for maintainers.

http:
  impersonate: chrome                 # curl_cffi profile: chrome, firefox, safari, edge, ...
  timeout_s: 30                       # 1-300 seconds
  warmup_url: https://www.example.com/   # optional; visited once per host before search
  headers:                            # optional extra request headers
    Accept-Language: en-CA,en;q=0.9

throttle:
  min_delay_s: 1.5                    # random delay between pages
  max_delay_s: 3.0
  navigation_retries: 2               # retries for failed/transient HTTP requests

blockers:                             # raise AccessBlockedError when matched
  - selector: 'iframe[src*="captcha"]'
    message: "CAPTCHA appeared; slow down, import fresh cookies, or use --proxy."
  - url_contains: "/login"
    message: "Redirected to login; import browser cookies first."

session:
  requires_login: false
  login_url: https://www.example.com/login   # required if requires_login is true
  state_file: sessions/{site}.json           # {site} is replaced with canonical site name

pagination:
  strategy: url                       # none | url | next
  max_pages: 5
  empty_pages_to_stop: 2              # stop after N consecutive pages with no new items
  url:                                # required for strategy: url
    param: page
    start: 1
    step: 1                           # non-zero; may be negative
  next:                               # required for strategy: next
    selectors:
      - 'a.pagination__next'
      - 'a[aria-label="Next"]'
    disabled_class_fragment: disabled

url_rules:
  strip_query: true                   # remove query string from listing URLs
  strip_fragment: true
  remove_params:
    - tracking_id

extract:
  card:
    selectors:                        # SoupSieve selectors; all matches are combined
      - 'li.search-result'
      - 'div.search-card'
    exclude_selectors:                # nodes removed before parsing
      - 'div[aria-label="Sponsored"]'
    no_results_selectors:             # matching page means legitimate empty result
      - 'div.no-results:-soup-contains("No listings found")'
    fields:
      title:                          # required field
        selectors:
          - 'h3.title'
          - 'a .name'
      price:
        selectors:
          - 'span.price'
      location:
        selectors:
          - 'span.location'
      url:
        selectors:
          - 'a::attr(href)'
          - '@self::attr(href)'       # when the card itself is the <a>
      image:
        selectors:
          - 'img::attr(src)'
          - 'img::attr(data-src)'
      listed_at:
        selectors:
          - 'time::attr(datetime)'
          - 'time'
```

### Selector dialect

All selectors (`extract.card.selectors`, `exclude_selectors`,
`no_results_selectors`, field selectors, blockers, and `pagination.next`) are
evaluated offline on HTML with BeautifulSoup/SoupSieve. They support standard
CSS plus SoupSieve extensions such as `:-soup-contains("text")`, `:not(...)`,
and `:has(...)`. There are no Playwright-only selectors (`:has-text(...)` is
not available).

Card selectors form a chain for alternative layouts. Matches are combined and
de-duplicated by HTML/node ancestry. Each field accepts either a selector string
or a mapping with these options:

| Option | Meaning |
| --- | --- |
| `selectors` | String or list of CSS selectors, tried in order. The first non-empty value wins. |
| `attr` | Attribute to read instead of text. Default `text`; `own_text` reads only direct text children. |
| `regex` | Regex applied with `search`; extracts the match (whole match if no groups, otherwise `group`, default 1). |
| `group` | Capture group used by `regex` (default 1; 0 is the whole match). |
| `filter_regex` | Value must match this regex or it is skipped. |
| `reject_regex` | Value is skipped if it matches this regex. |
| `all` | Collect every matching node's value from the first selector that yields results and join with `separator`. |
| `separator` | Join string for `all` (default a single space). |

Inline attribute shorthand is supported: `selector::attr(href)` and
`selector::text`. `@self` refers to the card element itself, which is useful
when a card selector targets an anchor element directly (as in the Facebook
Marketplace config).

Supported card fields are `title` (required), `price`, `location`, `url`,
`image`, and `listed_at`. Price strings are normalized to a float plus currency
(for example `US $1,250.00` -> `1250.0 USD`, `C $1,500.00` -> `1500.0 CAD`,
`Free` -> `0.0`); what cannot be parsed stays `None` while `price_raw` preserves
the original text. Configure `default_currency` for sites whose prices omit a
currency prefix (eBay is configured as `CAD`).

### Pagination behavior

- `none`: fetch only the start URL.
- `url`: rewrites the configured query parameter (`start + (n-1) * step`) and
  navigates. Stops at `max_pages`, `max_items`, repeated URLs, no-results
  markers, or after `empty_pages_to_stop` consecutive pages with no new
  listings.
- `next`: reads the next-page link's `href` from the page HTML and navigates to
  it (resolved relative to the current URL). Stops if the next link is
  missing/disabled (`disabled` attr, `aria-disabled="true"`, disabled class on
  the control or its parent), points to the same/already visited URL, or no new
  listings appear for `empty_pages_to_stop` pages.

Before each page after the first, a random delay between `throttle.min_delay_s`
and `throttle.max_delay_s` is applied. HTTP 429/5xx responses and transport
errors are retried up to `navigation_retries` times, honoring `Retry-After`
when present; HTTP 401/403/429 or matching blockers raise `AccessBlockedError`.

### Sessions and cookies

There is no browser login command. Log in with your own browser and import the
cookies, or omit cookies if the site allows public access:

```bash
webscraper cookies import facebook cookies.txt
webscraper cookies import craigslist cookies.txt
```

If `session.requires_login` is true and no session file exists, scraping adds a
warning and continues; the site's blocker config raises `AccessBlockedError` if
a login wall actually appears. At the end of a scrape, cookies from the HTTP
session are written back to the session file unless `--no-save-session` is
used. Session files and `data/` databases are git-ignored by default.

## Adding a New Site

1. Create `src/webscraper/site_configs/<site>.yaml` (use an existing config as a
   template) and validate it:

   ```bash
   webscraper validate-config src/webscraper/site_configs/<site>.yaml
   ```

2. Add an adapter in `src/webscraper/sites/<site>.py`:

   ```python
   from ..base import BaseScraper
   from ..normalize import region_slug


   class ExampleScraper(BaseScraper):
       site_name = "example"
       display_name = "Example Site"
       aliases = ("ex",)
       url_id_patterns = (r"/listing/(\d+)",)

       def build_search_url(self, query, location=None):
           # Validate inputs and format self.config.search_url_template.
           ...
   ```

   Most sites work with the default `BaseScraper.build_search_url` and
   `postprocess_listing`; override only what differs.

3. Register the class in `_SCRAPER_CLASSES` in
   `src/webscraper/sites/registry.py` (and import it there). The config's
   `site` value must match the adapter's `site_name`.

4. Add an HTML fixture under `tests/fixtures/` and tests for parsing, URL
   building, and the config, then run the test suite.

## Debugging Selectors

Marketplaces change markup often. To repair a site without network access:

1. Save the page HTML: use your browser's "Save Page As" / devtools "Copy
   outerHTML", or save a response body from a normal scrape.
2. Run the offline parser against it:

   ```bash
   webscraper parse facebook --html saved_page.html --max-items 5
   webscraper parse ebay --html saved_page.html --format csv --output /tmp/ebay.csv
   cat saved_page.html | webscraper parse cl --html -
   ```

3. Edit the YAML field/card selectors (or copy the YAML and pass `--config`)
   until output looks right, then validate the config and run a live scrape.

Typical failures:

- `No listing cards found ...`: card selectors did not match and no no-results
  marker matched. The page may be blocked, a challenge page, or using new
  markup. Check blockers, refresh cookies, or inspect a saved page.
- `Matched N card(s) ... but extracted no usable listings`: card selectors
  matched but field selectors (usually `title`) did not. Check field chains.
- `AccessBlockedError`: a blocker matched or HTTP 401/403/429 was returned. For
  CAPTCHA/login walls, import fresh browser cookies, slow down, or use
  `--proxy`.
- Empty output from a legitimate empty search: add a `no_results_selectors`
  entry so the page is recognized instead of raising a structure error.

Useful live options: `--dry-run` to inspect the resolved request,
`--impersonate firefox` to change the TLS/HTTP2 profile, and `--proxy` to route
through a different connection.

## Running Tests

```bash
.venv/bin/python -m pytest -q
```

or, with `uv`:

```bash
uv run pytest -q
```

Tests are fully offline: HTTP requests are replaced by fake fetcher/session
doubles (`tests/fakes.py`), and site pages are local HTML fixtures. The suite
covers normalization, selector dialect, config validation, parsing, exporters,
HTTP transport/cookies, SQLite persistence, web UI/API security and actions,
scraping engine behavior, and CLI commands. When `node` is available, the suite
also verifies the embedded frontend JavaScript syntax with `node --check`; it
does not launch a browser.

### Live-site smoke tests

Live tests are opt-in and skipped by the default offline run. They make one
small real search request per site (`max_items=3`, `max_pages=1`), use a
temporary database and session directory, and do not save cookies:

```bash
RUN_LIVE_TESTS=1 .venv/bin/python -m pytest -m live -q
```

Run a subset with a comma-separated list of site names or aliases:

```bash
RUN_LIVE_TESTS=1 LIVE_SITES=ebay,craigslist .venv/bin/python -m pytest -m live -q
```

Defaults are query `road bike`, Facebook location `toronto`, Craigslist
location `sfbay`, and no eBay location. Override them with
`LIVE_<SITE>_QUERY` and `LIVE_<SITE>_LOCATION` variables, for example
`LIVE_FACEBOOK_QUERY="vintage bicycle"` or `LIVE_EBAY_LOCATION="M5V 2T6"`.
Live tests assert at least one valid listing, URL/title sanity, SQLite
persistence, and a successful run record. Access blocks and network failures
are reported as skipped because they depend on the site/IP; parser, config,
or database regressions fail the test. These tests hit third-party sites and
may fail when live markup changes or rate limits apply, so they are not part of
the default offline test run.

## Project Limits and Responsible Use

- This project does not bypass login walls, CAPTCHAs, or bot protections. It
  uses browser-like HTTP impersonation and, optionally, cookies you export from
  your own authenticated browser.
- HTTP impersonation improves compatibility with normal browser endpoints; it
  cannot guarantee that a site will never rate-limit or challenge a connection.
- Respect each site's Terms of Service, robots.txt, and applicable laws. Keep
  concurrency low and leave the built-in throttling in place.
- Facebook Marketplace markup and GraphQL-backed pagination change frequently;
  expect to refresh `facebook_marketplace.yaml` selectors periodically and note
  that plain HTTP currently only reaches the first page. eBay and Craigslist
  also change markup from time to time, but their configs include fallback card
  layouts.
- Session files (`sessions/*.json`) and imported cookie files contain
  authentication secrets. They are git-ignored; never commit or share them.
  The web UI's cookie import writes the site's session file on the machine
  running the server, and `/api/sessions` only returns cookie metadata.
- The web UI/API has no user accounts or authentication and can start scrapes
  and delete saved queries. It binds to `127.0.0.1` by default; do not expose
  it to untrusted networks without adding authentication and TLS in front of it.
- Scraped prices/currencies are best-effort heuristics; validate before using
  them for financial decisions.
