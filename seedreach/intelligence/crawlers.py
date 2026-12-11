"""Optional paid helpers for the scraper: Firecrawl reads pages the plain scraper can't, Tavily finds a
company's own team or about page when its homepage doesn't link one.

Both are off without a key, and each has a per-run budget, so the free tiers (about 1,000 credits a month
each) can't be used up in a day. Neither is ever trusted blindly: a page the site itself refused (403, 404,
a block page) is an error, and Tavily results are kept only when they are on the company's own domain.
"""

from __future__ import annotations

import logging
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from seedreach.utils import registered_domain

log = logging.getLogger(__name__)

FIRECRAWL_URL = "https://api.firecrawl.dev/v2/scrape"
TAVILY_URL = "https://api.tavily.com/search"
# words for the pages most likely to name the founders or list an address
SITE_QUERY = "founders team about us contact"


class CrawlError(Exception):
    """The helper could not give a usable page (no key, budget spent, API error, or the site refused)."""


class CrawlBudgetSpent(CrawlError):
    """This run's paid calls are used up: try again next run, never a reason to give up on a company."""


class CrawlUnavailable(CrawlError):
    """Firecrawl itself is unreachable, rate-limited, out of credits or misconfigured: says nothing about the
    site, so the company is tried again next run instead of being skipped."""


class Budget:
    """A per-run limit on paid calls."""

    def __init__(self, limit: int) -> None:
        self.limit, self.used = max(0, limit), 0

    def take(self) -> bool:
        if self.used >= self.limit:
            return False
        self.used += 1
        return True


class Firecrawl:
    def __init__(self, api_key: str, budget: Budget, timeout: float = 60.0,
                 client: Optional[httpx.Client] = None) -> None:
        self.api_key = api_key.strip()
        self.budget = budget
        self.client = client or httpx.Client(timeout=timeout)

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def html(self, url: str) -> tuple[str, str]:
        """The page as rendered HTML (JavaScript run) and its final URL. Raises CrawlError."""
        if not self.enabled:
            raise CrawlError("no FIRECRAWL_API_KEY")
        if not self.budget.take():
            raise CrawlBudgetSpent(f"Firecrawl budget for this run is spent ({self.budget.limit} pages)")
        try:
            resp = self.client.post(FIRECRAWL_URL, headers={"Authorization": f"Bearer {self.api_key}"},
                                    json={"url": url, "formats": ["rawHtml"]})
            body: dict[str, Any] = resp.json()
        except (httpx.HTTPError, ValueError) as exc:  # network trouble or a garbled reply: Firecrawl's side
            raise CrawlUnavailable(f"Firecrawl request failed for {url}: {type(exc).__name__}") from exc
        if resp.status_code in (401, 402, 403, 408, 429) or resp.status_code >= 500:  # key, credits, limits, outage
            raise CrawlUnavailable(f"Firecrawl unavailable (HTTP {resp.status_code}) for {url}")
        if resp.status_code >= 400 or not body.get("success"):  # Firecrawl worked; the site can't be read
            raise CrawlError(f"Firecrawl could not read {url}: {body.get('code') or resp.status_code}")
        data = body.get("data") or {}
        meta = data.get("metadata") or {}
        status = meta.get("statusCode")
        if isinstance(status, int) and status >= 400:  # the site refused Firecrawl too: a block page, not theirs
            raise CrawlError(f"HTTP {status} for {url} (through Firecrawl)")
        html = data.get("rawHtml") or ""
        if not html.strip():
            raise CrawlError(f"Firecrawl returned an empty page for {url}")
        return html, meta.get("url") or meta.get("sourceURL") or url


class Tavily:
    def __init__(self, api_key: str, budget: Budget, timeout: float = 30.0,
                 client: Optional[httpx.Client] = None) -> None:
        self.api_key = api_key.strip()
        self.budget = budget
        self.client = client or httpx.Client(timeout=timeout)

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def site_pages(self, domain: str, limit: int = 5) -> list[tuple[str, str]]:
        """Pages on the company's own domain as (url, title), Tavily's best first. Empty on any problem.
        The scraper decides which are worth reading (team, about, contact), as it does for homepage links."""
        if not self.enabled or not self.budget.take():
            return []
        try:
            resp = self.client.post(TAVILY_URL, headers={"Authorization": f"Bearer {self.api_key}"},
                                    json={"query": f"site:{domain} {SITE_QUERY}", "max_results": 5,
                                          "search_depth": "basic", "include_domains": [domain]})
            resp.raise_for_status()
            results = resp.json().get("results") or []
        except (httpx.HTTPError, ValueError) as exc:
            log.info("Tavily search failed for %s: %s", domain, exc)
            return []
        home = registered_domain(domain)
        pages: list[tuple[str, str]] = []
        for r in results:
            url = (r.get("url") or "").split("#")[0]
            parsed = urlparse(url)
            # only the company's own site: a founder named on someone else's page never reaches the model
            if parsed.scheme in ("http", "https") and registered_domain(parsed.hostname or "") == home \
                    and url not in [u for u, _ in pages]:
                pages.append((url, r.get("title") or ""))
        return pages[:limit]
