"""Orchestrates scrape -> extract -> enrich -> generate -> Gmail draft, with dedupe."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from typing import Callable, Iterator, Optional
from urllib.parse import urlparse

import httpx

from seedreach.config import Settings
from seedreach.db import Database
from seedreach.enrichment.email_finder import EmailFinder, EmailResult
from seedreach.enrichment.company_facts import CompanyFactsClient
from seedreach.enrichment.job_boards import JobBoardChecker, Role
from seedreach.fields import is_technical
from seedreach.intelligence.extractor import CompanyProfile, ExtractionError, Extractor, clearly_not_software
from seedreach.intelligence.scraper import ScrapeDeferred, ScrapeError, Scraper, SiteDown
from seedreach.intelligence.plain_opener import PlainOpener, write_plain_opener
from seedreach.intelligence.subject import write_subject
from seedreach.outreach.already_emailed import already_emailed
from seedreach.outreach.generator import EmailDraft, LinkedInText, company_text, generate_email, generate_linkedin, matching_role
from seedreach.outreach.gmail_client import GmailDraftClient, GmailError, token_can_read
from seedreach.profile import load_profile
from seedreach.sourcing.base import BaseSourcingProvider, Lead, parse_preferences, region_rank
from seedreach.sourcing.funding_news import FundingNewsProvider
from seedreach.sourcing.hacker_news import HackerNewsProvider
from seedreach.sourcing.internship_lists import list_openings
from seedreach.sourcing.job_alerts import AlertJob, gmail_query, jobs_in
from seedreach.sourcing.launch_hn import LaunchHNProvider
from seedreach.sourcing.product_hunt import ProductHuntProvider
from seedreach.sourcing.yc_directory import YCDirectoryProvider, match_founder, yc_founder_profiles
from seedreach.trace import Trace, name_in_text
from seedreach.followups import FollowUp, draft_followups
from seedreach.tracker import Change, update_stages
from seedreach.utils import domain_of, non_company_kind, normalize_url

log = logging.getLogger(__name__)

# Outcomes: drafted | skipped (recorded, never retried) | duplicate (already known) | error (not recorded, retryable)
Reporter = Callable[["Result"], None]
NEEDS_CONTACT = "needs contact"  # skip reason prefix: a company worth writing to, but no address we trust
SITE_DOWN = "site not reachable this run"  # event and result prefix: tried again on the next run...
SITE_DOWN_DAYS = 3  # ...until it failed on this many different days: then it's skipped like any unreadable site
FOUNDER_INBOXES = {"founders", "founder"}  # generic-looking, but they reach the founders
_PAGE_KIND = {
    "job_board": "a job-board page", "news": "a news article", "investor": "an investor's website",
    "other": "not a company website",
}
_BUSINESS = {"hardware": "makes hardware", "services": "sells a service", "other": "doesn't sell software"}


def _not_company_site(kind: str, company: Optional[str] = None) -> str:
    about = f" about {company}" if company else ""
    return f"not the company's own site ({_PAGE_KIND.get(kind, kind)}{about}); add its website with `target`"


@dataclass
class Result:
    domain: str
    outcome: str
    detail: str
    draft: Optional[EmailDraft] = None
    to: Optional[str] = None
    # what we learned about the company, for the run digest (see src/digest.py)
    company: Optional[str] = None
    founder: Optional[str] = None
    role: Optional[str] = None  # an open internship in the candidate's kind of work, from its job board
    apply_url: Optional[str] = None
    role_posted: Optional[date] = None  # when that opening was first posted, if the board says
    size: str = ""  # e.g. "Seed, ~7 people" (Apollo)
    linkedin: Optional[LinkedInText] = None  # a note and message for the founder, when one is named (#20)
    founder_linkedin: Optional[str] = None  # the founder's LinkedIn profile, from their YC page (YC leads only)


@dataclass
class Finding:
    """A company worth writing to, with everything needed to write: the research step's output, before any draft.

    `Pipeline.run` turns each Finding into a Gmail draft. Other callers (an MCP server, say) can stop here and
    write the message themselves.
    """
    domain: str
    url: str
    source: str
    company: CompanyProfile
    founder: Optional[str]
    email: EmailResult
    role: Optional[str] = None  # an open internship in the candidate's kind of work, from its job board
    apply_url: Optional[str] = None
    role_posted: Optional[date] = None
    size: str = ""  # e.g. "Seed, ~7 people" (Apollo)
    linkedin: Optional[LinkedInText] = None
    subject: Optional[str] = None  # this company's own subject line; None: the email uses profile.subject
    role_is_internship: Optional[bool] = None
    founder_linkedin: Optional[str] = None  # the founder's LinkedIn profile, from their YC page (YC leads only)
    openings: list[Role] = field(default_factory=list)  # every recent internship on its board, any kind of work
    plain: PlainOpener = field(default_factory=PlainOpener)  # opener for candidates who aren't technical
    site_domain: str = ""  # where the site really is, when `url` redirects to another domain

    def to_dict(self) -> dict[str, object]:
        """Plain JSON-ready data, for callers outside Python's type system (an MCP tool result, say)."""
        return {
            "domain": self.domain, "url": self.url, "source": self.source,
            "company": self.company.company_name, "summary": self.company.one_line_summary,
            "core_domain": self.company.core_domain, "stage": self.company.stage,
            "hook": self.company.personalized_hook, "subject_line": self.subject,
            "plain_question": self.plain.question, "plain_subject": self.plain.subject_line,
            "founder": self.founder, "founder_linkedin": self.founder_linkedin,
            "email": self.email.email, "email_source": self.email.source, "email_confidence": self.email.confidence,
            "role": self.role, "role_is_internship": self.role_is_internship, "apply_url": self.apply_url,
            "role_posted": self.role_posted.isoformat() if self.role_posted else None, "size": self.size,
            "openings": [role.to_dict() for role in self.openings],
            "linkedin_note": self.linkedin.note if self.linkedin else None,
            "linkedin_message": self.linkedin.message if self.linkedin else None,
        }

    def note(self) -> str:
        """The `; role: …, posted …; size` tail shown after a company's status line."""
        posted = f", posted {self.role_posted}" if self.role and self.role_posted else ""
        size = f"; {self.size}" if self.size else ""
        return (f"; role: {self.role}" if self.role else "") + posted + size


