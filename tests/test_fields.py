"""Emails for any kind of role: which question, which opening and which companies suit a candidate."""

import dataclasses
from datetime import date
from pathlib import Path

import pytest

from seedreach.enrichment.job_boards import BoardCheck, Role, opening_for
from seedreach.fields import fields_in, fit, is_technical, title_fits
from seedreach.intelligence.extractor import CompanyProfile, ExtractionError
from seedreach.intelligence.plain_opener import ANGLES, SYSTEM_PROMPT, PlainOpener, _Answer, angle_for, write_plain_opener
from seedreach.outreach.generator import generate_email, generate_linkedin, matching_role, opening_line
from seedreach.profile import load_profile

ENGINEER = load_profile(Path(__file__).resolve().parent.parent / "profile.example.json")
STUDENT = dataclasses.replace(ENGINEER, intro="a third-year student", role_pitch="an intern", stack="", github="",
                              experience="I organised two college events.", projects={}, keywords={})
MARKETING = dataclasses.replace(STUDENT, role_pitch="a marketing intern")
PSYCHOLOGY = dataclasses.replace(STUDENT, intro="a psychology student who volunteers on a mental health helpline")
ACME = CompanyProfile(company_name="Acme", one_line_summary="A mental health app for shift workers.",
                      core_domain="Other", founder_first_name="Ada",
                      personalized_hook="I was curious how Acme keeps its sync idempotent across devices.")
QUESTION = "I wondered at what point a nurse starts to trust Acme with a bad week."


@pytest.mark.parametrize("pitch, intro, technical", [
    ("a remote Backend or Platform Engineering intern.", "", True),
    ("a product engineer", "", True),
    ("a growth engineer", "", True),  # the job is an engineer's, whatever comes first
    ("an AI intern", "", True),
    ("a data analyst intern", "", True),
    ("an AI product manager", "", False),  # "AI" alone doesn't make it engineering
    ("a marketing data analyst", "", False),
    ("a business development intern", "", False),
    ("a software sales intern", "", False),  # the industry, then the job
    ("a cloud marketing intern", "", False),
    ("a software sales engineer", "", True),
    ("a software and design intern", "", True),
    ("a growth engineering intern", "", True),  # which engineering, then the job
    ("a health tech software engineering intern", "", True),
    ("a machine learning research intern", "", True),
    ("an AI research intern", "", True),
    ("a research intern", "", False),
    ("an AI policy research intern", "", False),
    ("an intern", "a design student who did an engineering internship", False),  # background isn't who they are
    ("an intern", "a design student, now a software engineer", True),
    ("an intern", "a former marketing intern, now a software developer", True),
    ("an intern", "a marketing intern last summer, now a software developer", True),
    ("a marketing intern, developer tools", "", False),
    ("an intern", "a marketing intern working with a software engineer", False),  # someone else's job
    ("an intern", "a marketing student at a developer tools startup", False),
    ("an intern", "a finance student and self-taught developer", True),
    ("an intern", "a design student with two years as a web developer", True),
    ("an intern", "a Computer Science student who tried software sales", True),
    ("a UX research intern", "", False),
    ("a marketing intern", "a Computer Science student", False),  # the role asked for wins
    ("a founding engineer, after my marketing internship", "", True),  # background isn't the role
    ("an intern", "a Computer Engineering student", True),  # says nothing: who they are decides
    ("an intern", "a psychology student", False),
    ("an intern", "a design student who learned Python", False),  # what comes first
])
def test_the_role_asked_for_decides_whether_a_candidate_is_technical(pitch, intro, technical):
    profile = dataclasses.replace(STUDENT, role_pitch=pitch, intro=intro or STUDENT.intro)
    assert is_technical(profile) is technical


def test_when_nothing_says_a_github_link_decides():
    blank = dataclasses.replace(STUDENT, experience="I like people.")
    assert fields_in(blank.role_pitch) == [] and not is_technical(blank)
    assert is_technical(dataclasses.replace(blank, github="https://github.com/example"))


@pytest.mark.parametrize("title, engineer, marketing, psychology", [
    ("Backend Engineering Intern", True, False, False),
    ("Marketing Intern", False, True, False),
    ("Growth Marketing Intern (AI)", False, True, False),
    ("AI Engineer Intern", True, False, False),
    ("User Research Intern", False, False, True),
    ("Finance Intern", False, False, False),
    ("Software Sales Intern", False, False, False),
    ("HR Intern, Marketing Team", False, False, False),  # the job, not the team
    ("Marketing - HR Intern", False, False, False),
    ("Engineering: Marketing Intern", False, True, False),
    ("Marketing | Backend Engineering Intern", True, False, False),
    ("Marketing Intern for User Research", False, True, False),
    ("Summer Intern, Marketing", False, True, False),
    ("Summer Intern", None, None, None),  # doesn't say
])
def test_a_title_fits_only_its_own_kind_of_candidate(title, engineer, marketing, psychology):
    assert [title_fits(title, p) for p in (ENGINEER, MARKETING, PSYCHOLOGY)] == [engineer, marketing, psychology]


