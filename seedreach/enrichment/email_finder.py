"""Find a founder's email: Apollo -> the founder's own address on the site -> email-finder services, in order
(Hunter first; each one with a key, until one answers or all are out of credits) -> a guess in the site's format.

Every result carries a confidence:
  verified           Apollo, or a finder service, says the mailbox exists
  on site            a personal address printed on the company's pages
  generic            hello@ / founders@ / team@ printed on the site
  pattern from site  the founder's name in the format the site's own addresses use (first.last@, first@); drafted
                     to unless DRAFT_PATTERN_EMAILS=0, since nobody has checked that the mailbox exists
  guess              {first}@domain with no evidence beyond an MX record; the pipeline does not draft these
                     unless ALLOW_GUESSED_EMAILS is set. With Tomba keys, up to TOMBA_VERIFY_PER_RUN guesses a run
                     are checked with Tomba's Email Verifier first, and become "verified" when the mailbox exists.
"""

from __future__ import annotations

import logging
import re
import time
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
PROSPEO_URL = "https://api.prospeo.io/enrich-person"
TOMBA_URL = "https://api.tomba.io/v1/email-finder"
TOMBA_VERIFY_URL = "https://api.tomba.io/v1/email-verifier"
SNOV_TOKEN_URL = "https://api.snov.io/v1/oauth/access_token"
SNOV_START_URL = "https://api.snov.io/v2/emails-by-domain-by-name/start"
SNOV_RESULT_URL = "https://api.snov.io/v2/emails-by-domain-by-name/result"
FINDYMAIL_URL = "https://app.findymail.com/api/search/name"
SNOV_POLLS, SNOV_WAIT = 10, 3.0  # Snov searches in the background (6 s to 20+ s live): up to 30 s, then move on
# Seconds a service rests after too many requests: the whole second or minute, as Tomba's docs ask. The day's limit
# isn't here: the service is off for the run. Free plans: Tomba 1 a second, 2 a minute, 5 a day; Prospeo 1, 20, 50.
RESTS = {"second": 1.0, "minute": 60.0}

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
    "partner", "investor", "recruit", "newsletter",
)
_ROLE_EXACT = {"help", "sales", "admin", "media", "pr", "jobs", "hr", "care", "ops", "kyc", "accounts", "bd",
               "ir", "hiring", "talent", "finance", "events"}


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

Source = Literal["apollo", "hunter", "prospeo", "tomba", "snov", "findymail", "mailto", "heuristic"]
GUESS = "guess"
PATTERN = "pattern from site"


@dataclass(frozen=True)
class EmailResult:
    email: str
    source: Source
    confidence: str  # verified / on site / generic / pattern from site / guess (see module docstring)

    @property
    def is_guess(self) -> bool:
        return self.confidence == GUESS

    @property
    def is_pattern(self) -> bool:
        """The founder's name put into the site's own address format: likelier than a guess, still unchecked."""
        return self.confidence == PATTERN


