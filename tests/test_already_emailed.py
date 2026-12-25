"""A company you already wrote to yourself (by hand, or with another tool) is never drafted again."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from seedreach.config import Settings
from seedreach.enrichment.email_finder import EmailResult
from seedreach.outreach.already_emailed import already_emailed
from seedreach.outreach.gmail_client import GmailError
from tests.test_core import _traced_pipeline

SITE = "https://useshiplog.com"
MAIL = {"to": "Ada <ada@useshiplog.com>", "date": "Tue, 01 Dec 2026 10:00:00 +0530"}


class Mailbox:
    """A Gmail with these messages in Sent and Drafts, returned for any search as Gmail's own matching is loose."""

    def __init__(self, sent=(), drafts=(), fails: int = 0) -> None:
        self.sent, self.drafts, self.fails = list(sent), list(drafts), fails
        self.queries: list[str] = []
        self.saved: list[str] = []

    def message_headers(self, query, names, limit=5):
        self.queries.append(query)
        if self.fails:
            self.fails -= 1
            raise GmailError("Gmail API error: 503")
        return self.sent if query.startswith("in:sent ") else self.drafts

    def create_draft(self, to, *rest):
        self.saved.append(to)
        return "draft-1"


def _pipe(tmp_path: Path, mailbox: Mailbox, **settings):
    pipe = _traced_pipeline(tmp_path, "Ada Lovelace founded Shiplog.")
    pipe.gmail, pipe.can_read_mail, pipe.settings = mailbox, True, Settings(**settings)
    pipe.fetched = []
    read = pipe.scraper.fetch
    pipe.scraper = NS(fetch=lambda url: (pipe.fetched.append(url), read(url))[1])
    return pipe


def test_finds_the_latest_sent_email_and_its_date():
    found = already_emailed(Mailbox(sent=[MAIL, {**MAIL, "date": "Mon, 02 Nov 2026 10:00:00 +0530"}]), "useshiplog.com")
    assert found.sent and found.when == datetime(2026, 12, 1, 4, 30, tzinfo=timezone.utc)
    assert found.reason() == "already emailed on 2026-12-01 (in your Gmail Sent)"


def test_a_draft_counts_and_sent_wins_over_it():
    assert already_emailed(Mailbox(drafts=[MAIL]), "useshiplog.com").reason() == "already has a draft in your Gmail"
    assert already_emailed(Mailbox(sent=[MAIL], drafts=[MAIL]), "useshiplog.com").sent


@pytest.mark.parametrize("headers", [
    {"to": "ada@notuseshiplog.com"},  # a longer domain that ends the same way
    {"to": '"useshiplog.com news" <ada@acme.com>'},  # only the name mentions it
    {"to": "unsubscribe@useshiplog.com"}, {"to": "no-reply@useshiplog.com"},  # sent by the mail app
    {},
])
def test_mail_that_is_not_to_a_person_there_does_not_count(headers):
    assert already_emailed(Mailbox(sent=[headers], drafts=[headers]), "useshiplog.com") is None


@pytest.mark.parametrize("headers", [
    {"to": "Lovelace, Ada <ada@useshiplog.com>, "},  # malformed: an unquoted comma and a trailing one
    {"cc": "grace@acme.com, Ada <ADA@UseShiplog.com>"}, {"bcc": "ada@useshiplog.com"}, {"to": "ada@eu.useshiplog.com"},
])
def test_cc_bcc_and_subdomains_count(headers):
    found = already_emailed(Mailbox(sent=[headers]), "useshiplog.com")
    assert found and found.when is None and found.reason() == "already emailed (in your Gmail Sent)"


def test_an_address_on_another_domain_is_searched_too():
    mailbox = Mailbox(sent=[{"to": "ada@lovelace.dev"}])
    assert already_emailed(mailbox, "useshiplog.com") is None
    assert already_emailed(mailbox, "useshiplog.com", "Ada@lovelace.dev")
    assert "to:ada@lovelace.dev" in mailbox.queries[-1] and "to:useshiplog.com" in mailbox.queries[-1]


