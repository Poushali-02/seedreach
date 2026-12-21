"""Source leads from startup funding news: TechCrunch, Inc42, Entrackr and Startup Chronicle.

A startup that just raised a round is usually hiring. This source reads each feed, keeps the items whose
title announces a raise, checks robots.txt, and takes the startup's own website from the article body.

Contributed by Amit Dey (amit-dev01) in #102.
"""

from __future__ import annotations

import calendar
import logging
import re
import time
from typing import Iterable, Iterator, Optional
from urllib.parse import quote, unquote, urljoin, urlparse, urlsplit

import feedparser
import httpx
from bs4 import BeautifulSoup, Tag

from seedreach.config import Settings
from seedreach.sourcing.base import BaseSourcingProvider, Lead, parse_preferences, region_rank
from seedreach.utils import is_company_host, registered_domain, strip_markdown

log = logging.getLogger(__name__)

# (feed URL, regions its companies are in). TechCrunch covers everywhere, so its leads list no region.
FEEDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("https://techcrunch.com/category/startups/feed/", ()),
    ("https://inc42.com/feed/", ("India",)),
    ("https://entrackr.com/rss", ("India",)),
    # Its own funding category feed is empty; the main feed carries the funding news.
    ("https://startupchronicle.in/feed/", ("India",)),
)

# The article text, without the site's header, menus, sidebar and footer. Checked in order:
# TechCrunch, Inc42 and Startup Chronicle use WordPress's `.entry-content`; Entrackr's text sits in `#article-content-section`.
BODY_SELECTORS = (".entry-content", "#article-content-section", "article")

MAX_REDIRECTS = 5

# Words that mean a round on their own: "seed funding", "Series A", "pre-seed round".
_ROUND = re.compile(r"\b(funding|seed|series [a-h]|pre-series)\b", re.I)
# Verbs that mean a round only next to an amount: "Acme raises $5M" but not "Acme raises prices".
_RAISE_VERB = re.compile(r"\b(raises?|raised|raising|bags|secures|nabs)\b", re.I)
_AMOUNT = re.compile(
    r"([$₹€£]\s?\d|\b(rs\.?|inr|usd|eur)\s?\d"
    r"|\b\d+(\.\d+)?\s?(k|m|mn|mln|million|b|bn|billion|cr|crore|lakh)\b)",
    re.I,
)
_WORDS = re.compile(r"[a-z0-9]+")


def is_funding_title(title: str) -> bool:
    """True when a headline announces a raise: a round word (funding, seed, Series A), or a raise verb
    (raises, bags, secures, nabs) with an amount ("$5M", "₹40 Cr", "Rs 48 Cr")."""
    title = title or ""
    return bool(_ROUND.search(title) or (_RAISE_VERB.search(title) and _AMOUNT.search(title)))


def _words(text: str) -> str:
    """"Acme's $5M Seed" -> " acme s 5m seed ": lower-case words with a space on each side, for whole-word search."""
    return " " + " ".join(_WORDS.findall(text.lower())) + " "


def _subject(title: str) -> str:
    """The words before the raise verb, which name who raised: "Acme raises $5M from Shiplog" -> "Acme".
    Empty when the headline has no raise verb ("Shiplog leads Acme's Series A")."""
    match = _RAISE_VERB.search(title)
    return title[: match.start()] if match else ""


def article_body(soup: BeautifulSoup) -> Optional[Tag]:
    """The element holding the article text, or None when the page has none of BODY_SELECTORS."""
    for selector in BODY_SELECTORS:
        if body := soup.select_one(selector):
            return body
    return None


def _named(text: str, label: str, words: str) -> bool:
    return (len(text) >= 3 and f" {text} " in words) or (len(label) >= 3 and f" {label} " in words)


