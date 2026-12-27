"""Firecrawl and Tavily behind Scraper.fetch, with every HTTP call faked (no credits, no keys)."""

from __future__ import annotations

import json

import httpx
import pytest

from seedreach.config import Settings
from seedreach.intelligence.crawlers import Budget, CrawlError, Firecrawl, Tavily
from seedreach.intelligence.scraper import ScrapeError, Scraper

HOME = "<html><head><title>Acme</title></head><body><h1>Acme builds release tooling for monorepos</h1>" \
       + "<p>" + "Acme diffs release notes across packages and publishes them. " * 12 + "</p>" \
       + '<a href="/team">Team</a></body></html>'
TEAM = "<html><body><h2>Team</h2><p>Ada Lovelace, co-founder. Write to ada@acme.dev</p></body></html>"
NO_LINKS = "<html><head><title>Acme</title></head><body><p>" + "Acme builds release tooling. " * 20 + "</p></body></html>"


def site(routes: dict[str, tuple[int, str]]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        status, body = routes.get(str(request.url).rstrip("/"), (404, "missing"))
        return httpx.Response(status, text=body, headers={"content-type": "text/html"})
    return httpx.Client(transport=httpx.MockTransport(handler))


def firecrawl(pages: dict[str, tuple[int, str]], calls: list | None = None, limit: int = 10) -> Firecrawl:
    def handler(request: httpx.Request) -> httpx.Response:
        url = json.loads(request.content)["url"].rstrip("/")
        assert request.headers["authorization"] == "Bearer fc-test"
        if calls is not None:
            calls.append(url)
        if url not in pages:
            return httpx.Response(200, json={"success": False, "code": "SCRAPE_DNS_RESOLUTION_ERROR"})
        status, html = pages[url]
        return httpx.Response(200, json={"success": True, "data": {
            "rawHtml": html, "metadata": {"statusCode": status, "url": url}}})
    return Firecrawl("fc-test", Budget(limit), client=httpx.Client(transport=httpx.MockTransport(handler)))


def tavily(results: list[str], calls: list | None = None) -> Tavily:
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(json.loads(request.content)["query"])
        return httpx.Response(200, json={"results": [{"url": u, "title": t, "content": ""} for u, t in results]})
    return Tavily("tvly-test", Budget(5), client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_without_keys_nothing_changes():
    scraper = Scraper(Settings(), client=site({"https://acme.dev": (403, "no")}))
    assert not scraper.firecrawl.enabled and not scraper.tavily.enabled
    with pytest.raises(ScrapeError, match="HTTP 403"):
        scraper.fetch("https://acme.dev")


def test_a_blocked_site_is_read_through_firecrawl_with_the_same_parser():
    scraper = Scraper(Settings(), client=site({"https://acme.dev": (403, "blocked")}),
                      firecrawl=firecrawl({"https://acme.dev": (200, HOME), "https://acme.dev/team": (200, TEAM)}))
    page = scraper.fetch("https://acme.dev")
    assert page.read_with == "firecrawl"
    assert "ada@acme.dev" in page.mailtos and "https://acme.dev/team" in page.pages  # team page found, as usual


def test_a_page_the_site_still_refuses_is_never_used():
    scraper = Scraper(Settings(), client=site({"https://acme.dev": (403, "blocked")}),
                      firecrawl=firecrawl({"https://acme.dev": (403, "<html><body>Access denied</body></html>")}))
    with pytest.raises(ScrapeError, match=r"HTTP 403 for https://acme.dev; Firecrawl: HTTP 403"):
        scraper.fetch("https://acme.dev")


def test_a_thin_page_gets_one_firecrawl_try_and_keeps_the_longer_text():
    thin = "<html><head><title>Acme</title><meta name='description' content='Release tooling'></head><body></body></html>"
    scraper = Scraper(Settings(), client=site({"https://acme.dev": (200, thin)}),
                      firecrawl=firecrawl({"https://acme.dev": (200, NO_LINKS)}))
    page = scraper.fetch("https://acme.dev")
    assert page.read_with == "firecrawl" and "release tooling" in page.text


def test_a_readable_site_never_spends_a_firecrawl_credit():
    calls: list = []
    scraper = Scraper(Settings(), client=site({"https://acme.dev": (200, HOME), "https://acme.dev/team": (200, TEAM)}),
                      firecrawl=firecrawl({}, calls))
    assert scraper.fetch("https://acme.dev").read_with == "scraper" and calls == []


def test_the_firecrawl_budget_stops_paid_reads():
    calls: list = []
    fc = firecrawl({"https://a.dev": (200, NO_LINKS), "https://b.dev": (200, NO_LINKS)}, calls, limit=1)
    scraper = Scraper(Settings(), client=site({}), firecrawl=fc)
    assert scraper.fetch("https://a.dev").read_with == "firecrawl"
    with pytest.raises(ScrapeError, match="budget for this run is spent"):
        scraper.fetch("https://b.dev")
    assert calls == ["https://a.dev"]


def test_tavily_adds_team_pages_from_the_company_site_only():
    queries: list = []
    scraper = Scraper(Settings(), client=site({"https://acme.dev": (200, NO_LINKS), "https://acme.dev/about": (200, TEAM),
                                               "https://acme.dev/our-people": (200, TEAM)}),
                      tavily=tavily([("https://acme.dev/terms", "Terms of service"),
                                     ("https://acme.dev/about", "About Acme"),
                                     ("https://blog.example.com/acme-founders", "The founders of Acme"),
                                     ("https://acme.dev/careers/engineer", "Join the team"),
                                     ("https://acme.dev/our-people", "Our people")], queries))
    page = scraper.fetch("https://acme.dev")
    assert queries == ["site:acme.dev founders team about us contact"]
    # team pages first, then about; never terms, careers or another site's page
    assert page.searched_pages == ["https://acme.dev/our-people", "https://acme.dev/about"]
    assert "ada@acme.dev" in page.mailtos


def test_tavily_is_not_asked_when_the_homepage_links_a_team_page():
    queries: list = []
    scraper = Scraper(Settings(), client=site({"https://acme.dev": (200, HOME), "https://acme.dev/team": (200, TEAM)}),
                      tavily=tavily([("https://acme.dev/about", "About")], queries))
    assert scraper.fetch("https://acme.dev").searched_pages == [] and queries == []


def test_crawler_errors_never_leak_a_key():
    fc = Firecrawl("fc-secret-key", Budget(1),
                   client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401, json={}))))
    with pytest.raises(CrawlError) as err:
        fc.html("https://acme.dev")
    assert "fc-secret-key" not in str(err.value)


