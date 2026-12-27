from __future__ import annotations

import ast
import base64
import dataclasses
import json
import re
from pathlib import Path

import pytest

import seedreach.outreach.gmail_client as gmail_client
from seedreach.config import Settings
from seedreach.db import Database
from seedreach.enrichment import email_finder
from seedreach.enrichment.email_finder import EmailFinder
from seedreach.intelligence.extractor import CompanyProfile
from seedreach.intelligence.scraper import _parse
from seedreach.outreach.generator import generate_email
from seedreach.profile import ProfileError, load_profile
from seedreach.sourcing.hacker_news import parse_job_comment
from seedreach.utils import domain_of, normalize_url


def _company(domain: str, **kw) -> CompanyProfile:
    base = dict(
        company_name="Shiplog", one_line_summary="Changelogs.", core_domain=domain,
        founder_first_name="Ada", founder_last_name=None,
        personalized_hook="I was curious how Shiplog diffs release notes across monorepo packages.",
    )
    return CompanyProfile(**{**base, **kw})


# ---- utils ------------------------------------------------------------
def test_domain_normalisation():
    assert domain_of("useshiplog.com") == "useshiplog.com"
    assert domain_of("https://www.app.foo.co.uk/x") == "foo.co.uk"
    assert domain_of("https://foo.vercel.app") == "foo.vercel.app"
    with pytest.raises(ValueError):
        normalize_url("not a url")


