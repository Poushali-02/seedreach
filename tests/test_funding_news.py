"""The funding-news source (first written by amit-dev01 in #102). Every network call is faked."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from seedreach.config import Settings
from seedreach.pipeline import build_providers
from seedreach.sourcing.funding_news import (
    FEEDS,
    FundingNewsProvider,
    RobotChecker,
    RobotRules,
    extract_company_url,
    feeds_for,
    funding_leads,
    is_funding_title,
)
from seedreach.utils import is_company_host, non_company_kind

PAGES = Path(__file__).parent / "fixtures" / "funding_news"


def _page(name: str) -> str:
    return (PAGES / name).read_text(encoding="utf-8")


def test_feed_urls():
    urls = [url for url, _ in FEEDS]
    assert "https://entrackr.com/rss" in urls  # /feed/ answers 404
    assert dict(FEEDS)["https://inc42.com/feed/"] == ("India",)
    assert dict(FEEDS)["https://startupchronicle.in/feed/"] == ("India",)
    assert dict(FEEDS)["https://techcrunch.com/category/startups/feed/"] == ()


@pytest.mark.parametrize("title", [
    "Acme raises $15M as it bets ads can pay for free AI tools",
    "Shiplog Bags ₹250 Cr For Manufacturing",
    "Acme nabs $90M from three investors",
    "Exclusive: Shiplog secures Rs 48 Cr in seed round",
    "Acme closes a $5 Mn Series A round",
    "Founders raise $24.5M to bring military tactics to disasters",
    "Shiplog hits $3.75B valuation 8 months after its last mega-raise",
    "Acme lands seed funding from angels",
])
def test_funding_titles_are_kept(title):
    assert is_funding_title(title)


@pytest.mark.parametrize("title", [
    "StrictlyVC is going to Mountain View: join us February 4",
    "Acme brings its AI agent to Messages",
    "Shiplog IPO closes with 132X subscription",
    "Shiplog raises prices for its enterprise plan",
    "Acme secures a government contract",
    "",
])
def test_other_titles_are_dropped(title):
    assert not is_funding_title(title)


def test_investors_news_and_app_stores_are_not_company_sites():
    assert non_company_kind("accel.com") == "investor" and non_company_kind("www.peakxv.com") == "investor"
    assert non_company_kind("entrackr.com") == "news"
    assert non_company_kind("apps.apple.com") == "other" and non_company_kind("play.google.com") == "other"
    assert non_company_kind("news.google.com") == "other" and non_company_kind("api.whatsapp.com") == "other"
    assert is_company_host("acme.dev") and is_company_host("google.com")


def test_techcrunch_takes_the_named_company_from_the_body_not_the_menu():
    # The menu's StrictlyVC link came first on every page before the search was limited to the body.
    # In the body: a survey the title doesn't name, the App Store, then Acme's site, then its investor.
    title = "Acme raises $15M as it bets ads can pay for free AI tools"
    url = extract_company_url(_page("techcrunch.html"), "https://techcrunch.com/2026/12/15/acme-raises-15m/", title)
    assert url == "https://acme.dev"


def test_inc42_without_a_company_link_gives_nothing():
    # The header links Inc42's own D2CX event and the share bar a bit.ly; neither is the company.
    title = "Defence Tech Startup Shiplog Raises $8.3 Mn To Build Battlefield AI Platform"
    assert extract_company_url(_page("inc42.html"), "https://inc42.com/buzz/shiplog-raises/", title) is None


def test_inc42_body_link_is_used():
    html = _page("inc42.html").replace(
        "<p>Shiplog has raised", '<p><a href="https://www.shiplog.io/?utm_source=inc42">Shiplog</a> has raised')
    title = "Defence Tech Startup Shiplog Raises $8.3 Mn To Build Battlefield AI Platform"
    assert extract_company_url(html, "https://inc42.com/buzz/shiplog-raises/", title) == "https://www.shiplog.io"


def test_entrackr_skips_share_links_and_the_header():
    title = "Insurtech startup Acme raises Rs 65 Cr from Shiplog Capital"
    url = extract_company_url(_page("entrackr.html"), "https://entrackr.com/snippets/acme-raises-12910875", title)
    assert url == "https://www.acme.in"


def test_a_page_without_an_article_body_gives_nothing():
    html = '<html><body><a href="https://acme.dev">Acme</a></body></html>'
    assert extract_company_url(html, "https://techcrunch.com/x/", "Acme raises $1M") is None


def test_a_link_the_title_does_not_name_is_ignored():
    html = '<article><a href="https://cbsnews.example.com/story">according to CBS</a></article>'
    assert extract_company_url(html, "https://techcrunch.com/x/", "Founders raise $24.5M for disaster response") is None


def test_the_company_that_raised_wins_over_the_investor_named_after_it():
    html = ('<article><a href="https://shiplogcapital.com">Shiplog Capital</a> led the round in '
            '<a href="https://acme.dev">Acme</a>.</article>')
    assert extract_company_url(html, "https://techcrunch.com/x/", "Acme raises $5M from Shiplog Capital") == "https://acme.dev"
    # Only the investor is linked: nothing, rather than the investor's site.
    investor_only = '<article><a href="https://shiplogcapital.com">Shiplog Capital</a> led it.</article>'
    assert extract_company_url(investor_only, "https://techcrunch.com/x/", "Acme raises $5M from Shiplog Capital") is None
    # No raise verb, so who raised isn't clear: the first link the headline names.
    title = "Shiplog Capital leads $5 Mn Series A round in dessert brand Acme"
    assert extract_company_url(html, "https://entrackr.com/x/", title) == "https://shiplogcapital.com"


def test_malformed_links_are_skipped():
    html = '<article><a href="http://[acme.dev/">Acme</a> <a href="https://acme.dev/">Acme</a></article>'
    assert extract_company_url(html, "https://techcrunch.com/x/", "Acme raises $1M") == "https://acme.dev"


@pytest.mark.parametrize("url, allowed", [
    ("https://news.example/buzz/acme-raises/", True),
    ("https://news.example/buzz/acme-raises/?page=2", False),  # Disallow: /*?*
    ("https://news.example/buzz/acme-raises/?utm_source=x", True),  # the longer Allow: /*?*utm_* wins
    ("https://news.example/stories/acme/print", False),  # Disallow: /stories/*/print$
    ("https://news.example/stories/acme/printed", True),  # $ anchors the end
    ("https://news.example/wp-admin/admin-ajax.php", True),  # longer Allow wins over Disallow: /wp-admin/
    ("https://news.example/wp-admin/edit.php", False),
    ("https://news.example/caf%c3%a9/acme", False),  # Disallow: /café/ (percent-encoding normalised)
    ("https://news.example/amp;v=1/acme", False),  # Disallow: /amp;v=1 (path parameters kept)
])
def test_robots_rules_follow_rfc_9309(url, allowed):
    text = """
