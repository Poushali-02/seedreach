"""Fetch a startup's landing page (plus about/team pages) and reduce it to clean text."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from seedreach.config import Settings
from seedreach.intelligence.crawlers import Budget, CrawlBudgetSpent, CrawlError, CrawlUnavailable, Firecrawl, Tavily
from seedreach.enrichment.job_boards import Board, board_urls_in, find_boards
from seedreach.net import is_private_address, public_client
from seedreach.utils import domain_of, normalize_url, registered_domain

log = logging.getLogger(__name__)

MAX_TEXT_CHARS = 16_000
MAX_EXTRA_PAGES = 3
THIN_TEXT = 300  # fewer characters than this from the plain scraper: worth a Firecrawl read
EXTRA_PAGE_CHARS = 3_000  # each extra page keeps this much, so a long first page can't push it out
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Same-site pages likely to name the founders, best first, matched on the link's path and text.
# Contact pages rarely name anyone but often list an email, so they still get a slot when one is free.
_LINK_TIERS = tuple(re.compile(rf"\b({words})\b", re.I) for words in (  # whole words: "teams" is not "team"
    r"founders?|co-?founders?|team|people|leadership|who[- ]we[- ]are|über uns|ueber-uns|uber-uns|about[- ]us|our[- ]story",
    r"about|company|story|vision|mission",
    r"contact",
))
_SKIP_LINK = re.compile(r"career|jobs|blog/|news|press|privacy|terms|legal", re.I)
# A same-site careers page: not read for founders, but checked once for a job-board link (see fetch).
_CAREERS_LINK = re.compile(r"\b(careers?|jobs|join[- ]us|hiring|work[- ]with[- ]us)\b", re.I)
_FOUNDER_WORD = re.compile(r"co-?founder|founder|gründer", re.I)


def _excerpt(text: str, limit: int) -> str:
    """Up to `limit` characters, starting a little before the first mention of a founder if it's further in."""
    match = _FOUNDER_WORD.search(text)
    start = 0 if match is None or match.end() <= limit else max(0, match.start() - limit // 3)
    return text[start:start + limit]
_NOISE_TAGS = ("script", "style", "noscript", "svg", "iframe", "form", "template")
_FILE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js")


class ScrapeError(Exception):
    """The page could not be fetched or contained no usable HTML."""


class NotPublic(ScrapeError):
    """The address leads to a machine that isn't on the public internet: never read, by any reader."""


class SiteDown(ScrapeError):
    """The site didn't answer, or answered that it's busy or broken: it may well work on another day."""


class ScrapeDeferred(ScrapeError):
    """Not readable this run, but it may be next run (the Firecrawl budget was spent): don't skip for good."""


@dataclass
class ScrapedPage:
    url: str
    domain: str
    title: str = ""
    meta: dict[str, str] = field(default_factory=dict)
    text: str = ""
    mailtos: list[str] = field(default_factory=list)
    pages: list[str] = field(default_factory=list)  # every URL whose text is included
    truncated: bool = False  # text was cut to MAX_TEXT_CHARS
    job_boards: list[Board] = field(default_factory=list)  # Greenhouse/Lever/Ashby boards the site links to
    careers_url: str = ""  # a same-site careers page, if one is linked
    read_with: str = "scraper"  # "firecrawl" when the plain scraper couldn't read the site
    searched_pages: list[str] = field(default_factory=list)  # team/about pages Tavily found on the site

    def as_prompt_text(self) -> str:
        meta = "\n".join(f"{k}: {v}" for k, v in self.meta.items() if v)
        return f"URL: {self.url}\nTitle: {self.title}\n{meta}\n\n{self.text}"


def _mailto_addresses(href: str) -> list[str]:
    """Each address in a mailto link. One link can list several ("mailto:a@x.com,b@y.com"), and a site
    must never get to add a second recipient, so every part has to be one whole address on its own."""
    to = unquote(href[len("mailto:"):].split("?")[0])
    return [part.strip() for part in re.split(r"[,;]", to) if _EMAIL_RE.fullmatch(part.strip())]


def _extract_emails(candidates: list[str]) -> list[str]:
    out: list[str] = []
    for raw in candidates:
        email = raw.lower().strip().rstrip(".")
        if email.endswith(_FILE_SUFFIXES) or email in out:
            continue
        out.append(email)
    return out


def _parse(html: str, url: str) -> tuple[ScrapedPage, list[str]]:
    soup = BeautifulSoup(html, "html.parser")
    page = ScrapedPage(url=url, domain=domain_of(url))
    page.title = soup.title.get_text(strip=True) if soup.title else ""

    for tag in soup.find_all("meta"):
        key = tag.get("name") or tag.get("property")
        if key in {"description", "og:title", "og:description", "og:site_name", "twitter:description"}:
            page.meta[key] = (tag.get("content") or "").strip()

    mailtos = [
        address for a in soup.find_all("a", href=True) if a["href"].lower().startswith("mailto:")
        for address in _mailto_addresses(a["href"])
    ]
    # job boards can be linked, embedded in an iframe, or loaded by a script; read them before those tags go
    refs = [urljoin(url, tag.get(attr) or "") for tag, attr in
            [(a, "href") for a in soup.find_all("a", href=True)] +
            [(t, "src") for t in soup.find_all(["iframe", "script"], src=True)]]
    page.job_boards = find_boards(refs + board_urls_in(html))

    # candidate team/about links, same site only, ranked by how likely they are to name the founders
    host = registered_domain(urlparse(url).hostname or "")
    ranked: dict[str, int] = {}
    for a in soup.find_all("a", href=True):
        target = urljoin(url, a["href"]).split("#")[0]
        t = urlparse(target)
        if t.scheme not in ("http", "https") or registered_domain(t.hostname or "") != host:
            continue
        if target.rstrip("/") == url.rstrip("/") or len([s for s in t.path.split("/") if s]) > 2:
            continue  # the page itself, or a deep page such as a blog post
        if _SKIP_LINK.search(t.path):
            if not page.careers_url and _CAREERS_LINK.search(f"{t.path} {a.get_text(' ', strip=True)}"):
                page.careers_url = target
            continue
        label = f"{t.path} {a.get_text(' ', strip=True)}"
        tier = next((i for i, rx in enumerate(_LINK_TIERS) if rx.search(label)), None)
        if tier is not None and tier < ranked.get(target, len(_LINK_TIERS)):
            ranked[target] = tier
    extra_links = sorted(ranked, key=ranked.__getitem__)  # stable: page order within a tier

    for tag in soup(_NOISE_TAGS):
        tag.decompose()
    text = soup.get_text("\n")
    page.mailtos = _extract_emails(mailtos + _EMAIL_RE.findall(text))
    lines = (re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines())
    page.text = "\n".join(ln for ln in lines if ln)
    return page, extra_links


def _rank_found(found: list[tuple[str, str]], home: str) -> list[str]:
    """Search results kept by the same rules as homepage links: team/about/contact pages, best first; never
    terms, privacy, careers or blog posts (they don't name founders and each read can cost a credit)."""
    ranked: dict[str, int] = {}
    for url, title in found:
        path = urlparse(url).path
        if url.rstrip("/") == home.rstrip("/") or _SKIP_LINK.search(path):
            continue
        tier = next((i for i, rx in enumerate(_LINK_TIERS) if rx.search(f"{path} {title}")), None)
        if tier is not None:
            ranked[url] = min(tier, ranked.get(url, tier))
    return sorted(ranked, key=ranked.__getitem__)


class Scraper:
    def __init__(self, settings: Settings, client: Optional[httpx.Client] = None,
                 firecrawl: Optional[Firecrawl] = None, tavily: Optional[Tavily] = None) -> None:
        self.check_careers_page = settings.check_job_boards
        # optional helpers, off without a key; the budgets are per Scraper, which is one per run
        self.firecrawl = firecrawl or Firecrawl(settings.firecrawl_api_key, Budget(settings.firecrawl_pages_per_run))
        self.tavily = tavily or Tavily(settings.tavily_api_key, Budget(settings.tavily_searches_per_run))
        self._searched: dict[str, list[tuple[str, str]]] = {}  # domain -> Tavily results, so one search per site
        self.client = client or public_client(
            timeout=settings.http_timeout,
            follow_redirects=True,
            headers={
                "User-Agent": settings.user_agent,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )

    def _get_html(self, url: str) -> tuple[str, str]:
        last: Optional[Exception] = None
        for _attempt in range(2):
            try:
                resp = self.client.get(url)
                resp.raise_for_status()
                if "html" not in resp.headers.get("content-type", "html").lower():
                    raise ScrapeError(f"{url} is not an HTML page")
                return resp.text, str(resp.url)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (408, 429):  # too slow or too many requests: not now
                    raise SiteDown(f"HTTP {exc.response.status_code} for {url}") from exc
                if exc.response.status_code < 500:  # other 4xx will not improve on retry
                    raise ScrapeError(f"HTTP {exc.response.status_code} for {url}") from exc
                last = exc
            except httpx.HTTPError as exc:
                if is_private_address(exc):
                    raise NotPublic(f"Could not fetch {url}: {exc}") from exc
                last = exc
        raise SiteDown(f"Could not fetch {url}: {last}")

    def fetch(self, url: str) -> ScrapedPage:
        try:
            return self._fetch(url)
        except ValueError as exc:  # e.g. a redirect to a host with no dot ("http://intranet/")
            raise ScrapeError(f"{url}: {exc}") from exc

    def _crawl_html(self, url: str) -> tuple[str, str]:
        try:
            return self.firecrawl.html(url)
        except (CrawlBudgetSpent, CrawlUnavailable) as exc:  # nothing wrong with the site: try again next run
            raise ScrapeDeferred(str(exc)) from exc
        except CrawlError as exc:
            raise ScrapeError(str(exc)) from exc

    def _fetch(self, url: str) -> ScrapedPage:
        """The plain scraper first; Firecrawl only when it failed or read almost nothing."""
        url = normalize_url(url)
        try:
            page = self._read(url, self._get_html)
        except NotPublic:
            raise
        except ScrapeError as plain_error:
            if not self.firecrawl.enabled:
                raise
            try:
                page = self._read(url, self._crawl_html)
            except ScrapeDeferred as spent:
                raise ScrapeDeferred(f"{plain_error}; {spent}") from plain_error
            except ScrapeError as crawl_error:
                kind = SiteDown if isinstance(plain_error, SiteDown) else ScrapeError
                raise kind(f"{plain_error}; Firecrawl: {crawl_error}") from plain_error
            page.read_with = "firecrawl"
            log.info("%s read with Firecrawl (plain scraper: %s)", url, plain_error)
            return page
        if len(page.text) < THIN_TEXT and self.firecrawl.enabled:  # e.g. a JavaScript-built page with a title
            try:
                crawled = self._read(url, self._crawl_html)
            except ScrapeError as exc:
                log.debug("Firecrawl didn't help with a thin page: %s", exc)
            else:
                if len(crawled.text) > len(page.text):
                    crawled.read_with = "firecrawl"
                    # keep what the plain read found on linked pages: addresses and job boards
                    crawled.mailtos = _extract_emails(crawled.mailtos + page.mailtos)
                    crawled.job_boards += [b for b in page.job_boards if b not in crawled.job_boards]
                    crawled.careers_url = crawled.careers_url or page.careers_url
                    return crawled
        return page

    def _read(self, url: str, get_html: Callable[[str], tuple[str, str]]) -> ScrapedPage:
        html, final_url = get_html(url)
        page, extra_links = _parse(html, final_url)
        if not extra_links and self.tavily.enabled:  # no team/about link on the homepage: look on the site
            if page.domain not in self._searched:  # the plain read and a Firecrawl read share one search
                self._searched[page.domain] = self.tavily.site_pages(page.domain)
            extra_links = _rank_found(self._searched[page.domain], final_url)
            page.searched_pages = list(extra_links)
        page.pages = [final_url]

        extras: list[str] = []
        for link in extra_links[:MAX_EXTRA_PAGES]:
            try:
                sub_html, sub_url = get_html(link)
            except ScrapeDeferred:  # budget ran out mid-company: read all of it next run, not half of it now
                raise
            except ScrapeError as exc:
                log.debug("skipping extra page: %s", exc)
                continue
            if registered_domain(urlparse(sub_url).hostname or "") != registered_domain(page.domain):
                log.debug("skipping extra page that left the site: %s -> %s", link, sub_url)
                continue  # a redirect to another site: its names and addresses are not the company's
            sub, _ = _parse(sub_html, sub_url)
            page.truncated |= len(sub.text) > EXTRA_PAGE_CHARS
            extras.append(f"\n\n--- {sub_url} ---\n{_excerpt(sub.text, EXTRA_PAGE_CHARS)}")
            page.mailtos = _extract_emails(page.mailtos + sub.mailtos)
            page.pages.append(sub_url)
            page.job_boards += [b for b in sub.job_boards if b not in page.job_boards]

        # no board linked so far: one look at the careers page, only for its board link (its text isn't kept)
        if not page.job_boards and page.careers_url and self.check_careers_page:
            try:
                careers_html, careers_url = get_html(page.careers_url)
                page.job_boards = _parse(careers_html, careers_url)[0].job_boards
            except ScrapeError as exc:
                log.debug("careers page unavailable: %s", exc)

        # the first page gets what the extra pages leave, so the team page always reaches the model
        budget = MAX_TEXT_CHARS - sum(len(e) for e in extras)
        page.truncated |= len(page.text) > budget
        page.text = page.text[:budget] + "".join(extras)
        if len(page.text) < 80 and not page.meta:
            raise ScrapeError(f"{url} has too little readable text (JS-only site?)")
        return page
