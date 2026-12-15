"""Find a founder's email: Apollo -> the founder's own address on the site -> email-finder services, in order
(Hunter first; each one with a key, until one answers or all are out of credits) -> a guess in the site's format.

Every result carries a confidence:
  verified           Apollo, or a finder service, says the mailbox exists
  on site            a personal address printed on the company's pages
  generic            hello@ / founders@ / team@ printed on the site
  pattern from site  the founder's name in the format the site's own addresses use (first.last@, first@)
  guess              {first}@domain with no evidence beyond an MX record; the pipeline does not draft these
                     unless ALLOW_GUESSED_EMAILS is set
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal, Optional

import dns.exception
import dns.resolver
import httpx

from seedreach.config import Settings

log = logging.getLogger(__name__)

APOLLO_URL = "https://api.apollo.io/v1/people/match"
HUNTER_URL = "https://api.hunter.io/v2/email-finder"

# Inboxes nobody reads as a person (or that would be rude to cold-email).
_BAD_LOCALPARTS = {
    "support", "press", "jobs", "careers", "privacy", "legal", "abuse", "noreply", "no-reply",
    "security", "billing", "sales", "help", "admin", "webmaster", "postmaster", "media", "pr",
}
_GENERIC_OK = {"founders", "founder", "hello", "hi", "team", "contact", "info", "hey"}
# Customer-service and other role inboxes often carry a prefix or suffix (refunds@, loansupport@,
# customercare@), so these words count anywhere in the local part. Short ones only as the whole part.
_ROLE_WORDS = (
    "support", "refund", "billing", "invoice", "payment", "customer", "service", "complaint", "grievance",
    "compliance", "privacy", "legal", "abuse", "security", "noreply", "no-reply", "donotreply", "postmaster",
    "webmaster", "careers", "feedback", "enquir", "inquir", "nodal", "press", "marketing",
)
_ROLE_EXACT = {"help", "sales", "admin", "media", "pr", "jobs", "hr", "care", "ops", "kyc", "accounts", "bd"}


def is_role_inbox(local_part: str) -> bool:
    """A support, billing or other role inbox that no founder reads: never drafted to."""
    local = local_part.lower()
    return local in _BAD_LOCALPARTS or local in _ROLE_EXACT or any(word in local for word in _ROLE_WORDS)


_ADDRESS = re.compile(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", re.I)


def _at_domain(address: str, domain: str) -> bool:
    """One whole address whose host is the company's domain or a subdomain of it. Checking only the end
    of the string would let "evil@x.example,hello@acme.com" through as an acme.com address."""
    if not _ADDRESS.fullmatch(address):
        return False
    host = address.rsplit("@", 1)[1].lower()
    return host == domain or host.endswith("." + domain)

Source = Literal["apollo", "hunter", "mailto", "heuristic"]
GUESS = "guess"


@dataclass(frozen=True)
class EmailResult:
    email: str
    source: Source
    confidence: str  # verified / on site / generic / pattern from site / guess (see module docstring)

    @property
    def is_guess(self) -> bool:
        return self.confidence == GUESS


def _slug(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", ascii_name.lower())


def has_mx(domain: str, timeout: float = 5.0) -> bool:
    try:
        resolver = dns.resolver.Resolver()
        resolver.lifetime = timeout
        return len(resolver.resolve(domain, "MX")) > 0
    except (dns.exception.DNSException, OSError):
        return False


class EmailFinder:
    def __init__(self, settings: Settings, client: Optional[httpx.Client] = None) -> None:
        self.settings = settings
        self.client = client or httpx.Client(timeout=settings.http_timeout)
        self.apollo_enabled = bool(settings.apollo_api_key)  # off for the run once Apollo refuses the key
        # Finder services, tried in this order; each is dropped for the rest of the run once it refuses the key
        # or says its credits are used up (free tiers refill monthly, so the next run tries it again).
        self.finders = [name for name, key in (("hunter", settings.hunter_api_key),) if key]

    # ---- providers -----------------------------------------------------
    def _apollo(self, domain: str, company: str, first: str, last: Optional[str]) -> Optional[EmailResult]:
        if not self.apollo_enabled:
            return None
        payload = {
            "first_name": first, "last_name": last or "", "domain": domain,
            "organization_name": company, "reveal_personal_emails": False,
        }
        try:
            resp = self.client.post(
                APOLLO_URL, json=payload,
                headers={"X-Api-Key": self.settings.apollo_api_key, "Cache-Control": "no-cache"},
            )
            if resp.status_code in (401, 403):  # bad key, or the free plan (people/match is paid-only)
                self.apollo_enabled = False
                log.warning("Apollo email lookups are off for this run (HTTP %s): %s",
                            resp.status_code, resp.text[:160])
                return None
            resp.raise_for_status()
            person = resp.json().get("person") or {}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Apollo lookup failed: %s", exc)
            return None
        email = (person.get("email") or "").lower()
        if not email or "email_not_unlocked" in email or "@" not in email:
            return None
        status = person.get("email_status") or "unknown"
        return EmailResult(email, "apollo", "verified" if status == "verified" else f"apollo:{status}")

    def _hunter(self, domain: str, first: str, last: Optional[str]) -> Optional[EmailResult]:
        """Hunter's Email Finder. Trusted only when Hunter verified the mailbox ("valid"): accept-all and unknown
        addresses are as good as a guess. A miss costs no credit."""
        params = {"domain": domain, "first_name": first, "last_name": last} if last else \
            {"domain": domain, "full_name": first}
        try:
            resp = self.client.get(HUNTER_URL, params=params, headers={"X-API-KEY": self.settings.hunter_api_key})
        except httpx.HTTPError as exc:
            log.warning("Hunter lookup failed: %s", exc)
            return None
        if resp.status_code in (401, 403, 429):  # bad key, rate limit, or this month's credits are used up
            self.finders.remove("hunter")
            log.warning("Hunter lookups are off for this run (HTTP %s): %s", resp.status_code, resp.text[:160])
            return None
        if resp.status_code != 200:  # 400 invalid_domain, 451 claimed_email (asked not to be found), 5xx
            log.debug("Hunter lookup for %s: HTTP %s", domain, resp.status_code)
            return None
        try:
            data = resp.json().get("data") or {}
        except ValueError:
            return None
        email = (data.get("email") or "").lower()
        status = (data.get("verification") or {}).get("status")
        if status != "valid" or not _at_domain(email, domain) or is_role_inbox(email.split("@")[0]):
            return None
        return EmailResult(email, "hunter", "verified")

    def _services(self, domain: str, first: str, last: Optional[str]) -> Optional[EmailResult]:
        """The first finder service, in order, that returns an address it verified."""
        for name in list(self.finders):
            if result := getattr(self, f"_{name}")(domain, first, last):
                return result
        return None

    @staticmethod
    def _site_addresses(domain: str, mailtos: list[str]) -> tuple[list[str], list[str]]:
        """(personal, generic) addresses at the company's domain, minus inboxes nobody reads as a person."""
        usable = [m for m in mailtos if _at_domain(m, domain)]
        usable = [m for m in usable if not is_role_inbox(m.split("@")[0])]
        return ([m for m in usable if m.split("@")[0] not in _GENERIC_OK],
                [m for m in usable if m.split("@")[0] in _GENERIC_OK])

    @staticmethod
    def _site_pattern(personal: list[str]) -> Optional[str]:
        """The format the site's own personal addresses use: 'first.last', 'first_last' or 'first'."""
        local_parts = [m.split("@")[0] for m in personal]
        for sep in (".", "_"):
            if any(re.fullmatch(rf"[a-z]+\{sep}[a-z]+", p) for p in local_parts):
                return f"first{sep}last"
        return "first" if any(re.fullmatch(r"[a-z]{2,}", p) for p in local_parts) else None

    # ---- public --------------------------------------------------------
    def find(
        self, domain: str, company: str, first: Optional[str], last: Optional[str], mailtos: list[str],
    ) -> Optional[EmailResult]:
        """Best address in order: verified, the founder's own on the site, the founder's in the site's format,
        anyone's on the site, a generic inbox, then a bare guess."""
        f, l = _slug(first or ""), _slug(last or "")
        if first and (result := self._apollo(domain, company, first, last)):
            return result
        personal, generic = self._site_addresses(domain, mailtos)
        if f and (mine := next((m for m in personal + generic if f in _slug(m.split("@")[0])), None)):
            return EmailResult(mine, "mailto", "on site")
        if first and (result := self._services(domain, first, last)):  # after the site: credits only when needed
            return result
        pattern = self._site_pattern(personal)
        if f and pattern and (pattern == "first" or l) and has_mx(domain):
            local = f if pattern == "first" else f"{f}{pattern[5]}{l}"
            return EmailResult(f"{local}@{domain}", "heuristic", "pattern from site")
        if personal:
            return EmailResult(personal[0], "mailto", "on site")
        if generic:
            return EmailResult(generic[0], "mailto", "generic")
        if f and has_mx(domain):
            return EmailResult(f"{f}@{domain}", "heuristic", GUESS)
        return None