User-agent: *
Allow: /
Disallow: /*?*
Allow: /*?*utm_*
Disallow: /stories/*/print$
Disallow: /wp-admin/
Allow: /wp-admin/admin-ajax.php
Disallow: /café/
Disallow: /amp;v=1

User-agent: OtherBot
Disallow: /
"""
    assert RobotRules.parse(text, "Mozilla/5.0 TestAgent/1.0").allows(url) is allowed


def test_robots_group_for_our_agent_replaces_the_star_group():
    text = "User-agent: *\nDisallow: /\n\nUser-agent: testagent\nAllow: /\nDisallow: /drafts/\n"
    rules = RobotRules.parse(text, "Mozilla/5.0 TestAgent/1.0")
    assert rules.allows("https://news.example/buzz/") and not rules.allows("https://news.example/drafts/x")


def test_robot_checker_follows_robots_txt():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "refuses.example" and request.url.path == "/robots.txt":
            return httpx.Response(403)
        if request.url.host == "broken.example" and request.url.path == "/robots.txt":
            return httpx.Response(503)
        if request.url.host == "down.example":
            raise httpx.ConnectError("down")
        if request.url.host == "none.example" and request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "moved.example" and request.url.path == "/robots.txt":
            return httpx.Response(301, headers={"location": "https://moved.example/new-robots.txt"})
        if request.url.path == "/new-robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        return httpx.Response(200, text="ok")

    checker = RobotChecker(httpx.Client(transport=httpx.MockTransport(handler)), "TestAgent/1.0")
    assert not checker.is_allowed("https://news.example/private/acme-raises")
    assert checker.is_allowed("https://news.example/buzz/acme-raises")
    assert not checker.is_allowed("https://refuses.example/buzz/acme-raises")
    assert not checker.is_allowed("https://broken.example/buzz/acme-raises")  # 5xx: assume disallowed
    assert not checker.is_allowed("https://down.example/buzz/acme-raises")  # unreachable: same
    assert checker.is_allowed("https://none.example/buzz/acme-raises")  # no robots.txt: allowed
    assert not checker.is_allowed("http://[news.example/buzz/")  # malformed: never fetched
    assert not checker.is_allowed("https://news.example:99999/buzz/")  # invalid port: never fetched
    assert not checker.is_allowed("https://moved.example/private/x")  # a redirected robots.txt is followed
    assert checker.is_allowed("https://moved.example/buzz/x")


FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Startups</title>
  <item><title>Acme raises $15M as it bets ads can pay for free AI tools</title>
        <link>https://techcrunch.com/2026/12/15/acme-raises-15m/</link><description>Ads pay for it.</description></item>
  <item><title>StrictlyVC is going to Mountain View</title>
        <link>https://techcrunch.com/2026/12/10/strictlyvc-event/</link></item>
  <item><title>Shiplog raises a seed round</title>
        <link>https://techcrunch.com/private/shiplog-raises/</link></item>
  <item><title>Shiplog raises $2M after a move</title>
        <link>https://techcrunch.com/2026/12/12/moved/</link></item>
  <item><title>Acme raises $3M again, a week later</title>
        <link>https://techcrunch.com/2026/12/16/acme-again/</link></item>
</channel></rss>"""


