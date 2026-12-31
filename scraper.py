"""Polite, resilient web scraping toolkit.

A small scraping core built around the things that make scrapers safe to
run repeatedly against real sites:

* **robots.txt respect** — checked per domain before fetching (can be
  disabled explicitly, never silently).
* **Per-domain rate limiting** — a minimum delay between requests to the
  same host, so a crawl never hammers a server.
* **Retries with exponential backoff** — transient failures (network
  errors, HTTP 429/5xx) are retried; permanent ones (404 etc.) are not.
* **Structured extraction** — helpers for page title, links, tables and
  prices that return plain Python data you can dump to CSV/JSON.
* **Honest identification** — a descriptive default User-Agent. Rotation
  is available but **off by default**; pretending to be a browser should
  be a deliberate choice, not the default.

Parsing uses BeautifulSoup when installed and falls back to the standard
library ``html.parser`` otherwise, so the toolkit (and its tests) run
anywhere. HTTP uses ``requests`` when available, else ``urllib``.
The session/transport is injectable, which is how the tests mock the
network completely.

Example
-------
>>> scraper = PoliteScraper(min_delay=1.0)
>>> page = scraper.fetch("https://example.com/")
>>> page.title, len(page.links)
('Example Domain', 1)
>>> write_csv([{"title": page.title, "url": page.url}], "out.csv")
"""

from __future__ import annotations

import csv
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Callable, Iterable, Optional, Sequence

try:  # Preferred parser when available
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover - exercised only without bs4
    BeautifulSoup = None  # type: ignore[assignment]

try:  # Preferred HTTP client when available
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore[assignment]

DEFAULT_USER_AGENT = (
    "web-scraping-toolkit/1.0 (+https://github.com/GoodyOG/web-scraping-toolkit)"
)

# A small pool, only used when rotate_user_agent=True is passed explicitly.
USER_AGENT_POOL = [
    DEFAULT_USER_AGENT,
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
]

PRICE_RE = re.compile(
    r"(?:[$€£₦]\s?\d[\d,]*(?:\.\d{1,2})?|\d[\d,]*(?:\.\d{1,2})?\s?(?:USD|EUR|GBP|NGN))"
)


class ScrapeError(RuntimeError):
    """Raised when a page cannot be fetched after retries."""


class RobotsDisallowed(ScrapeError):
    """Raised when robots.txt disallows fetching the URL."""


@dataclass
class Page:
    """One fetched page plus its extracted structure."""

    url: str
    status: int
    html: str
    title: str = ""
    links: list[dict] = field(default_factory=list)   # {text, href}
    tables: list[list[list[str]]] = field(default_factory=list)
    prices: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# HTML extraction (BeautifulSoup if present, stdlib fallback otherwise)
# --------------------------------------------------------------------------