@pytest.mark.parametrize("title", [
    "Growth Engineering Intern", "Design Engineering Intern", "Cloud Compliance Engineering Intern",
    "Summer Intern, Growth Engineering", "Financial Software Engineering Intern", "Health Data Engineering Intern",
    "Clinical Data Science Intern", "Research Scientist Intern, Machine Learning", "Research Intern, AI", "AI Research Intern",
    "Growth Engineering Summer Intern", "Growth Engineering May-August 2027 Intern", "Design Engineering 2027 Summer Internship", "Clinical Data Science PhD Intern",
    "Intern, Growth Engineering Summer 2027", "AI Research Summer Intern", "Intern for Growth Engineering",
    "Software Engineering Intern for Marketing", "AI Intern, Sales Team", "Research Intern for Machine Learning",
])
def test_an_engineer_keeps_technical_openings_that_name_another_field(title):
    role = Role(title, "u1", "ashby:acme", date(2026, 12, 1))
    board = BoardCheck([role])
    assert board.best_for(ENGINEER) == board.best_role() == role
    assert board.best_for(MARKETING) is None and matching_role(title, MARKETING) is None


@pytest.mark.parametrize("title", ["Marketing Intern, Engineering", "Market Research Intern, AI", "User Research Intern (AI)",
                                   "AI Policy Research Intern", "HR Intern, Data Platform",
                                   "Growth Engineering Program Manager Intern", "Marketing Intern, Developer Tools",
                                   "Technical Writing Intern for Software Engineering Summer 2027"])
def test_an_engineer_is_not_offered_other_jobs_that_mention_engineering(title):
    assert BoardCheck([Role(title, "u1", "ashby:acme")]).best_for(ENGINEER) is None


def test_a_technical_email_is_unchanged():
    email = generate_email(ACME, ENGINEER, subject="Sync across devices", question=QUESTION, plain_subject="Trust")
    assert ACME.personalized_hook in email.body and QUESTION not in email.body
    assert email.subject == "Sync across devices"


def test_anyone_else_gets_the_everyday_question_and_never_the_technical_one():
    email = generate_email(ACME, PSYCHOLOGY, subject="Idempotent sync", question=QUESTION, plain_subject="Trusting Acme")
    assert QUESTION in email.body and "idempotent" not in email.body and email.subject == "Trusting Acme"
    note = generate_linkedin(ACME, PSYCHOLOGY, 300, question=QUESTION)
    assert QUESTION in note.message and "idempotent" not in note.note + note.message
    without = generate_email(ACME, MARKETING, subject="Idempotent sync")  # researched before the question existed
    assert "idempotent" not in (without.body + without.subject).lower()
    assert opening_line(ACME, MARKETING) == "I was reading about Acme and was curious who relies on it most."


def test_an_opening_is_named_only_to_its_own_kind_of_candidate():
    assert matching_role("Backend Intern", ENGINEER) == "Backend Intern"
    assert matching_role("Backend Intern", MARKETING) is None
    assert matching_role("Summer Intern", MARKETING) == "Summer Intern"
    roles = [Role("Backend Intern", "u1", "ashby:acme", date(2026, 12, 1)),
             Role("Marketing Intern", "u2", "ashby:acme", date(2026, 11, 1)),
             Role("Social Media Intern", "u3", "ashby:acme", date(2026, 12, 2))]
    board = BoardCheck(roles)
    assert board.best_for(ENGINEER) == board.best_role() == roles[0]
    assert board.best_for(MARKETING) == roles[2] and board.best_for(PSYCHOLOGY) is None
    assert board.best_for(MARKETING, 10, date(2026, 12, 20)) is None  # too old for this limit
    ai_marketing = Role("Growth Marketing Intern (AI)", "u4", "ashby:acme", date(2026, 12, 9))
    older = Role("Software Engineering Intern", "u5", "ashby:acme", date(2026, 11, 1))
    assert BoardCheck([ai_marketing, older]).best_for(ENGINEER) == older  # newer and "AI", but not their work


def test_an_internship_never_hides_a_new_grad_opening_from_someone_not_asking_for_one():
    newer = Role("Marketing Intern", "u1", "b", date(2026, 12, 20))
    older = Role("Marketing Associate, New Grad", "u2", "b", date(2026, 12, 1), internship=False)
    junior = dataclasses.replace(MARKETING, role_pitch="a marketing associate", looking_for=("junior",))
    board = BoardCheck([newer, older])
    assert board.best_for(junior) == older and board.best_for(MARKETING) == newer
    assert opening_for({"openings": [r.to_dict() for r in board.roles]}, junior).url == "u2"
    assert BoardCheck([newer]).best_for(junior) == newer  # all there is: for the digest, never the email
    assert matching_role(newer.title, junior, internship_only=newer.internship) is None