def test_a_spent_budget_defers_the_company_instead_of_failing_it():
    from seedreach.intelligence.scraper import ScrapeDeferred

    fc = firecrawl({"https://a.dev": (200, NO_LINKS)}, limit=1)
    scraper = Scraper(Settings(), client=site({}), firecrawl=fc)
    scraper.fetch("https://a.dev")
    with pytest.raises(ScrapeDeferred, match="budget for this run is spent"):
        scraper.fetch("https://b.dev")


def test_the_pipeline_retries_a_deferred_company_next_run(tmp_path):
    from types import SimpleNamespace as NS

    import seedreach.pipeline as pipeline
    from seedreach.db import Database
    from seedreach.intelligence.scraper import ScrapeDeferred

    pipe = pipeline.Pipeline.__new__(pipeline.Pipeline)
    pipe.settings, pipe.db, pipe.dry_run, pipe.include_large = Settings(), Database(tmp_path / "t.db"), False, False
    pipe.run_id, pipe.traces, pipe.founder_pages = "run-1", [], {}
    pipe.company_facts = NS(enabled=False, lookup=lambda d: None)
    pipe.can_read_mail = False

    def spent(url):
        raise ScrapeDeferred("Firecrawl budget for this run is spent (20 pages)")
    pipe.scraper = NS(fetch=spent)
    result = pipe.process("https://acme.dev", "hn")
    assert result.outcome == "error" and "budget" in result.detail and pipe.db.status_of("acme.dev") is None  # not skipped: next run tries again


def test_a_thin_page_upgraded_by_firecrawl_keeps_the_plain_reads_addresses():
    thin = ("<html><head><title>Acme</title><meta name='description' content='Release tooling'></head>"
            "<body><a href='/team'>Team</a></body></html>")
    scraper = Scraper(Settings(), client=site({"https://acme.dev": (200, thin), "https://acme.dev/team": (200, TEAM)}),
                      firecrawl=firecrawl({"https://acme.dev": (200, NO_LINKS)}))
    page = scraper.fetch("https://acme.dev")
    assert page.read_with == "firecrawl" and "ada@acme.dev" in page.mailtos  # found by the plain read's team page


def test_coverage_finds_founder_lines_and_labelled_names():
    from evals.coverage import _founders, _found, _mentions_founder
    from seedreach.intelligence.scraper import ScrapedPage

    page = ScrapedPage(url="https://acme.dev", domain="acme.dev", text="Our story\nAda Lovelace, Co-founder & CEO\nJobs")
    assert _mentions_founder(page) is True
    assert _mentions_founder(ScrapedPage(url="u", domain="d", text="Founded in 2024 by engineers")) is False
    assert _mentions_founder(None) is False
    label = {"founder_first_name": "Ada", "founder_last_name": "Lovelace", "other_founders": "Bo Chen; "}
    assert _founders(label) == [("Ada", "Lovelace"), ("Bo", "Chen")]
    assert _found(page, _founders(label)) is True and _found(page, []) is None


def test_a_budget_that_runs_out_mid_company_defers_the_whole_company():
    from seedreach.intelligence.scraper import ScrapeDeferred

    # the homepage costs the last credit; its team page would need one more
    fc = firecrawl({"https://acme.dev": (200, HOME), "https://acme.dev/team": (200, TEAM)}, limit=1)
    scraper = Scraper(Settings(), client=site({"https://acme.dev": (403, "blocked")}), firecrawl=fc)
    with pytest.raises(ScrapeDeferred):
        scraper.fetch("https://acme.dev")