def build_providers(settings: Settings, names: str = "all") -> list[BaseSourcingProvider]:
    available: dict[str, Callable[[Settings], BaseSourcingProvider]] = {
        "yc": YCDirectoryProvider,
        "launchhn": LaunchHNProvider,
        "hn": HackerNewsProvider,
        "producthunt": ProductHuntProvider,
        "funding": FundingNewsProvider,
    }
    if names == "all":
        return [factory(settings) for factory in available.values()]
    if names not in available:
        raise ValueError(f"Unknown source {names!r}; choose from: all, {', '.join(available)}")
    return [available[names](settings)]


def interleave(streams: list[Iterator[Lead]]) -> Iterator[Lead]:
    """Take one lead from each source in turn, so a single run draws on all of them."""
    active = list(streams)
    while active:
        for stream in list(active):
            lead = next(stream, None)
            if lead is None:
                active.remove(stream)
            else:
                yield lead


def ranked_interleave(streams: list[Iterator[Lead]], rank: Callable[[Lead], int]) -> Iterator[Lead]:
    """Like interleave, but always take the best-ranked lead (lowest rank) waiting at the front of a source.

    Sources take turns among equally ranked leads. Each source should yield its best leads first (the
    YC provider sorts by the same preference); only one lead per source is read ahead, so it stays lazy.
    """
    heads: list[tuple[Iterator[Lead], Lead]] = []
    for stream in streams:
        lead = next(stream, None)
        if lead is not None:
            heads.append((stream, lead))
    turn = 0
    while heads:
        best = min(rank(lead) for _, lead in heads)
        order = list(range(turn, len(heads))) + list(range(turn))
        i = next(i for i in order if rank(heads[i][1]) == best)
        stream, lead = heads[i]
        yield lead
        following = next(stream, None)
        if following is None:
            heads.pop(i)
            turn = i
        else:
            heads[i] = (stream, following)
            turn = i + 1
        turn = turn % len(heads) if heads else 0