def test_a_full_time_trainee_opening_is_named_when_the_board_says_it_is_not_an_internship():
    junior = dataclasses.replace(ENGINEER, role_pitch="a backend engineer", looking_for=("junior",))
    title = "New Grad Software Engineering Trainee"
    assert title in generate_email(ACME, junior, role=title, role_is_internship=False).body
    assert title in generate_linkedin(ACME, junior, role=title, role_is_internship=False).message
    assert title not in generate_email(ACME, junior, role=title).body  # nothing says: read from the title
    assert title not in generate_email(ACME, junior, role=title, role_is_internship=True).body


def test_shared_research_gives_each_candidate_their_own_opening():
    found = {"role": "Backend Intern", "apply_url": "u1", "role_is_internship": True, "openings": [
        Role("Backend Intern", "u1", "b", date(2026, 12, 1)).to_dict(), Role("Marketing Intern", "u2", "b").to_dict()]}
    assert opening_for(found, ENGINEER).url == "u1" and opening_for(found, MARKETING).url == "u2"
    assert opening_for(found, ENGINEER).posted == date(2026, 12, 1)
    assert opening_for(found, PSYCHOLOGY) is None
    before = {k: v for k, v in found.items() if k != "openings"}  # saved before every opening was kept
    assert opening_for(before, ENGINEER).title == "Backend Intern" and opening_for(before, MARKETING) is None
    assert opening_for(before | {"openings": []}, ENGINEER).title == "Backend Intern"  # a Finding built by hand
    assert opening_for({"openings": []}, ENGINEER) is None and opening_for({}, ENGINEER) is None


def test_fit_puts_shared_interests_and_openings_first():
    health = {"company": "Acme", "summary": ACME.one_line_summary, "core_domain": "Other"}
    tool = {"company": "Shiplog", "summary": "Release notes for software teams.", "core_domain": "DevTools"}
    assert fit(health, PSYCHOLOGY) > fit(tool, PSYCHOLOGY) == 0
    assert fit(tool, ENGINEER) > 0  # a project in the company's domain
    assert fit(tool, MARKETING, ["Marketing Intern"]) == 3 and fit(tool, MARKETING, ["Backend Intern"]) == 0


class _Says:
    def __init__(self, answer):
        self.answer, self.seen = answer, {}

    def ask(self, user, system, schema, tool):
        self.seen = {"user": user, "system": system, "schema": schema}
        if isinstance(self.answer, Exception):
            raise self.answer
        return schema(**self.answer)


def test_the_plain_opener_is_a_separate_prompt_and_never_fails_research():
    assert not {"question", "plain_question"} & set(CompanyProfile.model_fields)  # not in the extraction schema
    model = _Says({"question": QUESTION, "subject_line": "trusting Acme on a bad week"})
    assert write_plain_opener(model, ACME) == PlainOpener(question=QUESTION, subject_line="Trusting Acme on a bad week")
    assert model.seen["system"] == SYSTEM_PROMPT and "<website>" not in model.seen["user"]
    assert angle_for("Acme")[0] in model.seen["user"]
    assert write_plain_opener(_Says(ExtractionError("busy")), ACME) == PlainOpener()
    assert write_plain_opener(_Says({"question": QUESTION, "subject_line": "Acme"}), ACME).subject_line is None


@pytest.mark.parametrize("bad", ["", None, "Two\nlines", "I love how Acme works.", "x" * 300])
def test_a_question_that_breaks_a_rule_is_refused_so_the_model_is_asked_again(bad):
    with pytest.raises(ValueError):
        _Answer(question=bad)


def test_companies_are_asked_about_different_things():
    picked = {angle_for(f"Company {n}") for n in range(60)}
    assert picked == set(ANGLES) and angle_for("Acme") == angle_for(" acme ")


@pytest.mark.parametrize("profile, always, asked", [(ENGINEER, False, False), (ENGINEER, True, True), (MARKETING, False, True)])
def test_research_writes_the_everyday_question_only_when_it_is_needed(tmp_path, profile, always, asked):
    from seedreach.config import Settings
    from tests.test_core import _traced_pipeline

    pipe = _traced_pipeline(tmp_path, "Ada Lovelace founded Shiplog.")
    pipe.profile, pipe.settings = profile, Settings(_env_file=None, plain_openers=always)
    subjects = pipe.extractor.ask

    def ask(user, system, schema, tool):
        if schema is _Answer:
            return _Answer(question="I wondered who turned out to need Shiplog most.", subject_line="Who needs Shiplog")
        return subjects(user, system, schema, tool)

    pipe.extractor.ask = ask
    data = pipe.find("https://useshiplog.com", "hn").to_dict()
    assert data["plain_question"] == ("I wondered who turned out to need Shiplog most." if asked else None)
    assert data["plain_subject"] == ("Who needs Shiplog" if asked else None) and data["openings"] == []