def _client(requested: list[str]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if url.endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        if url.endswith("/feed/"):
            return httpx.Response(200, content=FEED.encode())
        if "moved" in url:
            return httpx.Response(301, headers={"location": "https://techcrunch.com/private/acme-moved/"})
        if "acme" in url:
            return httpx.Response(200, text=_page("techcrunch.html"))
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_funding_leads_from_a_feed():
    requested: list[str] = []
    feeds = (("https://techcrunch.com/category/startups/feed/", ()),)
    leads = list(funding_leads(_client(requested), "TestAgent/1.0", feeds))

    assert [lead.url for lead in leads] == ["https://acme.dev"]  # the second Acme article is a repeat
    assert leads[0].source == "funding" and leads[0].regions == ()
    assert leads[0].context == "Acme raises $15M as it bets ads can pay for free AI tools. Ads pay for it."
    assert not any("strictlyvc-event" in u for u in requested)  # not a funding item: never fetched
    assert not any("/private/" in u for u in requested if not u.endswith("robots.txt"))  # robots.txt says no
    assert any(u.endswith("/moved/") for u in requested)  # its redirect target is disallowed: not followed


DATED_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Startups</title>
  <item><title>Acme raises $3M in seed funding</title><pubDate>Thu, 26 Nov 2026 10:00:00 +0000</pubDate>
        <link>https://news.example/acme-old/</link></item>
  <item><title>Acme raises $15M in a Series A</title><pubDate>Mon, 14 Dec 2026 10:00:00 +0000</pubDate>
        <link>https://news.example/acme-new/</link></item>
</channel></rss>"""
NOW = 1797854400.0  # 21 Dec 2026 10:00 UTC: the first item is 25 days old, the second 7


def test_old_articles_are_skipped_before_fetching():
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if url.endswith("/robots.txt"):
            return httpx.Response(404)
        if url.endswith("/feed/"):
            return httpx.Response(200, content=DATED_FEED.encode())
        return httpx.Response(200, text=_page("techcrunch.html"))

    feeds = (("https://news.example/feed/", ()),)
    client = httpx.Client(transport=httpx.MockTransport(handler))

    leads = list(funding_leads(client, "TestAgent/1.0", feeds, max_age_days=10, now=NOW))
    assert [lead.context for lead in leads] == ["Acme raises $15M in a Series A."]
    assert not any("acme-old" in u for u in requested)  # too old: never fetched

    requested.clear()
    leads = list(funding_leads(client, "TestAgent/1.0", feeds, now=NOW))  # 0: no age limit
    assert [lead.context for lead in leads] == ["Acme raises $3M in seed funding."]  # the older item, then a repeat
    assert any("acme-old" in u for u in requested)


def test_article_age():
    from seedreach.sourcing.funding_news import article_age_days
    import feedparser

    old, new = feedparser.parse(DATED_FEED).entries
    assert round(article_age_days(old, NOW)) == 25 and round(article_age_days(new, NOW)) == 7
    assert article_age_days({"title": "no date"}, NOW) is None
    assert Settings().funding_max_age_days == 30

def test_regions_come_from_the_feed():
    feeds = (("https://inc42.com/feed/", ("India",)),)
    leads = list(funding_leads(_client([]), "TestAgent/1.0", feeds))
    assert leads and all(lead.regions == ("India",) for lead in leads)


def test_preferred_regions_feeds_come_first():
    assert feeds_for("") == list(FEEDS)
    assert [regions for _, regions in feeds_for("India")] == [("India",), ("India",), ("India",), ()]


def test_an_unreachable_feed_is_skipped():
    def handler(request: httpx.Request) -> httpx.Response:
        if "down.example" in str(request.url):
            raise httpx.ConnectError("down")
        return _client([])._transport.handle_request(request)

    feeds = (("https://down.example/feed/", ()), ("https://techcrunch.com/category/startups/feed/", ()))
    leads = list(funding_leads(httpx.Client(transport=httpx.MockTransport(handler)), "TestAgent/1.0", feeds))
    assert [lead.url for lead in leads] == ["https://acme.dev"]


def test_provider_is_registered_as_funding():
    client = _client([])
    provider = FundingNewsProvider(Settings(), client=client)
    assert provider.name == "funding" and provider.client is client
    assert [p.name for p in build_providers(Settings(), "funding")] == ["funding"]
    assert "funding" in [p.name for p in build_providers(Settings(), "all")]