class _StdlibExtractor(HTMLParser):
    """Minimal title/link/table extractor using only the standard library."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self.links: list[dict] = []
        self.tables: list[list[list[str]]] = []
        self._in_title = False
        self._link_href: Optional[str] = None
        self._link_text: list[str] = []
        self._table: Optional[list[list[str]]] = None
        self._row: Optional[list[str]] = None
        self._cell: Optional[list[str]] = None

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "title":
            self._in_title = True
        elif tag == "a" and attr.get("href"):
            self._link_href = urllib.parse.urljoin(self.base_url, attr["href"])
            self._link_text = []
        elif tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "a" and self._link_href is not None:
            self.links.append(
                {"text": " ".join("".join(self._link_text).split()),
                 "href": self._link_href}
            )
            self._link_href = None
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table is not None:
            if self._row:
                self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            self.tables.append(self._table)
            self._table = None

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._link_href is not None:
            self._link_text.append(data)
        if self._cell is not None:
            self._cell.append(data)


def extract(html: str, base_url: str) -> tuple[str, list[dict], list, list[str]]:
    """Return (title, links, tables, prices) extracted from raw HTML."""
    if BeautifulSoup is not None:
        soup = BeautifulSoup(html, "html.parser")
        title = soup.title.get_text(strip=True) if soup.title else ""
        links = [
            {
                "text": a.get_text(" ", strip=True),
                "href": urllib.parse.urljoin(base_url, a["href"]),
            }
            for a in soup.find_all("a", href=True)
        ]
        tables = [
            [
                [cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"])]
                for row in table.find_all("tr")
            ]
            for table in soup.find_all("table")
        ]
        text = soup.get_text(" ")
    else:
        parser = _StdlibExtractor(base_url)
        parser.feed(html)
        title = " ".join(parser.title.split())
        links, tables = parser.links, parser.tables
        text = re.sub(r"<[^>]+>", " ", html)
    prices = PRICE_RE.findall(text)
    return title, links, tables, prices


# --------------------------------------------------------------------------
# The scraper
# --------------------------------------------------------------------------

# transport(url, headers, timeout) -> (status, html)
Transport = Callable[[str, dict, float], tuple[int, str]]


def _default_transport(url: str, headers: dict, timeout: float) -> tuple[int, str]:
    if requests is not None:
        response = requests.get(url, headers=headers, timeout=timeout)
        return response.status_code, response.text
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            return response.status, response.read().decode(charset, "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


class PoliteScraper:
    """Fetch pages politely: robots.txt, rate limit, retries, extraction.

    Parameters
    ----------
    min_delay: minimum seconds between requests to the same domain.
    max_retries: attempts per URL for transient failures (429/5xx/network).
    backoff: base seconds for exponential backoff between retries.
    timeout: per-request timeout in seconds.
    respect_robots: check robots.txt before fetching (default True).
    rotate_user_agent: rotate through USER_AGENT_POOL (default False —
        the honest, descriptive agent is used unless you opt in).
    transport / sleep / clock: injectable for tests.
    """

    def __init__(
        self,
        *,
        min_delay: float = 1.0,
        max_retries: int = 3,
        backoff: float = 0.5,
        timeout: float = 20.0,
        respect_robots: bool = True,
        rotate_user_agent: bool = False,
        user_agent: str = DEFAULT_USER_AGENT,
        transport: Optional[Transport] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.min_delay = min_delay
        self.max_retries = max(1, max_retries)
        self.backoff = backoff
        self.timeout = timeout
        self.respect_robots = respect_robots
        self.rotate_user_agent = rotate_user_agent
        self.user_agent = user_agent
        self.transport = transport or _default_transport
        self.sleep = sleep
        self.clock = clock
        self._last_fetch_at: dict[str, float] = {}
        self._robots_cache: dict[str, Optional[urllib.robotparser.RobotFileParser]] = {}
        self._request_count = 0

    # -- politeness ------------------------------------------------------
    def _check_robots(self, url: str) -> None:
        if not self.respect_robots:
            return
        parsed = urllib.parse.urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._robots_cache:
            parser = urllib.robotparser.RobotFileParser()
            parser.set_url(f"{origin}/robots.txt")
            try:
                parser.read()
            except Exception:
                parser = None  # unreachable robots.txt -> allow, per convention
            self._robots_cache[origin] = parser
        parser = self._robots_cache[origin]
        if parser is not None and not parser.can_fetch(self.user_agent, url):
            raise RobotsDisallowed(f"robots.txt disallows {url}")

    def _respect_rate_limit(self, url: str) -> None:
        domain = urllib.parse.urlparse(url).netloc
        last = self._last_fetch_at.get(domain)
        if last is not None:
            wait = self.min_delay - (self.clock() - last)
            if wait > 0:
                self.sleep(wait)
        self._last_fetch_at[domain] = self.clock()

    def _headers(self) -> dict:
        if self.rotate_user_agent:
            agent = USER_AGENT_POOL[self._request_count % len(USER_AGENT_POOL)]
        else:
            agent = self.user_agent
        self._request_count += 1
        return {"User-Agent": agent, "Accept": "text/html,application/xhtml+xml"}

    # -- fetching ---------------------------------------------------------
    def fetch(self, url: str) -> Page:
        """Fetch one URL and return a Page with extracted structure."""
        self._check_robots(url)
        last_error: Optional[Exception] = None
        for attempt in range(self.max_retries):
            self._respect_rate_limit(url)
            try:
                status, html = self.transport(url, self._headers(), self.timeout)
            except Exception as exc:  # network-level failure: retryable
                last_error = exc
                status, html = 0, ""
            if status == 200:
                title, links, tables, prices = extract(html, url)
                return Page(url=url, status=status, html=html, title=title,
                            links=links, tables=tables, prices=prices)
            if status and status < 500 and status != 429:
                raise ScrapeError(f"{url} returned HTTP {status} (not retrying)")
            last_error = ScrapeError(f"{url} returned HTTP {status}")
            if attempt + 1 < self.max_retries:
                self.sleep(self.backoff * (2 ** attempt))
        raise ScrapeError(f"giving up on {url}: {last_error}")

    def fetch_many(self, urls: Iterable[str]) -> list[Page]:
        """Fetch several URLs sequentially (rate limit applies per domain)."""
        return [self.fetch(url) for url in urls]


# --------------------------------------------------------------------------
# Output helpers
# --------------------------------------------------------------------------

def write_csv(rows: Sequence[dict], path: str) -> None:
    """Write a list of dicts to CSV, columns = union of keys, in order."""
    if not rows:
        open(path, "w").close()
        return
    fieldnames: list[str] = []
    for row in rows:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def write_json(rows: Sequence[dict], path: str) -> None:
    """Write a list of dicts to a pretty-printed JSON file."""
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(list(rows), handle, indent=2, ensure_ascii=False)


if __name__ == "__main__":  # python scraper.py https://example.com/
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else "https://example.com/"
    result = PoliteScraper().fetch(target)
    print(f"{result.status} {result.url}")
    print(f"title: {result.title}")
    print(f"links: {len(result.links)}  tables: {len(result.tables)}  "
          f"prices: {result.prices}")
