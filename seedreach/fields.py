"""What kind of work someone is after, so their email asks about, and names, the right things.

The research is the same for everyone, but an email isn't: a question about webhook retries suits a backend
intern, not a marketing or psychology student. These functions read the candidate's own words (no model) and
answer three things: is this a technical candidate (`is_technical`), does a job title suit them (`title_fits`),
and how well does a company suit them (`fit`, for ordering leads).
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional

from seedreach.profile import Profile

# Kinds of work, by the words people use for them. Whole words only. "ai" and "data" are weak: an "AI product
# manager" or a "marketing data analyst" isn't an engineer, so they count as technical only on their own.
_FIELDS: dict[str, str] = {
    "engineering": r"software|engineers?|engineering|developers?|programm(?:er|ers|ing)|coding|coder|sde|swe|"
                   r"back[- ]?end|front[- ]?end|full[- ]?stack|web dev(?:elopment)?|app development|devops|sre|"
                   r"infrastructure|platform|cyber ?security|information security|embedded|firmware|robotics|"
                   r"computer (?:science|applications?)|information technology|b\.?tech|m\.?tech|bca|mca|cse|"
                   r"machine learning|deep learning|llms?|qa|android|ios|flutter|python|java(?:script)?|"
                   r"typescript|apis?|cloud|forward[ -]deployed",
    "ai": r"ai|ml|agentic",
    "data": r"data(?! entry)|analytics|statistics",
    "design": r"design(?:er|ers|ing|s)?|ux|ui|graphics?|illustrat\w+|animat(?:ion|or)|video edit\w+|figma|"
              r"photograph\w+|film(?:making)?",
    "product": r"product (?:manage\w+|owner|analyst|intern(?:ship)?|associate|strategy)",
    "marketing": r"marketing|growth|social media|seo|brand(?:ing)?|community|content|communications?|"
                 r"public relations|advertis\w+|influencer|campaigns?",
    "writing": r"writ(?:er|ing)|copywrit\w+|editor(?:ial)?|journalis[mt]|blogg\w+|literature|translat\w+",
    "sales": r"sales|business development|bizdev|partnerships?|account (?:executive|manager)|bdr|sdr|gtm|"
             r"go[- ]to[- ]market",
    "operations": r"operations|ops|logistics|supply chain|project (?:manage\w+|coordinat\w+)|data entry|"
                  r"event (?:manage\w+|coordinat\w+|planning)|founder'?s'? office|chief of staff|"
                  r"administrat\w+|management|business administration|bba|mba",
    "finance": r"financ(?:e|ial)|account(?:ing|ant|ancy|s)|(?<!e-)(?<!e )commerce|b\.?com|economics|"
               r"investment|audit\w*|bookkeeping|taxation",
    "people": r"human resources|hr|recruit\w+|talent|people (?:team|operations|ops)",
    "research": r"research\w*|psycholog\w+|sociolog\w+|anthropolog\w+|behaviou?ral|policy|social work",
    "support": r"customer (?:support|success|service|experience)|support (?:specialist|associate|agent|intern)",
    "legal": r"legal|law|lawyer|paralegal|compliance",
    "health": r"health\w*|clinical|counsel\w+|nurs(?:e|ing)|medic\w+|biolog\w+|pharma\w*|nutrition\w*|"
              r"well-?being|therap\w+",
    "education": r"teach\w+|tutor\w*|educat\w+|curriculum",
}
_PATTERNS = {name: re.compile(rf"(?<![\w.])(?:{words})(?![\w])", re.I) for name, words in _FIELDS.items()}
_WEAK = ("ai", "data")
TECHNICAL = ("engineering", *_WEAK)
# "a sales engineer", "a growth engineer": whatever comes first, the job is an engineer's.
# "software sales", "cloud marketing": the first word is the industry, the job is the word after it.
_INDUSTRY = re.compile(
    r"\b(?:software|cloud|platform|infrastructure|robotics|cyber ?security|information security|devops|apis?)\s+"
    rf"(?=(?:{'|'.join(_FIELDS[f] for f in ('product', 'marketing', 'writing', 'sales', 'finance', 'people', 'legal'))})"
    r"(?!\w))", re.I)
_ENGINEER = re.compile(r"(?<!business )\b(engineer|developer|programmer|sde|swe)\b", re.I)
# "a growth engineering intern", "Summer Intern, Design Engineering": the words before it say which engineering.
# A season, month, year or degree may come in between: "Growth Engineering Summer 2027 Intern".
_WHEN = (r"(?:[\s/–-]+(?:spring|summer|fall|autumn|winter|off[- ]cycle|q[1-4]|20\d\d|"
         r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
         r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
         r"ph\.?d\.?|msc?|bsc?|mba|undergrad(?:uate)?|"
         r"graduate|bachelor'?s|master'?s|student|remote|paid|part[- ]time|full[- ]time|\d+[- ]months?))*")
_JOB_WORD = r"(?:intern(?:ship)?s?|co-?op|trainee|apprentice(?:ship)?|associate|new[ -]grad(?:uate)?|graduate)\b"
_ENGINEERING_JOB = re.compile(
    rf"(?<!business )\b(?:engineering|data science)\b(?={_WHEN}(?:[\s/]+{_JOB_WORD}|\s*$))", re.I)
# "Research Scientist Intern, Machine Learning" is technical research; market, user or social research isn't.
_RESEARCH_JOB = re.compile(rf"\bresearch(?:er)?\b{_WHEN}\s+(?:scientist|assistant|fellow|{_JOB_WORD})", re.I)
_PEOPLE_RESEARCH = re.compile(r"\b(?:market|user|customer|consumer|social|policy|\w*psycholog\w+|sociolog\w+|"
                              r"anthropolog\w+|behaviou?ral)\b", re.I)

# Where `role_pitch` stops naming the role and starts on background: "a backend engineer, after my internship
# at Acme" or "a data engineer with internship experience". Only the words before this name the role sought.
# The words must stand alone, so "work-from-home" or "full-time" never cut the pitch.
_PITCH_BACKGROUND = re.compile(
    r"[,;:]|\s[-–—]\s|(?<![\w-])(after|with|who|having|following|from|since|during|where|while|once|until|"
    r"when|previously|formerly|including|plus|and\s+(?:previously|formerly|recently))(?![\w-])",
    re.I,
)
_BRACKETED = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
INTERN_RE = re.compile(r"\b(intern(ship)?s?|co-?op|apprentice(ship)?|trainee)\b", re.I)
# INTERN_RE, except a past one: "an ex-intern turned engineer", "a former intern" don't ask for an internship
_INTERN_SOUGHT = re.compile(r"(?<!ex-)(?<!former )" + INTERN_RE.pattern, re.I)


def role_sought(role_pitch: str) -> str:
    """The head of `role_pitch`, which completes "I'd love to join Acme as ...": "a backend engineer, after my
    internship at Shiplog" -> "a backend engineer". Bracketed asides are dropped first, so "a (remote) backend
    intern" keeps its role and "an engineer (internship at Acme)" doesn't gain one."""
    text = _BRACKETED.sub(" ", role_pitch)
    match = _PITCH_BACKGROUND.search(text)
    return text[: match.start()] if match else text