class Pipeline:
    drafting = True  # see __init__; a class default so test doubles built without __init__ draft too

    def __init__(self, settings: Settings, db: Database, *, dry_run: bool = False, include_large: bool = False,
                 drafting: bool = True) -> None:
        """`drafting=False` is for callers that only research (`find`, `find_leads`) and write the messages
        themselves: Gmail is then never signed in to, and `run` and `draft` must not be used."""
        self.settings = settings
        self.drafting = drafting
        self.db = db
        self.dry_run = dry_run
        self.include_large = include_large
        self.run_id = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.traces: list[Trace] = []  # one per company processed, kept in memory for the run summary
        self.profile = load_profile(settings.profile_path)
        self.scraper = Scraper(settings)
        self.extractor = Extractor(settings)
        self.finder = EmailFinder(settings)
        self.boards = JobBoardChecker(settings.http_timeout)
        self.company_facts = CompanyFactsClient(settings.apollo_api_key, settings.http_timeout)
        self.founder_pages: dict[str, str] = {}  # domain -> a page listing its founders (YC leads)
        self.yc_client = httpx.Client(timeout=settings.http_timeout, follow_redirects=True,
                                      headers={"User-Agent": settings.user_agent})
        # the tracker reads mail only with a token that already allows it, so it never forces a new sign-in
        self.can_read_mail = settings.job_alerts or (
            settings.track_mailbox and token_can_read(settings.google_token_file))
        self.gmail = GmailDraftClient(settings.google_credentials_file, settings.google_token_file, settings.headless,
                                      read_mail=self.can_read_mail)
        if drafting and not dry_run:
            self.gmail.ensure_authenticated()  # fail before spending LLM credits

    def _record(self, level: str, domain: str, message: str) -> None:
        # the CLI already prints a status line per company, so routine events only go to debug output
        log.log(logging.DEBUG if level == "INFO" else getattr(logging, level), "%s: %s", domain, message)
        if not self.dry_run:
            self.db.log(level, message, domain)

    def _generic_only(self, email: EmailResult, founder: Optional[str]) -> bool:
        """A hello@-style inbox that GENERIC_INBOX says not to draft to. founders@ is the founders' own."""
        if email.confidence != "generic" or email.email.split("@")[0] in FOUNDER_INBOXES:
            return False
        mode = self.settings.generic_inbox
        return mode == "never" or (mode == "no_founder" and founder is not None)

    def _skip(self, domain: str, url: str, source: str, reason: str, **kw: Optional[str]) -> Result:
        if not self.dry_run:
            self.db.mark_skipped(domain, url, source, reason, **kw)
        self._record("INFO", domain, f"skipped: {reason}")
        return Result(domain, "skipped", reason)

    def _in_mailbox(self, domain: str, address: str = "", site_domain: str = "") -> Optional[str]:
        """Why not to write to this company, when your own Gmail shows you already did (by hand, or with another
        tool), else None. Only for a pipeline that saves drafts, and only when the saved token can read mail."""
        if not (self.drafting and not self.dry_run and self.settings.track_mailbox and self.can_read_mail):
            return None
        found = already_emailed(self.gmail, domain, address, site_domain)
        return found.reason() if found else None

    def process(self, url: str, source: str, name_hint: Optional[str] = None, force: bool = False) -> Result:
        """Research a company and, if it's worth writing to, save the email as a Gmail draft (what `run` does)."""
        return self._guarded(url, source, lambda trace: self._process(url, source, name_hint, force, trace))

    def find(self, url: str, source: str = "manual", name_hint: Optional[str] = None,
             force: bool = False) -> Finding | Result:
        """Research only: a Finding when the company is worth writing to, else the skip or error Result.

        Same checks as `process` (dedupe, size, non-company pages, software only, a trusted address); skips are
        recorded as usual, but nothing is drafted and a found company is not marked drafted.
        """
        return self._guarded(url, source, lambda trace: self.research(url, source, name_hint, force, trace))

    def _guarded(self, url: str, source: str, step: Callable[[Trace], Finding | Result]) -> Finding | Result:
        trace = Trace(domain=url, source=source)
        try:
            out = step(trace)
        except Exception as exc:  # one bad lead must never stop the run, or block every later run
            log.debug("Unexpected error for %s", url, exc_info=True)
            try:
                domain = domain_of(url)
            except ValueError:
                domain = url
            detail = f"unexpected error: {type(exc).__name__}: {exc}"
            self._record("ERROR", domain, detail)
            out = Result(domain, "error", detail)
        if isinstance(out, Finding):
            domain, outcome, detail = out.domain, "found", f"{out.email.source}: {out.email.confidence}{out.note()}"
        else:
            domain, outcome, detail = out.domain, out.outcome, out.detail
        if outcome != "duplicate":  # duplicates cost nothing and did no work
            trace.domain, trace.outcome, trace.detail = domain, outcome, detail
            self.traces.append(trace)
            if not self.dry_run:
                self.db.record_trace(self.run_id, trace)
        return out

    def _process(self, url: str, source: str, name_hint: Optional[str], force: bool, trace: Trace) -> Result:
        found = self.research(url, source, name_hint, force, trace)
        return found if isinstance(found, Result) else self.draft(found, trace)

    def research(self, url: str, source: str, name_hint: Optional[str], force: bool,
                 trace: Trace) -> Finding | Result:
        """Everything before the message: is it a new, small software company, who founded it, and is there an
        address we trust. Returns a Finding to write to, or the skip/error/duplicate Result."""
        try:
            url = normalize_url(url)
        except ValueError as exc:
            return Result(url, "error", str(exc))
        domain = domain_of(url)

        status = self.db.status_of(domain)
        if status == "drafted" or (status == "skipped" and not force):
            return Result(domain, "duplicate", f"already {status}")
        if kind := non_company_kind(urlparse(url).hostname or ""):  # free: no scrape, no LLM call
            return self._skip(domain, url, source, _not_company_site(kind))
        try:  # before anything is spent on the company
            if why := self._in_mailbox(domain):
                return self._skip(domain, url, source, why)
        except GmailError as exc:  # draft() asks again, and drafts nothing without an answer
            self._record("WARNING", domain, f"could not check Gmail for earlier emails: {exc}")
        facts = None
        if self.settings.max_employees and self.company_facts.enabled:  # only with an Apollo key
            with trace.timed("size"):
                facts = self.company_facts.lookup(domain)
        if facts and facts.employees and facts.employees > self.settings.max_employees:
            return self._skip(domain, url, source,
                              f"too big: ~{facts.employees} employees (Apollo), over MAX_EMPLOYEES={self.settings.max_employees}")

        try:
            with trace.timed("scrape"):
                page = self.scraper.fetch(url)
        except ScrapeDeferred as exc:  # not read this run (Firecrawl budget spent): retried next run, not skipped
            self._record("INFO", domain, f"not read this run: {exc}")
            return Result(domain, "error", f"not read this run: {exc}")
        except SiteDown as exc:  # one bad moment (theirs or your network's) must not rule the company out for good
            self._record("INFO", domain, f"{SITE_DOWN}: {exc}")
            if self.db.days_logged(domain, SITE_DOWN) >= SITE_DOWN_DAYS:
                return self._skip(domain, url, source, f"scrape failed on {SITE_DOWN_DAYS} different days: {exc}")
            return Result(domain, "error", f"{SITE_DOWN}: {exc}")
        except ScrapeError as exc:
            return self._skip(domain, url, source, f"scrape failed: {exc}")
        if kind := non_company_kind(urlparse(page.url).hostname or ""):  # redirected to a job board
            return self._skip(domain, url, source, _not_company_site(kind))
        trace.pages, trace.text_chars, trace.truncated = len(page.pages), len(page.text), page.truncated
        if page.read_with != "scraper":  # recorded so the outcomes eval can tell what the paid helpers bought
            self._record("INFO", domain, f"site read with {page.read_with}")
        if page.searched_pages:
            self._record("INFO", domain, f"pages found by Tavily: {', '.join(page.searched_pages)}")

        try:
            with trace.timed("extract"):
                company = self.extractor.extract(page, name_hint)
        except ExtractionError as exc:  # not recorded: an API outage must not blacklist a company
            self._record("ERROR", domain, f"extraction failed: {exc}")
            return Result(domain, "error", f"extraction failed: {exc}")
        finally:
            usage = self.extractor.usage
            trace.model, trace.llm_calls = self.extractor.model, usage.calls
            trace.retried = trace.retried or usage.calls > 1
            trace.input_tokens, trace.output_tokens = usage.input_tokens, usage.output_tokens
        if company.page_type != "company":  # an article or posting about them, not their site
            return self._skip(domain, url, source, _not_company_site(company.page_type, company.company_name),
                              company_name=company.company_name)
        # a topic you named in profile.json ("keywords") is one you want, hardware or not
        wanted = self.profile.topic_for(company_text(company))
        if self.settings.skip_non_software and clearly_not_software(company) and not wanted:
            # before the job board and email lookups, so nothing more is spent on it
            what = _BUSINESS.get(company.business_type, company.business_type)
            return self._skip(domain, url, source,
                              f"not a software company: {what} ({company.one_line_summary})"
                              "; set SKIP_NON_SOFTWARE=0 to keep these",
                              company_name=company.company_name)
        if not self.include_large and company.stage == "growth/large":
            return self._skip(domain, url, source, f"{company.company_name} is growth/large stage",
                              company_name=company.company_name)
        trace.founder_in_text = name_in_text(company.founder_first_name, company.founder_last_name, page.text)
        if trace.founder_in_text is False:  # named from memory, not the page: greet the team instead
            company = company.model_copy(update={"founder_first_name": None, "founder_last_name": None})

        founder = " ".join(p for p in (company.founder_first_name, company.founder_last_name) if p) or None
        founder_linkedin = None
        if page_url := self.founder_pages.get(domain):
            listed = yc_founder_profiles(page_url, self.yc_client)
            if founder is None and listed:
                # the site names no founder, but YC lists them: reach that person instead of a team inbox
                founder, founder_linkedin = listed[0].name, listed[0].linkedin
                first, _, last = founder.partition(" ")
                company = company.model_copy(update={"founder_first_name": first,
                                                      "founder_last_name": last or None})
                self._record("INFO", domain, f"founder from YC: {founder} ({listed[0].title or 'founder'})")
            elif founder and (same := match_founder(founder, listed)):
                # the site's founder is on YC too: only their LinkedIn link is taken, never a different name
                founder_linkedin = same.linkedin
        elif founder:
            # not from the YC source this time (a `target --force` retry, say): keep the profile found on an
            # earlier run, but only for the same founder
            founder_linkedin = self.db.founder_linkedin(domain, founder)

        # an open internship matters most when there's no good address to write to, so read the job
        # board before the email checks: skipped companies keep their apply link too
        role = apply_url = role_posted = role_is_internship = None
        openings: list[Role] = []
        if page.job_boards and self.settings.check_job_boards:
            with trace.timed("jobs"):
                boards = self.boards.check(page.job_boards)
            max_age = self.settings.max_role_age_days
            best = boards.best_for(self.profile, max_age)
            openings = boards.recent(boards.roles, max_age)
            if best:
                role, apply_url, role_posted, role_is_internship = best.title, best.url or None, best.posted, best.internship
            theirs = boards.roles_for(self.profile)
            stale = len(theirs) - len(boards.recent(theirs, max_age))
            if stale:
                self._record("INFO", domain, f"{stale} internship(s) posted over {max_age} days ago not named")
            if boards.problems:
                self._record("INFO", domain, f"job boards not read: {', '.join(boards.problems)}")
        draft_role = matching_role(role, self.profile, internship_only=role_is_internship)
        linkedin = (generate_linkedin(company, self.profile, self.settings.linkedin_note_max, draft_role,
                                      role_is_internship=role_is_internship)
                    if self.settings.linkedin_note_max > 0 else None)
        about = dict(company=company.company_name, founder=founder, role=role, apply_url=apply_url,
                     role_posted=role_posted, size=facts.summary() if facts else "", linkedin=linkedin,
                     founder_linkedin=founder_linkedin)

        def skip(reason: str) -> Result:
            result = self._skip(domain, url, source, reason, company_name=company.company_name, founder_name=founder)
            if not self.dry_run:  # after the company's row is written, so the UPDATE finds it
                if linkedin:
                    self.db.save_linkedin(domain, linkedin.note, linkedin.message)
                self.db.save_founder_linkedin(domain, founder_linkedin)
            return replace(result, **about)

        with trace.timed("email"):
            email = self.finder.find(
                page.domain, company.company_name, company.founder_first_name,
                company.founder_last_name, page.mailtos,
            )
        if email is None and page.domain in getattr(self.finder, "opted_out", ()):
            # Not reached another way either: no LinkedIn note is saved or shown for them.
            result = self._skip(domain, url, source, "the founder asked an email-finder service not to process "
                                "their data", company_name=company.company_name, founder_name=founder)
            if not self.dry_run:  # and clear one saved on an earlier run (a `target --force` retry)
                self.db.save_linkedin(domain, None, None)
                self.db.save_founder_linkedin(domain, None)
            return replace(result, **{**about, "linkedin": None, "founder_linkedin": None})
        if email is None:
            return skip("no founder email found")
        trace.email_source = f"{email.source} ({email.confidence})"
        if email.is_guess and not self.settings.allow_guessed_emails:
            return skip(f"{NEEDS_CONTACT}: guessed {email.email}, not verified")
        if email.is_pattern and not self.settings.draft_pattern_emails:
            return skip(f"{NEEDS_CONTACT}: guessed {email.email} from the site's address format, not verified")
        if self._generic_only(email, founder):
            reach = f"; reach {founder} directly" if founder else ""
            return skip(f"{NEEDS_CONTACT}: only a generic inbox ({email.email}){reach}")
        if self.db.email_taken(email.email):
            return skip(f"email {email.email} already drafted")

        # last, and only for a company worth writing to: a separate small prompt, so it can't sway any skip
        with trace.timed("subject"):
            subject = write_subject(self.extractor, company)
        self._count_usage(trace)
        plain = PlainOpener()
        if self.settings.plain_openers or not is_technical(self.profile):
            with trace.timed("plain opener"):
                plain = write_plain_opener(self.extractor, company)
            self._count_usage(trace)
            if linkedin and plain.question:  # written above with the neutral line
                linkedin = generate_linkedin(company, self.profile, self.settings.linkedin_note_max, draft_role,
                                             plain.question, role_is_internship)
        return Finding(domain, url, source, company, founder, email, role=role, apply_url=apply_url,
                       role_posted=role_posted, size=facts.summary() if facts else "", linkedin=linkedin,
                       subject=subject, role_is_internship=role_is_internship, founder_linkedin=founder_linkedin,
                       openings=openings, plain=plain, site_domain=page.domain)

    def _count_usage(self, trace: Trace) -> None:
        """Add the extractor's latest call to the trace."""
        usage = self.extractor.usage
        trace.llm_calls = (trace.llm_calls or 0) + usage.calls
        trace.retried = trace.retried or usage.calls > 1
        trace.input_tokens = (trace.input_tokens or 0) + usage.input_tokens
        trace.output_tokens = (trace.output_tokens or 0) + usage.output_tokens

    def draft(self, found: Finding, trace: Optional[Trace] = None) -> Result:
        """Write the email for a Finding and save it as a Gmail draft (only prints it on a dry run)."""
        if not self.drafting:
            raise RuntimeError("this Pipeline was made with drafting=False")
        trace = trace or Trace(domain=found.domain, source=found.source)
        domain, email, role_note = found.domain, found.email, found.note()
        about = dict(company=found.company.company_name, founder=found.founder, role=found.role,
                     apply_url=found.apply_url, role_posted=found.role_posted, size=found.size,
                     linkedin=found.linkedin, founder_linkedin=found.founder_linkedin)
        # research may have run a while ago (or twice): check "never contact anyone twice" again before Gmail
        if self.db.status_of(domain) == "drafted":
            return Result(domain, "duplicate", "already drafted")
        if self.db.email_taken(email.email):
            return replace(self._skip(domain, found.url, found.source, f"email {email.email} already drafted",
                                      company_name=found.company.company_name, founder_name=found.founder), **about)
        # again, now that the address and any redirect are known: both can be on another domain, and research may be old
        try:
            why = self._in_mailbox(domain, email.email, found.site_domain)
        except GmailError as exc:
            self._record("ERROR", domain, f"could not check Gmail for earlier emails: {exc}")
            return Result(domain, "error", f"could not check Gmail for earlier emails: {exc}")
        if why:
            return replace(self._skip(domain, found.url, found.source, why, company_name=found.company.company_name,
                                      founder_name=found.founder), **about)
        draft_role = matching_role(found.role, self.profile, internship_only=found.role_is_internship)
        draft = generate_email(found.company, self.profile, role=draft_role, subject=found.subject,
                               question=found.plain.question, plain_subject=found.plain.subject_line,
                               role_is_internship=found.role_is_internship)
        if self.dry_run:
            return Result(domain, "drafted", f"dry run ({email.source}: {email.confidence}){role_note}",
                          draft, email.email, **about)

        try:
            with trace.timed("draft"):
                draft_id = self.gmail.create_draft(email.email, draft.subject, draft.body)
        except GmailError as exc:
            self._record("ERROR", domain, f"gmail draft failed: {exc}")
            return Result(domain, "error", f"gmail draft failed: {exc}")

        self.db.mark_drafted(
            domain, found.url, found.source, company_name=found.company.company_name, founder_name=found.founder,
            founder_email=email.email, email_source=f"{email.source} ({email.confidence})", draft_id=draft_id,
        )
        if found.linkedin:  # after the company's row is written, so the UPDATE finds it
            self.db.save_linkedin(domain, found.linkedin.note, found.linkedin.message)
        self.db.save_founder_linkedin(domain, found.founder_linkedin)
        self._record("INFO", domain, f"drafted to {email.email} via {email.source}{role_note}")
        return Result(domain, "drafted", f"{email.source}: {email.confidence}{role_note}", draft, email.email,
                      **about)

    def track(self) -> list[Change]:
        """Update where each drafted company stands: sent, replied or bounced (#18). Never fails the run."""
        if not self.drafting or not self.settings.track_mailbox:  # drafting=False never touches Gmail
            return []
        return update_stages(self.db, self.gmail, can_read=self.can_read_mail)

    def follow_up(self) -> list[FollowUp]:
        """Draft follow-ups for companies emailed a while ago with no reply (#17). Needs read access."""
        if not (self.drafting and self.settings.track_mailbox and self.can_read_mail):
            return []
        return draft_followups(self.db, self.gmail, self.profile, self.settings.follow_up_after_days,
                               self.settings.follow_ups_per_run)

    def job_alerts(self) -> list[AlertJob]:
        """Openings from your job-alert emails that no earlier run has listed (empty unless JOB_ALERTS=1).

        A problem reading mail is logged and gives an empty list: alerts must never fail a run.
        """
        if not self.drafting or not self.settings.job_alerts:
            return []
        try:
            emails = self.gmail.messages(gmail_query(self.settings.job_alert_days), 30)
        except GmailError as exc:
            log.warning("Job alerts not read: %s", exc)
            return []
        every = jobs_in(emails, internships_only=False)
        jobs = jobs_in(emails, internships_only=self.settings.job_alert_internships_only)
        if self.dry_run:  # dry runs record nothing, so the next real run still lists these
            new = [j for j in jobs if not self.db.alert_job_seen(j.apply_url)]
        else:
            new = [j for j in jobs if self.db.add_alert_job(j.portal, j.company, j.role, j.apply_url, j.location)]
        # always said, so "nothing new" can be told apart from "mail was never read"
        log.info("Job alerts: read %d email(s) from the last %d day(s): %d opening(s), %d kept, %d new",
                 len(emails), self.settings.job_alert_days, len(every), len(jobs), len(new))
        return new

    def listed_internships(self) -> list[AlertJob]:
        """New openings from the GitHub internship lists in INTERNSHIP_LISTS (empty when unset), at most
        INTERNSHIP_LIST_MAX. Needs no Gmail, so research-only pipelines can call it too. Never fails a run.
        """
        s = self.settings
        if not s.internship_lists.strip():
            return []
        jobs = list_openings(self.yc_client, s.internship_lists, max_age_days=s.internship_list_days,
                             regions=s.internship_list_regions)
        new: list[AlertJob] = []
        for job in jobs:
            if s.internship_list_max and len(new) >= s.internship_list_max:
                break
            if self.dry_run:  # record nothing, so the next real run still lists these
                if not self.db.alert_job_seen(job.apply_url):
                    new.append(job)
            elif self.db.add_alert_job(job.portal, job.company, job.role, job.apply_url, job.location):
                new.append(job)
        log.info("Internship lists: %d opening(s) kept, %d new", len(jobs), len(new))
        return new

    def run(self, limit: int, source: str = "all", on_result: Optional[Reporter] = None) -> list[Result]:
        """Process queued targets first, then fresh leads, until `limit` drafts exist."""
        return self._loop(limit, source, self.process, lambda r: r.outcome == "drafted", on_result)  # type: ignore[return-value]

    def find_leads(self, limit: int, source: str = "all", *, known: Optional[Callable[[str], bool]] = None,
                   on_result: Optional[Callable[[Finding | Result], None]] = None) -> list[Finding | Result]:
        """Research only: queued targets first, then fresh leads, until `limit` Findings exist. Nothing is drafted.

        Same order, region ranking and attempt limit as `run`. `known(domain)` lets a caller that keeps its own
        list of found companies (an MCP server, say) skip ones it already has, since a Finding isn't recorded here.
        """
        return self._loop(limit, source, self.find, lambda r: isinstance(r, Finding), on_result, known)

    def _loop(self, limit: int, source: str, step: Callable[[str, str, Optional[str]], Finding | Result],
              success: Callable[[Finding | Result], bool], on_result: Optional[Callable] = None,
              known: Optional[Callable[[str], bool]] = None) -> list[Finding | Result]:
        results: list[Finding | Result] = []
        seen: set[str] = set()  # domains handled in this call (dry runs and Findings record nothing)
        emails: set[str] = set()  # addresses already returned in this call: one Finding per address
        done = 0
        attempts, max_attempts = 0, limit * 6  # bound LLM spend on unproductive leads

        def handle(url: str, src: str, hint: Optional[str]) -> None:
            nonlocal done, attempts
            attempts += 1
            out = step(url, src, hint)
            if isinstance(out, Finding):
                if out.email.email.lower() in emails:  # another company in this batch already has this address
                    return
                emails.add(out.email.email.lower())
            if isinstance(out, Result) and out.outcome == "duplicate":
                attempts -= 1  # free: no network or LLM cost
                return
            results.append(out)
            if on_result:
                on_result(out)
            done += success(out)

        def skip_known(url: str) -> bool:
            try:
                return known is not None and known(domain_of(url))
            except ValueError:
                return False

        # the caller's known companies are left out before the queue is cut to size, so newer targets still come up
        queue = [row for row in self.db.pending_queue(10_000) if not skip_known(row["url"])][:limit * 3]
        for row in queue:
            if done >= limit or attempts >= max_attempts:
                return results
            seen.add(row["domain"])
            handle(row["url"], row["source"], None)

        streams = [p.iter_leads() for p in build_providers(self.settings, source)]
        prefer = parse_preferences(self.settings.prefer_regions)
        leads = (ranked_interleave(streams, lambda lead: region_rank(lead.regions, prefer))
                 if prefer else interleave(streams))
        for lead in leads:
            if done >= limit or attempts >= max_attempts:
                return results
            try:
                domain = domain_of(lead.url)
            except ValueError:
                continue
            if domain in seen or self.db.is_known(domain) or (known is not None and known(domain)):
                continue
            seen.add(domain)
            if lead.founders_url:
                self.founder_pages[domain] = lead.founders_url
            handle(lead.url, lead.source, lead.name_hint)
        return results