@pytest.mark.parametrize("status", [429, 500, 503, 402, 401])
def test_firecrawl_outages_and_limits_defer_instead_of_skipping(status):
    from seedreach.intelligence.scraper import ScrapeDeferred

    fc = Firecrawl("fc-test", Budget(5),
                   client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status, json={}))))
    scraper = Scraper(Settings(), client=site({"https://acme.dev": (403, "blocked")}), firecrawl=fc)
    with pytest.raises(ScrapeDeferred):
        scraper.fetch("https://acme.dev")


def test_a_site_firecrawl_reached_but_could_not_read_is_still_skipped():
    from seedreach.intelligence.scraper import ScrapeDeferred

    scraper = Scraper(Settings(), client=site({"https://gone.dev": (403, "x")}), firecrawl=firecrawl({}))
    with pytest.raises(ScrapeError) as err:
        scraper.fetch("https://gone.dev")  # DNS failure reported by Firecrawl: the site, not Firecrawl
    assert not isinstance(err.value, ScrapeDeferred)


def test_one_tavily_search_per_site_even_when_firecrawl_rereads_it():
    queries: list = []
    thin = "<html><head><title>Acme</title><meta name='description' content='Release tooling'></head><body></body></html>"
    scraper = Scraper(Settings(), client=site({"https://acme.dev": (200, thin)}),
                      firecrawl=firecrawl({"https://acme.dev": (200, NO_LINKS)}),
                      tavily=tavily([("https://acme.dev/terms", "Terms")], queries))
    scraper.fetch("https://acme.dev")
    assert len(queries) == 1


def test_a_team_page_that_redirects_off_site_is_never_read():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url).rstrip("/")
        if url == "https://acme.dev":
            return httpx.Response(200, text=HOME, headers={"content-type": "text/html"})
        if url == "https://acme.dev/team":
            return httpx.Response(301, headers={"location": "https://other.example/people"})
        if url == "https://other.example/people":
            return httpx.Response(200, text="<html><body>Bo Chen, founder. bo@other.example</body></html>",
                                  headers={"content-type": "text/html"})
        return httpx.Response(404)

    scraper = Scraper(Settings(), client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True))
    page = scraper.fetch("https://acme.dev")
    assert "bo@other.example" not in page.mailtos and "Bo Chen" not in page.text
    assert page.pages == ["https://acme.dev"]


@pytest.mark.parametrize("answer", [500, 502, 503, 429, 408, httpx.ReadTimeout("slow"), httpx.ConnectError("no network")])
def test_a_site_that_is_down_is_told_apart_from_one_that_cannot_be_read(answer):
    from seedreach.intelligence.scraper import ScrapeDeferred, SiteDown

    def handler(request):
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, text="busy", request=request)
    client = lambda: httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(SiteDown):
        Scraper(Settings(), client=client()).fetch("https://acme.dev")
    with pytest.raises(SiteDown):  # Firecrawl couldn't read it either
        Scraper(Settings(), client=client(), firecrawl=firecrawl({})).fetch("https://acme.dev")
    assert not issubclass(SiteDown, ScrapeDeferred)  # that one, from a team page, postpones the whole company


def test_a_team_page_that_is_down_does_not_postpone_the_company():
    page = Scraper(Settings(), client=site({"https://acme.dev": (200, HOME), "https://acme.dev/team": (503, "busy")})
                   ).fetch("https://acme.dev")
    assert page.pages == ["https://acme.dev"]


def test_a_site_that_is_down_is_retried_and_skipped_after_three_different_days(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    import seedreach.db as database
    import seedreach.pipeline as pipeline
    from seedreach.intelligence.scraper import SiteDown

    pipe = pipeline.Pipeline.__new__(pipeline.Pipeline)
    pipe.settings, pipe.db, pipe.dry_run, pipe.include_large = Settings(), database.Database(tmp_path / "t.db"), False, False
    pipe.run_id, pipe.traces, pipe.founder_pages = "run-1", [], {}
    pipe.company_facts = NS(enabled=False, lookup=lambda d: None)
    pipe.can_read_mail = False

    def down(url):
        raise SiteDown(f"Could not fetch {url}: timed out")
    pipe.scraper = NS(fetch=down)

    def visit(day):
        monkeypatch.setattr(database, "_now", lambda: f"2026-12-{day}T07:00:00+00:00")
        return pipe.process("https://acme.dev", "hn").outcome, pipe.db.status_of("acme.dev")
    assert visit("01") == visit("01") == visit("01") == ("error", None)  # one bad day counts once
    pipe.db.log("INFO", pipeline.SITE_DOWN, "other.dev")
    assert visit("02") == ("error", None)
    assert visit("03") == ("skipped", "skipped")
    assert visit("04") == ("duplicate", "skipped")
