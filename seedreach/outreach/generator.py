"""Draft a plain-text cold email whose project matches the company's domain, and its one follow-up.

Two styles, chosen by `email_style` in profile.json:
  short (default)  greeting, the opener, who you are, one project, one ask, two links: ~100-130 words
  long             every section: role pitch, all matching projects, experience, stack, closing, all links
A follow-up (`generate_followup`) is always short: a reminder, the same ask, the resume.
For LinkedIn (`generate_linkedin`): a connection note within the note limit, and a longer message to send once
they accept. Text only: you paste them yourself; seedreach never touches LinkedIn.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from seedreach.intelligence.extractor import CompanyProfile
from seedreach.profile import Profile
from seedreach.utils import display_name, strip_markdown

DEFAULT_ASK = "Would you be open to a quick chat about joining {company}?"
_SENTENCE = re.compile(r"(.+?[.!?])(?=\s+[A-Z(\"']|\s*$)", re.S)
_INTERN_RE = re.compile(r"\b(intern(ship)?s?|co-?op|apprentice(ship)?|trainee)\b", re.I)
_LEGACY_INTERN_SUBJECT = "internship inquiry - {company}"
# _INTERN_RE, except a past one: "an ex-intern turned engineer", "a former intern" don't ask for an internship
_INTERN_SOUGHT = re.compile(r"(?<!ex-)(?<!former )" + _INTERN_RE.pattern, re.I)


# Where `role_pitch` stops naming the role and starts on background: "a backend engineer, after my internship
# at Acme" or "a data engineer with internship experience". Only the words before this name the role sought.
# The words must stand alone, so "work-from-home" or "full-time" never cut the pitch.
_PITCH_BACKGROUND = re.compile(
    r"[,;:]|\s[-–—]\s|(?<![\w-])(after|with|who|having|following|from|since|during|where|while|once|until|"
    r"when|previously|formerly|including|plus|and\s+(?:previously|formerly|recently))(?![\w-])",
    re.I,
)
_BRACKETED = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")


def _role_sought(role_pitch: str) -> str:
    """The head of `role_pitch`, which completes "I'd love to join Acme as ...": "a backend engineer, after my
    internship at Shiplog" -> "a backend engineer". Bracketed asides are dropped first, so "a (remote) backend
    intern" keeps its role and "an engineer (internship at Acme)" doesn't gain one."""
    text = _BRACKETED.sub(" ", role_pitch)
    match = _PITCH_BACKGROUND.search(text)
    return text[: match.start()] if match else text


def wants_internship(profile: Profile) -> bool:
    """True when the candidate asks for an internship, co-op or apprenticeship.

    `profile.looking_for` decides when set: yes when it includes "internship", no for any mix of "full-time",
    "part-time" and "junior". Older profiles
    without it are guessed from the head of `role_pitch` (see `_role_sought`): an internship mentioned as
    background ("an engineer, after my internship at Acme") doesn't count, and `ask` is never read.
    """
    kinds = profile.looking_for or ()
    if isinstance(kinds, str):  # a Profile built in code rather than by load_profile
        kinds = (kinds,)
    kinds = [str(kind).strip().lower() for kind in kinds if str(kind).strip()]
    if kinds:
        return "internship" in kinds
    return bool(_INTERN_SOUGHT.search(_role_sought(profile.role_pitch or "")))


def matching_role(role: Optional[str], profile: Profile, *, internship_only: Optional[bool] = None) -> Optional[str]:
    """Keep a job-board role unless it's an internship opening and the candidate isn't asking for an internship."""
    if not role:
        return None
    is_intern = internship_only if internship_only is not None else bool(_INTERN_RE.search(role))
    if is_intern and not wants_internship(profile):
        return None
    return role


def _ask(profile: Profile, company_name: str) -> str:
    """Use explicit ask, else derive the closing line from `profile.role_pitch` rather than assuming an intern."""
    raw_ask = (profile.ask or "").strip()
    if raw_ask:
        return raw_ask.replace("{company}", company_name)
    pitch = (profile.role_pitch or "").strip().rstrip(".")
    if pitch:
        return f"I'd love to join {company_name} as {pitch}. Would you be open to a quick chat?"
    return DEFAULT_ASK.replace("{company}", company_name)


