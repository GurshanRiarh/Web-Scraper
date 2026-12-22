# Web Scraper

A config-driven, CSS-selector-based scraper for marketplace and classifieds
sites. It ships with adapters for **Facebook Marketplace**, **eBay**, and
**Craigslist**, and is structured so new sites can be added with a YAML config
and (usually) a tiny adapter class.

The browser (Playwright/Chromium) is used only to load pages, log in, wait for
cards, and advance pagination. HTML cards are parsed offline with
BeautifulSoup/SoupSieve, which keeps extraction declarative, fast, and easy to
debug without a browser.

## Features

- **Declarative site configs** (YAML): card selectors, field selector chains,
  pagination, blockers, wait timings, throttling, URL rules, and session setup.
- **Adapter architecture**: `BaseScraper` owns the engine; site classes only
  build search URLs, define listing-ID patterns, and apply small post-processing
  hooks.
- **Resilient extraction**: each field has an ordered list of CSS selectors
  (first non-empty wins), supporting text/attribute extraction, regex
  filtering/grouping, own-text extraction, and `@self` card-root selectors.
- **Pagination strategies**: `none`, URL-parameter pagination, next-button
  clicking, and infinite scroll with optional "load more" clicks.
- **Anti-bot awareness**: detects login walls, CAPTCHA iframes, and text
  markers; raises a clear error instead of exporting empty/garbage results.
- **Session persistence**: headed manual login saves Playwright storage state
  (cookies + localStorage) for logged-in sites such as Facebook Marketplace.
- **De-duplication and caps**: listings are de-duplicated by URL (or content
  hash) and capped by `--max-items`.
- **Exports**: JSON (with run metadata), JSONL, and CSV, written atomically.
- **Offline tooling**: `parse` extracts listings from saved/streamed HTML and
  `validate-config` checks a YAML config without touching a browser.
- **Test suite**: 208 offline tests covering normalization, selector dialect,
  config validation, parsing, exporters, adapters, pagination engine behavior,
  and CLI commands (no browser or network required).

## Requirements

- Python 3.10+ (developed and tested on Python 3.12)
- Playwright Chromium binaries for live scraping
- `uv` (recommended) or `pip`

## Installation

Using `uv`:

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
uv run playwright install chromium
```

Using `pip`:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
playwright install chromium
```

If Chromium fails to launch on Linux due to missing system libraries, run:

```bash
playwright install --with-deps chromium
```

After an editable install the `webscraper` command is available in the virtual
environment (or run `python -m webscraper`).

## Quick Start

### 1. Log in to Facebook Marketplace (one time)

```bash
webscraper login facebook
```

A headed Chromium window opens at the site's login URL. Log in manually
(including any 2FA/CAPTCHA), return to the terminal, and press Enter. The
session is saved to `sessions/facebook_marketplace.json`.

This file contains cookies/localStorage and is git-ignored. Do not share it.
Re-run `login` when the session expires.

### 2. Dry-run a request

```bash
webscraper scrape facebook -q "road bike" -l toronto --dry-run
```

This validates flags/config and prints the resolved start URL, pagination
strategy, session path, and limits without launching a browser.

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

Use `--url` instead of `--query`/`--location` to start from a direct search URL:

```bash
webscraper scrape ebay --url "https://www.ebay.com/sch/i.html?_nkw=road+bike" --max-pages 1
```

### 4. Inspect supported sites

```bash
webscraper sites
webscraper sites --json
```

## CLI Reference

```text
webscraper [--version] {scrape,login,sites,parse,validate-config} ...
```

### `webscraper scrape SITE`

| Flag | Description |
| --- | --- |
| `site` | Site name or alias: `facebook` (`fb`, `fb_marketplace`, `marketplace`), `ebay` (`e_bay`), `craigslist` (`cl`) |
| `-q, --query` | Search query |
| `-l, --location` | Facebook: Marketplace region slug (`toronto`, `nyc`); Craigslist: region subdomain (`sfbay`); eBay: optional postal code |
| `--url` | Direct search URL (alternative to `-q`/`-l`) |
| `--max-items` | Maximum listings to collect (default 50) |
| `--max-pages` | Override the site's page limit (for `scroll`, overrides `max_scrolls`) |
| `-f, --format` | One or more of `json`, `csv`, `jsonl` (default `json`) |
| `-o, --output-dir` | Output directory (default `outputs`) |
| `--config` | Custom site YAML config path |
| `--session-dir` | Directory for the session file (overrides the config path, keeping the file name) |
| `--headed` | Show the browser window |
| `--slow-mo-ms` | Slow Playwright actions by N milliseconds |
| `--no-save-session` | Do not write the session back to disk after scraping |
| `--dry-run` | Print resolved request info as JSON and exit |
| `-v, --verbose` / `--quiet` | Logging level (logs go to stderr; command results go to stdout) |

Omit `--query` and pass `--url` if a site's search URL cannot be built from a
query/location pair.

### `webscraper login SITE`