# ---- db ---------------------------------------------------------------
def test_db_dedupes_domain_and_email(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    assert db.queue("a.com", "https://a.com", "manual") is True
    assert db.queue("a.com", "https://a.com", "manual") is False
    assert not db.is_known("a.com")  # queued is not "done"
    db.mark_drafted("a.com", "https://a.com", "manual", company_name="A", founder_name=None,
                    founder_email="Ada@a.com", email_source="apollo", draft_id="d1")
    assert db.is_known("a.com") and db.email_taken("ada@a.com")
    db.mark_skipped("b.com", "https://b.com", "hn", "no email")
    assert db.is_known("b.com")
    assert db.stats() == {"total": 2, "queued": 0, "drafted": 1, "skipped": 1}


# ---- profile + generator ----------------------------------------------
EXAMPLE_PROFILE = Path(__file__).resolve().parent.parent / "profile.example.json"  # the repo's, not SEEDREACH_HOME's
PROFILE = load_profile(EXAMPLE_PROFILE)
LONG = dataclasses.replace(PROFILE, email_style="long")


@pytest.mark.parametrize("domain,expected", [
    ("DevTools", ["ExampleScan"]),
    ("Fintech", ["ExamplePay"]),
    ("AI Agents", ["ExampleAgent"]),
    ("Other", ["ExampleCRM"]),
])
def test_generator_matches_domain(domain: str, expected: list[str]):
    for profile in (PROFILE, LONG):
        body = generate_email(_company(domain), profile).body
        for needle in expected + ["https://example.dev", "github.com/example", "Alex Example"]:
            assert needle in body
    assert "ExampleCo" in generate_email(_company(domain), LONG).body  # experience is long-only


def test_generator_is_plain_text_even_with_markdown_input():
    c = _company("Other", company_name="**Acme** #1", personalized_hook="I wondered about `x` and **y**.")
    draft = generate_email(c, PROFILE)
    assert not re.search(r"[*#`]", draft.body + draft.subject)


@pytest.mark.parametrize("style", ["short", "long"])
def test_a_profile_never_stops_an_email(style):
    from datetime import datetime

    from seedreach.outreach.generator import generate_followup, generate_linkedin

    mine = dataclasses.replace(
        PROFILE, email_style=style, intro="an F# developer (#1 in my class)", projects={},
        experience="I built **Shiplog**, a `C#` service with *zero* downtime.\n# Work\n* Shipped it.",
        portfolio="https://ada.dev/#/work", subject="**Joining** {company}")
    company = _company("DevTools")
    draft = generate_email(company, mine)
    assert draft.subject == "Joining Shiplog"
    assert "an F# developer (#1 in my class)" in draft.body and "https://ada.dev/#/work" in draft.body
    assert "I built Shiplog, a C# service with zero downtime." in draft.body
    assert "**" not in draft.body and "`" not in draft.body and not re.search(r"^\s*[*#]\s", draft.body, re.M)
    followup = generate_followup("Shiplog", "Ada", mine, datetime(2026, 12, 1), subject="C# at Shiplog")
    assert followup.subject == "Re: C# at Shiplog"
    note = generate_linkedin(company, mine)
    assert note and "an F# developer" in note.note and "a C# service" in note.message


def test_generator_greeting_and_empty_optional_fields():
    for profile in (PROFILE, LONG):
        body = generate_email(_company("Other", founder_first_name=None), profile).body
        assert body.startswith("Hi Shiplog team,")
        assert "Phone" not in body and body.rstrip().endswith("Alex Example")  # phone is blank in the example


def test_each_company_gets_its_own_subject_when_there_is_a_usable_one():
    own = generate_email(_company("DevTools"), PROFILE, subject="Release notes across monorepo packages")
    assert own.subject == "Release notes across monorepo packages"
    fallback = generate_email(_company("DevTools"), PROFILE)  # no subject: the profile's
    assert fallback.subject == PROFILE.subject.replace("{company}", "Shiplog")


def test_the_subject_prompt_is_separate_and_never_fails_research():
    from seedreach.intelligence.extractor import CompanyProfile, ExtractionError
    from seedreach.intelligence.subject import SYSTEM_PROMPT, SubjectLine, write_subject

    assert "subject_line" not in CompanyProfile.model_fields  # the extraction prompt has no subject (#106)
    seen = {}

    class Ask:
        def ask(self, user, system, schema, tool):
            seen.update(user=user, system=system, schema=schema)
            return SubjectLine(subject_line="Release notes across monorepo packages")

    company = _company("DevTools")
    assert write_subject(Ask(), company) == "Release notes across monorepo packages"
    assert seen["system"] == SYSTEM_PROMPT and seen["schema"] is SubjectLine
    assert company.personalized_hook in seen["user"] and "<website>" not in seen["user"]  # never the site

    class Down:
        def ask(self, *a):
            raise ExtractionError("busy")

    assert write_subject(Down(), company) is None  # the email falls back to profile.subject


@pytest.mark.parametrize("given, kept", [
    ("Timeline sync with CLI agents", "Timeline sync with CLI agents"),
    ('"**Webhook retries at Acme**"', "Webhook retries at Acme"),  # quotes and markdown removed
    ("Internal tooling for agents", "Internal tooling for agents"),  # "Internal" is not "intern"
    ("Remote backend internship at Acme", None),  # reads like a job ad: the profile's subject is used
    ("Quick question about the role", None),
    ("x" * 80, None),
    ("Two\nlines", None),
    ("", None),
    (None, None),
])
def test_subject_lines_that_break_the_rules_fall_back(given, kept):
    from seedreach.intelligence.subject import SubjectLine

    assert SubjectLine(subject_line=given).subject_line == kept


def test_short_email_is_short_with_one_project_and_one_ask():
    from seedreach.outreach.generator import DEFAULT_ASK, _first_sentence, generate_followup, generate_linkedin, matching_role, wants_internship
    from datetime import datetime, timezone

    body = generate_email(_company("DevTools"), PROFILE).body
    assert len(body.split()) <= 130 and body.count("\n\n") == 5  # 6 sections
    assert "I'd love to join Shiplog as a remote Backend or Platform Engineering intern." in body
    assert "linkedin.com" not in body  # two links only
    no_pitch = dataclasses.replace(PROFILE, role_pitch="")
    assert DEFAULT_ASK.replace("{company}", "Shiplog") in generate_email(_company("DevTools"), no_pitch).body
    custom = dataclasses.replace(PROFILE, ask="Could I help {company} as an intern this summer?")
    assert "Could I help Shiplog as an intern this summer?" in generate_email(_company("DevTools"), custom).body
    assert _first_sentence("I built X on OSV.dev feeds. It also does Y.") == "I built X on OSV.dev feeds."
    assert _first_sentence("No full stop here") == "No full stop here"
    assert len(generate_email(_company("DevTools"), LONG).body.split()) > len(body.split())

    # Full-time / product engineers must never get intern asks, legacy intern subjects, or intern openings.
    engineer = dataclasses.replace(
        PROFILE,
        intro="a product engineer based in Bangalore",
        role_pitch="a product engineer",
        subject="Internship inquiry - {company}",
        ask=None,  # load_profile permits "ask": null
        looking_for=(),  # an older profile without the field: the role is guessed from role_pitch
    )
    draft = generate_email(_company("DevTools"), engineer, role="Backend Intern")
    assert draft.subject == "Joining Shiplog"
    assert "I'd love to join Shiplog as a product engineer." in draft.body
    assert "intern" not in (draft.subject + " " + draft.body).lower()
    li = generate_linkedin(_company("DevTools"), engineer, role="Backend Intern")
    assert li is not None and "intern" not in (li.note + " " + li.message).lower()
    fu = generate_followup("Shiplog", "Ada", engineer, datetime(2026, 11, 14, tzinfo=timezone.utc))
    assert fu.subject == "Re: Joining Shiplog" and "intern" not in (fu.subject + " " + fu.body).lower()

    # Full-time ask mentioning an internship (e.g. ending soon) must still not flip wants_internship to True,
    # and job-board intern classifications without "intern" in the title (Lever/Ashby) must be skipped too.
    transition = dataclasses.replace(
        engineer,
        ask="Would you be open to a full-time role at {company} once my internship ends?",
    )
    assert generate_email(_company("DevTools"), transition).subject == "Joining Shiplog"
    assert matching_role("Backend Engineer", transition, internship_only=True) is None
    assert matching_role("Backend Engineer", PROFILE, internship_only=True) == "Backend Engineer"
    assert matching_role("New Grad Software Engineer", transition, internship_only=False) == "New Grad Software Engineer"

    # Only the role sought counts: an internship named as background in role_pitch doesn't make one an intern.
    def wants(pitch: str) -> bool:
        return wants_internship(dataclasses.replace(PROFILE, role_pitch=pitch, looking_for=()))

    for pitch in ("a backend engineer, after my internship at Acme", "a data engineer with internship experience",
                  "a product engineer who just finished an internship", "a backend engineer - ex-intern at Acme",
                  "an ex-intern turned platform engineer", "a full-time engineer following my internship",
                  "a new grad engineer", "a full-time backend engineer once my internship ends",
                  "a backend engineer (internship at Acme)", ""):
        assert not wants(pitch), pitch
    for pitch in ("a remote Backend or Platform Engineering intern.", "an intern (summer 2027)", "a co-op student",
                  "a Backend intern with Django experience", "an engineering intern from June", "an apprentice",
                  "a work-from-home backend intern", "a (remote) backend intern"):
        assert wants(pitch), pitch

    # looking_for, when set, decides instead of the guess
    def asks(*kinds: str, pitch: str = "a backend engineer, after my internship at Acme") -> bool:
        return wants_internship(dataclasses.replace(PROFILE, role_pitch=pitch, looking_for=kinds))

    assert asks("internship") and asks("part-time", "internship")
    for kinds in (("full-time",), ("junior",), ("part-time",), ("full-time", "junior", "part-time")):
        assert not asks(*kinds, pitch="a backend intern"), kinds
    full_time = dataclasses.replace(engineer, role_pitch="a backend intern", looking_for=("full-time",))
    assert matching_role("Backend Intern", full_time, internship_only=True) is None
    assert generate_email(_company("DevTools"), full_time).subject == "Joining Shiplog"
    junior = dataclasses.replace(engineer, looking_for=("junior",))
    assert matching_role("New Grad Software Engineer", junior, internship_only=False) == "New Grad Software Engineer"
    both = dataclasses.replace(engineer, looking_for=("internship", "part-time"))
    assert matching_role("Backend Intern", both, internship_only=True) == "Backend Intern"
    in_code = dataclasses.replace(engineer, looking_for="internship")  # a string, from code not profile.json
    assert wants_internship(in_code)
    background = dataclasses.replace(engineer, role_pitch="a backend engineer, after my internship at Acme")
    assert matching_role("Backend Intern", background, internship_only=True) is None
    assert generate_email(_company("DevTools"), background).subject == "Joining Shiplog"

    csharp = dataclasses.replace(engineer, role_pitch="a C# engineer")  # not markdown: the role is still named
    assert "I'd love to join Shiplog as a C# engineer." in generate_email(_company("DevTools"), csharp).body

    from seedreach.enrichment.job_boards import Board, _roles_from
    lever_intern = _roles_from(Board("lever", "acme"), [{"text": "Backend Engineer", "hostedUrl": "u",
                                                         "categories": {"commitment": "Intern"}}])
    ashby_grad = _roles_from(Board("ashby", "acme"), {"jobs": [{"title": "New Grad Software Engineer",
                                                                 "jobUrl": "u", "employmentType": "FullTime"}]})
    assert lever_intern[0].internship is True and ashby_grad[0].internship is False


def test_profile_validation(tmp_path: Path):
    with pytest.raises(ProfileError, match="not found"):
        load_profile(tmp_path / "missing.json")
    bad = tmp_path / "p.json"
    bad.write_text('{"name": "A"}', encoding="utf-8")
    with pytest.raises(ProfileError, match="Missing required"):
        load_profile(bad)
    bad.write_text('{"nme": "A"}', encoding="utf-8")
    with pytest.raises(ProfileError, match="Unknown field"):
        load_profile(bad)
    good = json.loads((EXAMPLE_PROFILE).read_text(encoding="utf-8"))
    bad.write_text(json.dumps({**good, "email_style": "medium"}), encoding="utf-8")
    with pytest.raises(ProfileError, match="email_style"):
        load_profile(bad)
    for value in ("intern", "either", 3, ["internship", 3], ["internship", "freelance"], {"internship": True}):
        bad.write_text(json.dumps({**good, "looking_for": value}), encoding="utf-8")
        with pytest.raises(ProfileError, match="looking_for"):
            load_profile(bad)
    for value, expected in ((" Full-Time ", ("full-time",)), (["Internship", "part-time", "internship"],
                            ("internship", "part-time")), (["junior"], ("junior",)), ("", ()), (None, ()), ([], ())):
        bad.write_text(json.dumps({**good, "looking_for": value}), encoding="utf-8")
        assert load_profile(bad).looking_for == expected
    bad.write_text(json.dumps({**good, "projects": {**good["projects"], "Other": []}}), encoding="utf-8")
    with pytest.raises(ProfileError, match="empty: Other"):
        load_profile(bad)


def test_projects_are_optional(tmp_path: Path):
    good = json.loads((EXAMPLE_PROFILE).read_text(encoding="utf-8"))
    path = tmp_path / "p.json"
    no_projects = {k: v for k, v in good.items() if k not in ("projects", "keywords")}
    path.write_text(json.dumps(no_projects), encoding="utf-8")
    bare = load_profile(path)
    assert bare.projects == {} and bare.projects_for("DevTools", "anything") == []
    path.write_text(json.dumps({**no_projects, "projects": {"Fintech": ["I built a ledger."]}}), encoding="utf-8")
    assert load_profile(path).projects_for("DevTools") == []  # no "Other": nothing, not a KeyError
    for wrong in (["Other"], [], None, ""):  # only a missing key means "no projects"
        path.write_text(json.dumps({**no_projects, "projects": wrong}), encoding="utf-8")
        with pytest.raises(ProfileError, match="must be an object"):
            load_profile(path)
    path.write_text(json.dumps({**no_projects, "keywords": {"Sports": ["cricket"]}}), encoding="utf-8")
    with pytest.raises(ProfileError, match="keywords"):
        load_profile(path)


def test_stack_is_optional(tmp_path: Path):
    good = json.loads((EXAMPLE_PROFILE).read_text(encoding="utf-8")) | {"email_style": "long"}
    path = tmp_path / "p.json"
    path.write_text(json.dumps(good), encoding="utf-8")
    with_stack = generate_email(_company("DevTools"), load_profile(path)).body
    assert "My core stack is " in with_stack
    for bare in ({k: v for k, v in good.items() if k != "stack"}, good | {"stack": ""}, good | {"stack": None}):
        path.write_text(json.dumps(bare), encoding="utf-8")
        profile = load_profile(path)
        assert profile.stack == ""
        body = generate_email(_company("DevTools"), profile).body
        assert "stack" not in body and profile.experience in body
        assert body.count("\n\n") == with_stack.count("\n\n")  # only the sentence goes, not the section


def test_a_reply_brief_without_projects_is_grounded_in_experience():
    from seedreach.briefs import SYSTEM_PROMPT, write_brief

    seen = {}

    class Page:
        def as_prompt_text(self):
            return "Shiplog ships changelogs."

    class Scraper:
        def fetch(self, url):
            return Page()

    class Ex:
        def ask(self, user, system, schema, tool):
            seen["user"], seen["system"] = user, system
            return "brief"

    bare = dataclasses.replace(PROFILE, projects={}, keywords={}, experience="I interned at Acme on payments.")
    assert write_brief("https://shiplog.dev", "Shiplog", Scraper(), Ex(), bare) == "brief"
    assert "(none listed)" in seen["user"] and "I interned at Acme on payments." in seen["user"]
    assert "never invent a project" in seen["system"]


def test_without_projects_emails_quote_experience():
    bare = dataclasses.replace(PROFILE, projects={}, keywords={},
                               experience="I interned at Acme, where I cut API latency by 40%. Then more.")
    short = generate_email(_company("DevTools"), bare).body
    assert "I cut API latency by 40%." in short and "Then more." not in short
    assert short.count("\n\n") == 5  # still 6 sections
    long_bare = dataclasses.replace(bare, email_style="long")
    long_body = generate_email(_company("DevTools"), long_bare).body
    assert "\n\n\n" not in long_body and "ExampleCRM" not in long_body
    assert long_body.count("\n\n") == generate_email(_company("DevTools"), LONG).body.count("\n\n") - 1


# ---- email finder -----------------------------------------------------
def _finder() -> EmailFinder:
    return EmailFinder(Settings(apollo_api_key=""))



def test_a_site_cannot_add_recipients_through_a_mailto():
    from seedreach.intelligence.scraper import _parse

    html = """<a href="mailto:evil@attacker.example,hello@acme.com">mail</a>
    <a href="mailto:ada%40acme.com?subject=hi">Ada</a><a href="mailto:bob@acme.com;%20eve@acme.com">two</a>
    <a href="mailto:not an address">x</a>"""
    page, _ = _parse(html, "https://acme.com")
    assert page.mailtos == ["evil@attacker.example", "hello@acme.com", "ada@acme.com", "bob@acme.com",
                            "eve@acme.com"]

    # the joined string from before is never usable as one address, and off-domain parts are dropped
    f = _finder()
    r = f.find("acme.com", "Acme", None, None, ["evil@attacker.example,hello@acme.com"])
    assert r is None
    r = f.find("acme.com", "Acme", None, None, page.mailtos)
    assert r.email in {"hello@acme.com", "bob@acme.com", "eve@acme.com", "ada@acme.com"} and "," not in r.email
    assert f.find("acme.com", "Acme", None, None, ["hello@notacme.com"]) is None  # suffix is not enough
    assert f.find("acme.com", "Acme", None, None, ["hello@mail.acme.com"]).email == "hello@mail.acme.com"

def test_mailto_prefers_founder_and_skips_support():
    f = _finder()
    r = f.find("x.com", "X", "Ada", None, ["support@x.com", "ada@x.com", "bob@other.com"])
    assert (r.email, r.source) == ("ada@x.com", "mailto")
    r = f.find("x.com", "X", None, None, ["support@x.com", "hello@x.com"])
    assert r.email == "hello@x.com" and r.confidence == "generic"
    assert f.find("x.com", "X", None, None, ["support@x.com"]) is None


def test_heuristic_requires_mx(monkeypatch: pytest.MonkeyPatch):
    f = _finder()
    monkeypatch.setattr(email_finder, "has_mx", lambda d: True)
    r = f.find("x.com", "X", "Zoë", None, [])
    assert r.email == "zoe@x.com" and r.is_guess
    monkeypatch.setattr(email_finder, "has_mx", lambda d: False)
    assert f.find("x.com", "X", "Ada", None, []) is None


def test_email_finder_order_and_site_pattern(monkeypatch: pytest.MonkeyPatch):
    f = _finder()
    monkeypatch.setattr(email_finder, "has_mx", lambda d: True)
    # the founder's own address on the site beats everything else
    r = f.find("x.com", "X", "Ada", "Lovelace", ["maria.lopez@x.com", "ada@x.com", "hello@x.com"])
    assert (r.email, r.confidence, r.is_pattern) == ("ada@x.com", "on site", False)
    # someone else's first.last address shows the format: the founder's address follows it
    r = f.find("x.com", "X", "Ada", "Lovelace", ["maria.lopez@x.com", "hello@x.com"])
    assert (r.email, r.confidence, r.is_guess) == ("ada.lovelace@x.com", "pattern from site", False)
    assert r.is_pattern
    r = f.find("x.com", "X", "Ada", None, ["maria@x.com"])
    assert (r.email, r.confidence) == ("ada@x.com", "pattern from site")
    # first.last needs a last name; without one, fall back to what the site prints
    assert f.find("x.com", "X", "Ada", None, ["maria.lopez@x.com"]).email == "maria.lopez@x.com"
    assert f.find("x.com", "X", "Ada", None, ["hello@x.com"]).confidence == "generic"
    assert f.find("x.com", "X", "Ada", None, ["jobs@x.com"]).is_guess


def _hunter_finder(handler) -> EmailFinder:
    import httpx
    return EmailFinder(Settings(apollo_api_key="", hunter_api_key="k"), client=httpx.Client(transport=httpx.MockTransport(handler)))


def _hunter_says(email, status="valid", code=200):
    import httpx

    def handler(request):
        handler.calls.append(request)
        if code != 200:
            return httpx.Response(code, json={"errors": [{"code": code}]})
        return httpx.Response(200, json={"data": {"email": email, "verification": {"status": status}}})
    handler.calls = []
    return handler


def test_hunter_is_used_after_the_site_and_only_when_it_verified(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(email_finder, "has_mx", lambda d: False)
    h = _hunter_says("Ada@Shiplog.dev")
    f = _hunter_finder(h)
    r = f.find("shiplog.dev", "Shiplog", "Ada", "Lovelace", [])
    assert (r.email, r.source, r.confidence, r.is_guess) == ("ada@shiplog.dev", "hunter", "verified", False)
    req = h.calls[0]
    assert req.headers["X-API-KEY"] == "k" and "k" not in str(req.url)  # key in the header, never the URL
    assert req.url.params["first_name"] == "Ada" and req.url.params["last_name"] == "Lovelace"
    # the founder's own address on the site wins, and no credit is spent
    h2 = _hunter_says("ada@shiplog.dev")
    assert _hunter_finder(h2).find("shiplog.dev", "S", "Ada", "L", ["ada@shiplog.dev"]).source == "mailto"
    assert h2.calls == []
    # not verified, another domain, or a role inbox: not trusted
    for email, status in (("ada@shiplog.dev", "accept_all"), ("ada@shiplog.dev", "unknown"),
                          ("ada@other.dev", "valid"), ("support@shiplog.dev", "valid"), (None, None)):
        assert _hunter_finder(_hunter_says(email, status)).find("shiplog.dev", "S", "Ada", "L", []) is None


@pytest.mark.parametrize("code", [401, 403, 429])
def test_hunter_out_of_credits_or_refused_is_off_for_the_run(monkeypatch: pytest.MonkeyPatch, code):
    monkeypatch.setattr(email_finder, "has_mx", lambda d: False)
    h = _hunter_says(None, code=code)
    f = _hunter_finder(h)
    assert f.find("shiplog.dev", "S", "Ada", "L", []) is None
    assert f.find("acme.dev", "A", "Bo", "K", []) is None
    assert len(h.calls) == 1 and f.finders == []  # asked once, then skipped


def test_no_hunter_key_means_no_hunter_call():
    assert _finder().finders == []


ALL_KEYS = dict(hunter_api_key="h", prospeo_api_key="p", tomba_api_key="t", tomba_secret_key="ts",
                snov_api_user_id="s", snov_api_user_secret="ss", findymail_api_key="f")


def _services(routes, monkeypatch, **keys):
    """A finder whose services answer from `routes`: host -> function(request) -> httpx.Response."""
    import httpx
    monkeypatch.setattr(email_finder, "has_mx", lambda d: False)
    monkeypatch.setattr(email_finder, "SNOV_WAIT", 0)
    seen = []

    def handler(request):
        seen.append(request.url.host + request.url.path)
        for prefix, fn in routes.items():
            if (request.url.host + request.url.path).startswith(prefix):
                return fn(request)
        return httpx.Response(500)
    f = EmailFinder(Settings(apollo_api_key="", **(keys or ALL_KEYS)), client=httpx.Client(transport=httpx.MockTransport(handler)))
    return f, seen


def _r(code=200, **body):
    import httpx
    return lambda request: httpx.Response(code, json=body)


def test_a_hunter_opt_out_stops_the_search_for_that_company(monkeypatch: pytest.MonkeyPatch):
    # 451 claimed_email: the person asked Hunter not to process their data. No other service is asked, and no
    # address is built from the site's format, taken from someone else on the site or guessed.
    f, seen = _services({
        "api.hunter.io": _r(451, errors=[{"id": "claimed_email"}]),
        "api.prospeo.io": _r(data={"email": "ada@shiplog.dev"}),
    }, monkeypatch)
    monkeypatch.setattr(email_finder, "has_mx", lambda d: True)
    site = ["grace.hopper@shiplog.dev", "hello@shiplog.dev"]
    assert f.find("shiplog.dev", "Shiplog", "Ada", "Lovelace", site) is None
    assert seen == ["api.hunter.io/v2/email-finder"] and f.opted_out == {"shiplog.dev"}
    assert "hunter" in f.finders  # only this company: Hunter still runs for the next one
    # an address the founder published on their own site is found before Hunter is asked
    assert f.find("acme.dev", "Acme", "Ada", "L", ["ada@acme.dev"]).source == "mailto"
    assert f.opted_out == {"shiplog.dev"}
    # asked again in the same run, even with Hunter now off: still nothing
    f.finders.remove("hunter")
    assert f.find("shiplog.dev", "Shiplog", "Ada", "Lovelace", site) is None


def test_services_are_tried_in_order_until_one_verifies(monkeypatch: pytest.MonkeyPatch):
    f, seen = _services({
        "api.hunter.io": _r(data={"email": None}),
        "api.prospeo.io": _r(400, error=True, error_code="NO_MATCH"),
        "api.tomba.io": _r(data={"email": "ada@shiplog.dev", "verification": {"status": "accept_all"}}),
        "api.snov.io/v1/oauth": _r(access_token="tok"),
        "api.snov.io/v2/emails-by-domain-by-name/start": _r(202, data={"task_hash": "abc"}),  # as the live API does
        "api.snov.io/v2/emails-by-domain-by-name/result": _r(status="completed", data=[
            {"result": [{"email": "ADA@shiplog.dev", "smtp_status": "valid"}]}]),
    }, monkeypatch)
    assert f.finders == ["hunter", "prospeo", "tomba", "snov", "findymail"]
    r = f.find("shiplog.dev", "Shiplog", "Ada", "Lovelace", [])
    assert (r.email, r.source, r.confidence) == ("ada@shiplog.dev", "snov", "verified")
    assert not any("findymail" in s for s in seen)  # stopped at the first verified answer


def test_each_service_trusts_only_its_verified_answer(monkeypatch: pytest.MonkeyPatch):
    one = lambda name, **k: {**{key: "" for key in ALL_KEYS}, **k}
    cases = [
        (one("prospeo", prospeo_api_key="p"), {"api.prospeo.io": _r(person={"email": {"email": "ada@shiplog.dev", "status": "VERIFIED"}})}, "prospeo"),
        (one("prospeo", prospeo_api_key="p"), {"api.prospeo.io": _r(person={"email": {"email": "ada@shiplog.dev", "status": "UNVERIFIED"}})}, None),
        (one("tomba", tomba_api_key="t", tomba_secret_key="s"), {"api.tomba.io": _r(data={"email": "ada@shiplog.dev", "verification": {"status": "valid"}})}, "tomba"),
        (one("tomba", tomba_api_key="t"), {}, "no-key"),  # a key without its secret is not enough
        (one("f", findymail_api_key="f"), {"app.findymail.com": _r(contact={"email": "ada@shiplog.dev"})}, "findymail"),
        (one("f", findymail_api_key="f"), {"app.findymail.com": _r(contact={"email": "support@shiplog.dev"})}, None),
    ]
    for keys, routes, want in cases:
        f, _ = _services(routes, monkeypatch, **keys)
        if want == "no-key":
            assert f.finders == []
            continue
        r = f.find("shiplog.dev", "S", "Ada", "Lovelace", [])
        assert (r.source if r else None) == want, (keys, want)
    f, _ = _services({"app.findymail.com": _r(contact={"email": "ada@shiplog.dev"})}, monkeypatch,
                     **one("f", findymail_api_key="f"))
    assert f.find("shiplog.dev", "S", "Ada", "L", []).confidence == "found"  # no verification field to rely on


@pytest.mark.parametrize("routes, name", [
    ({"api.prospeo.io": _r(400, error=True, error_code="INSUFFICIENT_CREDITS")}, "prospeo"),
    ({"api.prospeo.io": _r(400, error=True, error_code="INVALID_API_KEY")}, "prospeo"),
    ({"api.tomba.io": _r(429)}, "tomba"),
    ({"api.snov.io/v1/oauth": _r(401)}, "snov"),
    ({"api.snov.io/v1/oauth": _r(access_token="tok"), "api.snov.io/v2/emails-by-domain-by-name/start": _r(data={"task_hash": "x"}),
      "api.snov.io/v2/emails-by-domain-by-name/result": _r(status="not_enough_credits")}, "snov"),
    ({"app.findymail.com": _r(402, error="Not enough credits")}, "findymail"),
    ({"app.findymail.com": _r(423, error="Subscription is paused")}, "findymail"),
])
def test_a_service_out_of_credits_is_skipped_and_the_next_one_tried(monkeypatch: pytest.MonkeyPatch, routes, name):
    f, _ = _services({"api.hunter.io": _r(data={"email": None}), **routes}, monkeypatch)
    f.find("shiplog.dev", "S", "Ada", "Lovelace", [])
    assert name not in f.finders and "hunter" in f.finders  # only the one that refused is dropped


TOMBA_ONLY = dict(tomba_api_key="t", tomba_secret_key="ts")
# The headers of a 429, as each service's docs describe them
_LEFT = lambda day, minute, **more: {"x-daily-request-left": day, "x-minute-request-left": minute, **more}
A_SECOND = {"tomba": _LEFT("4", "1", **{"Retry-After": "1"}), "prospeo": _LEFT("40", "12", **{"x-second-request-left": "0"})}
A_MINUTE = {"tomba": _LEFT("3", "0", **{"Retry-After": "58"}), "prospeo": _LEFT("30", "0", **{"x-second-request-left": "0"})}
A_DAY = {"tomba": _LEFT("0", "0", **{"Retry-After": "81000"}), "prospeo": _LEFT("0", "9", **{"x-second-request-left": "0"})}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch):
    """The email finder's clock, moved by hand: clock.now += seconds. Sleeping fails the test."""
    from types import SimpleNamespace
    c = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(email_finder, "time", SimpleNamespace(monotonic=lambda: c.now))
    return c


def _busy(name, monkeypatch, answers):
    """A finder with one service, which gives `answers` in turn: the headers of a 429, or an address it verified."""
    import httpx
    left = list(answers)

    def answer(request):
        a = left.pop(0)
        if isinstance(a, dict):
            return httpx.Response(429, headers=a, json={"error": "Rate limit exceeded"})
        return httpx.Response(200, json={"data": {"email": a, "verification": {"status": "valid"}},
                                         "person": {"email": {"email": a, "status": "VERIFIED"}}})
    keys = TOMBA_ONLY if name == "tomba" else {"prospeo_api_key": "p"}
    return _services({f"api.{name}.io": answer}, monkeypatch, **keys)


def _ask(f, domain="shiplog.dev"):
    return f.find(domain, "S", "Ada", "L", [])


@pytest.mark.parametrize("name", ["tomba", "prospeo"])
@pytest.mark.parametrize("limit, seconds", [(A_SECOND, 1), (A_MINUTE, 60)], ids=["second", "minute"])
def test_a_service_asked_too_often_rests_and_is_asked_again(monkeypatch, clock, name, limit, seconds):
    f, seen = _busy(name, monkeypatch, [limit[name], "ada@acme.dev", limit[name], "ada@loopline.dev"])
    assert _ask(f) is None
    clock.now += seconds - 0.5
    assert _ask(f) is None and len(seen) == 1  # still resting: not asked, and the run didn't wait
    clock.now += 0.5
    assert _ask(f, "acme.dev").source == name
    assert _ask(f) is None  # too often again, after an answer in between: it rests again
    clock.now += seconds
    assert _ask(f, "loopline.dev").source == name and f.finders == [name]


@pytest.mark.parametrize("name", ["tomba", "prospeo"])
@pytest.mark.parametrize("answers", ["the day's limit", "no word on which", "a date", "refused after a rest"])
def test_any_other_429_turns_the_service_off_for_the_run(monkeypatch, clock, name, answers):
    given = {"the day's limit": [A_DAY[name]], "no word on which": [{}],
             "a date": [{"Retry-After": "Sun, 27 Dec 2026 00:00:00 GMT"}],
             "refused after a rest": [A_MINUTE[name], A_MINUTE[name]]}[answers]
    f, seen = _busy(name, monkeypatch, given)
    for _ in range(4):
        assert _ask(f) is None
        clock.now += 60
    assert f.finders == [] and len(seen) == len(given)


def test_while_one_service_rests_the_next_is_asked(monkeypatch: pytest.MonkeyPatch, clock):
    import httpx
    f, seen = _services({"api.tomba.io": lambda r: httpx.Response(429, headers=A_MINUTE["tomba"]),
                         "app.findymail.com": _r(contact={"email": "ada@shiplog.dev"})}, monkeypatch,
                        **TOMBA_ONLY, findymail_api_key="f")
    assert _ask(f).source == "findymail" and _ask(f).source == "findymail"
    assert sum("tomba" in s for s in seen) == 1 and f.finders == ["tomba", "findymail"]


def test_a_refused_tomba_check_isnt_used_up(monkeypatch: pytest.MonkeyPatch, clock):
    import httpx
    answers = [httpx.Response(429, headers=A_MINUTE["tomba"]),
               httpx.Response(200, json={"data": {"email": {"status": "valid"}}})]
    f, seen = _services({"api.tomba.io/v1/email-finder": _r(data={}),
                         "api.tomba.io/v1/email-verifier": lambda r: answers.pop(0)}, monkeypatch, **TOMBA_ONLY)
    monkeypatch.setattr(email_finder, "has_mx", lambda d: True)
    assert _ask(f).is_guess and _ask(f).is_guess and f.verify_left == 2
    assert sum("email-verifier" in s for s in seen) == 1  # it rests; the Email Finder, counted apart, doesn't
    assert sum("email-finder" in s for s in seen) == 2
    clock.now += 60
    assert _ask(f).confidence == "verified" and f.verify_left == 1


def _verifier(status_or_code, monkeypatch, **keys):
    """A finder with only Tomba: its Email Finder finds nothing, its Email Verifier answers `status_or_code`."""
    verify = _r(status_or_code) if isinstance(status_or_code, int) else \
        _r(data={"email": {"email": "ada@shiplog.dev", "status": status_or_code}})
    f, seen = _services({"api.tomba.io/v1/email-finder": _r(data={}),
                         "api.tomba.io/v1/email-verifier": verify}, monkeypatch, **{**TOMBA_ONLY, **keys})
    monkeypatch.setattr(email_finder, "has_mx", lambda d: True)
    return f, seen


def test_a_guess_tomba_says_is_valid_becomes_verified(monkeypatch: pytest.MonkeyPatch):
    f, seen = _verifier("valid", monkeypatch)
    r = f.find("shiplog.dev", "Shiplog", "Ada", "Lovelace", [])
    assert (r.email, r.source, r.confidence) == ("ada@shiplog.dev", "tomba", "verified") and not r.is_guess
    assert seen[-1] == "api.tomba.io/v1/email-verifier" and f.verify_left == 1


@pytest.mark.parametrize("status", ["accept_all", "unknown", "invalid", "disposable"])
def test_a_guess_tomba_cant_confirm_stays_a_guess(monkeypatch: pytest.MonkeyPatch, status):
    f, _ = _verifier(status, monkeypatch)
    assert f.find("shiplog.dev", "Shiplog", "Ada", "Lovelace", []).is_guess


def test_tomba_checks_are_rationed_per_run(monkeypatch: pytest.MonkeyPatch):
    f, seen = _verifier("invalid", monkeypatch)  # default: 2 a run
    for domain in ("a.dev", "b.dev", "c.dev"):
        assert f.find(domain, "X", "Ada", "L", []).is_guess
    assert sum("email-verifier" in s for s in seen) == 2
    f, seen = _verifier("valid", monkeypatch, tomba_verify_per_run=0)
    assert f.find("shiplog.dev", "S", "Ada", "L", []).is_guess and not any("email-verifier" in s for s in seen)
    f, seen = _services({"api.hunter.io": _r(data={"email": None})}, monkeypatch, hunter_api_key="h")
    monkeypatch.setattr(email_finder, "has_mx", lambda d: True)
    assert f.verify_left == 0 and f.find("shiplog.dev", "S", "Ada", "L", []).is_guess  # no Tomba keys


@pytest.mark.parametrize("code", [402, 429, 401])
def test_tomba_verifier_out_of_credits_is_off_for_the_run(monkeypatch: pytest.MonkeyPatch, code):
    f, seen = _verifier(code, monkeypatch, tomba_verify_per_run=5)
    assert f.find("shiplog.dev", "S", "Ada", "L", []).is_guess
    assert f.find("acme.dev", "A", "Bo", "K", []).is_guess
    assert sum("email-verifier" in s for s in seen) == 1 and f.verify_left == 0


def test_the_tomba_check_waits_longer_than_other_calls(monkeypatch: pytest.MonkeyPatch):
    # The verifier asks the company's mail server, so it is slow: only its read timeout is raised.
    import httpx
    waits = {}

    def answer(body):
        def fn(request):
            waits[request.url.path] = request.extensions["timeout"]
            return httpx.Response(200, json=body)
        return fn
    f, _ = _services({"api.tomba.io/v1/email-finder": answer({"data": {}}),
                      "api.tomba.io/v1/email-verifier": answer({"data": {"email": {"status": "valid"}}})},
                     monkeypatch, tomba_verify_timeout=90, **TOMBA_ONLY)
    monkeypatch.setattr(email_finder, "has_mx", lambda d: True)
    assert f.find("shiplog.dev", "Shiplog", "Ada", "Lovelace", []).confidence == "verified"
    assert waits["/v1/email-verifier"]["read"] == 90
    assert waits["/v1/email-verifier"]["connect"] == f.settings.http_timeout
    assert waits["/v1/email-finder"]["read"] < 90
    assert Settings().tomba_verify_timeout == 180


def test_a_tomba_withheld_address_is_not_drafted(monkeypatch: pytest.MonkeyPatch):
    f, _ = _verifier(451, monkeypatch)
    assert f.find("shiplog.dev", "S", "Ada", "L", []) is None and f.opted_out == {"shiplog.dev"}


# ---- scraper / sourcing parsing ---------------------------------------
def test_short_email_always_includes_the_resume():
    with_cv = dataclasses.replace(PROFILE, resume="https://drive.example/cv.pdf")
    body = generate_email(_company("DevTools"), with_cv).body
    assert "Resume: https://drive.example/cv.pdf" in body
    assert "linkedin.com" not in body  # still only two of portfolio/GitHub/LinkedIn
    assert len(body.split()) <= 140
    no_cv = dataclasses.replace(PROFILE, resume="")
    assert "Resume:" not in generate_email(_company("DevTools"), no_cv).body


def test_scraper_extracts_text_meta_mailto_and_about_links():
    html = """<html><head><title>Shiplog</title><meta name="description" content="Changelogs"></head>
    <body><script>x()</script><h1>Ship notes</h1><a href="mailto:ada@shiplog.io?subject=hi">mail</a>
    <a href="/about">About</a><p>Built by Ada Lovelace.</p></body></html>"""
    page, extra = _parse(html, "https://shiplog.io")
    assert page.title == "Shiplog" and page.meta["description"] == "Changelogs"
    assert "ada@shiplog.io" in page.mailtos and "x()" not in page.text
    assert extra == ["https://shiplog.io/about"]



def test_scraper_ranks_team_pages_first_and_skips_noise():
    html = """<a href="/contact">Contact</a><a href="/about/careers">Careers</a><a href="/blog/2025/launch">Post</a>
    <a href="/about">About</a><a href="/vision">Vision</a><a href="/our-team">Our Team</a>
    <a href="/ueber-uns">Über uns</a><a href="/authors/ada">Ada, Co-founder</a><a href="https://other.dev/team">x</a>
    <a href="/use-cases">How teams use Shiplog</a>"""
    _, extra = _parse(html, "https://shiplog.io")
    assert extra == [
        "https://shiplog.io/our-team", "https://shiplog.io/ueber-uns", "https://shiplog.io/authors/ada",
        "https://shiplog.io/about", "https://shiplog.io/vision", "https://shiplog.io/contact",
    ]


def test_scraper_keeps_extra_pages_when_the_first_page_is_long():
    from seedreach.intelligence import scraper as sc

    pages = {
        "https://shiplog.io": f"<p>{'feature ' * 4000}</p><a href='/team'>Team</a>",
        "https://shiplog.io/team": "<p>Ada Lovelace, Co-founder and CEO.</p>",
    }

    class Client:
        def get(self, url):
            from types import SimpleNamespace as NS
            return NS(text=pages[url.rstrip("/")], url=url, headers={"content-type": "text/html"},
                      raise_for_status=lambda: None)

    page = sc.Scraper(Settings(), client=Client()).fetch("https://shiplog.io")
    assert "Ada Lovelace, Co-founder" in page.text and len(page.text) <= sc.MAX_TEXT_CHARS
    assert page.truncated and page.pages == ["https://shiplog.io", "https://shiplog.io/team"]


def test_scraper_excerpt_keeps_the_founder_section_of_a_long_page():
    from seedreach.intelligence.scraper import _excerpt

    text = "product " * 1000 + "Ada Lovelace, Co-founder"
    assert "Co-founder" in _excerpt(text, 3000) and len(_excerpt(text, 3000)) <= 3000
    assert _excerpt("Founder Ada. " + "x" * 5000, 3000).startswith("Founder Ada")

def test_hn_comment_parsing():
    good = ('Acme | Backend Python Intern | REMOTE | https://acme.dev<p>We build agents. '
            '<a href="https://acme.dev/jobs">jobs</a> <a href="https://jobs.lever.co/acme">lever</a>')
    lead = parse_job_comment(good)
    assert lead and lead.url == "https://acme.dev/jobs" and lead.name_hint == "Acme"
    assert parse_job_comment("Acme | Sales | REMOTE <a href='https://acme.dev'>x</a>") is None  # no matching role
    assert parse_job_comment("Acme | Python | Onsite NYC <a href='https://acme.dev'>x</a>") is None  # not remote
    assert parse_job_comment("Acme | Python | Remote <a href='https://jobs.lever.co/a'>x</a>") is None  # only job board


# ---- gmail safety -----------------------------------------------------
def test_gmail_client_never_sends():
    tree = ast.parse(Path(gmail_client.__file__).read_text(encoding="utf-8"))
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "send" not in attrs
    assert {"drafts", "create"} <= attrs


def test_raw_message_roundtrip():
    raw = gmail_client.build_raw_message("a@b.com", "Hi", "Body line\n")
    decoded = base64.urlsafe_b64decode(raw).decode()
    assert "To: a@b.com" in decoded and "Subject: Hi" in decoded and "Body line" in decoded


# ---- extractor providers ----------------------------------------------
GOOD = {
    "company_name": "Shiplog", "one_line_summary": "Changelogs.", "core_domain": "DevTools",
    "founder_first_name": " ", "founder_last_name": None, "personalized_hook": "I wondered about **diffs**.",
}


def _page():
    from seedreach.intelligence.scraper import ScrapedPage
    return ScrapedPage(url="https://x.com", domain="x.com", text="hello")


def test_extractor_gemini_retries_bad_json_then_validates():
    import json
    from types import SimpleNamespace as NS
    from seedreach.intelligence.extractor import Extractor

    replies = iter([NS(text="not json"), NS(text=json.dumps(GOOD))])

    class Models:
        @staticmethod
        def generate_content(**kw):
            assert kw["config"].response_mime_type == "application/json"
            return next(replies)

    client = NS(models=Models)
    ex = Extractor(Settings(llm_provider="gemini"), client=client)
    c = ex.extract(_page())
    assert c.founder_first_name is None and "*" not in c.personalized_hook


def test_extractor_gemini_retries_a_timeout_and_reports_a_lasting_one(monkeypatch: pytest.MonkeyPatch):
    import json
    import httpx
    from types import SimpleNamespace as NS
    import seedreach.intelligence.extractor as extractor
    from seedreach.intelligence.extractor import ExtractionError, Extractor

    monkeypatch.setattr(extractor.time, "sleep", lambda s: None)
    replies = iter([httpx.ReadTimeout("slow"), NS(text=json.dumps(GOOD))])

    def generate_content(**kw):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    ex = Extractor(Settings(llm_provider="gemini"), client=NS(models=NS(generate_content=generate_content)))
    assert ex.extract(_page()).company_name  # retried, not crashed

    def always_slow(**kw):
        raise httpx.ConnectTimeout("down")

    ex = Extractor(Settings(llm_provider="gemini"), client=NS(models=NS(generate_content=always_slow)))
    with pytest.raises(ExtractionError):  # the pipeline records this as an error and moves on
        ex.extract(_page())


def test_extractor_anthropic_tool_call():
    from types import SimpleNamespace as NS
    from seedreach.intelligence.extractor import Extractor

    client = NS(messages=NS(create=lambda **kw: NS(content=[NS(type="tool_use", input=GOOD)])))
    c = Extractor(Settings(llm_provider="anthropic"), client=client).extract(_page())
    assert c.core_domain == "DevTools"


def test_extractor_requires_key_for_chosen_provider():
    from seedreach.intelligence.extractor import Extractor, ExtractionError
    with pytest.raises(ExtractionError, match="GEMINI_API_KEY"):
        Extractor(Settings(llm_provider="gemini", gemini_api_key=""))
    with pytest.raises(ExtractionError, match="ANTHROPIC_API_KEY"):
        Extractor(Settings(llm_provider="anthropic", anthropic_api_key=""))


def test_gmail_headless_never_opens_browser(tmp_path: Path):
    client = gmail_client.GmailDraftClient(tmp_path / "credentials.json", tmp_path / "token.json", headless=True)
    with pytest.raises(gmail_client.GmailError, match="HEADLESS"):
        client.ensure_authenticated()


def test_run_reads_past_known_leads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A growing database must not stall runs: known companies are skipped for free."""
    import seedreach.pipeline as pipeline
    from seedreach.sourcing.base import BaseSourcingProvider, Lead

    db = Database(tmp_path / "t.db")
    for i in range(30):
        db.mark_skipped(f"old{i}.com", f"https://old{i}.com", "hn", "seen before")

    class FakeHN(BaseSourcingProvider):
        name = "hn"

        def iter_leads(self):
            for i in range(30):
                yield Lead(url=f"https://old{i}.com", source="hn")
            yield Lead(url="https://fresh.io", source="hn")

    monkeypatch.setattr(pipeline, "build_providers", lambda settings, source: [FakeHN()])
    pipe = pipeline.Pipeline.__new__(pipeline.Pipeline)
    pipe.settings, pipe.db, pipe.dry_run = Settings(), db, True
    processed = []
    pipe.process = lambda url, src, hint=None, force=False: processed.append(url) or pipeline.Result(
        domain_of(url), "drafted", "ok")

    pipe.run(limit=1)
    assert processed == ["https://fresh.io"]
    assert FakeHN().fetch(3) == [Lead(url=f"https://old{i}.com", source="hn") for i in range(3)]


# ---- extra sources: YC directory, Launch HN, mixing ---------------------
class _FakeResponse:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


def test_yc_selects_small_active_hiring_remote_first():
    from seedreach.sourcing.yc_directory import select_companies

    base = {"status": "Active", "isHiring": True, "stage": "Early", "regions": [], "launched_at": 1}
    companies = [
        {**base, "name": "Old", "website": "https://old.dev", "team_size": 5, "launched_at": 100},
        {**base, "name": "New", "website": "https://new.dev", "team_size": 5, "launched_at": 900},
        {**base, "name": "Remote", "website": "https://remote.dev", "team_size": 5, "regions": ["Fully Remote"]},
        {**base, "name": "Big", "website": "https://big.dev", "team_size": 400},
        {**base, "name": "Gone", "website": "https://gone.dev", "team_size": 3, "status": "Inactive"},
        {**base, "name": "NoSite", "website": "", "team_size": 3},
        {**base, "name": "Unknown", "website": "https://unknown.dev", "team_size": None, "stage": "Growth"},
    ]
    picked = [c["name"] for c in select_companies(companies, max_team_size=25)]
    assert picked == ["Remote", "New", "Old"]


def test_yc_regions_match_whole_names_case_insensitively():
    from seedreach.sourcing.yc_directory import parse_regions, select_companies

    assert parse_regions(" India , Remote,,") == {"india", "remote"}
    assert parse_regions("") == set()

    base = {"status": "Active", "isHiring": True, "team_size": 5, "launched_at": 1}
    companies = [
        {**base, "name": "Bengaluru", "website": "https://b.dev", "regions": ["India", "South Asia"]},
        {**base, "name": "Anywhere", "website": "https://a.dev", "regions": ["Remote", "Partly Remote"]},
        {**base, "name": "Hybrid", "website": "https://h.dev", "regions": ["Partly Remote"]},
        {**base, "name": "SF", "website": "https://s.dev", "regions": ["America / Canada"]},
        {**base, "name": "NoRegion", "website": "https://n.dev"},
    ]

    def names(regions):
        return sorted(c["name"] for c in select_companies(companies, 25, regions))

    assert names(parse_regions("India,Remote")) == ["Anywhere", "Bengaluru"]  # "Partly Remote" isn't "Remote"
    assert names(parse_regions("partly remote")) == ["Anywhere", "Hybrid"]
    assert names(set()) == names(None) == ["Anywhere", "Bengaluru", "Hybrid", "NoRegion", "SF"]


def test_yc_provider_filters_by_region_and_warns_on_unknown_names(caplog):
    from seedreach.sourcing.yc_directory import YCDirectoryProvider

    base = {"status": "Active", "isHiring": True, "team_size": 4}
    data = [
        {**base, "name": "Desi", "website": "https://desi.dev", "regions": ["India", "South Asia"]},
        {**base, "name": "Yank", "website": "https://yank.dev", "regions": ["United States of America"]},
    ]
    client = type("C", (), {"get": lambda self, url: _FakeResponse(data)})()
    with caplog.at_level("WARNING"):
        leads = YCDirectoryProvider(Settings(yc_regions="India, Indai"), client=client).fetch(5)
    assert [l.name_hint for l in leads] == ["Desi"]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == ["YC_REGIONS: no hiring YC company lists indai; check the spelling"]


def test_yc_provider_yields_leads_and_tolerates_outages():
    import httpx
    from seedreach.sourcing.yc_directory import YCDirectoryProvider

    data = [{"name": "Acme", "website": "https://acme.dev", "status": "Active", "isHiring": True,
             "team_size": 4, "batch": "Fall 2026", "one_liner": "Agents for X"}]
    client = type("C", (), {"get": lambda self, url: _FakeResponse(data)})()
    leads = YCDirectoryProvider(Settings(), client=client).fetch(5)
    assert [(l.url, l.source, l.name_hint) for l in leads] == [("https://acme.dev", "yc", "Acme")]
    assert "Fall 2026" in leads[0].context

    def boom(self, url):
        raise httpx.ConnectError("offline")
    down = type("C", (), {"get": boom})()
    assert YCDirectoryProvider(Settings(), client=down).fetch(5) == []


def test_launch_hn_uses_company_links_only():
    from seedreach.sourcing.launch_hn import LaunchHNProvider, parse_launch

    good = {"title": "Launch HN: Alter (YC S25) – Access control for agents", "url": "https://alterauth.com/"}
    lead = parse_launch(good)
    assert lead.url == "https://alterauth.com/" and lead.name_hint == "Alter" and lead.source == "launchhn"
    assert parse_launch({"title": "Launch HN: Repo (YC W24) – thing", "url": "https://github.com/x/y"}) is None
    assert parse_launch({"title": "Launch HN: Text (YC F26) – no link", "url": None}) is None

    pages = {0: {"hits": [good, good], "nbPages": 1}}
    client = type("C", (), {"get": lambda self, url, params: _FakeResponse(pages[params["page"]])})()
    assert [l.url for l in LaunchHNProvider(Settings(), client=client).fetch(10)] == ["https://alterauth.com/"]


def test_run_mixes_sources_and_skips_repeats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import seedreach.pipeline as pipeline
    from seedreach.sourcing.base import BaseSourcingProvider, Lead

    def source(name, urls):
        class P(BaseSourcingProvider):
            def iter_leads(self):
                return (Lead(url=u, source=name) for u in urls)
        P.name = name
        return P()

    providers = [source("yc", ["https://a.dev", "https://b.dev"]), source("hn", ["https://a.dev", "https://c.dev"])]
    monkeypatch.setattr(pipeline, "build_providers", lambda settings, src: providers)
    pipe = pipeline.Pipeline.__new__(pipeline.Pipeline)
    pipe.settings, pipe.db, pipe.dry_run = Settings(), Database(tmp_path / "t.db"), True
    processed = []
    pipe.process = lambda url, src, hint=None, force=False: processed.append((src, url)) or pipeline.Result(
        domain_of(url), "skipped", "x")

    pipe.run(limit=5)
    # turns alternate yc, hn, yc, hn; the second a.dev (from hn) is skipped as a repeat
    assert processed == [("yc", "https://a.dev"), ("yc", "https://b.dev"), ("hn", "https://c.dev")]



def test_region_preferences_parse_and_rank():
    from seedreach.sourcing.base import parse_preferences, region_rank

    prefer = parse_preferences(" India , Remote,,india")
    assert prefer == ("india", "remote")
    assert region_rank(["South Asia", "India"], prefer) == 0
    assert region_rank(["Remote", "India"], prefer) == 0  # the best match counts
    assert region_rank(["America / Canada", "Remote"], prefer) == 1
    assert region_rank(["Partly Remote"], prefer) == 2  # whole names only
    assert region_rank([], prefer) == 2
    assert region_rank(["India"], ()) == 0


def test_yc_prefer_regions_ranks_without_dropping():
    from seedreach.sourcing.yc_directory import YCDirectoryProvider

    base = {"status": "Active", "isHiring": True, "team_size": 5}
    data = [
        {**base, "name": "SF", "website": "https://s.dev", "regions": ["America / Canada"], "launched_at": 900},
        {**base, "name": "Anywhere", "website": "https://a.dev", "regions": ["Remote"], "launched_at": 500},
        {**base, "name": "Bengaluru", "website": "https://b.dev", "regions": ["India"], "launched_at": 100},
        {**base, "name": "Delhi", "website": "https://d.dev", "regions": ["India", "Remote"], "launched_at": 200},
    ]
    client = type("C", (), {"get": lambda self, url: _FakeResponse(data)})()
    leads = YCDirectoryProvider(Settings(prefer_regions="India,Remote"), client=client).fetch(10)
    # India first (newest first within it), then Remote, then the rest; nothing dropped
    assert [l.name_hint for l in leads] == ["Delhi", "Bengaluru", "Anywhere", "SF"]
    assert leads[0].regions == ("India", "Remote")
    # without a preference, the old order: remote-friendly first, then newest
    plain = YCDirectoryProvider(Settings(), client=client).fetch(10)
    assert [l.name_hint for l in plain] == ["Anywhere", "Delhi", "SF", "Bengaluru"]


def test_ranked_interleave_takes_preferred_leads_first_and_stays_lazy():
    from seedreach.pipeline import ranked_interleave
    from seedreach.sourcing.base import Lead, parse_preferences, region_rank

    def stream(name, regions_list):
        for i, regions in enumerate(regions_list):
            read.append(f"{name}{i}")
            yield Lead(url=f"https://{name}{i}.dev", source=name, regions=regions)

    read: list[str] = []
    prefer = parse_preferences("India,Remote")
    streams = [
        stream("yc", [("India",), ("India",), ("Remote",), ()]),
        stream("hn", [("Remote",), ("Remote",)]),
        stream("ph", [(), ()]),
    ]
    leads = ranked_interleave(streams, lambda lead: region_rank(lead.regions, prefer))
    first = next(leads)
    assert first.url == "https://yc0.dev"
    assert read == ["yc0", "hn0", "ph0"]  # one lead read ahead per source, no more
    order = [first.url] + [l.url for l in leads]
    assert [u.split("//")[1].split(".")[0] for u in order] == [
        "yc0", "yc1",           # India
        "hn0", "yc2", "hn1",    # Remote: sources take turns (yc just had two)
        "ph0", "yc3", "ph1",    # the rest
    ]


def test_run_ranks_sources_only_when_prefer_regions_is_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import seedreach.pipeline as pipeline
    from seedreach.sourcing.base import BaseSourcingProvider, Lead

    def source(name, leads):
        class P(BaseSourcingProvider):
            def iter_leads(self):
                return (Lead(url=u, source=name, regions=r) for u, r in leads)
        P.name = name
        return P()

    def run(settings):
        providers = [source("hn", [("https://h.dev", ("Remote",))]),
                     source("yc", [("https://i.dev", ("India",)), ("https://u.dev", ())])]
        monkeypatch.setattr(pipeline, "build_providers", lambda settings, src: providers)
        pipe = pipeline.Pipeline.__new__(pipeline.Pipeline)
        pipe.settings, pipe.db, pipe.dry_run = settings, Database(tmp_path / f"{id(settings)}.db"), True
        processed = []
        pipe.process = lambda url, src, hint=None, force=False: processed.append(url) or pipeline.Result(
            domain_of(url), "skipped", "x")
        pipe.run(limit=5)
        return processed

    assert run(Settings()) == ["https://h.dev", "https://i.dev", "https://u.dev"]
    assert run(Settings(prefer_regions="India,Remote")) == ["https://i.dev", "https://h.dev", "https://u.dev"]



def test_role_inboxes_are_never_used():
    from seedreach.enrichment.email_finder import EmailFinder, is_role_inbox

    for local in ("refunds", "loansupport", "customercare", "billing", "support", "help", "noreply",
                  "grievance.officer", "privacy-team", "sales", "partnerships", "partner", "investors",
                  "investor.relations", "ir", "recruiting", "hiring", "talent", "newsletter", "finance", "events"):
        assert is_role_inbox(local), local
    for local in ("aniket", "shashwat.s", "ada", "hello", "founders", "team", "irene", "talia", "irfan.k"):
        assert not is_role_inbox(local), local
    # xPay's and ClickPe's sites print only support addresses: neither is drafted to as a person
    personal, generic = EmailFinder._site_addresses(
        "xpaycheckout.com", ["refunds@xpaycheckout.com", "loansupport@xpaycheckout.com"])
    assert personal == [] and generic == []


def test_yc_founders_are_read_from_the_company_page():
    import html as html_mod
    import json as json_mod
    import httpx
    from seedreach.sourcing.yc_directory import yc_founders

    props = {"component": "CompanyShowPage", "props": {"company": {"founders": [
        {"full_name": "Rakshit Bansal", "title": "Founder"},
        {"full_name": "Aniket Gupta", "title": "Founder/CEO"}]}}}
    page = f'<div id="app" data-page="{html_mod.escape(json_mod.dumps(props))}"></div>'
    ok = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page)))
    assert yc_founders("https://www.ycombinator.com/companies/xpay", ok) == [
        ("Aniket Gupta", "Founder/CEO"), ("Rakshit Bansal", "Founder")]  # CEO first
    down = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    assert yc_founders("https://www.ycombinator.com/companies/xpay", down) == []
    junk = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html></html>")))
    assert yc_founders("https://www.ycombinator.com/companies/xpay", junk) == []


def test_yc_founder_turns_a_team_inbox_into_needs_contact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import seedreach.pipeline as pipeline
    from types import SimpleNamespace as NS
    from seedreach.enrichment.email_finder import EmailResult

    pipe = _traced_pipeline(tmp_path, "Shiplog builds changelogs.")  # the site names no founder
    real = pipe.extractor.extract
    pipe.extractor.extract = lambda page, hint: real(page, hint).model_copy(
        update={"founder_first_name": None, "founder_last_name": None})
    pipe.finder = NS(find=lambda *a: EmailResult("hello@useshiplog.com", "mailto", "generic"))
    from seedreach.sourcing.yc_directory import YCFounder
    monkeypatch.setattr(pipeline, "yc_founder_profiles",
                        lambda url, client: [YCFounder("Aniket Gupta", "Founder/CEO", "https://www.linkedin.com/in/aniket/")])
    pipe.founder_pages = {"useshiplog.com": "https://www.ycombinator.com/companies/shiplog"}
    r = pipe.process("https://useshiplog.com", "yc")
    assert r.outcome == "skipped" and r.founder == "Aniket Gupta"
    assert r.detail.startswith("needs contact: only a generic inbox (hello@useshiplog.com); reach Aniket Gupta")
    assert r.founder_linkedin == "https://www.linkedin.com/in/aniket/"
    (row,) = pipe.db.needs_contact()
    assert row["founder_linkedin"] == "https://www.linkedin.com/in/aniket/"

    pipe.founder_pages = {}  # not a YC lead: the team inbox is drafted as before ("Hi Shiplog team,")
    assert pipe.process("https://useshiplog2.com", "hn").outcome == "drafted"


def test_yc_founder_profiles_keep_only_linkedin_profiles():
    import html as html_mod
    import json as json_mod
    import httpx
    from seedreach.sourcing.yc_directory import YCFounder, linkedin_profile, yc_founder_profiles, yc_founders

    props = {"props": {"company": {"founders": [
        {"full_name": "Grace Hopper", "title": "Founder", "linkedin_url": "https://www.linkedin.com/company/shiplog"},
        {"full_name": "Ada Lovelace", "title": "Founder/CEO", "has_email": True,
         "linkedin_url": "http://in.linkedin.com/in/ada-lovelace?trk=yc"}]}}}
    page = f'<div data-page="{html_mod.escape(json_mod.dumps(props))}"></div>'
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page)))
    url = "https://www.ycombinator.com/companies/shiplog"
    assert yc_founder_profiles(url, client) == [
        YCFounder("Ada Lovelace", "Founder/CEO", "https://www.linkedin.com/in/ada-lovelace/"),  # one plain form
        YCFounder("Grace Hopper", "Founder", None)]  # a company page is not the founder
    assert yc_founders(url, client) == [("Ada Lovelace", "Founder/CEO"), ("Grace Hopper", "Founder")]  # unchanged
    for bad in (None, "", "https://evil.example/in/ada", "https://www.linkedin.com/search/results/people/?k=a"):
        assert linkedin_profile(bad) is None
    for odd in ({"props": None}, {"props": {"company": None}}, {"props": {"company": {"founders": None}}},
                {"props": {"company": {"founders": [None, "Ada", {"full_name": "Ada Lovelace"}]}}},
                {"props": {"company": []}}, {"props": []}):  # never raises, whatever shape YC sends
        body = f'<div data-page="{html_mod.escape(json_mod.dumps(odd))}"></div>'
        odd_client = httpx.Client(transport=httpx.MockTransport(lambda r, body=body: httpx.Response(200, text=body)))
        assert yc_founder_profiles(url, odd_client) in ([], [YCFounder("Ada Lovelace", "", None)])


def test_match_founder_needs_one_clear_match():
    from seedreach.sourcing.yc_directory import YCFounder, match_founder

    team = [YCFounder("Ada Lovelace", "CEO", "https://www.linkedin.com/in/ada/"),
            YCFounder("Ada Byron", "CTO", "https://www.linkedin.com/in/byron/"),
            YCFounder("Grace Hopper", "COO")]
    assert match_founder("ada lovelace", team) == team[0]
    assert match_founder("Grace", team) == team[2]
    assert match_founder("Ada", team) is None  # two Adas: a search beats a link to the wrong person
    assert match_founder("Alan Turing", team) is None and match_founder("", team) is None


def test_site_named_founder_gets_their_yc_linkedin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import seedreach.pipeline as pipeline
    from types import SimpleNamespace as NS
    from seedreach.enrichment.email_finder import EmailResult
    from seedreach.sourcing.yc_directory import YCFounder

    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")  # the site names Ada
    pipe.finder = NS(find=lambda *a: EmailResult("hello@useshiplog.com", "mailto", "generic"))  # needs contact
    monkeypatch.setattr(pipeline, "yc_founder_profiles", lambda url, client: [
        YCFounder("Grace Hopper", "CEO", "https://www.linkedin.com/in/grace/"),
        YCFounder("Ada Lovelace", "CTO", "https://www.linkedin.com/in/ada/")])
    pipe.founder_pages = {"useshiplog.com": "https://www.ycombinator.com/companies/shiplog"}
    r = pipe.process("https://useshiplog.com", "yc")
    assert r.outcome == "skipped" and r.founder == "Ada"  # the site's founder is kept, not YC's CEO
    assert r.founder_linkedin == "https://www.linkedin.com/in/ada/"
    (row,) = pipe.db.needs_contact()
    assert row["founder_linkedin"] == "https://www.linkedin.com/in/ada/"

    pipe.founder_pages = {}  # a `target --force` retry doesn't come through the YC source...
    again = pipe.process("https://useshiplog.com", "manual", force=True)
    assert again.founder_linkedin == "https://www.linkedin.com/in/ada/"  # ...and keeps the saved profile
    (row,) = pipe.db.needs_contact()
    assert row["founder_linkedin"] == "https://www.linkedin.com/in/ada/"
    pipe.db.save_founder_linkedin("useshiplog.com", "https://www.linkedin.com/in/someone-else/")
    assert pipe.db.founder_linkedin("useshiplog.com", "Grace") is None  # only for the same founder

    (tmp_path / "hn").mkdir()
    other = _traced_pipeline(tmp_path / "hn", "Shiplog was started by Ada.")
    drafted = other.process("https://useshiplog.com", "hn")
    assert drafted.outcome == "drafted" and drafted.founder_linkedin is None  # not a YC lead


def test_digest_and_cli_link_the_founder_profile_when_known(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from rich.console import Console
    from typer.testing import CliRunner

    import main
    from seedreach.digest import build_digest
    from seedreach.pipeline import Result

    profile = "https://www.linkedin.com/in/ada/"
    reach = Result("useshiplog.com", "skipped", "needs contact: guessed ada@useshiplog.com, not verified",
                   company="Shiplog", founder="Ada Lovelace", founder_linkedin=profile)
    assert f"Ada Lovelace, [LinkedIn profile]({profile})" in build_digest([reach])

    db = Database(tmp_path / "t.db")
    db.mark_skipped("useshiplog.com", "https://useshiplog.com", "yc", reach.detail,
                    company_name="Shiplog", founder_name="Ada Lovelace")
    db.save_founder_linkedin("useshiplog.com", profile)
    monkeypatch.setattr(main, "_db", lambda: db)
    monkeypatch.setattr(main, "console", Console(width=250, color_system=None))
    out = CliRunner().invoke(main.app, ["status"]).output
    assert profile in out and "search/results/people" not in out


# ---- CLI ---------------------------------------------------------------
def test_cli_starts_and_lists_commands():
    # Imported here so a broken main.py (e.g. a SyntaxError) fails this test by name.
    from typer.testing import CliRunner

    import main

    result = CliRunner().invoke(main.app, ["--help"])
    assert result.exit_code == 0, result.output
    for command in ("run", "target", "add-target", "status"):
        assert command in result.output


def test_add_target_csv_import_and_skips_bad_rows(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    import main

    db = Database(tmp_path / "test.db")
    monkeypatch.setattr(main, "_db", lambda: db)

    db.mark_drafted(
        "already.com", "https://already.com", "manual",
        company_name="Already", founder_name="Alice",
        founder_email="alice@already.com", email_source="test", draft_id="1",
    )

    csv_file = tmp_path / "companies.csv"
    # Encoded with BOM to verify utf-8-sig handling for Excel exports
    csv_content = (
        "company,url\n"
        "Shiplog,https://useshiplog.com\n"
        "Already Company,https://already.com\n"
        "Broken Company,not a valid url\n"
        "Empty URL,\n"
        "Duplicate Shiplog,https://useshiplog.com\n"
    )
    csv_file.write_bytes(csv_content.encode("utf-8-sig"))

    result = CliRunner().invoke(main.app, ["add-target", "--csv", str(csv_file)])
    assert result.exit_code == 0, result.output
    assert "queued  useshiplog.com" in result.output
    assert "already tracked  already.com (drafted)" in result.output
    assert "already tracked  useshiplog.com (queued)" in result.output
    assert "Row 4: Not a valid website URL" in result.output
    assert "Row 5: empty URL, skipping" in result.output
    assert "Done: 1 queued, 2 already tracked, 2 invalid." in result.output

    assert db.status_of("useshiplog.com") == "queued"
    assert db.status_of("already.com") == "drafted"


def test_add_target_csv_keeps_a_line_break_inside_a_cell(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    import main

    db = Database(tmp_path / "test.db")
    monkeypatch.setattr(main, "_db", lambda: db)
    csv_file = tmp_path / "notes.csv"
    # a "notes" cell with a line break in it, as a spreadsheet exports it (CRLF rows, quoted cell)
    csv_file.write_bytes(b'notes,url\r\n"first line\r\nsecond line",https://site1.com\r\nplain,https://site2.com\r\n')

    result = CliRunner().invoke(main.app, ["add-target", "--csv", str(csv_file)])
    assert result.exit_code == 0, result.output
    assert "Done: 2 queued, 0 already tracked, 0 invalid." in result.output
    assert db.status_of("site1.com") == "queued" and db.status_of("site2.com") == "queued"


def test_add_target_csv_website_column(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    import main

    db = Database(tmp_path / "test.db")
    monkeypatch.setattr(main, "_db", lambda: db)

    csv_file = tmp_path / "targets.csv"
    csv_file.write_text(
        "Name,Website\n"
        "Example,https://example.com\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(main.app, ["add-target", "--csv", str(csv_file)])
    assert result.exit_code == 0, result.output
    assert "queued  example.com" in result.output
    assert "Done: 1 queued, 0 already tracked, 0 invalid." in result.output
    assert db.status_of("example.com") == "queued"


def test_add_target_csv_errors_and_missing_args(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    import main

    db = Database(tmp_path / "test.db")
    monkeypatch.setattr(main, "_db", lambda: db)

    runner = CliRunner()

    # No arguments
    res_no_args = runner.invoke(main.app, ["add-target"])
    assert res_no_args.exit_code == 2
    assert "Provide at least one URL or specify a CSV file with --csv" in res_no_args.output

    # File not found
    res_missing = runner.invoke(main.app, ["add-target", "--csv", str(tmp_path / "missing.csv")])
    assert res_missing.exit_code == 1
    assert "File not found" in res_missing.output

    # Empty CSV
    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_text("", encoding="utf-8")
    res_empty = runner.invoke(main.app, ["add-target", "--csv", str(empty_csv)])
    assert res_empty.exit_code == 1
    assert "Empty CSV file" in res_empty.output

    # No url/website column
    no_col_csv = tmp_path / "no_col.csv"
    no_col_csv.write_text("name,notes\nAcme,test\n", encoding="utf-8")
    res_no_col = runner.invoke(main.app, ["add-target", "--csv", str(no_col_csv)])
    assert res_no_col.exit_code == 1
    assert "No 'url' or 'website' column found" in res_no_col.output


def test_add_target_cli_urls(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    import main

    db = Database(tmp_path / "test.db")
    monkeypatch.setattr(main, "_db", lambda: db)

    result = CliRunner().invoke(main.app, ["add-target", "https://site1.com", "not a url"])
    assert result.exit_code == 0, result.output
    assert "queued  site1.com" in result.output
    assert "Not a valid website URL" in result.output
    assert "Done: 1 queued, 0 already tracked, 1 invalid." in result.output
    assert db.status_of("site1.com") == "queued"


# ---- evals ---------------------------------------------------------------
def test_eval_snapshot_saves_pages_once_and_keeps_corrections(tmp_path: Path):
    from evals import snapshot as snap
    from seedreach.intelligence.scraper import ScrapedPage

    class FakeScraper:
        calls = 0

        def fetch(self, url):
            FakeScraper.calls += 1
            return ScrapedPage(url=url, domain=domain_of(url), text="Shiplog by Ada.", mailtos=["ada@useshiplog.com"])

    class FakeExtractor:
        def extract(self, page, hint):
            return _company("DevTools")

    companies = [{"url": "https://useshiplog.com", "source": "hacker_news", "case": "normal", "name_hint": "Shiplog"}]
    rows = snap.run(companies, FakeScraper(), FakeExtractor(), tmp_path, echo=None)
    assert rows[0]["company_name"] == "Shiplog" and rows[0]["founder_first_name"] == "Ada"
    assert rows[0]["emails_on_site"] == "ada@useshiplog.com" and rows[0]["checked"] == ""

    # a human corrects the row; a second run reuses the saved page and keeps the correction
    rows[0].update(core_domain="B2B SaaS", checked="yes")
    snap.write_csv(tmp_path / "labels.csv", rows)
    again = snap.run(companies, FakeScraper(), FakeExtractor(), tmp_path, echo=None)
    assert FakeScraper.calls == 1
    assert again[0]["core_domain"] == "B2B SaaS" and again[0]["checked"] == "yes"


def test_eval_snapshot_records_failures_and_retries_them(tmp_path: Path):
    from evals import snapshot as snap
    from seedreach.intelligence.extractor import ExtractionError
    from seedreach.intelligence.scraper import ScrapedPage

    class Scraper:
        def fetch(self, url):
            return ScrapedPage(url=url, domain=domain_of(url), text="Shiplog.")

    class FlakyExtractor:
        def __init__(self, fail):
            self.fail = fail

        def extract(self, page, hint):
            if self.fail:
                raise ExtractionError("Gemini API error: 503")
            return _company("DevTools")

    companies = [{"url": "https://useshiplog.com"}]
    first = snap.run(companies, Scraper(), FlakyExtractor(fail=True), tmp_path, echo=None)
    assert first[0]["company_name"] == "" and "503" in first[0]["notes"]
    second = snap.run(companies, Scraper(), FlakyExtractor(fail=False), tmp_path, echo=None)
    assert second[0]["company_name"] == "Shiplog" and second[0]["notes"] == ""


def test_eval_scoring_rules():
    from evals.run_evals import domain_ok, founder_outcome, hook_rule_problems, norm_name

    assert norm_name("Revieve Oy") == norm_name("revieve") and norm_name("Toolhouse AI") != norm_name("Toolhouse")
    assert domain_ok("DevTools|AI Agents", "AI Agents") and not domain_ok("Other", "B2B SaaS")
    assert founder_outcome(("", ""), (None, None)) == "correct"
    assert founder_outcome(("", ""), ("Quinn", "Slack")) == "invented"
    assert founder_outcome(("Derek", "Gregg"), ("Derek", None)) == "partial"
    assert founder_outcome(("René", "Fergen"), (None, None)) == "missed"
    assert founder_outcome(("Jacob", "Shen"), ("Kenny", "Stone")) == "wrong_person"
    assert founder_outcome(("Jacob", "Shen"), ("Kenny", "Stone"), "Kenny Stone") == "correct"
    assert founder_outcome(("Naftali", ""), ("Max", None), "Sam Bobb; Max") == "correct"
    assert hook_rule_problems("I noticed X. I was curious how Y.") == ["more than one sentence"]
    assert hook_rule_problems("I was curious how Shiplog v2.1 diffs notes.") == []


def test_eval_score_saved_counts_wrong_websites_as_unsendable(tmp_path: Path):
    import json

    from evals.run_evals import score_saved, summarize

    pred = _company("DevTools").model_dump()
    labels = [
        {"domain": "useshiplog.com", "right_website": "yes", "company_name": "Shiplog", "core_domain": "DevTools",
         "founder_first_name": "Ada", "founder_last_name": "", "hook_ok": "yes"},
        {"domain": "jobs.example", "right_website": "no", "company_name": "Shiplog", "core_domain": "DevTools",
         "founder_first_name": "", "founder_last_name": "", "hook_ok": "yes"},
    ]
    for label in labels:
        (tmp_path / f"{label['domain']}.json").write_text(json.dumps({"prediction": pred}), encoding="utf-8")
    summary = summarize(score_saved(labels, tmp_path))
    assert summary["company_name"] == 100.0 and summary["founder_correct"] == 100.0
    assert summary["wrong_website_rows"] == 1 and summary["sendable"] == 50.0


# ---- run traces -----------------------------------------------------------
def test_extractor_counts_tokens_across_retries():
    import json
    from types import SimpleNamespace as NS
    from seedreach.intelligence.extractor import Extractor

    usage = NS(prompt_token_count=1000, candidates_token_count=50, thoughts_token_count=None)
    replies = iter([NS(text="not json", usage_metadata=usage), NS(text=json.dumps(GOOD), usage_metadata=usage)])
    client = NS(models=NS(generate_content=lambda **kw: next(replies)))
    ex = Extractor(Settings(llm_provider="gemini"), client=client)
    ex.extract(_page())
    assert (ex.usage.calls, ex.usage.input_tokens, ex.usage.output_tokens) == (2, 2000, 100)


def _traced_pipeline(tmp_path: Path, founder_text: str):
    from types import SimpleNamespace as NS
    import seedreach.pipeline as pipeline
    from seedreach.enrichment.email_finder import EmailResult
    from seedreach.intelligence.extractor import Usage
    from seedreach.intelligence.scraper import ScrapedPage

    class FakeExtractor:
        model, usage = "fake-model", Usage()

        def extract(self, page, hint):
            self.usage = Usage(calls=1, input_tokens=900, output_tokens=40)
            return _company("DevTools")

        def ask(self, user, system, schema, tool):  # the separate subject prompt
            from seedreach.intelligence.subject import SubjectLine

            self.usage = Usage(calls=1, input_tokens=60, output_tokens=10)
            return SubjectLine(subject_line="Release notes across monorepo packages")

    pipe = pipeline.Pipeline.__new__(pipeline.Pipeline)
    pipe.settings, pipe.db, pipe.dry_run, pipe.include_large = Settings(), Database(tmp_path / "t.db"), False, False
    pipe.founder_pages, pipe.yc_client = {}, None
    pipe.run_id, pipe.traces, pipe.profile = "run-1", [], PROFILE
    pipe.scraper = NS(fetch=lambda url: ScrapedPage(
        url=url, domain="useshiplog.com", text=founder_text, pages=[url, url + "/about"], truncated=True))
    pipe.extractor = FakeExtractor()
    pipe.finder = NS(find=lambda *a: EmailResult("ada@useshiplog.com", "heuristic", "pattern from site"))
    pipe.gmail, pipe.can_read_mail = NS(create_draft=lambda *a: "draft-1"), False
    pipe.company_facts = NS(enabled=False, lookup=lambda domain: None)  # no Apollo key
    return pipe


# ---- research without drafting (the MCP server's path) -------------------
def test_find_returns_the_research_and_drafts_nothing(tmp_path: Path):
    import json as json_mod
    import seedreach.pipeline as pipeline

    pipe = _traced_pipeline(tmp_path, "Ada Lovelace founded Shiplog.")
    drafts: list = []
    pipe.gmail.create_draft = lambda *a: drafts.append(a) or "draft-1"
    found = pipe.find("https://useshiplog.com", "hn")
    assert isinstance(found, pipeline.Finding)
    assert (found.domain, found.founder, found.email.email) == ("useshiplog.com", "Ada", "ada@useshiplog.com")
    assert drafts == [] and pipe.db.status_of("useshiplog.com") is None  # not drafted, not marked
    assert pipe.traces[-1].outcome == "found"
    data = found.to_dict()
    json_mod.dumps(data)  # plain data, ready for a tool result
    assert data["company"] == found.company.company_name and data["email_confidence"] == "pattern from site"


def test_draft_turns_a_finding_into_the_same_draft_process_makes(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Ada Lovelace founded Shiplog.")
    via_process = pipe.process("https://useshiplog.com", "hn")
    (tmp_path / "b").mkdir()
    other = _traced_pipeline(tmp_path / "b", "Ada Lovelace founded Shiplog.")
    via_steps = other.draft(other.find("https://useshiplog.com", "hn"))
    assert via_steps.outcome == via_process.outcome == "drafted"
    assert (via_steps.detail, via_steps.to, via_steps.draft) == (via_process.detail, via_process.to, via_process.draft)
    assert other.db.status_of("useshiplog.com") == "drafted"


def test_a_research_only_pipeline_refuses_to_draft(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Ada Lovelace founded Shiplog.")
    pipe.drafting = False
    found = pipe.find("https://useshiplog.com", "hn")
    with pytest.raises(RuntimeError, match="drafting=False"):
        pipe.draft(found)


def test_find_leads_stops_at_the_limit_and_skips_what_the_caller_knows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace as NS
    import seedreach.pipeline as pipeline
    from seedreach.enrichment.email_finder import EmailResult
    from seedreach.sourcing.base import Lead

    urls = ["https://one.dev", "https://two.dev", "https://three.dev", "https://four.dev"]
    source = NS(iter_leads=lambda: iter(Lead(u, "hn") for u in urls))
    monkeypatch.setattr(pipeline, "build_providers", lambda settings, names: [source])
    pipe = _traced_pipeline(tmp_path, "Ada Lovelace founded it.")
    pipe.scraper = NS(fetch=_lead_page)
    pipe.finder = NS(find=lambda domain, *a: EmailResult(f"ada@{domain}", "heuristic", "pattern from site"))
    found = pipe.find_leads(2, known=lambda domain: domain == "one.dev")
    assert [f.domain for f in found] == ["two.dev", "three.dev"]
    assert all(isinstance(f, pipeline.Finding) for f in found)
    assert pipe.db.status_of("two.dev") is None  # found, not drafted


def test_find_leads_returns_each_company_and_each_address_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace as NS
    import seedreach.pipeline as pipeline
    from seedreach.enrichment.email_finder import EmailResult
    from seedreach.sourcing.base import Lead

    urls = ["https://queued.dev", "https://two.dev", "https://three.dev"]  # queued.dev is also queued
    source = NS(iter_leads=lambda: iter(Lead(u, "hn") for u in urls))
    monkeypatch.setattr(pipeline, "build_providers", lambda settings, names: [source])
    pipe = _traced_pipeline(tmp_path, "Ada Lovelace founded it.")
    pipe.scraper = NS(fetch=_lead_page)
    pipe.db.queue("queued.dev", "https://queued.dev", "manual")
    same = {"queued.dev": "ada@queued.dev", "two.dev": "team@shared.dev", "three.dev": "team@shared.dev"}
    pipe.finder = NS(find=lambda domain, *a: EmailResult(same[domain], "heuristic", "pattern from site"))
    found = pipe.find_leads(5)
    assert [f.domain for f in found] == ["queued.dev", "two.dev"]  # queued once; three.dev shares two.dev's address


def test_find_leads_reaches_newer_queued_targets_past_known_ones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace as NS
    import seedreach.pipeline as pipeline
    from seedreach.enrichment.email_finder import EmailResult

    monkeypatch.setattr(pipeline, "build_providers", lambda settings, names: [])
    pipe = _traced_pipeline(tmp_path, "Ada Lovelace founded it.")
    pipe.scraper = NS(fetch=_lead_page)
    pipe.finder = NS(find=lambda domain, *a: EmailResult(f"ada@{domain}", "heuristic", "pattern from site"))
    for i in range(5):  # oldest first; the first four are already with the caller
        pipe.db.queue(f"q{i}.dev", f"https://q{i}.dev", "manual")
    found = pipe.find_leads(1, known=lambda domain: domain != "q4.dev")
    assert [f.domain for f in found] == ["q4.dev"]


def test_draft_checks_never_twice_again(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Ada Lovelace founded Shiplog.")
    found = pipe.find("https://useshiplog.com", "hn")
    assert pipe.draft(found).outcome == "drafted"
    assert pipe.draft(found).outcome == "duplicate"  # same company again: no second Gmail draft
    other = pipe.find("https://useshiplog.com", "hn", force=True)
    assert other.outcome == "duplicate"  # research also refuses it now


def test_a_research_only_pipeline_never_touches_the_mailbox(tmp_path: Path):
    from types import SimpleNamespace as NS

    pipe = _traced_pipeline(tmp_path, "Ada Lovelace founded Shiplog.")
    pipe.drafting = False
    pipe.settings = Settings(track_mailbox=True, job_alerts=True)
    pipe.can_read_mail = True
    pipe.gmail = NS()  # any Gmail call would fail with AttributeError
    assert pipe.track() == [] and pipe.follow_up() == [] and pipe.job_alerts() == []


def _lead_page(url: str):
    from seedreach.intelligence.scraper import ScrapedPage
    from seedreach.utils import domain_of

    return ScrapedPage(url=url, domain=domain_of(url), text="Ada Lovelace founded it.", pages=[url], truncated=False)



def test_scraper_turns_a_redirect_to_a_bad_host_into_a_scrape_error():
    import httpx

    from seedreach.intelligence.scraper import ScrapeError, Scraper

    def handler(request):
        if request.url.host == "acme.com":
            return httpx.Response(302, headers={"location": "http://intranet/"})
        return httpx.Response(200, html="<html><body>internal page</body></html>")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    with pytest.raises(ScrapeError, match="intranet"):
        Scraper(Settings(), client=client).fetch("https://acme.com")


def test_one_unexpected_error_does_not_stop_the_run(tmp_path: Path):
    from seedreach.intelligence.scraper import ScrapedPage

    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")

    def fetch(url):
        if "broken" in url:
            raise RuntimeError("boom")
        return ScrapedPage(url=url, domain="useshiplog.com", text="Shiplog was started by Ada.", pages=[url])

    pipe.scraper.fetch = fetch
    pipe.db.queue("broken.dev", "https://broken.dev", "manual")
    pipe.db.queue("useshiplog.com", "https://useshiplog.com", "manual")
    results = pipe.run(limit=1, source="all")

    assert [(r.domain, r.outcome) for r in results] == [("broken.dev", "error"), ("useshiplog.com", "drafted")]
    assert "RuntimeError: boom" in results[0].detail
    assert any(e["level"] == "ERROR" and e["domain"] == "broken.dev" for e in pipe.db.recent_events(5))
    assert pipe.db.status_of("broken.dev") == "queued"  # an error is retried next run, never skipped

def test_pipeline_records_a_trace_per_company(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")  # first name only on the page
    assert pipe.process("https://useshiplog.com", "hn").outcome == "drafted"
    assert pipe.process("https://useshiplog.com", "hn").outcome == "duplicate"  # no second trace

    (t,) = pipe.traces
    assert (t.domain, t.outcome, t.pages, t.truncated, t.llm_calls, t.input_tokens) == (
        "useshiplog.com", "drafted", 2, True, 2, 960)  # extraction + the separate subject call
    assert t.founder_in_text is True and t.email_source == "heuristic (pattern from site)"
    assert set(t.ms) == {"scrape", "extract", "email", "subject", "draft"}

    (run,) = pipe.db.recent_runs()
    assert (run["companies"], run["drafted"], run["input_tokens"], run["truncated"]) == (1, 1, 960, 1)  # + subject call


def test_trace_flags_a_founder_the_page_never_names(tmp_path: Path):
    from seedreach.trace import name_in_text

    pipe = _traced_pipeline(tmp_path, "Changelogs for monorepos.")
    pipe.process("https://useshiplog.com", "hn")
    assert pipe.traces[0].founder_in_text is False
    assert pipe.db.recent_runs()[0]["founder_not_in_text"] == 1
    assert name_in_text("Ada", "Lovelace", "by ada lovelace,") and name_in_text(None, None, "x") is None
    assert not name_in_text("Ada", None, "Adam built it")


def test_dry_run_traces_stay_in_memory(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Ada")
    pipe.dry_run = True
    pipe.process("https://useshiplog.com", "hn")
    assert len(pipe.traces) == 1 and pipe.db.recent_runs() == []


# ---- reaching real people (v0.3.1) ------------------------------------------
def test_display_name_drops_legal_endings():
    from seedreach.utils import display_name

    assert display_name("Vernius Systems, Inc.") == "Vernius Systems"
    assert display_name("Revieve Oy") == "Revieve"
    assert display_name("Acme Pvt. Ltd.") == "Acme"
    assert display_name("Coverage Cat") == "Coverage Cat" and display_name("Inc") == "Inc"
    assert "Vernius Systems team" in generate_email(_company("Other", company_name="Vernius Systems, Inc.",
                                                            founder_first_name=None), PROFILE).body


def test_a_founder_who_opted_out_of_a_finder_is_skipped_and_not_listed(tmp_path: Path):
    from types import SimpleNamespace as NS

    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")
    pipe.finder = NS(find=lambda *a: None, opted_out={"useshiplog.com"})
    r = pipe.process("https://useshiplog.com", "hn")
    assert r.outcome == "skipped" and "asked an email-finder service not to process their data" in r.detail
    assert pipe.db.needs_contact() == []  # not offered as someone to reach another way
    assert r.linkedin is None and pipe.db.linkedin_texts() == []  # and no LinkedIn note for them
    # a note saved on an earlier run is cleared when the opt-out is seen on a retry
    pipe.db.save_linkedin("useshiplog.com", "Hi Ada", "Thanks for connecting")
    assert pipe.db.linkedin_texts()
    pipe.process("https://useshiplog.com", "hn", force=True)
    assert pipe.db.linkedin_texts() == []


def test_guessed_address_is_not_drafted_unless_allowed(tmp_path: Path):
    from types import SimpleNamespace as NS
    from seedreach.enrichment.email_finder import EmailResult

    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")
    pipe.finder = NS(find=lambda *a: EmailResult("ada@useshiplog.com", "heuristic", "guess"))
    r = pipe.process("https://useshiplog.com", "hn")
    assert r.outcome == "skipped" and r.detail.startswith("needs contact: guessed ada@useshiplog.com")
    (row,) = pipe.db.needs_contact()
    assert row["domain"] == "useshiplog.com" and row["founder_name"] == "Ada"

    (tmp_path / "allowed").mkdir()
    pipe = _traced_pipeline(tmp_path / "allowed", "Shiplog was started by Ada.")
    pipe.settings = Settings(allow_guessed_emails=True)
    pipe.finder = NS(find=lambda *a: EmailResult("ada@useshiplog.com", "heuristic", "guess"))
    assert pipe.process("https://useshiplog.com", "hn").outcome == "drafted"


def test_pattern_address_is_drafted_unless_switched_off(tmp_path: Path):
    from types import SimpleNamespace as NS
    from seedreach.enrichment.email_finder import EmailResult
    from seedreach.pipeline import Result

    def pipeline(name: str, settings: Settings, confidence: str = "pattern from site", source: str = "heuristic"):
        (tmp_path / name).mkdir()
        pipe = _traced_pipeline(tmp_path / name, "Shiplog was started by Ada.")
        pipe.settings = settings
        pipe.finder = NS(find=lambda *a: EmailResult("ada@useshiplog.com", source, confidence))
        return pipe

    off = Settings(draft_pattern_emails=False)
    assert pipeline("default", Settings()).process("https://useshiplog.com", "hn").outcome == "drafted"

    pipe = pipeline("off", off)
    r = pipe.process("https://useshiplog.com", "hn")
    assert r.outcome == "skipped" and r.draft is None
    assert r.detail == "needs contact: guessed ada@useshiplog.com from the site's address format, not verified"
    assert pipe.db.stats()["drafted"] == 0
    (row,) = pipe.db.needs_contact()  # listed for LinkedIn instead, with the note ready to paste
    assert (row["domain"], row["founder_name"]) == ("useshiplog.com", "Ada")
    (saved,) = pipe.db.linkedin_texts("useshiplog.com")
    assert r.linkedin and saved["linkedin_note"] == r.linkedin.note

    # research-only callers get the same answer
    assert isinstance(pipeline("find", off).find("https://useshiplog.com", "hn"), Result)
    # allowing bare guesses doesn't allow these: the two settings are separate
    both = Settings(draft_pattern_emails=False, allow_guessed_emails=True)
    assert pipeline("both", both).process("https://useshiplog.com", "hn").outcome == "skipped"
    # only this kind of address is affected
    assert pipeline("on-site", off, "on site", "mailto").process("https://useshiplog.com", "hn").outcome == "drafted"
    assert pipeline("verified", off, "verified", "hunter").process("https://useshiplog.com", "hn").outcome == "drafted"


def test_founder_not_on_the_page_is_not_used(tmp_path: Path):
    seen = {}
    pipe = _traced_pipeline(tmp_path, "Changelogs for monorepos.")  # the page never names Ada
    real_find = pipe.finder.find
    pipe.finder.find = lambda domain, company, first, last, mailtos: seen.update(first=first) or real_find()
    r = pipe.process("https://useshiplog.com", "hn")
    assert seen["first"] is None and r.draft.body.startswith("Hi Shiplog team,")


def test_non_company_pages_are_skipped(tmp_path: Path):
    from seedreach.utils import non_company_kind

    assert non_company_kind("axmed.teamtailor.com") == "job_board" and non_company_kind("jobs.acme.com") == "job_board"
    assert non_company_kind("techcrunch.com") == "news" and non_company_kind("github.com") == "other"
    assert non_company_kind("useshiplog.com") is None and non_company_kind("teamtailor.com.evil.dev") is None
    assert parse_job_comment("Acme | Python | Remote <a href='https://techcrunch.com/acme-raises'>x</a>") is None

    pipe = _traced_pipeline(tmp_path, "Ada")
    fetched = []
    pipe.scraper.fetch = lambda url: fetched.append(url)
    r = pipe.process("https://axmed.teamtailor.com/jobs/1-ai-engineer", "hn")
    assert r.outcome == "skipped" and "job-board page" in r.detail and fetched == []  # no scrape, no LLM


def test_model_flagged_article_is_skipped(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Ada")
    real = pipe.extractor.extract
    pipe.extractor.extract = lambda page, hint: real(page, hint).model_copy(update={"page_type": "news"})
    r = pipe.process("https://some-blog.dev/acme-raises", "hn")
    assert r.outcome == "skipped" and "a news article about Shiplog" in r.detail


def test_model_flagged_growth_large_company_is_skipped(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Ada")
    real = pipe.extractor.extract
    pipe.extractor.extract = lambda page, hint: real(page, hint).model_copy(update={"stage": "growth/large"})
    r = pipe.process("https://useshiplog.com", "hn")
    assert r.outcome == "skipped" and "is growth/large stage" in r.detail


def test_early_and_unknown_stages_are_not_skipped(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")
    real = pipe.extractor.extract
    from types import SimpleNamespace as NS
    from seedreach.enrichment.email_finder import EmailResult

    for i, stage in enumerate(("unknown", "pre-seed/seed", "early")):
        pipe.extractor.extract = lambda page, hint, s=stage: real(page, hint).model_copy(update={"stage": s})
        pipe.finder = NS(find=lambda *a, idx=i: EmailResult(f"founder{idx}@example.com", "heuristic", "pattern from site"))
        r = pipe.process(f"https://stage-test-{i}.dev", "hn")
        assert r.outcome == "drafted"


def test_include_large_flag_allows_growth_large_company(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")
    pipe.include_large = True
    real = pipe.extractor.extract
    pipe.extractor.extract = lambda page, hint: real(page, hint).model_copy(update={"stage": "growth/large"})
    r = pipe.process("https://useshiplog.com", "hn")
    assert r.outcome == "drafted"


def test_non_software_companies_are_skipped_before_any_lookup(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Ada")
    real = pipe.extractor.extract
    looked_up = []
    from seedreach.enrichment.email_finder import EmailResult
    pipe.finder.find = lambda *a: looked_up.append(a) or EmailResult("ada@useshiplog.com", "heuristic", "pattern from site")
    pipe.extractor.extract = lambda page, hint: real(page, hint).model_copy(
        update={"business_type": "services", "core_domain": "Other",
                "one_line_summary": "Mobile MRI scans for clinics."})
    r = pipe.process("https://useshiplog.com", "hn")
    assert r.outcome == "skipped" and looked_up == []
    assert r.detail.startswith("not a software company: sells a service (Mobile MRI scans for clinics.)")

    pipe.settings = Settings(skip_non_software=False)  # opted out: drafted as before
    assert pipe.process("https://useshiplog2.com", "hn").outcome == "drafted" and len(looked_up) == 1


def test_a_device_in_a_software_domain_is_kept():
    from seedreach.intelligence.extractor import clearly_not_software

    # rhem.ai, an AI wellness device: the model sometimes says "hardware" but files it under AI Agents
    assert not clearly_not_software(_company("AI Agents", business_type="hardware"))
    assert clearly_not_software(_company("Other", business_type="hardware"))  # e.g. a reactor maker
    assert not clearly_not_software(_company("Other"))  # software, just not in a listed domain


def test_profile_keywords_pick_the_paragraph_whatever_the_model_says(tmp_path: Path):
    cricket = _company("Other", one_line_summary="Live cricket scoring for local clubs.")
    assert "ExampleScore" in generate_email(cricket, PROFILE).body  # "cricket" is a Sports keyword
    assert "ExampleScore" in generate_email(_company("B2B SaaS", one_line_summary="Sports analytics."), PROFILE).body
    # whole words only: "transport" is not "sport"; and no keyword means the model's domain decides
    assert "ExampleCRM" in generate_email(_company("Other", one_line_summary="Transport routing."), PROFILE).body
    assert "ExampleScan" in generate_email(_company("DevTools"), PROFILE).body
    assert "ExampleCRM" in generate_email(cricket, dataclasses.replace(PROFILE, keywords={})).body

    bad = json.loads((EXAMPLE_PROFILE).read_text("utf-8"))
    bad["keywords"] = {"Chess": ["chess"]}  # no "Chess" entry under projects
    (tmp_path / "p.json").write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ProfileError, match="keywords"):
        load_profile(tmp_path / "p.json")


def test_a_keyword_topic_is_kept_even_when_it_is_hardware(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")
    real = pipe.extractor.extract
    pipe.extractor.extract = lambda page, hint: real(page, hint).model_copy(
        update={"business_type": "hardware", "core_domain": "Other",
                "one_line_summary": "A cricket bat sensor with a coaching app."})
    assert pipe.process("https://useshiplog.com", "hn").outcome == "drafted"


def test_business_type_defaults_to_software():
    # an answer without the field (an older model reply, or one that leaves it out) is kept, never skipped
    assert _company("DevTools").business_type == "software"
    assert CompanyProfile(**{**_company("DevTools").model_dump(exclude={"business_type"})}).business_type == "software"
    assert "business_type" in CompanyProfile.model_json_schema()["properties"]
    with pytest.raises(Exception):
        _company("DevTools", business_type="biotech")


def test_eval_reports_software_startups_the_model_would_skip():
    from evals.run_evals import score_row, summarize

    def row(domain, label_type, pred_type, pred_domain="Other"):
        label = {"domain": domain, "company_name": "Shiplog", "core_domain": "DevTools",
                 "founder_first_name": "Ada", "founder_last_name": "", "business_type": label_type}
        pred = {**_company("DevTools").model_dump(), "business_type": pred_type, "core_domain": pred_domain}
        return score_row(label, pred, None)

    summary = summarize([row("a.dev", "", "software"), row("b.dev", "software", "hardware"),
                         row("rhem.ai", "software", "hardware", "AI Agents"),  # kept: a software domain
                         row("rinse.com", "services", "services"), row("oklo.com", "hardware", "software")])
    assert summary["software_skipped"] == ["b.dev"]
    assert summary["non_software_caught"] == "1 of 2"


def test_eval_reports_the_mean_and_range_across_runs():
    from evals.run_evals import spread

    runs = [{"sendable": 70.0, "founder_correct": 92.6, "founder_outcomes": {"invented": 1}, "core_domain": 88.9},
            {"sendable": 53.3, "founder_correct": 88.9, "founder_outcomes": {}, "core_domain": 81.5}]
    text = spread(runs)
    assert "Across 2 runs" in text
    assert "mean 61.6%   range 53.3-70%" in text  # ready to send
    assert "mean 0.5   range 0-1" in text  # invented founders, as a count


def test_eval_reports_startups_the_model_would_skip_as_large():
    from evals.run_evals import score_row, summarize

    def row(domain, large, stage):
        label = {"domain": domain, "company_name": "Shiplog", "core_domain": "DevTools",
                 "founder_first_name": "Ada", "founder_last_name": "", "large": large}
        return score_row(label, {**_company("DevTools").model_dump(), "stage": stage}, None)

    summary = summarize([row("tiny.dev", "", "growth/large"), row("big.com", "yes", "growth/large"),
                         row("huge.com", "yes", "unknown"), row("seed.dev", "no", "early")])
    assert summary["startups_skipped_as_large"] == ["tiny.dev"]
    assert summary["large_caught"] == "1 of 2"
    # answers without a stage (main today) score as "nothing skipped"
    assert summarize([row("x.dev", "", None)])["startups_skipped_as_large"] == []


def test_eval_scores_wrong_website_catches():
    from evals.run_evals import score_row, summarize

    label = {"domain": "jobs.example", "right_website": "no", "company_name": "Shiplog", "core_domain": "DevTools",
             "founder_first_name": "", "founder_last_name": ""}
    caught = score_row(label, {**_company("DevTools").model_dump(), "page_type": "job_board"}, None)
    missed = score_row(label, _company("DevTools").model_dump(), None)
    assert summarize([caught, missed])["wrong_website_caught"] == 50.0


# ---- job boards in the draft (#13) -----------------------------------------
def test_draft_names_the_role_before_the_ask_and_stays_short():
    from seedreach.outreach.generator import _ask

    ask = _ask(PROFILE, "Shiplog")
    body = generate_email(_company("DevTools"), PROFILE, role="Software Engineering Intern, Backend").body
    assert f"I saw your Software Engineering Intern, Backend opening. {ask}" in body
    assert len(body.split()) <= 140
    assert "opening" not in generate_email(_company("DevTools"), PROFILE).body  # no role, no mention
    long = generate_email(_company("DevTools"), LONG, role="AI Intern").body
    assert "I saw your AI Intern opening. I'm " in long
    messy = generate_email(_company("DevTools"), PROFILE, role="  **ML**   Intern\n(Remote) ").body
    assert "I saw your ML Intern (Remote) opening." in messy  # still plain text


def test_pipeline_names_an_open_role_from_the_job_board(tmp_path: Path):
    from types import SimpleNamespace as NS
    from seedreach.enrichment.job_boards import Board, BoardCheck, Role
    from seedreach.intelligence.scraper import ScrapedPage

    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")
    pipe.scraper = NS(fetch=lambda url: ScrapedPage(
        url=url, domain="useshiplog.com", text="Shiplog was started by Ada.", pages=[url],
        job_boards=[Board("ashby", "shiplog")]))
    seen = []

    def check(boards):
        seen.append(boards)
        return BoardCheck(roles=[Role("Finance Intern", "u1", "ashby:shiplog"),
                                 Role("Backend Engineering Intern", "u2", "ashby:shiplog")])
    pipe.boards = NS(check=check)

    result = pipe.process("https://useshiplog.com", "hn")
    assert result.outcome == "drafted" and result.detail.endswith("; role: Backend Engineering Intern")
    assert "I saw your Backend Engineering Intern opening." in result.draft.body
    assert seen == [[Board("ashby", "shiplog")]] and "jobs" in pipe.traces[0].ms

    (tmp_path / "off").mkdir()
    off = _traced_pipeline(tmp_path / "off", "Shiplog was started by Ada.")
    off.scraper, off.boards = pipe.scraper, pipe.boards
    off.settings = Settings(check_job_boards=False)  # switched off: the board isn't read
    assert "opening" not in off.process("https://useshiplog.com", "hn").draft.body and len(seen) == 1


# ---- generic inboxes -------------------------------------------------------
def _inbox_pipeline(tmp_path: Path, name: str, page_text: str, address: str, mode: str = "no_founder"):
    from types import SimpleNamespace as NS
    from seedreach.enrichment.email_finder import EmailResult

    (tmp_path / name).mkdir()
    pipe = _traced_pipeline(tmp_path / name, page_text)
    pipe.settings = Settings(generic_inbox=mode)
    pipe.finder = NS(find=lambda *a: EmailResult(address, "mailto", "generic"))
    return pipe


def test_generic_inbox_with_a_named_founder_goes_to_needs_contact(tmp_path: Path):
    named = "Shiplog was started by Ada."  # the founder is on the page, so the greeting would be "Hi Ada,"
    pipe = _inbox_pipeline(tmp_path, "named", named, "hello@useshiplog.com")
    r = pipe.process("https://useshiplog.com", "hn")
    assert r.outcome == "skipped" and r.detail == (
        "needs contact: only a generic inbox (hello@useshiplog.com); reach Ada directly")
    (row,) = pipe.db.needs_contact()
    assert (row["domain"], row["founder_name"]) == ("useshiplog.com", "Ada")

    # founders@ reaches the founders, so it's still drafted
    assert _inbox_pipeline(tmp_path, "f", named, "founders@useshiplog.com").process(
        "https://useshiplog.com", "hn").outcome == "drafted"
    # "always" restores the old behaviour
    assert _inbox_pipeline(tmp_path, "a", named, "hello@useshiplog.com", "always").process(
        "https://useshiplog.com", "hn").outcome == "drafted"


def test_generic_inbox_without_a_named_founder(tmp_path: Path):
    unnamed = "Changelogs for monorepos."  # no founder on the page: "Hi Shiplog team,"
    drafted = _inbox_pipeline(tmp_path, "d", unnamed, "hello@useshiplog.com").process("https://useshiplog.com", "hn")
    assert drafted.outcome == "drafted" and drafted.draft.body.startswith("Hi Shiplog team,")
    never = _inbox_pipeline(tmp_path, "n", unnamed, "hello@useshiplog.com", "never")
    r = never.process("https://useshiplog.com", "hn")
    assert r.outcome == "skipped" and r.detail == "needs contact: only a generic inbox (hello@useshiplog.com)"


def test_founder_linkedin_is_dropped_when_the_founder_changes(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.mark_skipped("useshiplog.com", "https://useshiplog.com", "yc", "needs contact: x", founder_name="Ada")
    db.save_founder_linkedin("useshiplog.com", "https://www.linkedin.com/in/ada/")
    db.mark_skipped("useshiplog.com", "https://useshiplog.com", "yc", "needs contact: y", founder_name="Ada")
    assert db.founder_linkedin("useshiplog.com", "Ada") == "https://www.linkedin.com/in/ada/"  # same founder: kept
    db.mark_skipped("useshiplog.com", "https://useshiplog.com", "yc", "email taken", founder_name="Grace")
    assert db.founder_linkedin("useshiplog.com", "Grace") is None  # never Ada's profile under Grace's name
    db.mark_skipped("useshiplog.com", "https://useshiplog.com", "yc", "needs contact: z", founder_name="Ada")
    assert db.founder_linkedin("useshiplog.com", "Ada") is None  # and gone for good, not hidden


def test_founder_linkedin_link_prefers_the_profile():
    from seedreach.utils import founder_linkedin_link

    assert founder_linkedin_link("https://www.linkedin.com/in/ada/", "Ada") == "https://www.linkedin.com/in/ada/"
    assert founder_linkedin_link(None, "Ada", "Shiplog") == (
        "https://www.linkedin.com/search/results/people/?keywords=Ada+Shiplog")


def test_linkedin_people_search_link():
    from seedreach.utils import linkedin_people_search

    assert linkedin_people_search("Ada Lovelace", "Shiplog, Inc.") == (
        "https://www.linkedin.com/search/results/people/?keywords=Ada+Lovelace+Shiplog")
    assert linkedin_people_search("Ada") == "https://www.linkedin.com/search/results/people/?keywords=Ada"


# ---- company size from Apollo ---------------------------------------------
def _apollo_client(handler):
    import httpx
    from seedreach.enrichment.company_facts import CompanyFactsClient

    return CompanyFactsClient("test-key", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_company_facts_reads_apollo_and_turns_off_when_refused(caplog):
    import httpx

    # trimmed from real Apollo responses (2026-11-13): a 7-person seed startup and a large company
    orgs = {
        "context.dev": {"organization": {"estimated_num_employees": 7, "latest_funding_stage": "Seed",
                                         "total_funding_printed": "9.1M", "founded_year": 2025}},
        "stripe.com": {"organization": {"estimated_num_employees": 9400,
                                        "latest_funding_stage": "Venture (Round not Specified)"}},
        "lim.run": {"organization": {}},  # Apollo knows nothing
    }
    client = _apollo_client(lambda r: httpx.Response(200, json=orgs[r.url.params["domain"]]))
    seed = client.lookup("context.dev")
    assert (seed.employees, seed.funding_stage, seed.summary()) == (7, "Seed", "Seed, ~7 people")
    assert client.lookup("stripe.com").employees == 9400
    assert client.lookup("lim.run") is None

    calls = []

    def refuse(request):
        calls.append(request)
        return httpx.Response(403, json={"error": "not included in your Free plan", "error_code": "API_INACCESSIBLE"})
    blocked = _apollo_client(refuse)
    with caplog.at_level("WARNING"):
        assert blocked.lookup("a.dev") is None and blocked.lookup("b.dev") is None
    assert len(calls) == 1 and not blocked.enabled  # asked once, then stopped for the run
    assert sum("Apollo company lookups are off" in m for m in caplog.messages) == 1


def test_pipeline_skips_companies_apollo_says_are_too_big(tmp_path: Path):
    from types import SimpleNamespace as NS
    from seedreach.enrichment.company_facts import CompanyFacts

    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")
    sizes = {"useshiplog.com": CompanyFacts(employees=7, funding_stage="Seed"),
             "stripe.com": CompanyFacts(employees=9400)}
    pipe.company_facts = NS(enabled=True, lookup=lambda domain: sizes.get(domain))
    scraped = []
    real_fetch = pipe.scraper.fetch
    pipe.scraper = NS(fetch=lambda url: scraped.append(url) or real_fetch(url))

    big = pipe.process("https://stripe.com", "hn")
    assert big.outcome == "skipped" and big.detail == "too big: ~9400 employees (Apollo), over MAX_EMPLOYEES=100"
    assert scraped == []  # skipped before scraping: no page fetched, no LLM call

    small = pipe.process("https://useshiplog.com", "hn")
    assert small.outcome == "drafted" and small.detail.endswith("; Seed, ~7 people")
    assert "size" in pipe.traces[-1].ms

    (tmp_path / "off").mkdir()
    off = _traced_pipeline(tmp_path / "off", "Shiplog was started by Ada.")
    off.company_facts = NS(enabled=True, lookup=lambda domain: sizes.get(domain))
    off.settings = Settings(max_employees=0)  # check turned off: even a big company goes ahead
    assert off.process("https://stripe.com", "hn").outcome != "skipped"


def test_apollo_email_lookup_stops_after_the_plan_refuses_it(caplog, monkeypatch: pytest.MonkeyPatch):
    import httpx

    calls = []

    def refuse(request):
        calls.append(request)
        return httpx.Response(403, json={"error": "The api/v1/people/match API is not included in your Free plan"})
    monkeypatch.setattr(email_finder, "has_mx", lambda d: True)
    finder = EmailFinder(Settings(apollo_api_key="test-key"), client=httpx.Client(transport=httpx.MockTransport(refuse)))
    with caplog.at_level("WARNING"):
        first = finder.find("x.com", "X", "Ada", "Lovelace", ["ada@x.com"])
        finder.find("y.com", "Y", "Bob", None, ["bob@y.com"])
    assert first.email == "ada@x.com" and first.confidence == "on site"  # falls back to the site
    assert len(calls) == 1 and not finder.apollo_enabled
    assert sum("Apollo email lookups are off" in m for m in caplog.messages) == 1


# ---- run digest (phone summary) --------------------------------------------
def test_digest_lists_roles_founders_and_drafts_without_email_addresses():
    from seedreach.digest import build_digest
    from seedreach.pipeline import Result

    results = [
        Result("ramp.com", "drafted", "mailto: on site; role: SWE Intern", to="ada@ramp.com", company="Ramp",
               role="Software Engineering Intern, Backend", apply_url="https://jobs.ashbyhq.com/ramp/1",
               size="Seed, ~7 people"),
        Result("acme.dev", "skipped", "needs contact: only a generic inbox (hello@acme.dev); reach Ada directly",
               company="Acme", founder="Ada Lovelace", role="AI Intern", apply_url="https://jobs.lever.co/acme/2"),
        Result("news.com", "skipped", "not the company's own site"),
        Result("down.dev", "error", "extraction failed"),
    ]
    text = build_digest(results)
    assert "### Apply" in text and "- **Ramp** (ramp.com): [Software Engineering Intern, Backend](" \
        "https://jobs.ashbyhq.com/ramp/1), Seed, ~7 people" in text
    assert "- **Acme** (acme.dev): [AI Intern](https://jobs.lever.co/acme/2)" in text  # skipped, but can apply
    assert "### Reach the founder on LinkedIn" in text and "Ada Lovelace, [find on LinkedIn](" \
        "https://www.linkedin.com/search/results/people/?keywords=Ada+Lovelace+Acme)" in text
    assert "### Drafts to review in Gmail" in text and "- **Ramp** (ramp.com): Software Engineering Intern" in text
    assert "@" not in text and "news.com" not in text and "down.dev" not in text
    assert build_digest([Result("news.com", "skipped", "not the company's own site")]) == ""
    assert build_digest(results[:1], dry_run=True).startswith("_Dry run")


def test_skipped_companies_keep_their_open_role_for_the_digest(tmp_path: Path):
    from types import SimpleNamespace as NS
    from seedreach.enrichment.email_finder import EmailResult
    from seedreach.enrichment.job_boards import Board, BoardCheck, Role
    from seedreach.intelligence.scraper import ScrapedPage

    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")
    pipe.scraper = NS(fetch=lambda url: ScrapedPage(url=url, domain="useshiplog.com",
                                                    text="Shiplog was started by Ada.", pages=[url],
                                                    job_boards=[Board("ashby", "shiplog")]))
    pipe.boards = NS(check=lambda boards: BoardCheck(roles=[Role("Backend Intern", "https://jobs.ashbyhq.com/s/1", "x")]))
    pipe.finder = NS(find=lambda *a: EmailResult("hello@useshiplog.com", "mailto", "generic"))  # generic: skipped
    r = pipe.process("https://useshiplog.com", "hn")
    assert r.outcome == "skipped" and r.detail.startswith("needs contact")
    assert (r.company, r.founder, r.role, r.apply_url) == (
        "Shiplog", "Ada", "Backend Intern", "https://jobs.ashbyhq.com/s/1")



def test_old_openings_are_not_named_and_the_digest_shows_the_posting_date(tmp_path: Path):
    from datetime import date, timedelta
    from types import SimpleNamespace as NS
    from seedreach.digest import build_digest
    from seedreach.enrichment.email_finder import EmailResult
    from seedreach.enrichment.job_boards import Board, BoardCheck, Role
    from seedreach.intelligence.scraper import ScrapedPage
    from seedreach.pipeline import Result

    def process(posted):
        pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")
        pipe.scraper = NS(fetch=lambda url: ScrapedPage(url=url, domain="useshiplog.com",
                                                        text="Shiplog was started by Ada.", pages=[url],
                                                        job_boards=[Board("ashby", "shiplog")]))
        pipe.boards = NS(check=lambda boards: BoardCheck(roles=[Role("Backend Intern", "https://j/1", "x", posted)]))
        pipe.finder = NS(find=lambda *a: EmailResult("hello@useshiplog.com", "mailto", "generic"))
        return pipe.process("https://useshiplog.com", "hn")

    today = date.today()
    fresh = process(today - timedelta(days=3))
    assert (fresh.role, fresh.role_posted) == ("Backend Intern", today - timedelta(days=3))
    old = process(today - timedelta(days=200))  # over MAX_ROLE_AGE_DAYS (60)
    assert (old.role, old.apply_url, old.role_posted) == (None, None, None)

    digest = build_digest([Result("ramp.com", "drafted", "ok", company="Ramp", role="Backend Intern",
                                  apply_url="https://j/1", role_posted=date(2026, 11, 3))])
    assert "[Backend Intern](https://j/1), posted 3 Nov 2026" in digest


def test_run_writes_the_digest_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace as NS
    from typer.testing import CliRunner
    import main
    from seedreach.pipeline import Result

    found = [Result("ramp.com", "drafted", "ok", company="Ramp", role="Backend Intern",
                    apply_url="https://jobs.ashbyhq.com/ramp/1")]
    monkeypatch.setattr(main, "_pipeline", lambda db, dry_run, **kw: NS(run=lambda *a, **k: found, job_alerts=lambda: [], listed_internships=lambda: [], traces=[]))
    monkeypatch.setattr(main, "_db", lambda: None)
    out = tmp_path / "digest.md"
    assert CliRunner().invoke(main.app, ["run", "--dry-run", "--digest", str(out)]).exit_code == 0
    assert "[Backend Intern](https://jobs.ashbyhq.com/ramp/1)" in out.read_text(encoding="utf-8")

    found.clear()  # nothing for you: the file is still written, but empty
    assert CliRunner().invoke(main.app, ["run", "--dry-run", "--digest", str(out)]).exit_code == 0
    assert out.read_text(encoding="utf-8") == ""


# ---- run summary (Telegram / Discord) ----------------------------------------
def _summary_results():
    from seedreach.pipeline import Result

    return [
        Result("hillstar.io", "drafted", "apollo: verified", to="ada@hillstar.io", company="HillStar, Inc."),
        Result("alter.dev", "drafted", "site: on site", to="bo@alter.dev"),  # no name: falls back to the domain
        Result("rhem.ai", "skipped", "needs contact: guessed cy@rhem.ai, not verified", company="Rhem Labs"),
        Result("shiplog.com", "skipped", "email ada@hillstar.io already drafted", company="Shiplog"),
        Result("down.dev", "error", "gmail draft failed: dee@down.dev"),
    ]


def test_summary_lists_company_names_only():
    from seedreach.notify import build_summary
    from seedreach.pipeline import Result

    text = build_summary(_summary_results())
    alert_text = build_summary(_summary_results(), alert_count=2)
    assert alert_text == (
        "seedreach: 2 new drafts: HillStar, alter.dev · 2 skipped "
        "· 2 new from job alerts · 1 error"
    )
    assert "@" not in alert_text
    assert "https://" not in alert_text
    assert text == "seedreach: 2 new drafts: HillStar, alter.dev · 2 skipped · 1 error"
    assert "@" not in text  # skip and error reasons can hold addresses: never included
    assert build_summary([Result("a.dev", "skipped", "x")]) == "seedreach: no new drafts · 1 skipped"
    assert build_summary([Result("a.dev", "drafted", "x", company="Acme")]) == (
        "seedreach: 1 new draft: Acme · 0 skipped")


def test_summary_posts_to_configured_channels_only():
    import httpx
    from seedreach.notify import send_summary

    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert send_summary("hi", Settings(_env_file=None), client) == [] and sent == []  # nothing set: no call

    settings = Settings(_env_file=None, telegram_bot_token="T0K", telegram_chat_id="42",
                        discord_webhook_url="https://discord.test/hook")
    assert send_summary("hi", settings, client) == ["Telegram", "Discord"]
    assert sent == [("https://api.telegram.org/botT0K/sendMessage", {"chat_id": "42", "text": "hi"}),
                    ("https://discord.test/hook", {"content": "hi"})]

    sent.clear()  # a token without a chat id is not enough for Telegram
    assert send_summary("hi", Settings(_env_file=None, telegram_bot_token="T0K"), client) == [] and sent == []


def test_summary_send_failure_only_warns(caplog: pytest.LogCaptureFixture):
    import httpx
    from seedreach.notify import send_summary

    def handler(request: httpx.Request) -> httpx.Response:
        if "telegram" in request.url.host:
            return httpx.Response(401)
        raise httpx.ConnectError("down", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    settings = Settings(_env_file=None, telegram_bot_token="S3CRET", telegram_chat_id="42",
                        discord_webhook_url="https://discord.test/hook/S3CRET")
    with caplog.at_level("WARNING"):
        assert send_summary("hi", settings, client) == []  # no exception
    assert "Telegram summary not sent (HTTP 401)" in caplog.text
    assert "Discord summary not sent (ConnectError)" in caplog.text
    assert "S3CRET" not in caplog.text  # the URLs hold the secrets


@pytest.mark.parametrize("args, sends", [([], True), (["--dry-run"], False)])
def test_cli_run_sends_summary_even_when_every_attempt_failed(monkeypatch: pytest.MonkeyPatch, args, sends,
                                                             tmp_path: Path):
    from types import SimpleNamespace as NS
    from typer.testing import CliRunner

    import main
    from seedreach.pipeline import Result

    results = [Result("down.dev", "error", "extraction failed")]
    monkeypatch.setattr(main, "_db", lambda: None)
    monkeypatch.setattr(main, "_pipeline", lambda db, dry_run, **kw: NS(
        run=lambda *a, **k: results, job_alerts=lambda: [], listed_internships=lambda: [], traces=[], track=lambda: [],
        follow_up=lambda: [], db=Database(tmp_path / "t.db"), profile=None, scraper=None, extractor=None))
    sent = []
    monkeypatch.setattr(main, "send_summary", lambda text, settings: sent.append(text))

    out = CliRunner().invoke(main.app, ["run", *args])
    assert out.exit_code == 1, out.output  # the run still fails for schedulers
    assert sent == (["seedreach: no new drafts · 0 skipped · 1 error"] if sends else [])


# ---- tracker (#18) ---------------------------------------------------------
class _FakeMailbox:
    """Answers the tracker's two questions from dicts: is the draft still there, and what matches a search."""

    def __init__(self, drafts=(), sent=None, replies=None, bounces=None, broken=()):
        self.drafts, self.broken = set(drafts), set(broken)
        self.sent, self.replies, self.bounces = sent or {}, replies or {}, bounces or {}  # replies: domain -> headers

    def draft_exists(self, draft_id):
        if draft_id in self.broken:
            raise RuntimeError("Gmail API error: 500")
        return draft_id in self.drafts

    def message_dates(self, query, limit=5):
        if query.startswith("in:sent to:"):
            return self.sent.get(query.split()[1][len("to:"):], [])
        return self.bounces.get(query.split('"')[1], [])  # from:mailer-daemon "<address>"

    def message_headers(self, query, names, limit=5):
        return self.replies.get(query.split()[0][len("from:"):], [])


def _reply(sender, subject="Re: Remote Backend/AI engineering internship", date="Sat, 21 Nov 2026 09:00:00 +0000",
           **extra):
    return {"from": sender, "subject": subject, "date": date, **extra}


def _drafted(db, domain, draft_id):
    db.mark_drafted(domain, f"https://{domain}", "hn", company_name=domain.split(".")[0].title(), founder_name=None,
                    founder_email=f"ada@{domain}", email_source="mailto (on site)", draft_id=draft_id)


def test_tracker_migration_upgrades_an_old_database(tmp_path: Path):
    import sqlite3

    from seedreach.db import MIGRATIONS, SCHEMA

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:  # a database from before the tracker: schema only, user_version 0
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO companies (domain, url, source, status, founder_email, draft_id, created_at, "
                     "updated_at) VALUES ('acme.com', 'https://acme.com', 'hn', 'drafted', 'ada@acme.com', 'd1', "
                     "'2026-11-01T00:00:00+00:00', '2026-11-01T00:00:00+00:00')")
    db = Database(path)
    Database(path)  # opening again changes nothing
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)")}
    assert {"stage", "stage_source", "stage_at", "sent_at", "replied_at", "followup_draft_id",
            "followed_up_at"} <= cols
    assert db.stage_counts() == {"drafted": 1} and db.drafted()[0]["founder_email"] == "ada@acme.com"