def _subject(profile: Profile, company_name: str, company_subject: Optional[str] = None) -> str:
    """Use site subject when given; upgrade legacy internship default if candidate isn't seeking an internship."""
    if company_subject:
        return company_subject
    raw = (profile.subject or "").strip()
    if not raw or (raw.lower() == _LEGACY_INTERN_SUBJECT and not wants_internship(profile)):
        return f"Joining {company_name}"
    return raw.replace("{company}", company_name)


@dataclass(frozen=True)
class EmailDraft:
    subject: str
    body: str


# Markdown that would show as stray marks in a plain-text email, and what stays of it. A mark only counts where
# markdown would read it as one, so "C#", "F#", "#1" and a link such as https://ada.dev/#/work are left alone.
_MARKDOWN = (
    (re.compile(r"^[ \t]*#{1,6}[ \t]+", re.M), ""),                                # a heading
    (re.compile(r"^[ \t]*\*[ \t]+", re.M), ""),                                    # a bullet
    (re.compile(r"(?<![^\s(\"'])(\*{1,3})(?=\S)([^*\n]+?)(?<=\S)\1(?!\w)"), r"\2"),  # bold, italic
    (re.compile(r"`+([^`\n]+)`+"), r"\1"),                                        # code
)


def _plain_text(text: str) -> str:
    """The text without markdown. Never an error: what you wrote in your profile must not stop your emails."""
    for pattern, kept in _MARKDOWN:
        text = pattern.sub(kept, text)
    return text


def _first_sentence(paragraph: str) -> str:
    """'I built X, a Y. It does Z.' -> 'I built X, a Y.' (dots inside names like OSV.dev don't count)."""
    match = _SENTENCE.match(paragraph.strip())
    return match.group(1).strip() if match else paragraph.strip()


def _links(profile: Profile, limit: int) -> list[str]:
    """Up to `limit` of portfolio, GitHub and LinkedIn, then the resume whenever it's set.

    The resume is always kept alongside links when present.
    """
    labelled = [("Portfolio", profile.portfolio), ("GitHub", profile.github), ("LinkedIn", profile.linkedin)]
    links = [f"{label}: {value}" for label, value in labelled if value][:limit]
    if profile.resume:
        links.append(f"Resume: {profile.resume}")
    return links


def _role_line(role: Optional[str]) -> str:
    """'I saw your Backend Intern opening.' for a role read from the company's job board, else ''."""
    if not role:
        return ""
    title = re.sub(r"\s+", " ", strip_markdown(role)).strip()
    if len(title) > 90:
        title = title[:90].rsplit(" ", 1)[0]
    return f"I saw your {title} opening." if title else ""


def company_text(company: CompanyProfile) -> str:
    """What we know the company does, in words: the text a profile's `keywords` are looked for in."""
    return f"{company.company_name}. {company.one_line_summary} {company.personalized_hook}"


def _short(company: CompanyProfile, profile: Profile, name: str, greeting: str, role: str) -> list[str]:
    paragraphs = profile.projects_for(company.core_domain, company_text(company))
    proof = _first_sentence(paragraphs[0] if paragraphs else profile.experience)  # no projects: your experience
    ask = _ask(profile, name)
    return [
        greeting,
        company.personalized_hook,
        f"I'm {profile.first_name}, {profile.intro.rstrip('.')}. {proof}",
        f"{role} {ask}" if role else ask,
        "\n".join(_links(profile, 2)),
        f"Best,\n{profile.name}",
    ]


def _long(company: CompanyProfile, profile: Profile, name: str, greeting: str, role: str) -> list[str]:
    signature = "\n".join(filter(None, [profile.name, profile.phone]))
    intro = (profile.intro or "").strip().rstrip(".")
    role_pitch = (profile.role_pitch or "").strip().rstrip(".")
    pitch = f"I'm {profile.first_name}, {intro}, and I'd love to join {name} as {role_pitch}."
    return [
        greeting,
        company.personalized_hook,
        f"{role} {pitch}" if role else pitch,
        "\n\n".join(profile.projects_for(company.core_domain, company_text(company))),
        f"{profile.experience} My core stack is {profile.stack}." if profile.stack.strip() else profile.experience,
        profile.closing,
        "\n".join(_links(profile, 3)),
        f"Best,\n{signature}",
    ]


@dataclass(frozen=True)
class LinkedInText:
    note: str     # the connection-request note, within the note limit
    message: str  # the longer message to send once they accept


