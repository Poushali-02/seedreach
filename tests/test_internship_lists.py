from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from seedreach.config import Settings
from seedreach.db import Database
from seedreach.digest import build_digest
from seedreach.notify import build_summary
from seedreach.outreach import gmail_client
from seedreach.pipeline import Pipeline
from seedreach.sourcing.internship_lists import list_openings, openings_in, parse_repos

NOW = 1_800_000_000.0
DAY = 86400
REPO = "acme/Summer2027-Internships"


def _item(**over) -> dict:
    item = {
        "company_name": "Acme", "title": "Backend Intern", "url": "https://jobs.lever.co/acme/1",
        "locations": ["Bengaluru, Karnataka, India"], "active": True, "is_visible": True,
        "date_posted": NOW - DAY,
    }
    item.update(over)
    return item


LISTINGS = [
    _item(),
    _item(company_name="Shiplog", url="https://shiplog.dev/jobs/2", locations=["Indianapolis, IN"],
          date_posted=NOW - 2 * DAY),
    _item(company_name="Old Co", url="https://example.com/old", date_posted=NOW - 30 * DAY),
    _item(company_name="Closed Co", url="https://example.com/closed", active=False),
    _item(company_name="Hidden Co", url="https://example.com/hidden", is_visible=False),
    _item(company_name="Senior Co", url="https://example.com/senior", title="Senior Backend Engineer"),
    _item(company_name="", url="https://example.com/nameless"),
    _item(company_name="Bad Link Co", url="javascript:alert(1)"),
    "not an object",
]


def test_parse_repos():
    assert parse_repos(" acme/list , ada/other@main, nonsense, a/b/c, /x ") == [
        ("acme/list", None), ("ada/other", "main")]
    assert parse_repos("") == []


def test_keeps_open_recent_internships_newest_first():
    jobs = openings_in(LISTINGS, REPO, now=NOW)
    assert [(j.company, j.role) for j in jobs] == [("Acme", "Backend Intern"), ("Shiplog", "Backend Intern")]
    assert jobs[0].portal == REPO and jobs[0].location == "Bengaluru, Karnataka, India"
    assert jobs[0].apply_url == "https://jobs.lever.co/acme/1"


def test_age_limit_can_be_turned_off():
    companies = [j.company for j in openings_in(LISTINGS, REPO, max_age_days=0, now=NOW)]
    assert "Old Co" in companies


def test_regions_match_whole_words():
    jobs = openings_in(LISTINGS, REPO, regions="India", now=NOW)
    assert [j.company for j in jobs] == ["Acme"]  # "Indianapolis" is not India
    remote = [_item(locations=["Remote in India"])]
    assert len(openings_in(remote, REPO, regions="remote", now=NOW)) == 1


def test_malformed_locations_are_skipped_not_fatal():
    odd = [_item(company_name="Num Co", url="https://example.com/n", locations=7),
           _item(company_name="Dict Co", url="https://example.com/d", locations={"city": "Pune"}),
           _item(company_name="Str Co", url="https://example.com/s", locations="Pune, India")]
    jobs = openings_in(odd, REPO, regions="India", now=NOW)
    assert [(j.company, j.location) for j in jobs] == [("Str Co", "Pune, India")]  # one string: one place


def test_a_busy_first_list_does_not_starve_later_ones():
    busy = [_item(company_name=f"Busy {i}", url=f"https://example.com/b{i}", date_posted=NOW - 3 * DAY)
            for i in range(30)]
    fresh = [_item(company_name="Fresh", url="https://example.com/f", date_posted=NOW - DAY)]
    routes = {RAW.format(repo=REPO, branch="dev"): httpx.Response(200, json=busy),
              RAW.format(repo="ada/other", branch="dev"): httpx.Response(200, json=fresh)}
    client, _ = _client(routes)
    assert list_openings(client, f"{REPO}, ada/other", now=NOW)[0].company == "Fresh"