def wants_internship(profile: Profile) -> bool:
    """True when the candidate asks for an internship, co-op or apprenticeship.

    `profile.looking_for` decides when set: yes when it includes "internship", no for any mix of "full-time",
    "part-time" and "junior". Older profiles without it are guessed from the head of `role_pitch` (see
    `role_sought`): an internship mentioned as background ("an engineer, after my internship at Acme") doesn't
    count, and `ask` is never read.
    """
    kinds = profile.looking_for or ()
    if isinstance(kinds, str):  # a Profile built in code rather than by load_profile
        kinds = (kinds,)
    kinds = [str(kind).strip().lower() for kind in kinds if str(kind).strip()]
    if kinds:
        return "internship" in kinds
    return bool(_INTERN_SOUGHT.search(role_sought(profile.role_pitch or "")))


def fields_in(text: str) -> list[str]:
    """The kinds of work named in `text`, in the order they appear: "a marketing and design intern" ->
    ["marketing", "design"]. Empty when it names none ("an intern")."""
    found = [(m.start(), name) for name, pattern in _PATTERNS.items() if (m := pattern.search(text or ""))]
    return [name for _, name in sorted(found)]


# "Writing Intern for Software Engineering": what follows is the team, not the job.
_BEFORE_TEAM = re.compile(rf"{INTERN_RE.pattern}(?=\s+(?:for|in|on|at|within|under|supporting)\b)", re.I)

# In an intro, other people's jobs and the company's product: "working with a software engineer", "at a developer
# tools startup", "whose brother is an engineer".
_OTHERS = re.compile(
    r"\b(?:(?:work|pair|collaborat|partner)\w*\s+(?:\w+\s+){0,2}with|alongside|whose|at|for|under|supporting|helping|managing)\b"
    r"(?:(?!\b(?:now|turned)\b)[^,;.])*", re.I)