NOTE_ASK = "Would love to connect."
_CLAUSE_BREAKS = (", and ", ", so ", "; ", " and I ", ", which ", " - ")


def _fit_sentence(sentence: str, budget: int) -> str:
    """The sentence, or its first clause, ending with a full stop, within `budget` characters; else ""."""
    s = sentence.strip().rstrip(".?!")
    if len(s) + 1 <= budget:
        return s + "."
    for sep in _CLAUSE_BREAKS:
        head = s.split(sep, 1)[0].rstrip(",")
        if 30 <= len(head) and len(head) + 1 <= budget:
            return head + "."
    return ""


def generate_linkedin(company: CompanyProfile, profile: Profile, limit: int = 200,
                      role: Optional[str] = None) -> Optional[LinkedInText]:
    """A connection note (at most `limit` characters) and a longer after-accept message, for a named founder.

    The note is: hi, who you are, the opener shortened to a full clause, an ask to connect. It never ends
    mid-word: parts that don't fit are dropped, the opener first. None when the site names no founder,
    since a note goes to a person.
    """
    first = strip_markdown(company.founder_first_name or "").split(" ")[0]
    if not first:
        return None
    name = display_name(company.company_name)
    intro = re.sub(r"\s*\([^)]*\)", "", profile.intro).strip().rstrip(".")  # "(expected 2028)" etc. dropped
    greeting, me = f"Hi {first},", f"I'm {profile.first_name}, {intro}."
    if len(f"{greeting} {me} {NOTE_ASK}") > limit:
        me = f"I'm {profile.first_name}."
    budget = limit - len(f"{greeting} {me}  {NOTE_ASK}")
    hook = _fit_sentence(strip_markdown(company.personalized_hook), budget) or \
        _fit_sentence(f"I came across {name}", budget)
    note = " ".join(p for p in (greeting, me, hook, NOTE_ASK) if p)
    if len(note) > limit:  # a very long name or a tiny limit: the bare minimum
        note = f"{greeting} {NOTE_ASK}"[:limit]

    sections = _short(company, profile, name, greeting, _role_line(matching_role(role, profile)))
    sections[0] = f"{greeting} thanks for connecting!"
    sections[-1] = profile.first_name  # a message, not a letter: no "Best," block
    message = "\n\n".join(s for s in sections if s) + "\n"
    return LinkedInText(note=_plain_text(note), message=_plain_text(message))


def generate_followup(company_name: str, founder_name: Optional[str], profile: Profile, sent_at: datetime,
                      subject: str = "") -> EmailDraft:
    """A short nudge, once, about a week after your first email: same ask, the resume, nothing else.

    `subject` is the first email's subject as it was sent; the reply keeps it ("Re: ...") so Gmail threads it.
    """
    name = display_name(company_name)
    first = strip_markdown(founder_name).split()[0] if founder_name and strip_markdown(founder_name) else ""
    ask = _ask(profile, name)
    sections = [
        f"Hi {first}," if first else f"Hi {name} team,",
        f"Following up on my email from {sent_at.day} {sent_at:%B}, in case it got buried. {ask}",
        "\n".join(_links(profile, 0)),
        f"Thanks,\n{profile.name}",
    ]
    body = "\n\n".join(s for s in sections if s) + "\n"
    original = subject or _subject(profile, name)
    reply_subject = original if re.match(r"\s*re\s*:", original, re.I) else f"Re: {original}"
    return EmailDraft(subject=_plain_text(reply_subject), body=_plain_text(body))


def generate_email(company: CompanyProfile, profile: Profile, role: Optional[str] = None,
                   subject: Optional[str] = None) -> EmailDraft:
    """`role`: an open role read from the company's job board, named in the draft when it matches the profile.
    `subject`: this company's own subject line (seedreach.intelligence.subject); else profile.subject."""
    name = display_name(company.company_name)
    first = strip_markdown(company.founder_first_name) if company.founder_first_name else ""
    greeting = f"Hi {first}," if first else f"Hi {name} team,"
    style = _long if profile.email_style == "long" else _short
    sections = style(company, profile, name, greeting, _role_line(matching_role(role, profile)))
    body = "\n\n".join(s for s in sections if s) + "\n"
    subject = _subject(profile, name, subject)
    return EmailDraft(subject=_plain_text(subject), body=_plain_text(body))