def test_tracker_follows_each_draft_through_the_mailbox(tmp_path: Path):
    from datetime import datetime, timezone

    from seedreach.tracker import update_stages

    db = Database(tmp_path / "t.db")
    for domain, draft in (("waiting.dev", "d1"), ("gone.dev", "d2"), ("sent.dev", "d3"), ("bounce.dev", "d4"),
                          ("met.dev", "d5"), ("broken.dev", "d6")):
        _drafted(db, domain, draft)
    db.set_stage("met.dev", "interview", "manual")
    early, late = (datetime(2026, 11, d, 9, tzinfo=timezone.utc) for d in (20, 21))

    # without read access, only the missing draft can be seen
    changes = update_stages(db, _FakeMailbox(drafts={"d1"}, broken={"d6"}), can_read=False)
    assert {(c.domain, c.stage) for c in changes} == {
        ("gone.dev", "draft gone"), ("sent.dev", "draft gone"), ("bounce.dev", "draft gone")}

    box = _FakeMailbox(drafts={"d1"}, broken={"d6"},
                       sent={"ada@sent.dev": [late, early], "ada@bounce.dev": [early]},
                       replies={"sent.dev": [_reply("Ada <ada@sent.dev>")], "met.dev": [_reply("ada@met.dev")]},
                       bounces={"ada@bounce.dev": [late]})
    changes = update_stages(db, box, can_read=True)
    assert {(c.domain, c.stage) for c in changes} == {("sent.dev", "sent"), ("bounce.dev", "sent")}
    sent_row = next(r for r in db.drafted() if r["domain"] == "sent.dev")
    assert sent_row["sent_at"] == "2026-11-20T09:00:00+00:00"  # the earliest sent copy

    changes = update_stages(db, box, can_read=True)  # next run: replies and bounces
    assert {(c.domain, c.stage) for c in changes} == {("sent.dev", "replied"), ("bounce.dev", "bounced")}
    stages = {r["domain"]: (r["stage"], r["stage_source"]) for r in db.drafted()}
    assert stages["waiting.dev"] == ("drafted", None)       # still in Drafts
    assert stages["gone.dev"] == ("draft gone", "mailbox")  # deleted, never sent
    assert stages["met.dev"] == ("interview", "manual")      # your own stage is never overwritten
    assert stages["broken.dev"] == ("drafted", None)         # an error for one company: retried next time
    assert next(r for r in db.drafted() if r["domain"] == "sent.dev")["replied_at"] == "2026-11-21T09:00:00+00:00"
    assert update_stages(db, box, can_read=True) == []      # nothing new the third time


