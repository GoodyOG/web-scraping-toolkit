# Web Scraping Toolkit

A small, polite, resilient web scraping core in Python — the parts that
make a scraper safe to run repeatedly against real sites, plus structured
extraction to CSV/JSON.

Built as a portfolio project to demonstrate production-minded scraping
design: respect the site, survive transient failures, and return clean
data instead of raw HTML soup.

## What it does

- **robots.txt respect** — checked per domain before any fetch, cached,
  and enforced (a disallowed URL raises before the network is touched).
  Can be disabled explicitly, never silently.
- **Per-domain rate limiting** — a configurable minimum delay between
  requests to the same host, so a crawl never hammers a server.
- **Retries with exponential backoff** — network errors and HTTP 429/5xx
  are retried; permanent failures like 404 are not.
- **Structured extraction** — page title, links (resolved to absolute
  URLs), tables (as rows of cells) and prices, returned as plain Python
  data ready for `write_csv()` / `write_json()`.
- **Honest identification by default** — requests carry a descriptive
  User-Agent naming the toolkit. Browser-style UA rotation exists but is
  **off by default**; it should be a deliberate choice, not the default.
- **Runs anywhere** — uses `requests` + BeautifulSoup when installed and
  falls back to the Python standard library (`urllib` + `html.parser`)
  otherwise, with the same extraction results.

## Repository layout

| Path | What it is |
| --- | --- |
| `scraper.py` | The toolkit: `PoliteScraper`, `extract()`, CSV/JSON writers |
| `examples/job_board_scraper.py` | Worked example: job listings → CSV |
| `test_scraper.py` | Unit tests, fully offline (mocked transport, local fixtures) |
| `requirements.txt` | Optional dependencies (toolkit also runs stdlib-only) |

## Usage

```python
from scraper import PoliteScraper, write_csv

scraper = PoliteScraper(min_delay=1.0)   # robots.txt on, 1s per domain
page = scraper.fetch("https://example.com/")

print(page.title)          # 'Example Domain'
print(page.links)          # [{'text': ..., 'href': 'https://...'}, ...]
print(page.tables)         # [[['Role', 'Pay'], ['Developer', '$1,200']]]
print(page.prices)         # ['$49', ...]

write_csv(
    [{"title": page.title, "url": page.url, "links": len(page.links)}],
    "pages.csv",
)
```

Quick check from the command line:

```bash
python scraper.py https://example.com/
```

### Example: job-board listings to CSV

`examples/job_board_scraper.py` shows the pattern for extracting
structured listings — title, company, location, link — de-duplicating by
link and writing `jobs.csv`. The CSS selectors are documented
placeholders: inspect the board you are permitted to scrape and adapt the
class names. Check the site's robots.txt and terms first;
`PoliteScraper` enforces robots.txt and rate limiting for you.

```bash
python examples/job_board_scraper.py https://board.example/jobs jobs.csv
```

## Design decisions

- **Politeness is the default, evasion is opt-in.** Honest User-Agent,
  robots.txt enforcement and rate limiting are on unless you explicitly
  turn them off.
- **Retry only what's transient.** 429/5xx and network errors retry with
  backoff; a 404 fails fast instead of wasting the site's and your time.
- **Extraction returns data, not soup.** Callers get dicts/lists they can
  diff, store or export, and the parsing layer is swappable
  (BeautifulSoup vs stdlib) without changing call sites.
- **Testable without the network.** The HTTP transport, sleep and clock
  are injectable, so rate limiting, retries and robots handling are all
  unit-tested offline.

## Tests

```bash
python -m unittest test_scraper -v   # or: python -m pytest -v
```

12 tests cover: title/link/table/price extraction, successful fetch,
honest vs rotated User-Agent, retry on 5xx and network errors, no retry
on 404, giving up after max retries, per-domain rate-limit waiting,
robots.txt disallow (with zero network calls), CSV/JSON round-trips, and
the job-board example parser.
