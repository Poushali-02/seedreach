"""Application settings loaded from environment / .env."""

from __future__ import annotations

import os
import re
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import PrivateAttr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def find_root() -> Path:
    """The folder that holds .env, profile.json, credentials.json and the database.

    SEEDREACH_HOME wins when set. In a source checkout it is the checkout itself, as before. When seedreach
    is installed as a package (for example by another project), it is the current folder. It is looked up
    on every call, so setting SEEDREACH_HOME or changing folder after import still counts.
    """
    home = os.environ.get("SEEDREACH_HOME")
    if home:
        return Path(home).expanduser().resolve()
    checkout = Path(__file__).resolve().parent.parent
    if _is_seedreach_checkout(checkout):
        return checkout
    return Path.cwd()


_BUILDING_ROOT: ContextVar[Path | None] = ContextVar("_BUILDING_ROOT", default=None)  # see Settings.__init__


def _is_seedreach_checkout(folder: Path) -> bool:
    # seedreach's own pyproject.toml next to main.py, not any project that happens to have both files
    pyproject = folder / "pyproject.toml"
    if not (pyproject.is_file() and (folder / "main.py").is_file()):
        return False
    return re.search(r'^name\s*=\s*"seedreach"\s*$', pyproject.read_text(encoding="utf-8"), re.M) is not None

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class Settings(BaseSettings):
    # ".env" here means "the .env in find_root()": __init__ swaps in that path each time a Settings is made.
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    def __init__(self, **values: object) -> None:
        root = find_root()
        if "_env_file" not in values and type(self).model_config.get("env_file") == ".env":
            values["_env_file"] = root / ".env"
        token = _BUILDING_ROOT.set(root)  # so relative paths anchor to the same folder as .env
        try:
            super().__init__(**values)
        finally:
            _BUILDING_ROOT.reset(token)
        self._root = root

    _root: Path = PrivateAttr(default_factory=find_root)

    @property
    def root(self) -> Path:
        """The settings folder this object was made for; profile.json and relative paths come from here."""
        return self._root

    @property
    def profile_path(self) -> Path:
        return self._root / "profile.json"

    llm_provider: Literal["gemini", "anthropic"] = "gemini"
    gemini_api_key: str = ""
    # A named model, not a "-latest" alias: an alias can start answering as a different model overnight,
    # which changes drafts and makes eval scores impossible to compare. Update it when Google retires it.
    gemini_model: str = "gemini-3.5-flash-lite"
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-haiku-5-5"
    apollo_api_key: str = ""
    # Email-finder services, tried in order after Apollo and the site's own addresses; each off without a key.
    # Hunter's free plan: 50 credits a month, and a lookup that finds nothing costs none.
    hunter_api_key: str = ""
    prospeo_api_key: str = ""
    tomba_api_key: str = ""
    tomba_secret_key: str = ""
    # Guessed {first}@domain addresses checked with Tomba's Email Verifier per run (free plan: 50 a month,
    # 10 a day). Only "valid" counts; the rest stay unverified. 0 turns the check off.
    tomba_verify_per_run: int = 2
    # Seconds to wait for one check: Tomba asks the company's mail server, and its docs say to allow 180.
    tomba_verify_timeout: float = 180.0
    snov_api_user_id: str = ""
    snov_api_user_secret: str = ""
    findymail_api_key: str = ""
    # Optional crawlers, each off without a key. Firecrawl reads a site the plain scraper couldn't (blocked,
    # or built by JavaScript); Tavily finds a company's own team/about page when the homepage links none.
    # The limits are per run, so the free tiers (about 1,000 credits a month each) last.
    firecrawl_api_key: str = ""
    firecrawl_pages_per_run: int = 20
    tavily_api_key: str = ""
    tavily_searches_per_run: int = 3  # 10 found nothing usable on 25 real companies (11 Dec); raise if it earns it
    # With an Apollo key: skip companies Apollo says have more than this many employees (before scraping,
    # so they cost no LLM call). Companies Apollo knows nothing about are kept. 0 turns the check off.
    max_employees: int = 100
    # USD per million tokens, from your provider's pricing page; 0 shows tokens only (e.g. on a free tier)
    llm_price_input_per_m: float = 0.0
    llm_price_output_per_m: float = 0.0

    google_credentials_file: Path = Path("credentials.json")
    google_token_file: Path = Path("token.json")
    db_path: Path = Path("outreach.db")

    http_timeout: float = 15.0
    user_agent: str = DEFAULT_USER_AGENT
    hn_lookback_days: int = 62
    launchhn_lookback_days: int = 120
    yc_max_team_size: int = 25  # YC directory: skip companies larger than this
    # YC directory: only companies listing one of these regions, comma-separated (e.g. "India,Remote").
    # Names must match YC's own region names exactly (case doesn't matter). Empty means every region.
    yc_regions: str = ""
    # Rank leads from every source by region, comma-separated, most wanted first (e.g. "India,Remote"):
    # companies listing the first come first, then the second, then the rest. Nothing is dropped. Only
    # YC lists regions; HN's roles count as "Remote"; Inc42 and Entrackr funding news count as "India";
    # Launch HN, Product Hunt and TechCrunch leads count as "the rest".
    prefer_regions: str = ""
    log_level: str = "INFO"
    headless: bool = False  # set on servers/CI: never open a browser for Gmail sign-in
    allow_guessed_emails: bool = False  # draft to {first}@domain guesses with no evidence (most bounce or go unread)
    # Draft to an address made from the founder's name and the format of the site's other addresses (the site shows
    # sam.lee@, so ada.lovelace@)? Nobody has checked that it exists. Off: the company goes under "Needs a contact".
    draft_pattern_emails: bool = True
    # Draft to a generic inbox (hello@, info@, contact@, team@)? "no_founder" (default): only when the site
    # names no founder; when it does, the company goes under "Needs a contact" so you can reach the founder
    # directly. "always": the old behaviour. "never": never. founders@ always counts as the founders' own.
    generic_inbox: Literal["always", "no_founder", "never"] = "no_founder"
    # Also write an everyday opening question and subject for each company, for candidates who aren't engineers
    # (one small extra LLM call). Always done when your own profile isn't technical; turn it on only when the
    # research is shared by people with different profiles.
    plain_openers: bool = False
    # Read the company's public Greenhouse/Lever/Ashby board for open internships and name one in the draft
    check_job_boards: bool = True
    # Skip companies the model says clearly don't sell software (hardware makers, services such as clinics
    # or laundry, energy producers). When unsure the model answers "software", so those are kept.
    skip_non_software: bool = True
    # Don't name an internship first posted more than this many days ago (openings often stay listed long
    # after anyone reads applications). 0 turns the limit off. Roles whose board gives no date are kept.
    max_role_age_days: int = 60
    # Funding news: skip articles published more than this many days ago, so a feed that posts rarely doesn't
    # bring raises from months back. 0 turns the limit off. Articles with no date are kept.
    funding_max_age_days: int = 30
    # Read your own job-alert emails (Naukri and LinkedIn so far) and list each new opening in the run digest with its
    # apply link. Needs Gmail's read-only scope, so the first run after turning this on signs you in again.
    job_alerts: bool = False
    job_alert_days: int = 3  # how far back to look for alert emails
    # After each real run, check which drafts you sent and which got a reply or bounced (`status` shows it).
    # Sent, replies and bounces need read access, used only if your Gmail token already has it (JOB_ALERTS=1
    # gives it); without it, only "draft gone" is seen. With it, a company already in your Sent or Drafts is
    # skipped before drafting. 0 turns both off.
    track_mailbox: bool = True
    # One follow-up draft, in the same Gmail conversation, for companies you emailed this many days ago that
    # haven't replied (needs the tracker's read access). 0 turns follow-ups off.
    follow_up_after_days: int = 7
    follow_ups_per_run: int = 5  # at most this many follow-up drafts per run, oldest first
    # A LinkedIn connection note (at most this many characters) and an after-accept message for each named
    # founder, to paste yourself (`python main.py linkedin`). 200 fits a free account's note; 300 with
    # Premium. 0 turns them off. seedreach never logs in to or automates LinkedIn.
    linkedin_note_max: int = 200
    # Keep only titles that say intern/internship/new grad/co-op. 0 keeps every role the portal sent.
    job_alert_internships_only: bool = True
    # Internship lists on GitHub (comma-separated `owner/name`, e.g. SimplifyJobs/Summer2027-Internships):
    # `run` lists their new openings in the digest with apply links, like job alerts. Empty turns it off.
    internship_lists: str = ""
    internship_list_days: int = 7  # only openings posted this many days ago or less; 0 for any age
    # Only openings whose location names one of these (comma-separated, e.g. "India, Remote"); empty keeps all
    internship_list_regions: str = ""
    internship_list_max: int = 20  # at most this many new openings per run; 0 for no limit
    # Optional run summary after `run` to Telegram and/or Discord (company names and counts only);
    # unset means no message
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    discord_webhook_url: str = ""

    @field_validator("google_credentials_file", "google_token_file", "db_path")
    @classmethod
    def _anchor_to_root(cls, value: Path) -> Path:
        return value if value.is_absolute() else (_BUILDING_ROOT.get() or find_root()) / value


def get_settings() -> Settings:
    return _settings_for(find_root())


@lru_cache(maxsize=8)
def _settings_for(root: Path) -> Settings:  # one cached Settings per settings folder
    return Settings()
