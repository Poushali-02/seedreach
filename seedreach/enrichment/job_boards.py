"""Find open internships on a company's public job board (Greenhouse, Lever or Ashby).

The scraper notices links to these boards on the company's own pages; this module reads each board's
free public JSON API and keeps internship roles. It never raises on network or data errors: a board
that can't be read is reported with a reason instead, so "checked, nothing open" stays distinct from
"couldn't check".

Public APIs (no key):
  Greenhouse  https://boards-api.greenhouse.io/v1/boards/<token>/jobs        {"jobs": [{"title", "absolute_url",
                                                                                "first_published"}]}
  Lever       https://api.lever.co/v0/postings/<site>?mode=json              [{"text", "hostedUrl", "categories",
                                                                               "createdAt"}]
  Ashby       https://api.ashbyhq.com/posting-api/job-board/<name>           {"jobs": [{"title", "jobUrl", "isListed",
                                                                                "employmentType", "publishedAt"}]}
The boards only list open postings, but an opening can stay up for years, so each role keeps the date it was
first posted: Greenhouse "first_published" (ISO time), Lever "createdAt" (milliseconds since 1970), Ashby
"publishedAt" (ISO time). Greenhouse's "updated_at" isn't used: it changes for every job whenever the board
is synced. An unknown board returns 404 on all three. Ashby can also return 200 with no jobs for a name that has
no board, so an empty Ashby result means "nothing found", not "no internships".
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import parse_qs, urlparse

import httpx

from seedreach.fields import is_technical, title_fits, wants_internship
from seedreach.profile import Profile

log = logging.getLogger(__name__)

# board host -> ATS name. Paths look like /<token>, /<token>/jobs/<id>, or /embed/job_board?for=<token>.
_HOSTS = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
}
_API = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{token}/jobs",
    "lever": "https://api.lever.co/v0/postings/{token}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{token}",
}
# Board URLs anywhere in raw HTML: careers pages often carry them in page data, not in <a> tags.
_BOARD_URL = re.compile(r"https?://(?:boards|job-boards)\.greenhouse\.io/[^\s\"'<>]+|"
                        r"https?://jobs\.lever\.co/[^\s\"'<>]+|https?://jobs\.ashbyhq\.com/[^\s\"'<>]+")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_NOT_TOKENS = {"embed", "jobs", "api", "v0", "v1"}

# Whole words only, so "Internal Tools" and "International" don't count.
_INTERN = re.compile(r"\b(intern(ship)?s?|new[ -]grad(uate)?s?|co-?op)\b", re.I)
_INTERN_ONLY = re.compile(r"\b(intern(ship)?s?|co-?op)\b", re.I)
# Only engineering/AI/data roles get named in a draft: a "Finance Intern" opening isn't one to mention.
_ENGINEERING = re.compile(
    r"\b(software|engineer(ing)?|developer|backend|back-end|full[ -]?stack|platform|infrastructure|"
    r"ai|ml|machine learning|data|scientist|deployment|forward[ -]deployed|devops|security|systems?)\b",
    re.I,
)
# Within those, roles closest to backend/AI work come first.
_PREFERRED = re.compile(r"\b(backend|back-end|ai|ml|machine learning|platform|infrastructure|data|python)\b", re.I)


@dataclass(frozen=True)
class Board:
    ats: str  # "greenhouse" | "lever" | "ashby"
    token: str

    @property
    def label(self) -> str:
        return f"{self.ats}:{self.token}"


@dataclass(frozen=True)
class Role:
    title: str
    url: str
    board: str  # Board.label
    posted: Optional[date] = None  # when the opening was first posted; None if the board doesn't say
    internship: bool = True  # False for full-time new-grad roles matched by _INTERN without intern/co-op flags

    def to_dict(self) -> dict[str, object]:
        return {"title": self.title, "url": self.url or None, "internship": self.internship,
                "posted": self.posted.isoformat() if self.posted else None}


def _today() -> date:
    return datetime.now(timezone.utc).date()


@dataclass
class BoardCheck:
    roles: list[Role] = field(default_factory=list)  # internship roles, any discipline
    problems: list[str] = field(default_factory=list)  # e.g. "lever:acme not_found"

    def best_role(self, max_age_days: int = 0, today: Optional[date] = None) -> Optional[Role]:
        """The engineering internship to name in a draft, preferring backend/AI/data, then the newest.

        With `max_age_days`, openings first posted longer ago than that are left out (an opening can stay
        listed long after anyone reads applications). Roles with no posting date are kept. None if no role
        is left.
        """
        return self._preferred(self.recent(self.engineering_roles(), max_age_days, today))

    @staticmethod
    def _preferred(roles: list[Role]) -> Optional[Role]:
        return min(roles, default=None, key=lambda r: (not _PREFERRED.search(r.title),
                                                       -(r.posted.toordinal() if r.posted else 0)))

    def engineering_roles(self) -> list[Role]:
        return [r for r in self.roles if _ENGINEERING.search(r.title)]

    def roles_for(self, profile: Profile) -> list[Role]:
        """The roles in this candidate's kind of work: engineering, AI and data for a technical profile, without
        the ones that only mention it ("Growth Marketing Intern (AI)")."""
        if is_technical(profile):
            return [r for r in self.engineering_roles() if title_fits(r.title, profile) is not False]
        return [r for r in self.roles if title_fits(r.title, profile)]

    def best_for(self, profile: Profile, max_age_days: int = 0, today: Optional[date] = None) -> Optional[Role]:
        """The role to name in this candidate's email, from `roles_for`: for a technical profile backend, AI and data
        first (like `best_role`), then the newest; for anyone else the newest. None if there is none.

        An internship comes last for someone who isn't asking for one, so it never hides a new-grad opening. It is
        still returned when it's all there is, for the digest; `matching_role` keeps it out of the email."""
        roles = self.recent(self.roles_for(profile), max_age_days, today)
        if not wants_internship(profile):
            roles = [r for r in roles if not r.internship] or roles
        if is_technical(profile):
            return self._preferred(roles)
        return max(roles, key=lambda r: r.posted.toordinal() if r.posted else 0, default=None)

    @staticmethod
    def recent(roles: list[Role], max_age_days: int = 0, today: Optional[date] = None) -> list[Role]:
        """The roles posted within `max_age_days` (0: all of them). Roles with no posting date are kept."""
        if max_age_days <= 0:
            return list(roles)
        today = today or _today()
        return [r for r in roles if r.posted is None or (today - r.posted).days <= max_age_days]


