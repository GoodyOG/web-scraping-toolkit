"""Unit tests for scraper.py and the job-board example.

Fully offline: the HTTP transport is mocked and HTML fixtures are local
strings. Run with either:
    python -m unittest test_scraper -v
    python -m pytest test_scraper.py -v
"""

import csv
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "examples"))

from scraper import (  # noqa: E402
    DEFAULT_USER_AGENT,
    PoliteScraper,
    RobotsDisallowed,
    ScrapeError,
    extract,
    write_csv,
    write_json,
)
from job_board_scraper import parse_listings  # noqa: E402

SAMPLE_HTML = """
<html><head><title>  Acme Jobs  </title></head><body>
  <a href="/about">About us</a>
  <a href="https://other.example/x">External</a>
  <table>
    <tr><th>Role</th><th>Pay</th></tr>
    <tr><td>Developer</td><td>$1,200</td></tr>
    <tr><td>Designer</td><td>₦450,000</td></tr>
  </table>
  <p>Plans from $49/month or 120 USD.</p>
</body></html>
"""

JOBS_HTML = """
<html><body>
  <div class="job-card">
    <h2 class="job-title"><a href="/jobs/1">Backend Developer</a></h2>
    <span class="company">Acme Ltd</span>
    <span class="location">Lagos (Remote)</span>
  </div>
  <div class="job-card">
    <h2 class="job-title"><a href="/jobs/2">AI Engineer</a></h2>
    <span class="company">Beta AI</span>
    <span class="location">Abuja</span>
  </div>
</body></html>
"""


class FakeTransport:
    """Replays scripted (status, html) replies or raises scripted errors."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, url, headers, timeout):
        self.calls.append({"url": url, "headers": headers})
        outcome = self.script.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make_scraper(transport, **kwargs):
    kwargs.setdefault("respect_robots", False)  # robots tested separately
    kwargs.setdefault("sleep", lambda _s: None)
    kwargs.setdefault("min_delay", 0)
    return PoliteScraper(transport=transport, **kwargs)


class TestExtract(unittest.TestCase):
    def test_title_links_tables_prices(self):
        title, links, tables, prices = extract(SAMPLE_HTML, "https://acme.example/jobs")
        self.assertEqual(title, "Acme Jobs")
        self.assertEqual(
            links[0], {"text": "About us", "href": "https://acme.example/about"}
        )
        self.assertEqual(links[1]["href"], "https://other.example/x")
        self.assertEqual(tables[0][0], ["Role", "Pay"])
        self.assertEqual(tables[0][1], ["Developer", "$1,200"])
        self.assertIn("$49", prices)
        self.assertIn("₦450,000", prices)


class TestFetch(unittest.TestCase):
    def test_successful_fetch_extracts_structure(self):
        transport = FakeTransport([(200, SAMPLE_HTML)])
        page = make_scraper(transport).fetch("https://acme.example/jobs")
        self.assertEqual(page.status, 200)
        self.assertEqual(page.title, "Acme Jobs")
        self.assertEqual(len(page.links), 2)

    def test_honest_user_agent_by_default(self):
        transport = FakeTransport([(200, SAMPLE_HTML), (200, SAMPLE_HTML)])
        scraper = make_scraper(transport)
        scraper.fetch("https://a.example/")
        scraper.fetch("https://b.example/")
        agents = [c["headers"]["User-Agent"] for c in transport.calls]
        self.assertEqual(agents, [DEFAULT_USER_AGENT, DEFAULT_USER_AGENT])

    def test_user_agent_rotation_only_when_opted_in(self):
        transport = FakeTransport([(200, SAMPLE_HTML)] * 3)
        scraper = make_scraper(transport, rotate_user_agent=True)
        for host in ("a", "b", "c"):
            scraper.fetch(f"https://{host}.example/")
        agents = [c["headers"]["User-Agent"] for c in transport.calls]
        self.assertEqual(len(set(agents)), 3)

    def test_retries_on_500_then_succeeds(self):
        transport = FakeTransport([(500, "boom"), (503, "boom"), (200, SAMPLE_HTML)])
        page = make_scraper(transport, max_retries=3).fetch("https://acme.example/")
        self.assertEqual(page.status, 200)
        self.assertEqual(len(transport.calls), 3)

    def test_retries_on_network_error(self):
        transport = FakeTransport([ConnectionError("reset"), (200, SAMPLE_HTML)])
        page = make_scraper(transport).fetch("https://acme.example/")
        self.assertEqual(page.status, 200)

    def test_404_is_not_retried(self):
        transport = FakeTransport([(404, "nope")])
        with self.assertRaises(ScrapeError):
            make_scraper(transport).fetch("https://acme.example/missing")
        self.assertEqual(len(transport.calls), 1)

    def test_gives_up_after_max_retries(self):
        transport = FakeTransport([(500, "x"), (500, "x")])
        with self.assertRaises(ScrapeError):
            make_scraper(transport, max_retries=2).fetch("https://acme.example/")
        self.assertEqual(len(transport.calls), 2)

    def test_rate_limit_waits_between_same_domain_requests(self):
        sleeps = []
        now = [100.0]
        transport = FakeTransport([(200, SAMPLE_HTML), (200, SAMPLE_HTML)])
        scraper = PoliteScraper(
            transport=transport,
            respect_robots=False,
            min_delay=2.0,
            sleep=sleeps.append,
            clock=lambda: now[0],
        )
        scraper.fetch("https://acme.example/one")
        now[0] += 0.5  # only 0.5s later -> must wait the remaining 1.5s
        scraper.fetch("https://acme.example/two")
        self.assertEqual(sleeps, [1.5])


class TestRobots(unittest.TestCase):
    def test_disallowed_url_raises_before_fetching(self):
        transport = FakeTransport([(200, SAMPLE_HTML)])
        scraper = PoliteScraper(transport=transport, sleep=lambda _s: None,
                                min_delay=0)
        # Pre-seed the robots cache with a disallow-all parser.
        import urllib.robotparser

        parser = urllib.robotparser.RobotFileParser()
        parser.parse(["User-agent: *", "Disallow: /private/"])
        scraper._robots_cache["https://acme.example"] = parser
        with self.assertRaises(RobotsDisallowed):
            scraper.fetch("https://acme.example/private/page")
        self.assertEqual(transport.calls, [])  # never hit the network
        # ...while an allowed path on the same domain goes through.
        page = scraper.fetch("https://acme.example/public")
        self.assertEqual(page.status, 200)


class TestOutputHelpers(unittest.TestCase):
    def test_write_csv_and_json_round_trip(self):
        rows = [
            {"title": "Dev", "company": "Acme"},
            {"title": "AI Eng", "company": "Beta", "location": "Remote"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "out.csv")
            write_csv(rows, csv_path)
            with open(csv_path, newline="", encoding="utf-8") as handle:
                read_back = list(csv.DictReader(handle))
            self.assertEqual(read_back[0]["title"], "Dev")
            self.assertEqual(read_back[1]["location"], "Remote")

            json_path = os.path.join(tmp, "out.json")
            write_json(rows, json_path)
            with open(json_path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), rows)


class TestJobBoardExample(unittest.TestCase):
    def test_parse_listings(self):
        listings = parse_listings(JOBS_HTML, "https://board.example/jobs")
        self.assertEqual(len(listings), 2)
        self.assertEqual(
            listings[0],
            {
                "title": "Backend Developer",
                "company": "Acme Ltd",
                "location": "Lagos (Remote)",
                "link": "https://board.example/jobs/1",
            },
        )
        self.assertEqual(listings[1]["company"], "Beta AI")


if __name__ == "__main__":
    unittest.main()