def extract_company_url(html: str, article_url: str, title: str) -> Optional[str]:
    """The funded company's own site, from a link in the article body that the title names.

    Only links inside the article body count, so the site's menus and footer (its newsletter, its events)
    can't be taken for the company. A link counts when the headline names it, by the link text ("Acme")
    or the domain (acme.dev): the funded company is in the headline, while other companies mentioned in
    passing and sources quoted usually aren't. When the headline says who raised ("Acme raises $5M from
    Shiplog Capital"), only a link naming them counts, so the investor's site is never taken instead.
    News sites, job boards, social networks, app stores and known investors never count.
    Returns the site's home page, or None.
    """
    soup = BeautifulSoup(html, "html.parser")
    body = article_body(soup)
    if body is None:
        return None
    try:
        article_domain = registered_domain(urlparse(article_url).hostname or "")
    except ValueError:
        return None
    headline, subject = _words(title), _words(_subject(title))

    for a in body.find_all("a", href=True):
        try:
            parsed = urlparse(urljoin(article_url, a["href"].strip()))
            host = (parsed.hostname or "").lower()
        except ValueError:
            continue  # a malformed link, such as an unclosed [IPv6] host
        if parsed.scheme not in ("http", "https") or "." not in host:
            continue
        domain = registered_domain(host)
        if domain == article_domain or not is_company_host(host):
            continue  # the news site's own pages, other news, socials, app stores, investors
        text = _words(a.get_text(" ", strip=True)).strip()
        label = domain.split(".")[0]
        if _named(text, label, subject if subject.strip() else headline):
            return f"https://{host}"
    return None


def _normalize(path: str) -> str:
    """Percent-encoding made uniform, so `/caf%C3%A9`, `/café` and `/caf%c3%a9` compare equal (RFC 9309)."""
    return quote(unquote(path), safe="/?&=;:@!$'()*+,~-._")


def _rule_regex(path: str) -> re.Pattern[str]:
    """A robots.txt path pattern as a regex: `*` matches anything, a final `$` anchors the end (RFC 9309)."""
    anchored = path.endswith("$")
    body = re.escape(_normalize(path[:-1] if anchored else path)).replace(r"\*", ".*")
    return re.compile(body + ("$" if anchored else ""))