def _job_part(text: str, title: bool = True) -> str:
    """The part of a title or pitch that names the job, without the team it's in: "Marketing Intern, Engineering" and
    "Engineering - Marketing Intern" -> "Marketing Intern", "Writing Intern for Software Engineering" -> "Writing
    Intern", and "Summer Intern, Growth Engineering" -> "Growth Engineering". In an intro (`title=False`) it is simply
    the first part that names a kind of work."""
    parts = _PITCH_BACKGROUND.split(_BRACKETED.sub(" ", text).replace("|", ","))
    parts = [part for part in parts if part and fields_in(part)] or [text]
    part = next((part for part in parts if INTERN_RE.search(part)), parts[0]) if title else parts[0]
    team = next((m for m in _BEFORE_TEAM.finditer(part) if fields_in(part[: m.start()])), None)
    return part[: team.end()] if team else part


def _technical(text: str, title: bool = True) -> Optional[bool]:
    """Whether `text` names technical work; None when it names no kind of work at all. `title`: it is a job title or
    the role asked for, where only the job counts ("Marketing Intern, Developer Tools"). False for an intro, which can
    say later who they are ("a marketing intern last summer, now a software developer")."""
    everything = fields_in(text or "")
    if not everything:
        return None
    if _RESEARCH_JOB.search(text) and not _PEOPLE_RESEARCH.search(text) \
            and set(everything) <= {"research", *TECHNICAL}:
        return everything != ["research"]  # "Research Intern, AI" is technical, plain "Research Intern" isn't
    job = _job_part(text, title)
    words = job if title and INTERN_RE.search(job) else text
    if _ENGINEER.search(words if title else _OTHERS.sub(" ", text)) or _ENGINEERING_JOB.search(job):
        return True
    strong = [name for name in fields_in(_INDUSTRY.sub(" ", words)) if name not in _WEAK]
    return strong[0] == "engineering" if strong else True


def _own_words(profile: Profile) -> str:
    """The first of the profile's texts that names a kind of work: the role asked for decides, then who they are,
    then what they've done. "" when none does."""
    texts = (role_sought(profile.role_pitch or ""), profile.intro, profile.experience, profile.stack)
    return next((text for text in texts if fields_in(text or "")), "")


def is_technical(profile: Profile) -> bool:
    """True for engineering, AI and data candidates. The role asked for wins: a Computer Science student asking to
    be "a marketing intern" is not technical here. When nothing says, a GitHub link does."""
    words = _own_words(profile)
    answer = _technical(words, title=words == role_sought(profile.role_pitch or ""))
    return bool(profile.github) if answer is None else answer


def title_fits(title: str, profile: Profile) -> Optional[bool]:
    """Whether a job title is this candidate's kind of work; None when the title doesn't say ("Summer Intern")."""
    technical = _technical(title)
    if technical is None:
        return None
    if technical != is_technical(profile):
        return False
    return technical or bool(set(fields_in(_job_part(title))) & set(fields_in(_own_words(profile))) - set(TECHNICAL))


# Words too common in profiles and company summaries to mean a shared interest.
_COMMON = frozenset("""about after around based being build building built business college company companies create
created currently customer customers developer developers during engineer engineering every experience first founder
founders graduating helped helping helps india intern interned internship large learn learning looking manage
management managed other people platform platforms product products project projects recently remote science
service services small software startup startups student students studying support their there these third through
tools university using various where which while with worked working world would years""".split())


def _interests(text: str) -> set[str]:
    words = (word.rstrip("s") for word in re.findall(r"[a-z]{5,}", (text or "").lower()) if word not in _COMMON)
    return {word for word in words if len(word) >= 5 and word not in _COMMON}


def fit(company: Mapping[str, Any], profile: Profile, openings: Iterable[str] = ()) -> int:
    """How well a company suits this candidate, for putting the best leads first: higher is better, 0 is neutral.

    `company` is a Finding's `to_dict()` (`summary`, `hook`, `core_domain`); `openings` are its open titles.
    3 for an opening in their field, 2 for one of their own `keywords` topics, 1 for a project in the company's
    domain, and up to 2 for interests both mention ("mental health" and a therapy app).
    """
    text = f"{company.get('company') or ''}. {company.get('summary') or ''} {company.get('hook') or ''}"
    score = 3 if any(title_fits(title, profile) for title in openings) else 0
    score += 2 if profile.topic_for(text) else 0
    score += 1 if company.get("core_domain") in profile.projects and company.get("core_domain") != "Other" else 0
    mine = _interests(f"{role_sought(profile.role_pitch or '')} {profile.intro} {profile.experience}")
    return score + min(2, len(mine & _interests(str(company.get("summary") or ""))))
