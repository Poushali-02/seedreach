"""Source leads from startup funding news: TechCrunch, Inc42 and Entrackr.

A startup that just raised a round is usually hiring. This source reads each feed, keeps the items whose
title announces a raise, checks robots.txt, and takes the startup's own website from the article body.

Contributed by Amit Dey (amit-dev01) in #102.
"""

from __future__ import annotations

import logging
import re
from typing import Iterable, Iterator, Optional
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import feedparser
import httpx
from bs4 import BeautifulSoup, Tag

from seedreach.config import Settings
from seedreach.sourcing.base import BaseSourcingProvider, Lead
from seedreach.utils import is_company_host, registered_domain, strip_markdown

log = logging.getLogger(__name__)

# (feed URL, regions its companies are in). TechCrunch covers everywhere, so its leads list no region.
FEEDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("https://techcrunch.com/category/startups/feed/", ()),
    ("https://inc42.com/feed/", ("India",)),
    ("https://entrackr.com/rss", ("India",)),
)

# The article text, without the site's header, menus, sidebar and footer. Checked in order:
# TechCrunch and Inc42 use WordPress's `.entry-content`; Entrackr's text sits in `#article-content-section`.
BODY_SELECTORS = (".entry-content", "#article-content-section", "article")

# "Acme raises $5M", "Shiplog bags ₹40 Cr", "seed round", "Series A". Events and opinion pieces don't match.
_FUNDING_TITLE = re.compile(r"\b(raises?|raised|raising|funding|seed|series [a-h]|bags|secures|nabs)\b", re.I)
_WORDS = re.compile(r"[a-z0-9]+")


def is_funding_title(title: str) -> bool:
    """True when a headline announces a raise (raises / funding / seed / series and the like)."""
    return bool(_FUNDING_TITLE.search(title or ""))


def _words(text: str) -> str:
    """"Acme's $5M Seed" -> " acme s 5m seed ": lower-case words with a space on each side, for whole-word search."""
    return " " + " ".join(_WORDS.findall(text.lower())) + " "


def article_body(soup: BeautifulSoup) -> Optional[Tag]:
    """The element holding the article text, or None when the page has none of BODY_SELECTORS."""
    for selector in BODY_SELECTORS:
        if body := soup.select_one(selector):
            return body
    return None


def extract_company_url(html: str, article_url: str, title: str) -> Optional[str]:
    """The funded company's own site, from the first link in the article body that the title names.

    Only links inside the article body count, so the site's menus and footer (its newsletter, its events)
    can't be taken for the company. A link counts when the headline names it, by the link text ("Acme")
    or the domain (acme.dev): the funded company is in the headline, while its investors, other companies
    mentioned in passing and sources quoted usually aren't. News sites, job boards, social networks, app
    stores and investors' sites never count. Returns the site's home page, or None.
    """
    soup = BeautifulSoup(html, "html.parser")
    body = article_body(soup)
    if body is None:
        return None
    article_domain = registered_domain(urlparse(article_url).hostname or "")
    headline = _words(title)

    for a in body.find_all("a", href=True):
        parsed = urlparse(urljoin(article_url, a["href"].strip()))
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or "." not in host:
            continue
        domain = registered_domain(host)
        if domain == article_domain or not is_company_host(host):
            continue  # the news site's own pages, other news, socials, app stores, investors
        text = _words(a.get_text(" ", strip=True)).strip()
        label = domain.split(".")[0]
        named = (len(text) >= 3 and f" {text} " in headline) or (len(label) >= 3 and f" {label} " in headline)
        if named:
            return f"https://{host}"
    return None


class RobotChecker:
    """robots.txt rules, fetched once per site and cached. A site whose robots.txt refuses us (401/403)
    is treated as disallowing everything; one without a robots.txt (404) or unreachable allows everything."""

    def __init__(self, client: httpx.Client, user_agent: str) -> None:
        self.client = client
        self.user_agent = user_agent
        self._parsers: dict[str, RobotFileParser] = {}

    def is_allowed(self, url: str) -> bool:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._parsers:
            rp = RobotFileParser()
            try:
                resp = self.client.get(f"{origin}/robots.txt")
                if resp.status_code in (401, 403):
                    rp.parse(["User-agent: *", "Disallow: /"])
                elif resp.status_code < 400:
                    rp.parse(resp.text.splitlines())
                else:
                    rp.parse([])
            except httpx.HTTPError:
                rp.parse([])
            self._parsers[origin] = rp
        return self._parsers[origin].can_fetch(self.user_agent, url)


def funding_leads(
    client: httpx.Client,
    user_agent: str,
    feeds: Iterable[tuple[str, tuple[str, ...]]] = FEEDS,
) -> Iterator[Lead]:
    """Leads from funding news, lazily: one article is fetched only when the next lead is asked for.

    For each feed, items whose title doesn't announce a raise are skipped without fetching the article,
    as are articles robots.txt disallows. An article whose body doesn't link the company is dropped rather
    than guessed. Never raises on network or feed problems: that feed is logged and skipped.
    """
    robots = RobotChecker(client, user_agent)
    seen: set[str] = set()
    for feed_url, regions in feeds:
        try:
            resp = client.get(feed_url)
            resp.raise_for_status()
            entries = feedparser.parse(resp.content).entries
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Funding news feed unavailable (%s): %s", feed_url, exc)
            continue

        for entry in entries:
            title = strip_markdown(entry.get("title") or "")
            article_url = (entry.get("link") or "").strip()
            if not article_url or not is_funding_title(title):
                continue
            if not robots.is_allowed(article_url):
                log.debug("robots.txt disallows %s; skipping", article_url)
                continue
            try:
                page = client.get(article_url)
                page.raise_for_status()
            except httpx.HTTPError as exc:
                log.debug("Could not fetch article %s: %s", article_url, exc)
                continue

            company_url = extract_company_url(page.text, str(page.url), title)
            if not company_url or company_url in seen:
                continue
            seen.add(company_url)
            summary = BeautifulSoup(entry.get("summary") or "", "html.parser").get_text(" ", strip=True)
            context = strip_markdown(f"{title}. {summary}")[:300]
            yield Lead(url=company_url, source="funding", context=context or None, regions=regions)


class FundingNewsProvider(BaseSourcingProvider):
    name = "funding"

    def __init__(self, settings: Settings, client: Optional[httpx.Client] = None) -> None:
        self.settings = settings
        self.client = client or httpx.Client(
            timeout=settings.http_timeout, follow_redirects=True,
            headers={"User-Agent": settings.user_agent, "Accept-Language": "en-US,en;q=0.9"},
        )

    def iter_leads(self) -> Iterator[Lead]:
        return funding_leads(self.client, self.settings.user_agent)