def test_cli_mark_export_and_status_show_the_tracker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import csv

    from typer.testing import CliRunner

    import main

    db = Database(tmp_path / "t.db")
    _drafted(db, "acme.com", "d1")
    monkeypatch.setattr(main, "_db", lambda: db)
    runner = CliRunner()

    assert runner.invoke(main.app, ["mark", "acme.com", "hired"]).exit_code == 2      # not a stage
    assert runner.invoke(main.app, ["mark", "nodraft.dev", "offer"]).exit_code == 1   # nothing to track
    out = runner.invoke(main.app, ["mark", "https://www.acme.com/", "Interview"])
    assert out.exit_code == 0, out.output
    assert (db.drafted()[0]["stage"], db.drafted()[0]["stage_source"]) == ("interview", "manual")

    target = tmp_path / "tracker.csv"
    assert runner.invoke(main.app, ["export", "--csv", str(target)]).exit_code == 0
    with target.open(encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    assert tuple(rows[0]) == main.EXPORT_COLUMNS
    assert rows[1][:2] == ["acme.com", "Acme"] and rows[1][5] == "interview"

    out = runner.invoke(main.app, ["status"])
    assert out.exit_code == 0, out.output
    assert "Tracker: interview: 1" in out.output and "Replies and next steps" in out.output


def test_gmail_draft_exists_and_message_dates():
    from types import SimpleNamespace as NS

    import httplib2
    from googleapiclient.errors import HttpError

    def http_error(status):
        return HttpError(httplib2.Response({"status": str(status)}), b"")

    def call(result=None, error=None):
        def execute():
            if error:
                raise error
            return result
        return NS(execute=execute)

    def service(get_draft, messages):
        return NS(users=lambda: NS(
            drafts=lambda: NS(get=lambda **kw: get_draft),
            messages=lambda: NS(list=lambda **kw: call({"messages": [{"id": m} for m in messages]}),
                                get=lambda id, **kw: call({"payload": {"headers": [
                                    {"name": "Date", "value": messages[id]}]}}))))

    client = gmail_client.GmailDraftClient(Path("c.json"), Path("t.json"))
    client._service = service(call({"id": "d1"}), {})
    assert client.draft_exists("d1") is True
    client._service = service(call(error=http_error(404)), {})
    assert client.draft_exists("d1") is False   # sent or deleted
    client._service = service(call(error=http_error(500)), {})
    with pytest.raises(gmail_client.GmailError):
        client.draft_exists("d1")

    client._service = service(call(), {"m1": "Fri, 20 Nov 2026 14:30:00 +0530", "m2": "not a date"})
    (when,) = client.message_dates("from:ada@acme.com")
    assert when.isoformat() == "2026-11-20T09:00:00+00:00"   # converted to UTC; the bad header is skipped


def test_token_can_read(tmp_path: Path):
    token = tmp_path / "token.json"
    assert gmail_client.token_can_read(token) is False  # no token yet
    token.write_text(json.dumps({"scopes": gmail_client.SCOPES}), encoding="utf-8")
    assert gmail_client.token_can_read(token) is False
    token.write_text(json.dumps({"scopes": gmail_client.SCOPES + [gmail_client.READ_SCOPE]}), encoding="utf-8")
    assert gmail_client.token_can_read(token) is True



def test_only_a_persons_reply_counts():
    from seedreach.tracker import is_human_reply

    # what a real inbox held for four "replies" (19 Nov): only the first is a person answering
    assert is_human_reply(_reply("Ada <ada@acme.com>"), "acme.com")
    assert is_human_reply(_reply("Bob <bob@acme.com>"), "acme.com")       # a colleague answered for the founder
    assert is_human_reply(_reply("ada@mail.acme.com"), "acme.com")         # a subdomain of the company
    assert not is_human_reply(_reply("ada@acme.com", **{"auto-submitted": "auto-replied"}), "acme.com")
    assert not is_human_reply(_reply("ada@acme.com", subject="Support Request Received"), "acme.com")
    assert not is_human_reply(_reply("news@acme.com", subject="Put Acme to work in your product"), "acme.com")
    # a founder who sends through a mailing service: List-Unsubscribe on a real reply
    assert is_human_reply(_reply("ada@acme.com", **{"list-unsubscribe": "<https://unsub.example>"}), "acme.com")
    assert not is_human_reply(_reply("ada@acme.com", precedence="bulk"), "acme.com")
    assert not is_human_reply(_reply("ada@acme.com", **{"x-autoreply": "yes"}), "acme.com")
    assert not is_human_reply(_reply("eve@notacme.com"), "acme.com")      # a look-alike domain
    assert is_human_reply(_reply("ada@acme.com", **{"auto-submitted": "no"}), "acme.com")


# ---- follow-ups (#17) ------------------------------------------------------
class _FakeDrafts:
    """first_sent finds the original email; create_draft records what would be saved."""

    def __init__(self, broken=()):
        self.broken, self.created = set(broken), []

    def first_sent(self, to, after):
        from seedreach.outreach.gmail_client import SentMessage
        if to in self.broken:
            raise RuntimeError("Gmail API error: 500")
        return SentMessage(f"thread-{to}", f"<orig-{to}>", "Remote Backend/AI engineering internship - Due")

    def create_draft(self, to, subject, body, reply_to=None):
        self.created.append((to, subject, body, reply_to))
        return f"draft-{len(self.created)}"


def test_generate_followup_is_short_and_replies_in_the_same_thread():
    from datetime import datetime, timezone

    from seedreach.outreach.generator import generate_followup

    sent = datetime(2026, 11, 14, 8, 19, tzinfo=timezone.utc)
    d = generate_followup("Acme, Inc.", "Ada Lovelace", PROFILE, sent, "Internship inquiry - Acme")
    assert d.subject == "Re: Internship inquiry - Acme"
    assert d.body.startswith("Hi Ada,\n\nFollowing up on my email from 14 November, in case it got buried.")
    assert "Acme" in d.body and "Inc" not in d.body
    assert len(d.body.split()) < 80 and not re.search(r"[*#`]", d.body)

    team = generate_followup("Acme", None, PROFILE, sent, "Re: Internship inquiry - Acme")
    assert team.body.startswith("Hi Acme team,") and team.subject == "Re: Internship inquiry - Acme"  # one "Re:"
    assert generate_followup("Acme", "", PROFILE, sent).subject == "Re: " + PROFILE.subject.replace("{company}", "Acme")


def test_followups_only_for_quiet_companies_once_each(tmp_path: Path):
    from datetime import datetime, timezone

    from seedreach.followups import draft_followups

    db = Database(tmp_path / "t.db")
    now = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
    for domain, stage, sent_on in (("due.dev", "sent", 14), ("older.dev", "sent", 10), ("recent.dev", "sent", 21),
                                   ("replied.dev", "replied", 10), ("bounced.dev", "bounced", 10),
                                   ("met.dev", "interview", 10), ("broken.dev", "sent", 12)):
        _drafted(db, domain, f"d-{domain}")
        db.set_stage(domain, "sent", "mailbox", datetime(2026, 11, sent_on, 9, tzinfo=timezone.utc).isoformat())
        if stage != "sent":
            db.set_stage(domain, stage, "mailbox")

    # a dry run records nothing and creates no draft
    gmail = _FakeDrafts(broken={"ada@broken.dev"})
    preview = draft_followups(db, gmail, PROFILE, 7, 5, dry_run=True, now=now)
    assert [f.domain for f in preview] == ["older.dev", "due.dev"] and gmail.created == []

    # one per run here: the oldest first; a broken company is skipped, the next is still drafted
    assert [f.domain for f in draft_followups(db, gmail, PROFILE, 7, 1, now=now)] == ["older.dev"]
    done = draft_followups(db, gmail, PROFILE, 7, 5, now=now)
    assert [f.domain for f in done] == ["due.dev"]
    to, subject, body, reply_to = gmail.created[-1]
    assert to == "ada@due.dev" and subject == "Re: Remote Backend/AI engineering internship - Due"
    assert (reply_to.thread_id, reply_to.message_id) == ("thread-ada@due.dev", "<orig-ada@due.dev>")
    assert "14 November" in body

    assert draft_followups(db, gmail, PROFILE, 7, 5, now=now) == []      # exactly once each
    assert draft_followups(db, gmail, PROFILE, 0, 5, now=now) == []      # 0 days: follow-ups off
    rows = {r["domain"]: r["followed_up_at"] for r in db.drafted()}
    assert rows["due.dev"] and rows["older.dev"] and not rows["broken.dev"] and not rows["recent.dev"]


def test_gmail_follow_up_draft_joins_the_original_thread():
    import base64
    from email import message_from_bytes
    from types import SimpleNamespace as NS

    from seedreach.outreach.gmail_client import SentMessage

    created = {}

    def create(userId, body):
        created.update(body)
        return NS(execute=lambda: {"id": "draft-9"})

    listed = {"messages": [{"id": "new", "threadId": "t1"}, {"id": "orig", "threadId": "t1"}]}
    got = {"orig": {"threadId": "t1", "payload": {"headers": [
        {"name": "Message-ID", "value": "<abc@mail.gmail.com>"}, {"name": "Subject", "value": "Internship - Acme"}]}}}
    client = gmail_client.GmailDraftClient(Path("c.json"), Path("t.json"))
    client._service = NS(users=lambda: NS(
        drafts=lambda: NS(create=create),
        messages=lambda: NS(list=lambda **kw: NS(execute=lambda: listed),
                            get=lambda id, **kw: NS(execute=lambda: got[id]))))

    original = client.first_sent("ada@acme.com", "2026/11/13")
    assert original == SentMessage("t1", "<abc@mail.gmail.com>", "Internship - Acme")  # the oldest one
    assert client.create_draft("ada@acme.com", "Re: Internship - Acme", "Hi", reply_to=original) == "draft-9"
    assert created["message"]["threadId"] == "t1"
    msg = message_from_bytes(base64.urlsafe_b64decode(created["message"]["raw"]))
    assert msg["In-Reply-To"] == msg["References"] == "<abc@mail.gmail.com>"
    assert msg["Subject"] == "Re: Internship - Acme"

def test_recent_alert_jobs_returns_newest_first(tmp_path, monkeypatch):
    from seedreach.db import Database

    db = Database(tmp_path / "test.db")
    timestamps = iter(("2026-11-14T10:00:00+00:00", "2026-11-15T10:00:00+00:00"))
    monkeypatch.setattr("seedreach.db._now", lambda: next(timestamps))

    db.add_alert_job("LinkedIn", "Older Labs", "Java Intern", "https://example.com/old")
    db.add_alert_job("LinkedIn", "Newer Labs", "Python Intern", "https://example.com/new")

    assert [row["company"] for row in db.recent_alert_jobs(2)] == [
        "Newer Labs",
        "Older Labs",
    ]
    assert len(db.recent_alert_jobs(1)) == 1


def test_status_shows_job_alerts_only_when_present(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import main
    from seedreach.db import Database

    db = Database(tmp_path / "test.db")
    monkeypatch.setattr(main, "_db", lambda: db)
    runner = CliRunner()

    empty_result = runner.invoke(main.app, ["status"])
    assert empty_result.exit_code == 0, empty_result.output
    assert "From your job alerts" not in empty_result.output

    db.add_alert_job(
        "LinkedIn", "Example Labs", "Python Intern", "https://example.com/job", "Remote")

    result = runner.invoke(main.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "From your job alerts" in result.output
    assert "Example Labs" in result.output
    assert "Python Intern" in result.output


def test_status_preserves_brackets_in_job_alerts(tmp_path, monkeypatch):
    from rich.console import Console
    from typer.testing import CliRunner

    import main
    from seedreach.db import Database

    db = Database(tmp_path / "test.db")
    monkeypatch.setattr(main, "_db", lambda: db)
    monkeypatch.setattr(main, "console", Console(width=200, color_system=None))

    db.add_alert_job(
        "LinkedIn",
        "Example [Labs]",
        "Intern [Summer 2027] [/b]",
        "https://example.com/brackets",
        "Remote [EU]",
    )

    result = CliRunner().invoke(main.app, ["status"])

    assert result.exit_code == 0, result.output
    assert "Example [Labs]" in result.output
    assert "Intern [Summer 2027] [/b]" in result.output
    assert "Remote [EU]" in result.output


def test_recent_alert_jobs_orders_equal_timestamps(tmp_path, monkeypatch):
    from seedreach.db import Database

    monkeypatch.setattr("seedreach.db._now", lambda: "2026-11-19T10:00:00+00:00")
    db = Database(tmp_path / "test.db")

    db.add_alert_job(
        "LinkedIn", "First Labs", "Java Intern", "https://example.com/first"
    )
    db.add_alert_job(
        "LinkedIn", "Second Labs", "Python Intern", "https://example.com/second"
    )

    rows = db.recent_alert_jobs(2)
    assert [row["company"] for row in rows] == ["Second Labs", "First Labs"]

    limited_rows = db.recent_alert_jobs(1)
    assert [row["company"] for row in limited_rows] == ["Second Labs"]


# ---- LinkedIn note (#20) ---------------------------------------------------
def test_linkedin_note_fits_the_limit_and_reads_as_sentences():
    from seedreach.outreach.generator import NOTE_ASK, generate_linkedin

    li = generate_linkedin(_company("DevTools"), PROFILE)
    assert li.note.startswith("Hi Ada, I'm ") and li.note.endswith(NOTE_ASK)
    assert len(li.note) <= 200 and not re.search(r"[*#`]", li.note)
    assert "(" not in li.note  # "(graduating 2028)"-style asides are dropped from the intro
    assert "Shiplog" in li.note  # the opener, shortened to a full sentence

    long_hook = ("I saw that Shiplog turns every merged pull request into a customer-facing changelog entry across "
                 "dozens of monorepo packages, and I was curious how you keep entries stable when a release is "
                 "reverted and re-applied")
    li = generate_linkedin(_company("DevTools", personalized_hook=long_hook), PROFILE)
    assert len(li.note) <= 200 and "I was curious" not in li.note  # cut at a clause, never mid-word
    assert re.search(r"\w\. Would love to connect\.$", li.note)

    roomy = generate_linkedin(_company("DevTools", personalized_hook=long_hook), PROFILE, limit=300)
    assert 200 < len(roomy.note) <= 300 and "I was curious" in roomy.note  # Premium's limit keeps it all
    tiny = generate_linkedin(_company("DevTools"), PROFILE, limit=60)
    assert len(tiny.note) <= 60 and tiny.note.startswith("Hi Ada,")

    assert generate_linkedin(_company("DevTools", founder_first_name=None), PROFILE) is None  # a note needs a person


def test_linkedin_message_is_the_short_email_as_a_message():
    from seedreach.outreach.generator import generate_linkedin

    msg = generate_linkedin(_company("DevTools"), PROFILE, role="Backend Intern").message
    assert msg.startswith("Hi Ada, thanks for connecting!\n\n")
    assert "Shiplog diffs release notes" in msg and "Backend Intern" in msg
    assert "Best," not in msg and msg.rstrip().endswith(PROFILE.first_name)
    assert not re.search(r"[*#`]", msg)


def test_pipeline_keeps_linkedin_texts_for_real_runs_only(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Shiplog was started by Ada.")
    result = pipe.process("https://useshiplog.com", "hn")
    assert result.outcome == "drafted" and result.linkedin.note.startswith("Hi Ada,")
    (row,) = pipe.db.linkedin_texts("useshiplog.com")
    assert row["linkedin_note"] == result.linkedin.note and "thanks for connecting" in row["linkedin_message"]

    (tmp_path / "dry").mkdir()
    dry = _traced_pipeline(tmp_path / "dry", "Shiplog was started by Ada.")
    dry.dry_run = True
    assert dry.process("https://useshiplog.com", "hn").linkedin is not None  # shown in the dry run...
    assert dry.db.linkedin_texts() == []                                     # ...but never saved

    (tmp_path / "off").mkdir()
    off = _traced_pipeline(tmp_path / "off", "Shiplog was started by Ada.")
    off.settings = Settings(linkedin_note_max=0)
    assert off.process("https://useshiplog.com", "hn").linkedin is None


def test_cli_linkedin_and_digest_show_the_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from rich.console import Console
    from typer.testing import CliRunner

    import main
    from seedreach.digest import build_digest
    from seedreach.outreach.generator import generate_linkedin
    from seedreach.pipeline import Result

    db = Database(tmp_path / "t.db")
    monkeypatch.setattr(main, "_db", lambda: db)
    monkeypatch.setattr(main, "console", Console(width=200, color_system=None))
    runner = CliRunner()
    assert "No LinkedIn notes yet" in runner.invoke(main.app, ["linkedin"]).output

    li = generate_linkedin(_company("DevTools"), PROFILE)
    _drafted(db, "useshiplog.com", "d1")
    db.save_linkedin("useshiplog.com", li.note, li.message)
    listing = runner.invoke(main.app, ["linkedin"]).output
    assert li.note[:40] in listing and "thanks for connecting" not in listing  # notes only in the list
    one = runner.invoke(main.app, ["linkedin", "useshiplog.com"]).output
    assert "After they accept" in one and "thanks for connecting" in one

    reach = Result("useshiplog.com", "skipped", "needs contact: guessed ada@useshiplog.com, not verified",
                   company="Shiplog", founder="Ada Lovelace", linkedin=li)
    drafted = Result("ramp.com", "drafted", "mailto: on site", to="ada@ramp.com", company="Ramp",
                     founder="Ada Byron", linkedin=li)
    digest = build_digest([reach, drafted])
    notes = digest.split("### LinkedIn notes", 1)[1]  # both on the phone: a needs-contact founder and a drafted one
    assert "**Shiplog** (useshiplog.com): Ada Lovelace, [find on LinkedIn](" in notes
    assert "**Ramp** (ramp.com): Ada Byron, [find on LinkedIn](" in notes
    assert notes.count(f"> {li.note}") == 2  # a blockquote, which wraps on a phone screen
    assert notes.count("<details><summary>After they accept</summary>") == 2  # the long message, folded
    assert "> Hi Ada, thanks for connecting!\n>\n> " in notes  # paragraphs kept inside the quote
    assert "@" not in digest  # still no email address
    assert build_digest([dataclasses.replace(drafted, outcome="skipped", detail="no founder email found")]).startswith(
        "### LinkedIn notes")  # no address at all: the note is the only way in, so it's still listed


# ---- reply briefs (#16) ----------------------------------------------------
BRIEF = {
    "what_they_build": "Shiplog turns merged pull requests into **customer-facing** changelogs for dev teams.",
    "stack_signals": ["GitHub App", "REST API and a TypeScript SDK", ""],
    "recent": ["Monorepo support, launched 3 Nov 2026"],
    "project_angle": "ExampleScan reads package manifests, close to how Shiplog maps changes to packages.",
    "questions": ["How do you group commits?", "Write to ada@useshiplog.com about @vercel?", "Q3?", "Q4?", "Q5?"],
}


def _replied(db, domain="useshiplog.com", who="Ada"):
    _drafted(db, domain, "d-" + domain)
    db.set_stage(domain, "replied", "mailbox", "2026-11-17T09:00:00+00:00", who=who)


def test_a_reply_names_the_sender_but_never_the_address(tmp_path: Path):
    from seedreach.tracker import _sender_name, update_stages

    db = Database(tmp_path / "t.db")
    _drafted(db, "useshiplog.com", "d1")
    db.set_stage("useshiplog.com", "sent", "mailbox", "2026-11-06T11:51:00+00:00")
    box = _FakeMailbox(replies={"useshiplog.com": [_reply("=?UTF-8?Q?Jos=C3=A9_Ada?= <ada@useshiplog.com>")]})
    (change,) = update_stages(db, box, can_read=True)
    assert (change.stage, change.who, change.at) == ("replied", "José Ada", "2026-11-21T09:00:00+00:00")
    assert db.reply_alerts_due()[0]["replied_by"] == "José Ada"  # kept for the alert, decoded
    assert _sender_name({"from": "ada@useshiplog.com"}) == ""  # no display name: nothing, not the address
    assert _sender_name({"from": "=?UTF-8?Q?a=40b.com?= <a@b.com>"}) == ""  # an encoded address too
    assert _sender_name({"from": "=?UTF-8?B?a?= <ada@useshiplog.com>"}) == "=?UTF-8?B?a?="  # bad Base64: as it came

    db.set_stage("useshiplog.com", "sent", "mailbox", "2026-11-06T11:51:00+00:00")  # check again, malformed name
    box = _FakeMailbox(replies={"useshiplog.com": [_reply("=?UTF-8?B?a?= <ada@useshiplog.com>")]})
    assert [c.stage for c in update_stages(db, box, can_read=True)] == ["replied"]  # still recorded
    assert db.drafted()[0]["replied_by"] == "Jos\u00e9 Ada"  # the first sender is kept, not overwritten


def _brief_tools(replies, pages=None):
    """A scraper that returns one page, and an Extractor whose fake Gemini answers from `replies`."""
    from types import SimpleNamespace as NS

    from seedreach.intelligence.extractor import Extractor

    seen = []

    def generate_content(**kw):
        seen.append(kw)
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return NS(text=json.dumps(reply))

    scraper = NS(fetch=lambda url: (pages or {}).get(url) or _page())
    extractor = Extractor(Settings(llm_provider="gemini"), client=NS(models=NS(generate_content=generate_content)))
    return (lambda: (scraper, extractor)), seen


def test_reply_alert_is_sent_once_with_a_safe_brief(tmp_path: Path):
    from seedreach.briefs import CompanyBrief, deliver_replies

    db = Database(tmp_path / "t.db")
    _replied(db)
    tools, seen = _brief_tools(iter([BRIEF]))
    sent = []
    (rb,) = deliver_replies(db, tools, lambda: PROFILE, tmp_path / "briefs", lambda b: sent.append(b) or True)
    assert sent == [rb]
    assert seen[0]["config"].response_schema is CompanyBrief  # the brief's own schema, not the extractor's
    assert "ExampleScan" in seen[0]["contents"]  # your projects are given to pick from

    text = rb.text()
    assert text.startswith("seedreach: Ada at Useshiplog replied (17 Nov).")
    assert "What they build:\nShiplog turns merged pull requests into customer-facing" in text  # no markdown
    assert "- REST API and a TypeScript SDK" in text and "\n- \n" not in text  # empty items dropped
    assert "1. How do you group commits?" in text and "5. Q5?" in text
    assert "ada@useshiplog.com" not in text and "(address left out)" in text  # an address from the site

    md = (tmp_path / "briefs" / "useshiplog.com.md").read_text(encoding="utf-8")
    assert md == rb.markdown() and md.startswith("# Ada at Useshiplog replied\n") and "### Questions to ask" in md
    assert "@" not in md and "&#64;vercel" in md  # nobody on GitHub gets mentioned by the brief
    assert "python main.py mark useshiplog.com interview" in md

    assert CompanyBrief.model_validate_json(db.drafted()[0]["reply_brief"]) == rb.brief  # saved as JSON
    assert deliver_replies(db, tools, lambda: PROFILE, None, lambda b: True) == []  # once: no second alert or call
    assert len(seen) == 1


def test_an_alert_goes_out_without_a_brief_and_the_brief_is_not_saved(tmp_path: Path):
    from seedreach.briefs import deliver_replies
    from seedreach.intelligence.extractor import ExtractionError
    from seedreach.profile import ProfileError

    db = Database(tmp_path / "t.db")
    _replied(db, "a.dev", who="")
    _replied(db, "b.dev")

    def no_key():
        raise ExtractionError("GEMINI_API_KEY is not set")

    def no_profile():
        raise ProfileError("profile.json not found")

    sent = []

    def send(b):
        sent.append(b)
        return True

    found = deliver_replies(db, no_key, lambda: PROFILE, None, send)
    assert [b.title for b in found] == ["A replied", "Ada at B replied"] and all(b.brief is None for b in found)
    assert "No brief this time" in found[0].text() and "python main.py brief a.dev" in found[0].text()
    assert db.reply_alerts_due() == [] and all(r["reply_brief"] is None for r in db.drafted())  # nothing cached

    _replied(db, "c.dev")
    tools, seen = _brief_tools(iter([BRIEF]))
    (rb,) = deliver_replies(db, tools, no_profile, None, send)  # profile.json broken: still alerted
    assert rb.brief is None and seen == [] and len(sent) == 3


def test_an_alert_that_cannot_be_written_is_tried_again(tmp_path: Path):
    from seedreach.briefs import deliver_replies

    db = Database(tmp_path / "t.db")
    _replied(db)
    tools, seen = _brief_tools(iter([BRIEF]))
    blocked = tmp_path / "not-a-folder"
    blocked.write_text("a file where the folder should be", encoding="utf-8")
    sent = []

    def send(b):
        sent.append(b)
        return True

    assert deliver_replies(db, tools, lambda: PROFILE, blocked, send) == []  # no exception
    assert sent == [] and len(db.reply_alerts_due()) == 1  # nothing sent, still due

    (rb,) = deliver_replies(db, tools, lambda: PROFILE, tmp_path / "briefs", send)
    assert sent == [rb] and rb.brief is not None and len(seen) == 1  # the saved brief, no second LLM call
    assert (tmp_path / "briefs" / "useshiplog.com.md").exists()


def test_an_alert_that_reached_nowhere_stays_due(tmp_path: Path):
    from seedreach.briefs import deliver_replies

    db = Database(tmp_path / "t.db")
    _replied(db)
    tools, _ = _brief_tools(iter([BRIEF]))

    def broken(b):
        raise RuntimeError("notifier crashed")

    assert deliver_replies(db, tools, lambda: PROFILE, None, lambda b: False) == []  # Telegram/Discord all failed
    assert deliver_replies(db, tools, lambda: PROFILE, None, broken) == []
    assert len(db.reply_alerts_due()) == 1  # still due: tried again next run
    (rb,) = deliver_replies(db, tools, lambda: PROFILE, tmp_path / "b", lambda b: False)
    assert db.reply_alerts_due() == []  # the file reached the GitHub issue step, which retries on its own


def test_one_failed_alert_doesnt_stop_the_others(tmp_path: Path):
    from seedreach.briefs import deliver_replies

    db = Database(tmp_path / "t.db")
    _drafted(db, "a.dev", "d-a")
    db.set_stage("a.dev", "replied", "mailbox", "2026-11-16T09:00:00+00:00", who="Ada")  # older: tried first
    _replied(db, "b.dev")
    tools, _ = _brief_tools(iter([BRIEF] * 4))

    folder = tmp_path / "briefs"
    (folder / "a.dev.md").mkdir(parents=True)  # a.dev's file can't be written; b.dev's can
    (rb,) = deliver_replies(db, tools, lambda: PROFILE, folder, lambda b: True)
    assert rb.domain == "b.dev" and (folder / "b.dev.md").is_file()
    assert [r["domain"] for r in db.reply_alerts_due()] == ["a.dev"]  # only the failed one stays due

    _replied(db, "c.dev")  # no folder: a.dev's send fails, c.dev's works
    (rb,) = deliver_replies(db, tools, lambda: PROFILE, None, lambda b: b.domain != "a.dev")
    assert rb.domain == "c.dev" and [r["domain"] for r in db.reply_alerts_due()] == ["a.dev"]


def test_send_alert_counts_only_a_channel_that_took_it(monkeypatch: pytest.MonkeyPatch):
    from rich.console import Console

    import main
    from seedreach.briefs import ReplyBrief

    rb = ReplyBrief("acme.com", "Acme", "Ada", "2026-11-17T09:00:00+00:00", None)
    monkeypatch.setattr(main, "console", Console(width=120, color_system=None))
    on = Settings(_env_file=None, telegram_bot_token="t", telegram_chat_id="42")
    for settings, worked, expected in ((on, [], False), (on, ["Telegram"], True),
                                       (Settings(_env_file=None), [], True)):  # nothing set up: printing counts
        monkeypatch.setattr(main, "get_settings", lambda s=settings: s)
        monkeypatch.setattr(main, "send_summary", lambda text, s, w=worked: w)
        assert main._send_alert(rb) is expected


def test_a_brief_needs_five_questions_and_stays_short():
    from types import SimpleNamespace as NS

    from pydantic import ValidationError

    from seedreach.briefs import CompanyBrief
    from seedreach.intelligence.extractor import Extractor

    for bad in (dict(BRIEF, questions=[]), dict(BRIEF, questions=["  ", "*", "Q?", "Q?", "Q?"]),
                dict(BRIEF, what_they_build="**"), dict(BRIEF, recent=["x" * 301])):
        with pytest.raises(ValidationError):
            CompanyBrief.model_validate(bad)
    big = CompanyBrief.model_validate(dict(BRIEF, questions=[f"Q{i}?" for i in range(8)],
                                           stack_signals=[f"s{i}" for i in range(9)], recent=["a", "b", "c", "d"]))
    assert (len(big.questions), len(big.stack_signals), len(big.recent)) == (5, 5, 3)

    replies = iter([NS(text=json.dumps(dict(BRIEF, questions=[]))), NS(text=json.dumps(BRIEF))])
    ex = Extractor(Settings(llm_provider="gemini"), client=NS(models=NS(generate_content=lambda **kw: next(replies))))
    from seedreach.briefs import SYSTEM_PROMPT, TOOL_NAME
    assert len(ex.ask("x", SYSTEM_PROMPT, CompanyBrief, TOOL_NAME).questions) == 5  # asked again, not saved empty


def test_migration_5_doesnt_resend_old_replies(tmp_path: Path):
    import sqlite3

    from seedreach.db import MIGRATIONS, SCHEMA

    path = tmp_path / "v4.db"
    with sqlite3.connect(path) as conn:  # a database as #98 left it: migrations 1-4 only
        conn.executescript(SCHEMA)
        for steps in MIGRATIONS[:4]:
            for sql in steps:
                conn.execute(sql)
        conn.execute("PRAGMA user_version = 4")
        conn.execute("INSERT INTO companies (domain, url, source, status, company_name, founder_email, created_at, "
                     "updated_at, stage, replied_at, reply_brief, briefed_at) VALUES ('old.dev', 'https://old.dev', "
                     "'hn', 'drafted', 'Old', 'ada@old.dev', '2026-11-01T00:00:00+00:00', '2026-11-01T00:00:00+00:00', "
                     "'replied', '2026-11-10T00:00:00+00:00', '# Ada at Old replied', '2026-11-10T01:00:00+00:00')")
        conn.execute("INSERT INTO companies (domain, url, source, status, company_name, founder_email, created_at, "
                     "updated_at, stage, sent_at) VALUES ('quiet.dev', 'https://quiet.dev', 'hn', 'drafted', 'Quiet', "
                     "'ada@quiet.dev', '2026-11-01T00:00:00+00:00', '2026-11-01T00:00:00+00:00', 'sent', "
                     "'2026-11-02T00:00:00+00:00')")
    db = Database(path)  # opening it runs migration 5
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)")}
    assert {"replied_by", "reply_alerted_at"} <= cols
    assert db.reply_alerts_due() == []  # a reply from before the upgrade is not news
    rows = {r["domain"]: r for r in db.drafted()}
    assert rows["old.dev"]["reply_brief"] is None  # the old Markdown format is cleared, to be written again

    db.set_stage("quiet.dev", "replied", "mailbox", "2026-11-21T09:00:00+00:00", who="Bo")  # a reply after it
    assert [r["domain"] for r in db.reply_alerts_due()] == ["quiet.dev"]


def test_notify_cuts_long_messages_to_each_apps_limit():
    import httpx

    from seedreach.notify import DISCORD_LIMIT, TELEGRAM_LIMIT, _fit, _units, send_summary

    posted = {}

    def handler(request: httpx.Request) -> httpx.Response:
        posted[request.url.host] = json.loads(request.content)
        return httpx.Response(200)

    settings = Settings(_env_file=None, telegram_bot_token="t", telegram_chat_id="42",
                        discord_webhook_url="https://discord.test/hook/x")
    long = "\n".join(f"line {i} " + "x" * 50 for i in range(200))
    assert send_summary(long, settings, httpx.Client(transport=httpx.MockTransport(handler))) == ["Telegram", "Discord"]
    tg, dc = posted["api.telegram.org"]["text"], posted["discord.test"]["content"]
    assert _units(tg) <= TELEGRAM_LIMIT and _units(dc) <= DISCORD_LIMIT
    assert tg.endswith("(cut to fit this app)") and long.startswith(tg.rsplit("\n", 2)[0])
    assert send_summary("short", settings, httpx.Client(transport=httpx.MockTransport(handler)))
    assert posted["api.telegram.org"]["text"] == "short"

    rocket = "\U0001F680"  # 1 character, 2 UTF-16 units
    for count in (1001, 2049):  # under each app's limit in characters, over it in UTF-16 units (Discord, Telegram)
        assert send_summary(rocket * count, settings, httpx.Client(transport=httpx.MockTransport(handler)))
        tg, dc = posted["api.telegram.org"]["text"], posted["discord.test"]["content"]
        assert _units(tg) <= TELEGRAM_LIMIT and _units(dc) <= DISCORD_LIMIT
        assert dc.endswith("(cut to fit this app)")
        assert tg.endswith("(cut to fit this app)") == (count == 2049)

    emoji = rocket * 1001
    cut = _fit(emoji, DISCORD_LIMIT)
    assert _units(cut) <= DISCORD_LIMIT and cut.endswith("(cut to fit this app)")
    assert cut.replace("\n(cut to fit this app)", "") == "\U0001F680" * len(cut.split("\n")[0])  # whole characters


def test_run_and_track_send_reply_alerts_and_brief_shows_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace as NS

    from rich.console import Console
    from typer.testing import CliRunner

    import main
    from seedreach.tracker import Change

    db = Database(tmp_path / "t.db")
    for d in ("useshiplog.com", "acme.com"):
        _drafted(db, d, "d-" + d)
    monkeypatch.setattr(main, "_db", lambda: db)
    monkeypatch.setattr(main, "console", Console(width=200, color_system=None))
    sent = []
    monkeypatch.setattr(main, "send_summary", lambda text, settings: sent.append(text) or ["Telegram"])
    tools, seen = _brief_tools(iter([BRIEF, BRIEF, BRIEF, dict(BRIEF, what_they_build="Fresh take.")]))
    monkeypatch.setattr(main, "_brief_tools", tools)
    monkeypatch.setattr(main, "load_profile", lambda path=None: PROFILE)
    runner = CliRunner()

    # `track`: the mailbox shows a reply; the alert is sent and written for the GitHub issue
    def tracked(db_, gmail, can_read):
        db_.set_stage("useshiplog.com", "replied", "mailbox", "2026-11-17T09:00:00+00:00", who="Ada")
        return [Change("useshiplog.com", "Shiplog", "replied", "2026-11-17T09:00:00+00:00", "Ada")]

    monkeypatch.setattr(main, "token_can_read", lambda path: True)
    monkeypatch.setattr(main, "GmailDraftClient", lambda *a, **k: NS(ensure_authenticated=lambda: None))
    monkeypatch.setattr(main, "update_stages", tracked)
    out = runner.invoke(main.app, ["track", "--briefs", str(tmp_path / "t-briefs")])
    assert out.exit_code == 0, out.output
    assert [s for s in sent if s.startswith("seedreach: Ada at Useshiplog replied")]
    assert (tmp_path / "t-briefs" / "useshiplog.com.md").exists()

    # a quiet `track` (nothing new in the mailbox) still sends an alert that's due, e.g. one that failed before
    _drafted(db, "later.dev", "d-later")
    db.set_stage("later.dev", "replied", "manual", "2026-11-17T10:00:00+00:00")  # due, but not a change now
    monkeypatch.setattr(main, "update_stages", lambda db_, gmail, can_read: [])
    out = runner.invoke(main.app, ["track", "--briefs", str(tmp_path / "t-briefs")])
    assert out.exit_code == 0 and "No changes." in out.output, out.output
    assert [s for s in sent if s.startswith("seedreach: Later replied")]
    assert (tmp_path / "t-briefs" / "later.dev.md").exists()

    # `run`: the pipeline's tracker sees another reply; the same delivery happens after it
    def pipe_track():
        db.set_stage("acme.com", "replied", "mailbox", "2026-11-18T09:00:00+00:00", who="Bob")
        return []

    scraper, extractor = tools()
    monkeypatch.setattr(main, "_pipeline", lambda db_, dry_run, **kw: NS(
        run=lambda *a, **k: [], job_alerts=lambda: [], listed_internships=lambda: [], traces=[], track=pipe_track, follow_up=lambda: [],
        db=db, profile=PROFILE, scraper=scraper, extractor=extractor))
    out = runner.invoke(main.app, ["run", "--briefs", str(tmp_path / "r-briefs")])
    assert out.exit_code == 0, out.output
    assert [s for s in sent if s.startswith("seedreach: Bob at Acme replied")]
    assert (tmp_path / "r-briefs" / "acme.com.md").exists() and db.reply_alerts_due() == []

    # `brief`: the saved brief without an LLM call, then a fresh one with --new
    assert runner.invoke(main.app, ["brief", "nodraft.dev"]).exit_code == 1
    calls = len(seen)
    out = runner.invoke(main.app, ["brief", "https://useshiplog.com/"])
    assert out.exit_code == 0 and "Ada at Useshiplog replied" in out.output and len(seen) == calls
    out = runner.invoke(main.app, ["brief", "useshiplog.com", "--new"])
    assert out.exit_code == 0 and "Fresh take." in out.output


def test_a_model_written_subject_with_brackets_prints_in_the_dry_run_preview(capsys):
    import main
    from seedreach.outreach.generator import EmailDraft
    from seedreach.pipeline import Result

    draft = EmailDraft(subject="Sync for [/v2] timelines", body="Hi [team],\n")
    main._report(Result("acme.dev", "drafted", "dry run (mailto: on site)", draft, "ada@acme.dev"))
    out = capsys.readouterr().out
    assert "Sync for [/v2] timelines" in out and "Hi [team]," in out  # shown as written, not read as markup


def test_eval_scores_subject_lines():
    from evals.run_evals import subject_on_topic, subject_rule_problems

    assert subject_rule_problems("Timeline sync with coding agents", "Cardboard") == []
    assert subject_rule_problems(None, "Cardboard") == ["none usable (falls back to profile.subject)"]
    assert "only the company name" in subject_rule_problems("Cardboard", "Cardboard")
    assert "2 words (3 to 8 wanted)" in subject_rule_problems("Timeline sync", "Cardboard")
    hook = "I was curious how you keep the timeline in sync when coding agents edit it."
    assert subject_on_topic("Timeline sync with coding agents", hook, "An AI video editor.", "Cardboard") is True
    assert subject_on_topic("Scaling payments for banks", hook, "An AI video editor.", "Cardboard") is False
    assert subject_on_topic(None, hook, "", "Cardboard") is None


def test_answers_saved_before_subject_lines_are_left_out_of_subject_scores():
    from evals.run_evals import score_row, summarize

    label = {"domain": "acme.dev", "company_name": "Acme", "core_domain": "DevTools",
             "founder_first_name": "Ada", "founder_last_name": ""}
    old = {"company_name": "Acme", "core_domain": "DevTools", "founder_first_name": "Ada",
           "personalized_hook": "I was curious how Acme diffs release notes."}  # no subject_line key
    summary = summarize([score_row(label, old, None)])
    assert summary["subject_given"] is None and summary["subject_rules_ok"] is None and summary["subject_off"] == []
    new = summarize([score_row(label, {**old, "subject_line": "Release note diffs"}, None)])
    assert new["subject_given"] == 100.0


def test_subjects_with_plural_job_words_or_only_the_name_fall_back():
    from seedreach.intelligence.subject import SubjectLine, write_subject

    assert SubjectLine(subject_line="Engineering positions at Acme").subject_line is None
    assert SubjectLine(subject_line="Summer applications").subject_line is None

    class Says:
        def __init__(self, text):
            self.text = text

        def ask(self, *a):
            return SubjectLine(subject_line=self.text)

    shiplog = _company("DevTools")  # company_name "Shiplog"
    assert write_subject(Says("Shiplog"), shiplog) is None
    assert write_subject(Says("SHIPLOG!"), shiplog) is None
    assert write_subject(Says("Shiplog release diffs"), shiplog) == "Shiplog release diffs"


def test_a_normal_draft_is_not_reported_as_retried(tmp_path: Path):
    pipe = _traced_pipeline(tmp_path, "Ada Lovelace founded Shiplog.")
    assert pipe.process("https://useshiplog.com", "hn").outcome == "drafted"
    t = pipe.traces[-1]
    assert t.llm_calls == 2 and t.retried is False  # extraction + subject, neither asked twice


@pytest.mark.parametrize("local, first, last, theirs", [
    ("ian", "Ian", "Lee", True), ("ian.lee", "Ian", "Lee", True), ("ianlee", "Ian", "Lee", True),
    ("ianl", "Ian", "Lee", True), ("lee.ian", "Ian", "Lee", True), ("leeian", "Ian", "Lee", True),
    ("ian_acme", "Ian", None, True), ("ian2", "Ian", None, True), ("jose.r", "José", "Ruiz", True),
    ("jean-luc", "Jean-Luc", "Roy", True), ("maryann", "Mary Ann", None, True),
    ("brian", "Ian", "Lee", False), ("adriana", "Ian", None, False), ("christian", "Ian", "Lee", False),
    ("samantha", "Sam", "Lee", False), ("adam", "Ada", "Lovelace", False), ("hello", "", "", False)])
def test_an_address_is_the_founders_only_when_the_name_stands_on_its_own(local, first, last, theirs):
    from seedreach.enrichment.email_finder import is_theirs

    assert is_theirs(local, first, last or "") is theirs


def test_a_colleague_whose_name_contains_the_founders_is_not_taken_for_them(monkeypatch):
    from seedreach.enrichment import email_finder
    from seedreach.enrichment.email_finder import EmailFinder

    monkeypatch.setattr(email_finder, "has_mx", lambda d: True)
    found = EmailFinder(Settings()).find("x.com", "X", "Ian", "Lee", ["brian@x.com", "partnerships@x.com"])
    assert (found.email, found.confidence) == ("ian@x.com", "pattern from site")  # not brian@, "on site"
    found = EmailFinder(Settings()).find("x.com", "X", "Ian", "Lee", ["brian@x.com", "ian.lee@x.com"])
    assert (found.email, found.confidence) == ("ian.lee@x.com", "on site")


def test_a_slow_dns_server_gets_a_second_try(monkeypatch):
    import dns.exception
    import dns.resolver
    from seedreach.enrichment.email_finder import has_mx

    answers = []

    def resolve(self, domain, kind):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(dns.resolver.Resolver, "__init__", lambda self: None)
    monkeypatch.setattr(dns.resolver.Resolver, "resolve", resolve)
    answers[:] = [dns.exception.Timeout(), ["mx1"]]
    assert has_mx("x.com") is True
    answers[:] = [dns.exception.Timeout(), OSError("no network"), ["not asked a third time"]]
    assert has_mx("x.com") is False and len(answers) == 1
    answers[:] = [dns.resolver.NXDOMAIN(), ["not asked again"]]
    assert has_mx("x.com") is False and len(answers) == 1


def test_text_from_a_website_never_breaks_the_printed_report(tmp_path, monkeypatch, capsys):
    from typer.testing import CliRunner
    import main
    from seedreach.db import Database
    from seedreach.pipeline import Result

    main._report(Result("acme.dev", "skipped", "not a software company: tools [/x] for [bold]cooks", to="ada[/x]@acme.dev"))
    out = " ".join(capsys.readouterr().out.split())
    assert "tools [/x] for [bold]cooks" in out and "ada[/x]@acme.dev" in out

    db = Database(tmp_path / "t.db")
    db.mark_skipped("acme.dev", "https://acme.dev", "hn", "needs contact: a [/x] b", company_name="Acme [/x]",
                    founder_name="Ada [/y]")
    db.log("ERROR", "extraction failed: [/z]", "acme.dev")
    monkeypatch.setattr(main, "_db", lambda: db)
    done = CliRunner().invoke(main.app, ["status"])
    assert done.exit_code == 0, done.output
    assert "[/z]" in done.output and "[/x]" in done.output