def opening_for(found: Mapping[str, Any], profile: Profile) -> Optional[Role]:
    """The opening to name in this candidate's email, from a Finding's `to_dict()`: research is done once and shared,
    but a marketing and a backend candidate should each hear about their own kind of opening. Data with no
    `openings` (saved before they were kept) may still have the engineering `role`. Pass the result to `matching_role` before naming it."""
    def day(value: object) -> Optional[date]:
        return _posted(value) if isinstance(value, str) else None

    openings = found.get("openings")
    if not openings:
        title = found.get("role")
        if not title or title_fits(title, profile) is False:
            return None
        intern = found.get("role_is_internship")
        return Role(title, found.get("apply_url") or "", "", day(found.get("role_posted")),
                    _has_intern_only(title) if intern is None else bool(intern))
    roles = [Role(o["title"], o.get("url") or "", "", day(o.get("posted")), bool(o.get("internship", True)))
             for o in openings if o.get("title")]
    return BoardCheck(roles).best_for(profile)


def board_urls_in(html: str) -> list[str]:
    """Every Greenhouse/Lever/Ashby URL in a page's raw HTML, including ones inside scripts or page data."""
    return _BOARD_URL.findall(html.replace("\\/", "/"))  # JSON often escapes slashes as \/


def find_boards(urls: Iterable[str]) -> list[Board]:
    """Job boards referenced by these URLs (links, iframes or scripts on the company's pages), deduplicated."""
    boards: list[Board] = []
    for raw in urls:
        try:
            parsed = urlparse(raw.strip())
        except ValueError:
            continue
        ats = _HOSTS.get((parsed.hostname or "").lower())
        if ats is None:
            continue
        token = (parse_qs(parsed.query).get("for") or [""])[0]  # Greenhouse embeds: /embed/job_board?for=<token>
        if not token:
            parts = [p for p in parsed.path.split("/") if p]
            token = parts[0] if parts else ""
        if token.lower() in _NOT_TOKENS or not _TOKEN.match(token):
            continue
        board = Board(ats, token)
        if board not in boards:
            boards.append(board)
    return boards


def _posted(value: object) -> Optional[date]:
    """A posting date from an ISO time ("2026-10-22T11:22:01-04:00") or Lever's epoch milliseconds."""
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return datetime.fromtimestamp(value / 1000, timezone.utc).date()
        if isinstance(value, str) and len(value) >= 10:
            return date.fromisoformat(value[:10])  # the date as the board wrote it; time and zone don't matter
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _is_internship(title: str, *flags: object) -> bool:
    return bool(_INTERN.search(title)) or any(str(f).strip().lower() in {"intern", "internship"} for f in flags)


def _has_intern_only(title: str, *flags: object) -> bool:
    return bool(_INTERN_ONLY.search(title)) or any(str(f).strip().lower() in {"intern", "internship"} for f in flags)


def _roles_from(board: Board, data: object) -> list[Role]:
    roles: list[Role] = []
    if board.ats == "lever":
        rows = data if isinstance(data, list) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = str(row.get("text") or "").strip()
            categories = row.get("categories")
            commitment = categories.get("commitment") if isinstance(categories, dict) else ""
            if title and _is_internship(title, commitment):
                roles.append(Role(title, str(row.get("hostedUrl") or ""), board.label,
                                  _posted(row.get("createdAt")), _has_intern_only(title, commitment)))
        return roles
    rows = data.get("jobs") if isinstance(data, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        if board.ats == "ashby":
            if row.get("isListed") is False:
                continue
            url, flags, posted = row.get("jobUrl"), (row.get("employmentType"),), row.get("publishedAt")
        else:
            url, flags, posted = row.get("absolute_url"), (), row.get("first_published")
        if title and _is_internship(title, *flags):
            roles.append(Role(title, str(url or ""), board.label, _posted(posted), _has_intern_only(title, *flags)))
    return roles


class JobBoardChecker:
    def __init__(self, timeout: float = 15.0, client: Optional[httpx.Client] = None) -> None:
        self.client = client or httpx.Client(timeout=timeout, follow_redirects=True)

    def check(self, boards: Iterable[Board]) -> BoardCheck:
        result = BoardCheck()
        for board in boards:
            try:
                resp = self.client.get(_API[board.ats].format(token=board.token))
            except httpx.TimeoutException:
                result.problems.append(f"{board.label} timeout")
                continue
            except httpx.HTTPError as exc:
                result.problems.append(f"{board.label} unreachable")
                log.debug("job board %s unreachable: %s", board.label, exc)
                continue
            if resp.status_code == 404:
                result.problems.append(f"{board.label} not_found")
                continue
            if resp.status_code >= 400:
                result.problems.append(f"{board.label} http_{resp.status_code}")
                continue
            try:
                data = resp.json()
            except ValueError:
                result.problems.append(f"{board.label} bad_json")
                continue
            result.roles.extend(_roles_from(board, data))
        return result