class RobotRules:
    """The robots.txt rules for one site and user agent, matched as RFC 9309 says: the longest matching
    pattern wins, Allow wins a tie, and `*` and `$` are wildcards."""

    def __init__(self, rules: list[tuple[bool, str]] = (), *, disallow_all: bool = False) -> None:
        self.disallow_all = disallow_all
        self._rules = [(allow, len(path), _rule_regex(path)) for allow, path in rules if path]

    @classmethod
    def parse(cls, text: str, user_agent: str) -> "RobotRules":
        """Keep the groups naming our user agent, or else the `*` groups."""
        groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
        agents: list[str] = []
        rules: list[tuple[bool, str]] = []
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (part.strip() for part in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if rules:  # a user-agent line after rules starts a new group
                    groups.append((agents, rules))
                    agents, rules = [], []
                agents.append(value.lower())
            elif key in ("allow", "disallow") and agents:
                rules.append((key == "allow", value))
        if agents:
            groups.append((agents, rules))

        ua = user_agent.lower()
        mine = [r for names, rs in groups for r in rs if any(n != "*" and n in ua for n in names)]
        if not mine:
            mine = [r for names, rs in groups for r in rs if "*" in names]
        return cls(mine)

    def allows(self, url: str) -> bool:
        if self.disallow_all:
            return False
        parsed = urlsplit(url)  # unlike urlparse, keeps `;parameters` in the path
        path = _normalize((parsed.path or "/") + (f"?{parsed.query}" if parsed.query else ""))
        best: Optional[tuple[int, bool]] = None  # (length, allow)
        for allow, length, pattern in self._rules:
            if pattern.match(path) and (best is None or length > best[0] or (length == best[0] and allow)):
                best = (length, allow)
        return True if best is None else best[1]


class RobotChecker:
    """robots.txt rules, fetched once per site and cached for the run.

    Redirects to the file are followed. No robots.txt (404 and other 4xx answers) allows everything. A site
    that can't be reached, answers 5xx or redirects too often is treated as disallowing everything, as RFC 9309 asks, and so is one that refuses us the file
    (401/403), to be safe.
    """

    def __init__(self, client: httpx.Client, user_agent: str) -> None:
        self.client = client
        self.user_agent = user_agent
        self._rules: dict[str, RobotRules] = {}

    def is_allowed(self, url: str) -> bool:
        try:
            parsed = urlparse(url)
            parsed.port  # raises ValueError for a port out of range, before httpx sees it
            origin = f"{parsed.scheme}://{parsed.netloc}"
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        if origin not in self._rules:
            try:
                resp = self.client.get(f"{origin}/robots.txt", follow_redirects=True)
                if resp.status_code >= 500 or resp.status_code in (401, 403) or resp.is_redirect:
                    rules = RobotRules(disallow_all=True)
                elif resp.status_code >= 400:
                    rules = RobotRules()
                else:
                    rules = RobotRules.parse(resp.text, self.user_agent)
            except (httpx.HTTPError, httpx.InvalidURL):
                rules = RobotRules(disallow_all=True)
            self._rules[origin] = rules
        return self._rules[origin].allows(url)


def fetch_allowed(client: httpx.Client, robots: RobotChecker, url: str) -> Optional[httpx.Response]:
    """GET a page, following redirects by hand so robots.txt is checked for every address on the way.
    None when robots.txt refuses one of them, there are too many redirects, or the request fails."""
    for _ in range(MAX_REDIRECTS + 1):
        if not robots.is_allowed(url):
            log.debug("robots.txt disallows %s; skipping", url)
            return None
        try:
            resp = client.get(url, follow_redirects=False)
            if not resp.is_redirect:
                resp.raise_for_status()
                return resp
            url = urljoin(str(resp.url), resp.headers.get("location", ""))
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            log.debug("Could not fetch article %s: %s", url, exc)
            return None
    log.debug("Too many redirects for %s", url)
    return None


def article_age_days(entry: object, now: float) -> Optional[float]:
    """Days since a feed item was published (or updated, when it has no publish date); None when it has neither."""
    get = getattr(entry, "get", None)
    if get is None:
        return None
    stamp = get("published_parsed") or get("updated_parsed")
    if not stamp:
        return None
    try:
        return (now - calendar.timegm(stamp)) / 86400
    except (TypeError, ValueError, OverflowError):
        return None


def funding_leads(
    client: httpx.Client,
    user_agent: str,
    feeds: Iterable[tuple[str, tuple[str, ...]]] = FEEDS,
    *,
    max_age_days: int = 0,
    now: Optional[float] = None,
) -> Iterator[Lead]:
    """Leads from funding news, lazily: one article is fetched only when the next lead is asked for.

    Feeds are read in the order given. Items whose title doesn't announce a raise are skipped without
    fetching the article, as are items published more than `max_age_days` ago (0 keeps every age; an item
    with no date is kept) and articles robots.txt disallows. An article whose body doesn't link the
    company is dropped rather than guessed. Never raises on network or feed problems: that feed or that
    article is logged and skipped.
    """
    robots = RobotChecker(client, user_agent)
    now = time.time() if now is None else now
    seen: set[str] = set()
    for feed_url, regions in feeds:
        try:
            resp = client.get(feed_url)
            resp.raise_for_status()
            entries = feedparser.parse(resp.content).entries
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            log.warning("Funding news feed unavailable (%s): %s", feed_url, exc)
            continue

        for entry in entries:
            title = strip_markdown(entry.get("title") or "")
            article_url = (entry.get("link") or "").strip()
            if not article_url or not is_funding_title(title):
                continue
            age = article_age_days(entry, now)
            if max_age_days and age is not None and age > max_age_days:
                continue  # a feed that posts rarely still lists raises from months ago
            page = fetch_allowed(client, robots, article_url)
            if page is None:
                continue
            company_url = extract_company_url(page.text, str(page.url), title)
            if not company_url or company_url in seen:
                continue
            seen.add(company_url)
            summary = BeautifulSoup(entry.get("summary") or "", "html.parser").get_text(" ", strip=True)
            context = strip_markdown(f"{title}. {summary}")[:300]
            yield Lead(url=company_url, source="funding", context=context or None, regions=regions)


def feeds_for(prefer_regions: str) -> list[tuple[str, tuple[str, ...]]]:
    """FEEDS with the preferred regions' feeds first (stable), since a run ranks each source's next lead
    only, so a source must yield its preferred-region leads first. Unchanged without PREFER_REGIONS."""
    preferences = parse_preferences(prefer_regions)
    return sorted(FEEDS, key=lambda feed: region_rank(feed[1], preferences))


class FundingNewsProvider(BaseSourcingProvider):
    name = "funding"

    def __init__(self, settings: Settings, client: Optional[httpx.Client] = None) -> None:
        self.settings = settings
        self.client = client or httpx.Client(
            timeout=settings.http_timeout, follow_redirects=True,
            headers={"User-Agent": settings.user_agent, "Accept-Language": "en-US,en;q=0.9"},
        )

    def iter_leads(self) -> Iterator[Lead]:
        return funding_leads(self.client, self.settings.user_agent, feeds_for(self.settings.prefer_regions),
                             max_age_days=self.settings.funding_max_age_days)