def test_the_domain_a_site_redirects_to_is_searched_too():
    mailbox = Mailbox(sent=[{"to": "grace@shiplog.dev"}])
    assert already_emailed(mailbox, "useshiplog.com", "ada@shiplog.dev") is None  # someone else at that domain
    assert already_emailed(mailbox, "useshiplog.com", "ada@shiplog.dev", "Shiplog.dev")
    assert "to:shiplog.dev" in mailbox.queries[-1] and "ada@shiplog.dev" not in mailbox.queries[-1]


@pytest.mark.parametrize("box", [{"sent": [MAIL]}, {"drafts": [MAIL]}])
def test_pipeline_skips_it_before_spending_anything(tmp_path: Path, box):
    mailbox = Mailbox(**box)
    pipe = _pipe(tmp_path, mailbox)
    out = pipe.process(SITE, "hn")
    assert out.outcome == "skipped" and out.detail.startswith("already") and "@" not in out.detail
    assert pipe.fetched == [] and mailbox.saved == []
    assert pipe.db.status_of("useshiplog.com") == "skipped"
    assert pipe.process(SITE, "hn", force=True).outcome == "skipped"  # --force doesn't write to them twice either


def test_pipeline_drafts_when_the_mailbox_is_clear(tmp_path: Path):
    mailbox = Mailbox()
    assert _pipe(tmp_path, mailbox).process(SITE, "hn").outcome == "drafted"
    assert mailbox.saved == ["ada@useshiplog.com"]


def test_draft_checks_again_with_the_address(tmp_path: Path):
    mailbox = Mailbox()
    pipe = _pipe(tmp_path, mailbox)
    pipe.finder = NS(find=lambda *a: EmailResult("ada@lovelace.dev", "apollo", "verified"))
    found = pipe.find(SITE, "hn")
    mailbox.sent = [{"to": "ada@lovelace.dev", "date": MAIL["date"]}]  # written to by hand since the research
    out = pipe.draft(found)
    assert out.outcome == "skipped" and out.company == found.company.company_name and mailbox.saved == []


def test_a_colleague_at_the_redirected_domain_counts(tmp_path: Path):
    mailbox = Mailbox(sent=[{"to": "grace@shiplog.dev", "date": MAIL["date"]}])
    pipe = _pipe(tmp_path, mailbox)
    read = pipe.scraper.fetch

    def redirected(url):
        page = read(url)
        page.url, page.domain = "https://shiplog.dev", "shiplog.dev"
        return page

    pipe.scraper = NS(fetch=redirected)
    pipe.finder = NS(find=lambda *a: EmailResult("ada@shiplog.dev", "apollo", "verified"))
    out = pipe.process(SITE, "hn")
    assert out.outcome == "skipped" and out.detail.startswith("already emailed") and mailbox.saved == []
    assert out.domain == "useshiplog.com" and pipe.db.status_of("useshiplog.com") == "skipped"


def test_no_answer_from_gmail_means_no_draft_and_a_retry(tmp_path: Path):
    mailbox = Mailbox(fails=2)
    pipe = _pipe(tmp_path, mailbox)
    assert pipe.process(SITE, "hn").outcome == "error"
    assert mailbox.saved == [] and pipe.db.status_of("useshiplog.com") is None  # not recorded: tried again next run
    assert pipe.process(SITE, "hn").outcome == "drafted"


@pytest.mark.parametrize("change", ["tracker off", "cannot read", "dry run", "research only"])
def test_the_mailbox_is_left_alone(tmp_path: Path, change):
    mailbox = Mailbox(sent=[MAIL])
    pipe = _pipe(tmp_path, mailbox, track_mailbox=change != "tracker off")
    pipe.can_read_mail, pipe.dry_run = change != "cannot read", change == "dry run"
    pipe.drafting = change != "research only"
    assert pipe.find(SITE, "hn").company.company_name
    assert mailbox.queries == []
