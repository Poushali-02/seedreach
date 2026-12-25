"""Candidate profile, loaded from profile.json (git-ignored) so no personal data lives in code."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from seedreach.config import find_root

_REQUIRED = ("name", "intro", "role_pitch", "experience")
# The kinds of role a candidate can ask for (`looking_for`, one or more). None given means not said: the engine
# guesses from role_pitch. "junior" is an entry-level full-time role; only "internship" asks for intern openings.
LOOKING_FOR = ("internship", "full-time", "part-time", "junior")


class ProfileError(Exception):
    """profile.json is missing or malformed."""


@dataclass(frozen=True)
class Profile:
    name: str
    intro: str  # e.g. "a Computer Science student (graduating 2028) based in Berlin"
    role_pitch: str  # completes "I'd love to join <Company> as ..."
    experience: str  # one or two sentences on your most relevant experience
    stack: str = ""  # optional: a long email leaves its stack sentence out without it
    # core_domain -> paragraphs; "Other" is the fallback. Optional: without a project, emails quote `experience`.
    projects: dict[str, list[str]] = field(default_factory=dict)
    portfolio: str = ""
    github: str = ""
    linkedin: str = ""
    resume: str = ""
    phone: str = ""
    subject: str = "Joining {company}"
    closing: str = "If it would be useful, I'm happy to share more detail or jump on a short call."
    email_style: str = "short"  # "short": ~120 words, one project, one ask; "long": every section below
    ask: str = ""  # the short email's last line; may use {company}. Empty: a default ask
    # Your own topics, picked by words on the company's site rather than by the model:
    # {"Sports": ["sport", "cricket"]} uses projects["Sports"] when one of those words appears.
    keywords: dict[str, list[str]] = field(default_factory=dict)
    # One or more of LOOKING_FOR, e.g. ("internship", "part-time"): intern openings are named, and the old
    # internship subject kept, only with "internship". Empty: guessed from role_pitch (older profiles).
    looking_for: tuple[str, ...] = ()

    @property
    def first_name(self) -> str:
        return self.name.split()[0]

    def topic_for(self, text: str) -> str:
        """The first of your `keywords` topics with a word in `text` (whole words, plurals too), or ""."""
        for topic, words in self.keywords.items():
            if topic in self.projects and any(
                    re.search(rf"\b{re.escape(w.strip())}s?\b", text, re.I) for w in words if w.strip()):
                return topic
        return ""

    def projects_for(self, core_domain: str, text: str = "") -> list[str]:
        """Paragraphs for a company: a `keywords` topic found in `text` wins over the model's domain, then "Other".
        Empty when none of those exists (projects are optional)."""
        return self.projects.get(self.topic_for(text) or core_domain) or self.projects.get("Other") or []


def _looking_for(raw: Any, file_name: str) -> tuple[str, ...]:
    """`"internship"` or `["Internship", "part-time"]` -> ("internship", "part-time"): lower-cased, in order,
    without repeats. null, "" and [] mean not said. Anything else, or an unknown kind, is a ProfileError."""
    items = [raw] if isinstance(raw, str) else ([] if raw is None else raw)
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        items = None
    kinds: list[str] = []
    for item in items or []:
        kind = item.strip().lower()
        if kind and kind not in kinds:
            kinds.append(kind)
    if items is None or set(kinds) - set(LOOKING_FOR):
        raise ProfileError(f'"looking_for" in {file_name} must be one or more of: {", ".join(LOOKING_FOR)} '
                           '(a string, or a list for several).')
    return tuple(kinds)


def load_profile(path: Path | None = None) -> Profile:
    path = path or find_root() / "profile.json"
    if not path.exists():
        raise ProfileError(
            f"{path.name} not found. Copy profile.example.json to profile.json and fill in your details."
        )
    try:
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ProfileError(f"{path.name} is not valid JSON: {exc}") from exc

    known = {f.name for f in fields(Profile)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ProfileError(f"Unknown field(s) in {path.name}: {', '.join(unknown)}")
    missing = [k for k in _REQUIRED if not data.get(k)]
    if missing:
        raise ProfileError(f"Missing required field(s) in {path.name}: {', '.join(missing)}")

    data["stack"] = data.get("stack") or ""  # null means none, like leaving it out
    if data.get("email_style", "short") not in ("short", "long"):
        raise ProfileError(f'"email_style" in {path.name} must be "short" or "long".')
    if "looking_for" in data:
        data["looking_for"] = _looking_for(data["looking_for"], path.name)
    projects = data.get("projects", {})  # only a missing key defaults: [] or null is a mistake, not "none"
    if not isinstance(projects, dict):
        raise ProfileError('"projects" must be an object: topic -> paragraphs (an "Other" entry is the fallback).')
    data["projects"] = {k: [v] if isinstance(v, str) else list(v) for k, v in projects.items()}
    empty = [k for k, v in data["projects"].items() if not any(str(p).strip() for p in v)]
    if empty:  # a topic with nothing in it would quote nothing: leave the topic out instead
        raise ProfileError(f'"projects" entries need at least one paragraph; empty: {", ".join(empty)}.')
    keywords = data.get("keywords", {})
    if not isinstance(keywords, dict) or set(keywords) - set(data["projects"]):
        raise ProfileError('Every topic under "keywords" needs an entry of the same name under "projects".')
    data["keywords"] = {k: [v] if isinstance(v, str) else list(v) for k, v in keywords.items()}
    return Profile(**data)