Opens a headed browser at `session.login_url`, waits for you to log in, and
saves storage state to the session file. Only sites whose config defines
`session.login_url` can use this command (currently Facebook Marketplace).

### `webscraper sites [--json]`

Lists adapters, aliases, login requirements, pagination strategies, and config
paths.

### `webscraper parse SITE --html FILE`

Parses saved HTML offline (or stdin with `--html -`) using a site config.

| Flag | Description |
| --- | --- |
| `--html` | Path to an HTML file, or `-` for stdin |
| `--base-url` | Base URL for resolving relative links (defaults to `base_url` in the config) |
| `--config` | Custom site YAML config path |
| `--max-items` | Limit parsed listings |
| `-f, --format` | `json` to stdout, or `json`/`csv`/`jsonl` with `--output` |
| `-o, --output` | Write listings to this file and print a small JSON summary |

### `webscraper validate-config PATH`

Validates a YAML config (unknown keys, selector syntax, pagination
requirements, session rules, etc.) and prints a JSON summary.

## Output

Files are written to `outputs/<site>_<UTC timestamp>.{json,csv,jsonl}` by
default, using atomic replace.

### JSON

```json
{
  "metadata": {
    "site": "ebay",
    "query": "road bike",
    "location": null,
    "start_url": "https://www.ebay.com/sch/i.html?_nkw=road+bike&_ipg=60",
    "final_url": "https://www.ebay.com/sch/i.html?_nkw=road+bike&_ipg=60&_pgn=2",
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
      "url": "https://www.ebay.com/itm/234567890123",
      "price": 1250.0,
      "currency": "USD",
      "price_raw": "US $1,250.00",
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

`extra` is JSON-encoded. Prices are normalized to floats while `price_raw`
keeps the original text; `currency` is inferred from the price text or the
config's `default_currency` when a numeric price exists.

## Architecture

```text
src/webscraper/
  cli.py            argparse CLI commands and JSON summaries
  config.py         frozen dataclasses + YAML loader/validator
  selector.py       CSS selector dialect, field extraction, card selection
  normalize.py      text cleanup, price/currency parsing, URL normalization
  models.py         Listing, ScrapeRequest, ScrapeResult, ListingCollector
  parser.py         HTML cards -> Listing objects
  browser.py        Playwright lifecycle, storage state, navigation retries
  base.py           generic scraping engine (waiting, blockers, pagination)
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
tests/              offline unit/integration tests + HTML fixtures
```

Scrape flow:

1. CLI loads the adapter and config, builds a `ScrapeRequest`, and resolves the
   start URL.
2. `BaseScraper.scrape` opens a browser context (loading saved session state if
   configured) and navigates with retries.
3. On each page the engine checks blockers, waits for a card selector (or a
   no-results marker), reads `outerHTML` for cards across the selector chain,
   and parses them with SoupSieve selectors.
4. Site `postprocess_listing` hooks add listing IDs and drop junk rows.
5. The pagination strategy (`none`, `url`, `click`, `scroll`) advances until
   `max_items`, page limits, empty-page thresholds, or stale scroll rounds.
6. Listings are exported and a JSON summary is printed to stdout.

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

wait:
  card_timeout_ms: 15000              # max wait for a card selector
  settle_ms: 800                      # pause after navigation
  poll_ms: 250                        # polling interval while waiting

throttle:
  min_delay_s: 1.5                    # random delay range between pages
  max_delay_s: 3.0
  navigation_retries: 2               # retries for failed page loads

blockers:                             # raise AccessBlockedError when matched
  - selector: 'iframe[src*="captcha"]'
    message: "CAPTCHA appeared; slow down or solve it in headed mode."
  - url_contains: "/login"
    message: "Redirected to login; run webscraper login example first."

session:
  requires_login: false
  login_url: https://www.example.com/login   # required if requires_login is true
  state_file: sessions/{site}.json           # {site} is replaced with canonical site name

pagination:
  strategy: url                       # none | url | click | scroll
  max_pages: 5                        # used by url/click strategies
  empty_pages_to_stop: 2              # stop after N consecutive pages with no new items
  url:
    param: page
    start: 1
    step: 1
  next:                               # click strategy
    selectors:
      - 'a.pagination__next'
      - 'button[aria-label="Next"]'
    disabled_class_fragment: disabled
  scroll:                             # scroll strategy
    max_scrolls: 15
    pause_ms: 1800
    scroll_fraction: 0.85             # fraction of viewport height per step (jittered)
    stale_rounds: 3                   # stop after N passes with no new listings
    load_more_selectors:
      - 'div[role="button"]:has-text("See more")'

url_rules:
  strip_query: true                   # remove query string from listing URLs
  strip_fragment: true
  remove_params:                      # extra query params to drop
    - tracking_id

extract:
  card:
    selectors:                        # Playwright selectors; all matches are combined
      - 'li.search-result'
      - 'div.search-card'
    exclude_selectors:                # SoupSieve selectors; nodes removed before parsing
      - 'div[aria-label="Sponsored"]'
    no_results_selectors:             # Playwright selectors; visible => legitimate empty page
      - 'div.no-results:has-text("No listings found")'
    fields:
      title:                          # required field
        selectors:
          - 'h3.title'
          - 'a .name'
      price:
        selectors:
          - 'span.price'
          - 'div.price::text'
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

Two selector engines are used depending on the section:

- **BeautifulSoup / SoupSieve**: field `selectors`, `exclude_selectors`.
  Supports standard CSS plus SoupSieve extensions such as
  `:-soup-contains("text")`, `:not(...)`, and `:has(...)`.
- **Playwright**: `extract.card.selectors`, `no_results_selectors`,
  `blockers[].selector`, `pagination.next.selectors`, and
  `load_more_selectors`. Playwright-only pseudo-classes like `:has-text(...)`
  work here.

Card selectors form a chain for alternative layouts. When scraping live pages,
matches from every card selector are combined and de-duplicated by HTML; the
offline parser de-duplicates identical/nested nodes.

Each field accepts either a selector string or a mapping with these options:

| Option | Meaning |
| --- | --- |
| `selectors` | String or list of CSS selectors, tried in order. The first non-empty value wins. |
| `attr` | Attribute to read instead of text. Default `text`; `own_text` reads only direct text children (useful when wrappers contain nested spans). |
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
the original text.

### Pagination behavior

- `none`: fetch only the start URL.
- `url`: rewrites the configured query parameter (`start + (n-1) * step`) and
  navigates. Stops at `max_pages`, `max_items`, repeated URLs, or after
  `empty_pages_to_stop` consecutive pages with no new listings.
- `click`: clicks the first visible next control, waits for URL or content
  signature change to finish, and stops if the control is missing/disabled or
  no new listings appear. Falls back to navigating the control's `href` if the
  click fails.
- `scroll`: scrolls in jittered viewport fractions, optionally clicking a
  load-more button each pass, and re-parses cards after each pass. Stops at
  `max_scrolls` (or `--max-pages`), `max_items`, or after `stale_rounds` passes
  with no new listings. `pages_visited` counts scroll passes.

Before each navigation, a random delay between `throttle.min_delay_s` and
`throttle.max_delay_s` is applied.

### Facebook login and sessions

`facebook_marketplace.yaml` sets `session.requires_login: true` and
`login_url`. When the session file is missing, scraping continues with a warning
because some Marketplace pages may still load; if Facebook redirects to login or
shows a login dialog, a blocker raises `AccessBlockedError` with instructions to
run `webscraper login facebook`. Use `--headed` to watch a run or solve a
CAPTCHA manually.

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
   `src/webscraper/sites/registry.py` (and import it there).

4. Add an HTML fixture under `tests/fixtures/` and tests for parsing, URL
   building, and the config, then run the test suite.

## Debugging Selectors

Marketplaces change markup often. To repair a site without running a browser:

1. Save the rendered page HTML: open the page in a headed browser
   (`webscraper scrape ... --headed --max-pages 1`), use DevTools "Copy
   outerHTML" on the results container, or save from a browser extension.
2. Run the offline parser against it:

   ```bash
   webscraper parse facebook --html saved_page.html --max-items 5
   webscraper parse ebay --html saved_page.html --format csv --output /tmp/ebay.csv
   cat saved_page.html | webscraper parse cl --html -
   ```

3. Edit the YAML field/card selectors (or copy the YAML and pass `--config`)
   until output looks right, then validate the config and run a live scrape.
4. `--html` works with saved fixtures for regression testing too.

Typical failures:

- `No listing cards appeared ... within N ms`: no card selector matched and no
  no-results marker appeared. The page may be blocked, still loading, or using
  new markup. Try `--headed`, check blockers, and inspect card selectors.
- `Matched N card(s) ... but extracted no usable listings`: card selectors
  matched but field selectors (usually `title`) did not. Check field chains.
- `AccessBlockedError`: a blocker config matched. For CAPTCHA/login walls,
  rerun with `--headed` or refresh the saved session.
- Empty output from a legitimate empty search: add a `no_results_selectors`
  entry so the page is recognized instead of timing out.

## Running Tests

```bash
.venv/bin/python -m pytest -q
```

or, with `uv`:

```bash
uv run pytest -q
```

Tests are fully offline: Playwright and network access are replaced by HTML
fixtures and fake browser/page doubles (`tests/fakes.py`).

## Project Limits and Responsible Use

- This project does not bypass login walls, CAPTCHAs, or bot protections. It
  uses a normal browser session that you authenticate yourself.
- Respect each site's Terms of Service, robots.txt, and applicable laws. Keep
  concurrency low and leave the built-in throttling in place.
- Facebook Marketplace layout and class names change frequently; expect to
  refresh `facebook_marketplace.yaml` selectors periodically. eBay and
  Craigslist also change markup from time to time, but their configs already
  include fallback card layouts.
- Session files (`sessions/*.json`) contain authentication cookies. They are
  git-ignored; never commit or share them.
- Scraped prices/currencies are best-effort heuristics; validate before using
  them for financial decisions.