def _slug(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", ascii_name.lower())


def is_theirs(local_part: str, first: str, last: str = "") -> bool:
    """Whether the part before the @ is this person's name: ada@, ada.lovelace@, adal@, lovelace.ada@. A name inside
    another word doesn't count: brian@ is not Ian's."""
    f, l = _slug(first), _slug(last)
    if not f:
        return False
    local = re.sub(r"[^a-z]", "", local_part.lower())
    if f in re.split(r"[^a-z]+", local_part.lower()) or local == f or (l and local == l + f):
        return True
    return bool(l) and local.startswith(f) and l.startswith(local[len(f):])


def has_mx(domain: str, timeout: float = 5.0) -> bool:
    for _attempt in range(2):  # a slow or failing DNS server gets a second try: "no" skips the company for good
        try:
            resolver = dns.resolver.Resolver()
            resolver.lifetime = timeout
            return len(resolver.resolve(domain, "MX")) > 0
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return False
        except (dns.exception.DNSException, OSError):
            continue
    return False


def _limit_hit(resp: httpx.Response) -> Optional[str]:
    """Which limit a 429 is about: "day", "minute", "second", or None when it doesn't say. Tomba and Prospeo send how
    many requests are left of each; Tomba leaves out the second, and asks to wait 1 (Retry-After)."""
    for limit, header in (("day", "daily"), ("minute", "minute"), ("second", "second")):
        if resp.headers.get(f"x-{header}-request-left") == "0":
            return limit
    wait = resp.headers.get("retry-after", "")
    if not wait.isdigit():  # not sent, or a date
        return None
    return "second" if int(wait) <= 1 else "minute" if int(wait) <= 60 else "day"


class _OptedOut(Exception):
    """A finder service said the person asked it not to process their data (Hunter answers HTTP 451)."""

    def __init__(self, service: str) -> None:
        super().__init__(service)
        self.service = service


class EmailFinder:
    def __init__(self, settings: Settings, client: Optional[httpx.Client] = None) -> None:
        self.settings = settings
        self.client = client or httpx.Client(timeout=settings.http_timeout)
        self.apollo_enabled = bool(settings.apollo_api_key)  # off for the run once Apollo refuses the key
        # Finder services, tried in this order; each is dropped for the rest of the run once it refuses the key
        # or says its credits are used up (free tiers refill monthly, so the next run tries it again). One that was
        # only asked too often in a second or a minute rests and is asked again (_rest).
        self.finders = [name for name, key in (
            ("hunter", settings.hunter_api_key),
            ("prospeo", settings.prospeo_api_key),
            ("tomba", settings.tomba_api_key and settings.tomba_secret_key),
            ("snov", settings.snov_api_user_id and settings.snov_api_user_secret),
            ("findymail", settings.findymail_api_key),
        ) if key]
        self._snov_token = ""
        self._rest_until: dict[str, float] = {}  # a service that was asked too often -> when to ask it again
        # Tomba Email Verifier checks left this run, for guesses only (its free credits are few: ration them).
        self.verify_left = max(0, settings.tomba_verify_per_run) \
            if settings.tomba_api_key and settings.tomba_secret_key else 0
        # Domains whose founder asked a finder service not to process their data (Hunter's HTTP 451). For these,
        # find() stops: no other service, no address built from the site's format, no guess.
        self.opted_out: set[str] = set()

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
            return self._off("hunter", resp)
        if resp.status_code == 451:  # claimed_email: the person asked Hunter not to process their data
            raise _OptedOut("hunter")
        if resp.status_code != 200:  # 400 invalid_domain, 5xx
            log.debug("Hunter lookup for %s: HTTP %s", domain, resp.status_code)
            return None
        try:
            data = resp.json().get("data") or {}
        except ValueError:
            return None
        status = (data.get("verification") or {}).get("status")
        return self._trusted("hunter", data.get("email"), domain, status == "valid")

    # ---- shared by the services ----------------------------------------
    def _resting(self, name: str) -> bool:
        return time.monotonic() < self._rest_until.get(name, 0.0)

    def _rest(self, name: str, resp: httpx.Response) -> bool:
        """After a 429: True when it was only too many requests in a second or a minute. The service is then left alone
        for that long, while the run goes on, and asked again for a later company. False when it should be off for the
        run: the day's limit, no word on which limit it was, or refused again right after a rest."""
        limit = _limit_hit(resp)
        if limit not in RESTS or name in self._rest_until:
            return False
        self._rest_until[name] = time.monotonic() + RESTS[limit]
        log.warning("%s: too many requests in one %s; asking it again later in this run", name.capitalize(), limit)
        return True

    def _off(self, name: str, resp: httpx.Response) -> None:
        """Drop a service for the rest of the run: bad key, the day's limit, or this month's credits used up."""
        if name in self.finders:
            self.finders.remove(name)
        limit = _limit_hit(resp) if resp.status_code == 429 else None
        log.warning("%s lookups are off for this run (HTTP %s%s): %s", name.capitalize(), resp.status_code,
                    f", limit per {limit}" if limit else "", resp.text[:160])
        return None

    @staticmethod
    def _trusted(name: str, email: Optional[str], domain: str, verified: bool,
                 confidence: str = "verified") -> Optional[EmailResult]:
        """The address, only if the service verified it, it is at the company's domain and not a role inbox."""
        email = (email or "").strip().lower()
        if not verified or not _at_domain(email, domain) or is_role_inbox(email.split("@")[0]):
            return None
        return EmailResult(email, name, confidence)  # type: ignore[arg-type]

    def _prospeo(self, domain: str, first: str, last: Optional[str]) -> Optional[EmailResult]:
        """Prospeo's enrich-person, asking for verified emails only. NO_MATCH costs nothing."""
        person = {"first_name": first, "last_name": last, "company_website": domain} if last else \
            {"full_name": first, "company_website": domain}
        try:
            resp = self.client.post(PROSPEO_URL, json={"only_verified_email": True, "data": person},
                                    headers={"X-KEY": self.settings.prospeo_api_key})
            body = resp.json() if resp.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Prospeo lookup failed: %s", exc)
            return None
        code = body.get("error_code") if isinstance(body, dict) else None
        if resp.status_code == 429 and self._rest("prospeo", resp):
            return None
        if resp.status_code == 429 or code in ("INVALID_API_KEY", "INSUFFICIENT_CREDITS") or resp.status_code in (401, 402, 403):
            return self._off("prospeo", resp)
        self._rest_until.pop("prospeo", None)  # it answered
        if resp.status_code != 200 or not isinstance(body, dict):
            return None
        email = ((body.get("person") or {}).get("email") or {})
        return self._trusted("prospeo", email.get("email"), domain, str(email.get("status")).upper() == "VERIFIED")

    def _tomba(self, domain: str, first: str, last: Optional[str]) -> Optional[EmailResult]:
        """Tomba's Email Finder. Not found is a 200 with no email, and costs nothing."""
        params = {"domain": domain, "first_name": first, "last_name": last} if last else \
            {"domain": domain, "full_name": first}
        try:
            resp = self.client.get(TOMBA_URL, params=params, headers={
                "X-Tomba-Key": self.settings.tomba_api_key, "X-Tomba-Secret": self.settings.tomba_secret_key})
        except httpx.HTTPError as exc:
            log.warning("Tomba lookup failed: %s", exc)
            return None
        if resp.status_code == 429 and self._rest("tomba", resp):
            return None
        if resp.status_code in (401, 402, 403, 429):
            return self._off("tomba", resp)
        self._rest_until.pop("tomba", None)  # it answered
        if resp.status_code != 200:
            return None
        try:
            data = resp.json().get("data") or {}
        except ValueError:
            return None
        status = (data.get("verification") or {}).get("status")
        return self._trusted("tomba", data.get("email"), domain, status == "valid")

    def _verify_guess(self, email: str, domain: str) -> Optional[EmailResult]:
        """A guessed address, as "verified" when Tomba's Email Verifier says the mailbox exists ("valid").
        accept_all, unknown and invalid stay unverified. Uses one of this run's `verify_left` checks; out of
        credits, the day's limit or a bad key ends the checks for the run. Raises _OptedOut on HTTP 451."""
        if self.verify_left <= 0 or self._resting("tomba verifier"):  # Tomba counts it apart from its Email Finder
            return None
        self.verify_left -= 1
        try:
            resp = self.client.get(TOMBA_VERIFY_URL, params={"email": email}, headers={
                "X-Tomba-Key": self.settings.tomba_api_key, "X-Tomba-Secret": self.settings.tomba_secret_key},
                timeout=httpx.Timeout(self.settings.http_timeout, read=self.settings.tomba_verify_timeout))
        except httpx.HTTPError as exc:
            log.warning("Tomba verification failed: %s", exc)
            return None
        if resp.status_code == 451:  # the owner asked Tomba to withhold this address
            raise _OptedOut("tomba")
        if resp.status_code == 429 and self._rest("tomba verifier", resp):
            self.verify_left += 1  # a refused request isn't counted by Tomba either
            return None
        if resp.status_code in (400, 401, 402, 403, 429):
            self.verify_left = 0
            log.warning("Tomba verification is off for this run (HTTP %s): %s", resp.status_code, resp.text[:160])
            return None
        self._rest_until.pop("tomba verifier", None)  # it answered
        if resp.status_code != 200:
            return None
        try:
            checked = (resp.json().get("data") or {}).get("email") or {}
        except (ValueError, AttributeError):
            return None
        return self._trusted("tomba", email, domain, checked.get("status") == "valid")

    def _snov(self, domain: str, first: str, last: Optional[str]) -> Optional[EmailResult]:
        """Snov's name + domain search: start it, then ask for the result a few times. Only "valid" counts."""
        if not last:  # Snov's search takes a first and a last name
            return None
        try:
            if not self._snov_token:
                tok = self.client.post(SNOV_TOKEN_URL, data={
                    "grant_type": "client_credentials", "client_id": self.settings.snov_api_user_id,
                    "client_secret": self.settings.snov_api_user_secret})
                if tok.status_code != 200 or not tok.json().get("access_token"):
                    return self._off("snov", tok)
                self._snov_token = tok.json()["access_token"]
            auth = {"Authorization": f"Bearer {self._snov_token}"}
            start = self.client.post(SNOV_START_URL, headers=auth,
                                     json={"rows": [{"first_name": first, "last_name": last, "domain": domain}]})
            if start.status_code in (401, 402, 403, 429):
                return self._off("snov", start)
            task = ((start.json() or {}).get("data") or {}).get("task_hash")
            if start.status_code not in (200, 202) or not task:  # Snov answers 202 Accepted: the search runs on
                return None
            for _ in range(SNOV_POLLS):
                time.sleep(SNOV_WAIT)
                res = self.client.get(SNOV_RESULT_URL, headers=auth, params={"task_hash": task})
                body = res.json() if res.content else {}
                if res.status_code in (401, 402, 403, 429) or body.get("status") == "not_enough_credits":
                    return self._off("snov", res)
                if body.get("status") != "in_progress":
                    break
            else:
                return None
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Snov lookup failed: %s", exc)
            return None
        for row in body.get("data") or []:
            for hit in row.get("result") or []:
                if found := self._trusted("snov", hit.get("email"), domain, hit.get("smtp_status") == "valid"):
                    return found
        return None

    def _findymail(self, domain: str, first: str, last: Optional[str]) -> Optional[EmailResult]:
        """Findymail's find-from-name. Its docs show no verification field, so a hit is labelled "found"."""
        try:
            resp = self.client.post(FINDYMAIL_URL, json={"name": f"{first} {last or ''}".strip(), "domain": domain},
                                    headers={"Authorization": f"Bearer {self.settings.findymail_api_key}",
                                             "Accept": "application/json"})
        except httpx.HTTPError as exc:
            log.warning("Findymail lookup failed: %s", exc)
            return None
        if resp.status_code in (401, 402, 403, 423, 429):  # 402 no credits, 423 subscription paused
            return self._off("findymail", resp)
        if resp.status_code != 200:
            return None
        try:
            contact = resp.json().get("contact") or {}
        except ValueError:
            return None
        return self._trusted("findymail", contact.get("email"), domain, True, "found")

    def _services(self, domain: str, first: str, last: Optional[str]) -> Optional[EmailResult]:
        """The first finder service, in order, that returns an address it verified.

        Raises _OptedOut when a service says the person asked not to have their data processed: the
        remaining services are not asked about them."""
        for name in list(self.finders):
            if self._resting(name):
                continue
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
        if domain in self.opted_out:  # asked earlier in this run: the answer stands
            return None
        f, l = _slug(first or ""), _slug(last or "")
        if first and (result := self._apollo(domain, company, first, last)):
            return result
        personal, generic = self._site_addresses(domain, mailtos)
        if f and (mine := next((m for m in personal + generic
                               if is_theirs(m.split("@")[0], first or "", last or "")), None)):
            return EmailResult(mine, "mailto", "on site")
        try:
            if first and (result := self._services(domain, first, last)):  # after the site: credits only when needed
                return result
        except _OptedOut as opt_out:
            # Respect it: nothing further is tried for this company, so none of their addresses is drafted to.
            log.info("%s: the founder asked %s not to process their data; not looking further", domain,
                     opt_out.service.capitalize())
            self.opted_out.add(domain)
            return None
        pattern = self._site_pattern(personal)
        if f and pattern and (pattern == "first" or l) and has_mx(domain):
            local = f if pattern == "first" else f"{f}{pattern[5]}{l}"
            return EmailResult(f"{local}@{domain}", "heuristic", PATTERN)
        if personal:
            return EmailResult(personal[0], "mailto", "on site")
        if generic:
            return EmailResult(generic[0], "mailto", "generic")
        if f and has_mx(domain):
            guess = f"{f}@{domain}"
            try:
                if verified := self._verify_guess(guess, domain):
                    return verified
            except _OptedOut:
                log.info("%s: the founder asked Tomba to withhold their address; not drafting", domain)
                self.opted_out.add(domain)
                return None
            return EmailResult(guess, "heuristic", GUESS)
        return None
