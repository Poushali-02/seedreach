"""Source leads from Y Combinator companies that are hiring.

Uses the community-maintained yc-oss mirror of the public YC company directory
(https://github.com/yc-oss/api), which is plain JSON: no scraping, no key. It already
flags which companies are hiring, plus their team size, batch and regions.
"""

from __future__ import annotations

import html
import json
import logging
import re
from typing import Any, Iterator, NamedTuple, Optional

import httpx

from seedreach.config import Settings
from seedreach.sourcing.base import BaseSourcingProvider, Lead, parse_preferences, region_rank
from seedreach.utils import strip_markdown

log = logging.getLogger(__name__)

API = "https://yc-oss.github.io/api/companies/hiring.json"


def _is_remote_friendly(company: dict[str, Any]) -> bool:
    return any("remote" in str(r).lower() for r in company.get("regions") or [])


def parse_regions(raw: str) -> set[str]:
    """`"India, Remote"` -> {"india", "remote"}. Empty entries are ignored."""
    return {r.strip().lower() for r in raw.split(",") if r.strip()}


def _region_names(company: dict[str, Any]) -> set[str]:
    return {str(r).strip().lower() for r in company.get("regions") or []}


def select_companies(
    companies: list[dict[str, Any]], max_team_size: int, regions: Optional[set[str]] = None,
    prefer: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Active, hiring, small companies with a website: remote-friendly first, then newest launches.

    With `regions`, keep only companies that list at least one of them. Names are matched whole
    (case-insensitive), so "remote" doesn't also match YC's separate "Partly Remote" region.
    With `prefer` (see parse_preferences), companies listing the first preferred region come first,
    then the second, and so on, then the rest; the usual order applies within each group.
    """
    picked = []
    for c in companies:
        if c.get("status") != "Active" or not c.get("isHiring") or not c.get("website"):
            continue
        if regions and not regions & _region_names(c):
            continue
        size = c.get("team_size")
        if isinstance(size, int):
            if size > max_team_size:
                continue
        elif c.get("stage") != "Early":  # unknown size: only keep if YC marks it early-stage
            continue
        picked.append(c)
    picked.sort(key=lambda c: (region_rank(c.get("regions") or [], prefer),
                               not _is_remote_friendly(c), -(c.get("launched_at") or 0)))
    return picked


class YCDirectoryProvider(BaseSourcingProvider):
    name = "yc"

    def __init__(self, settings: Settings, client: Optional[httpx.Client] = None) -> None:
        self.settings = settings
        self.client = client or httpx.Client(timeout=max(settings.http_timeout, 30.0))

    def iter_leads(self) -> Iterator[Lead]:
        try:
            resp = self.client.get(API)
            resp.raise_for_status()
            companies = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("YC directory unavailable: %s", exc)
            return

        regions = parse_regions(self.settings.yc_regions)
        prefer = parse_preferences(self.settings.prefer_regions)
        known = {name for c in companies for name in _region_names(c)}
        for setting, names in (("YC_REGIONS", regions), ("PREFER_REGIONS", set(prefer))):
            unknown = names - known
            if unknown:  # most likely a typo: YC's names are e.g. "India", "Remote", "America / Canada"
                log.warning("%s: no hiring YC company lists %s; check the spelling",
                            setting, ", ".join(sorted(unknown)))
        for c in select_companies(companies, self.settings.yc_max_team_size, regions, prefer):
            batch = c.get("batch") or "YC"
            yield Lead(
                url=c["website"],
                source=self.name,
                name_hint=strip_markdown(c.get("name") or "")[:80] or None,
                context=strip_markdown(f"{batch}: {c.get('one_liner') or ''}")[:300],
                regions=tuple(str(r) for r in c.get("regions") or []),
                founders_url=c.get("url") or None,
            )


class YCFounder(NamedTuple):
    """One founder as the company's public YC page lists them."""
    name: str
    title: str
    linkedin: Optional[str] = None  # https://www.linkedin.com/in/<slug>/, or None when YC has none


_LINKEDIN_PROFILE = re.compile(r"^https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/([^/?#\s]+)/?(?:[?#].*)?$", re.I)


def linkedin_profile(url: object) -> Optional[str]:
    """A LinkedIn profile link in one plain form (https://www.linkedin.com/in/<slug>/), or None for anything else.

    Only personal profiles (/in/) pass: a company page, a search or a link to another site is not a founder.
    """
    match = _LINKEDIN_PROFILE.match(str(url or "").strip())
    return f"https://www.linkedin.com/in/{match.group(1)}/" if match else None


def yc_founder_profiles(page_url: str, client: httpx.Client) -> list[YCFounder]:
    """The founders on a company's YC page, CEO first, with their LinkedIn profile when YC lists one.

    [] if the page can't be read. Never raises. YC pages embed their data as JSON in a `data-page`
    attribute; the founders are under props.company. The page says whether YC holds an email for a founder
    (`has_email`) but never shows the address, so there is none to read here.
    """
    try:
        resp = client.get(page_url)
        resp.raise_for_status()
        match = re.search(r'data-page="([^"]*)"', resp.text)
        props = json.loads(html.unescape(match.group(1)))["props"] if match else {}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.debug("YC founders not read from %s: %s", page_url, exc)
        return []
    company = props.get("company") if isinstance(props, dict) else None
    listed = company.get("founders") if isinstance(company, dict) else None
    founders = []
    for f in listed if isinstance(listed, list) else []:  # a page shaped otherwise lists no one
        if not isinstance(f, dict):
            continue
        name = strip_markdown(str(f.get("full_name") or "")).strip()
        if name:
            founders.append(YCFounder(name, str(f.get("title") or ""), linkedin_profile(f.get("linkedin_url"))))
    return sorted(founders, key=lambda f: "ceo" not in f.title.lower())


def yc_founders(page_url: str, client: httpx.Client) -> list[tuple[str, str]]:
    """[(name, title)] from a company's YC page, CEO first; [] if the page can't be read. Never raises.

    Kept for callers that unpack pairs; yc_founder_profiles also gives each founder's LinkedIn profile.
    """
    return [(f.name, f.title) for f in yc_founder_profiles(page_url, client)]


def match_founder(name: str, founders: list[YCFounder]) -> Optional[YCFounder]:
    """The one YC founder whose name contains every word of `name` (case ignored); None if none or several.

    So "Ada" or "Ada Lovelace" from the company's site finds "Ada Lovelace" on YC, but "Ada" matches nobody
    when two founders are called Ada: a LinkedIn link to the wrong person is worse than a search.
    """
    words = set(name.lower().split())
    if not words:
        return None
    hits = [f for f in founders if words <= set(f.name.lower().split())]
    return hits[0] if len(hits) == 1 else None
