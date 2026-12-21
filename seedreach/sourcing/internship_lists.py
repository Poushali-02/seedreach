"""Internship lists kept on GitHub, such as SimplifyJobs/Summer2027-Internships.

These community lists keep their openings in `.github/scripts/listings.json`: one object per opening with
`company_name`, `title`, `url` (where to apply), `locations`, `active`, `is_visible` and `date_posted` (Unix
seconds). With INTERNSHIP_LISTS set, `run` lists each new opening in the digest with its apply link, like
job-alert emails. Most openings are at large companies and link to a job board rather than the company's
own site, so they don't become drafts.

Only public files are read, and only from raw.githubusercontent.com. A list that can't be read is skipped.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Iterable, Optional

import httpx

from seedreach.sourcing.base import parse_preferences
from seedreach.sourcing.job_alerts import AlertJob, is_internship

log = logging.getLogger(__name__)

LISTINGS_PATH = ".github/scripts/listings.json"
BRANCHES = ("dev", "main")  # the lists keep their data on `dev`; `main` as a fallback


def parse_repos(raw: str) -> list[tuple[str, Optional[str]]]:
    """`"SimplifyJobs/Summer2027-Internships, acme/list@main"` -> [(repo, None), ("acme/list", "main")].

    Entries that aren't `owner/name` are dropped.
    """
    repos: list[tuple[str, Optional[str]]] = []
    for part in raw.split(","):
        repo, _, branch = part.strip().partition("@")
        if repo.count("/") == 1 and all(repo.split("/")):
            repos.append((repo, branch or None))
    return repos


def _location_matches(locations: Iterable[str], preferences: tuple[str, ...]) -> bool:
    """Whole words only, so "India" matches "Bengaluru, India" and "Remote in India" but not "Indianapolis"."""
    text = " ".join(str(loc) for loc in locations).lower()
    return any(re.search(rf"\b{re.escape(p)}\b", text) for p in preferences)


def openings_in(listings: object, repo: str, *, max_age_days: int = 7, regions: str = "",
                now: Optional[float] = None) -> list[AlertJob]:
    """The open internships in one list's `listings.json`, newest first (see `_dated_openings`)."""
    return [job for _, job in _dated_openings(listings, repo, max_age_days=max_age_days, regions=regions, now=now)]


def _dated_openings(listings: object, repo: str, *, max_age_days: int = 7, regions: str = "",
                    now: Optional[float] = None) -> list[tuple[float, AlertJob]]:
    """(date posted, opening) for the open internships in one list's `listings.json`, newest first.

    Kept: active and visible entries whose title says intern/co-op/new grad, posted within `max_age_days`
    (0 keeps every age). With `regions` ("India, Remote"), only openings whose location names one of them
    as a whole word.
    Malformed entries (a `locations` that isn't a list or a string, say) are skipped.
    """
    if not isinstance(listings, list):
        return []
    now = time.time() if now is None else now
    preferences = parse_preferences(regions)
    kept: list[tuple[float, AlertJob]] = []
    for item in listings:
        if not isinstance(item, dict) or not item.get("active") or item.get("is_visible") is False:
            continue
        company = str(item.get("company_name") or "").strip()
        role = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if not (company and role and url.startswith(("https://", "http://"))) or not is_internship(role):
            continue
        try:
            posted = float(item.get("date_posted") or 0)
        except (TypeError, ValueError):
            posted = 0.0
        if max_age_days and now - posted > max_age_days * 86400:
            continue
        raw_locations = item.get("locations") or []
        if isinstance(raw_locations, str):
            raw_locations = [raw_locations]
        if not isinstance(raw_locations, list):
            continue
        locations = [str(loc) for loc in raw_locations if loc]
        if preferences and not _location_matches(locations, preferences):
            continue
        kept.append((posted, AlertJob(repo, company, role, url, "; ".join(locations[:3]))))
    kept.sort(key=lambda pair: pair[0], reverse=True)
    return kept


def fetch_listings(client: httpx.Client, repo: str, branch: Optional[str] = None) -> Optional[object]:
    """A list's `listings.json`, parsed, or None when no branch has one or it isn't JSON."""
    for name in (branch,) if branch else BRANCHES:
        url = f"https://raw.githubusercontent.com/{repo}/{name}/{LISTINGS_PATH}"
        try:
            resp = client.get(url)
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Internship list %s unavailable: %s", repo, exc)
            return None
    log.warning("Internship list %s has no %s", repo, LISTINGS_PATH)
    return None


def list_openings(client: httpx.Client, repos: str, *, max_age_days: int = 7, regions: str = "",
                  now: Optional[float] = None) -> list[AlertJob]:
    """Openings from every list in `repos` (comma-separated `owner/name[@branch]`), each apply link once,
    newest first across all lists, so a per-run cap can't leave a later list unread. Never raises on network
    problems: that list is logged and skipped.
    """
    dated: list[tuple[float, AlertJob]] = []
    for repo, branch in parse_repos(repos):
        listings = fetch_listings(client, repo, branch)
        dated += _dated_openings(listings, repo, max_age_days=max_age_days, regions=regions, now=now)
    dated.sort(key=lambda pair: pair[0], reverse=True)  # stable: an earlier list wins a tie
    seen: set[str] = set()
    jobs: list[AlertJob] = []
    for _, job in dated:
        if job.apply_url not in seen:
            seen.add(job.apply_url)
            jobs.append(job)
    return jobs