def test_not_a_list_gives_nothing():
    assert openings_in({"jobs": []}, REPO, now=NOW) == []
    assert openings_in(None, REPO, now=NOW) == []


def _client(routes: dict[str, httpx.Response]) -> tuple[httpx.Client, list[str]]:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return routes.get(str(request.url), httpx.Response(404))

    return httpx.Client(transport=httpx.MockTransport(handler)), asked


RAW = "https://raw.githubusercontent.com/{repo}/{branch}/.github/scripts/listings.json"


def test_reads_dev_then_main_and_skips_missing_lists():
    routes = {
        RAW.format(repo=REPO, branch="dev"): httpx.Response(200, json=LISTINGS),
        RAW.format(repo="ada/other", branch="main"): httpx.Response(
            200, json=[_item(company_name="Other", url="https://other.dev/jobs/1"),
                       _item(url="https://jobs.lever.co/acme/1")]),  # same opening as REPO's: listed once
    }
    client, asked = _client(routes)
    jobs = list_openings(client, f"{REPO}, ada/other, nobody/missing", now=NOW)
    assert [j.company for j in jobs] == ["Acme", "Other", "Shiplog"]  # newest first across lists
    assert jobs[0].portal == REPO  # the repeat in ada/other is dropped
    assert RAW.format(repo="nobody/missing", branch="main") in asked


def test_a_named_branch_is_the_only_one_tried():
    client, asked = _client({})
    assert list_openings(client, "acme/list@trunk", now=NOW) == []
    assert asked == [RAW.format(repo="acme/list", branch="trunk")]


def test_network_errors_and_bad_json_never_raise():
    def handler(request: httpx.Request) -> httpx.Response:
        if "broken" in str(request.url):
            raise httpx.ConnectError("down")
        return httpx.Response(200, text="<html>not json</html>")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert list_openings(client, "acme/broken, acme/html", now=NOW) == []


def _pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, dry_run: bool, **settings) -> Pipeline:
    monkeypatch.setattr("seedreach.pipeline.load_profile", lambda path=None: {})
    monkeypatch.setattr(gmail_client.GmailDraftClient, "ensure_authenticated", lambda self: None)
    monkeypatch.setattr("seedreach.sourcing.internship_lists.time.time", lambda: NOW)
    pipe = Pipeline(Settings(gemini_api_key="k", **settings), Database(tmp_path / "t.db"), dry_run=dry_run)
    pipe.yc_client, _ = _client({RAW.format(repo=REPO, branch="dev"): httpx.Response(200, json=LISTINGS)})
    return pipe


def test_off_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pipe = _pipeline(tmp_path, monkeypatch, dry_run=False)
    pipe.yc_client = None  # would fail if used
    assert pipe.listed_internships() == []


def test_run_lists_each_opening_once_up_to_the_max(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pipe = _pipeline(tmp_path, monkeypatch, dry_run=False, internship_lists=REPO, internship_list_max=1)
    assert [j.company for j in pipe.listed_internships()] == ["Acme"]
    assert [j.company for j in pipe.listed_internships()] == ["Shiplog"]  # Acme was listed; the max moves on
    assert pipe.listed_internships() == []


def test_dry_run_records_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pipe = _pipeline(tmp_path, monkeypatch, dry_run=True, internship_lists=REPO)
    assert len(pipe.listed_internships()) == 2
    assert len(pipe.listed_internships()) == 2


def test_digest_and_summary_show_listed_openings():
    jobs = openings_in(LISTINGS, REPO, now=NOW)
    digest = build_digest([], listed=jobs)
    assert "### From internship lists" in digest
    assert "### From your job alerts" not in digest
    assert (f"- **Acme**: [Backend Intern](https://jobs.lever.co/acme/1), Bengaluru, Karnataka, India ({REPO})"
            in digest)
    assert build_summary([], 0, 2).endswith("· 2 new from internship lists")
    assert "internship lists" not in build_summary([], 3)

