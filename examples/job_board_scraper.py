"""Example: extract job listings (title / company / location / link) to CSV.

This is a worked *example* of building on the toolkit, not a scraper for
any specific live board. Job boards all mark up listings differently, so
the selectors below are placeholders — point ``LISTING_URL`` at a board
you are allowed to scrape, inspect its HTML, and adjust the class names
in ``parse_listings`` to match. Always check the site's robots.txt and
terms first; ``PoliteScraper`` enforces robots.txt and rate limiting for
you.

Usage:
    python examples/job_board_scraper.py https://board.example/jobs
    # writes jobs.csv in the current directory
"""

from __future__ import annotations

import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scraper import PoliteScraper, write_csv  # noqa: E402

try:
    from bs4 import BeautifulSoup
except ImportError:  # stdlib fallback keeps the example runnable anywhere
    BeautifulSoup = None  # type: ignore[assignment]


def parse_listings(html: str, base_url: str) -> list[dict]:
    """Extract listings from one results page.

    Placeholder structure assumed (adapt the class names to your target):

        <div class="job-card">
          <h2 class="job-title"><a href="/jobs/123">Backend Developer</a></h2>
          <span class="company">Acme Ltd</span>
          <span class="location">Lagos (Remote)</span>
        </div>
    """
    if BeautifulSoup is not None:
        soup = BeautifulSoup(html, "html.parser")
        listings = []
        for card in soup.select(".job-card"):
            title_el = card.select_one(".job-title a") or card.select_one(".job-title")
            link_el = card.select_one("a[href]")
            company_el = card.select_one(".company")
            location_el = card.select_one(".location")
            if not title_el:
                continue
            listings.append(
                {
                    "title": title_el.get_text(" ", strip=True),
                    "company": company_el.get_text(" ", strip=True) if company_el else "",
                    "location": location_el.get_text(" ", strip=True) if location_el else "",
                    "link": urljoin(base_url, link_el["href"]) if link_el else "",
                }
            )
        return listings
    return _parse_listings_stdlib(html, base_url)


class _CardParser(HTMLParser):
    """Stdlib fallback: pull the same fields out of .job-card blocks."""

    FIELDS = {"job-title": "title", "company": "company", "location": "location"}

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.listings: list[dict] = []
        self._card: dict | None = None
        self._depth = 0
        self._field: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        classes = dict(attrs).get("class", "").split()
        if self._card is None and "job-card" in classes:
            self._card = {"title": "", "company": "", "location": "", "link": ""}
            self._depth = 1
            return
        if self._card is not None:
            self._depth += 1
            for cls, field_name in self.FIELDS.items():
                if cls in classes:
                    self._field, self._text = field_name, []
            if tag == "a" and dict(attrs).get("href") and not self._card["link"]:
                self._card["link"] = urljoin(self.base_url, dict(attrs)["href"])

    def handle_endtag(self, tag):
        if self._card is None:
            return
        if self._field and tag in ("h2", "h3", "span", "div", "p"):
            self._card[self._field] = " ".join("".join(self._text).split())
            self._field = None
        self._depth -= 1
        if self._depth == 0:
            if self._card["title"]:
                self.listings.append(self._card)
            self._card = None

    def handle_data(self, data):
        if self._field:
            self._text.append(data)


def _parse_listings_stdlib(html: str, base_url: str) -> list[dict]:
    parser = _CardParser(base_url)
    parser.feed(html)
    return parser.listings


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    url = argv[1]
    output = argv[2] if len(argv) > 2 else "jobs.csv"

    scraper = PoliteScraper(min_delay=1.0)  # robots.txt + 1s/domain delay
    page = scraper.fetch(url)
    listings = parse_listings(page.html, page.url)

    # De-duplicate by link (boards often repeat promoted listings).
    seen, unique = set(), []
    for job in listings:
        key = job["link"] or (job["title"], job["company"])
        if key not in seen:
            seen.add(key)
            unique.append(job)

    write_csv(unique, output)
    print(f"{len(unique)} listings written to {output}")
    for job in unique:
        print(f"- {job['title']} @ {job['company']} ({job['location']}) {job['link']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
