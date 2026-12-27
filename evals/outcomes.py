"""What happened after the drafts: which addresses bounced, which got replies, and where companies are lost.

    python -m evals.outcomes [--db PATH]

Reads the tracker's stages from your own database (outreach.db, or the runner's copy synced to it), read-only.
Nothing is sent anywhere. Unlike the other evals this needs no answer key: the mailbox is the answer key.

Stages (set by `track`): sent, replied and bounced were read from the mailbox; "draft gone" means the draft
was deleted or sent without read access to confirm; no stage means the draft is still waiting.
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Optional

from seedreach.config import get_settings

LATER_STAGES = ("interview", "offer", "closed")  # set by hand with `mark`, after a reply


def _replied(r: sqlite3.Row) -> bool:
    # a company moved on to interview or offer still replied; replied_at stays set when the stage moves on
    # the stage wins over old timestamps: `mark` can correct a company back, and never clears them
    if r["stage"] in ("bounced", "sent", "draft gone"):
        return False
    return bool(r["replied_at"]) or r["stage"] in ("replied", "interview", "offer")


def _sent(r: sqlite3.Row) -> bool:
    """The email left the mailbox, whatever stage the company is at now."""
    if r["stage"] == "draft gone":  # corrected to "draft gone": not known to have left the mailbox
        return False
    return r["stage"] in ("sent", "bounced") or bool(r["sent_at"]) or _replied(r)
SMALL = 10  # below this many, a rate is shown but marked as too few to trust


def _confidence(email_source: Optional[str]) -> str:
    """'heuristic (pattern from site)' -> 'pattern from site'; guesses grouped whatever the MX note says."""
    m = re.search(r"\(([^()]*(?:\([^()]*\))?[^()]*)\)\s*$", email_source or "")
    conf = (m.group(1) if m else email_source or "unknown").strip()
    return "guess" if conf.startswith("guess") else conf


def _reason(reason: Optional[str]) -> str:
    """A skip reason without the company-specific part, so they can be counted."""
    r = (reason or "unknown").lower()
    for key, label in (
        ("needs contact: guessed", "needs contact: guessed address"),
        ("needs contact: only a generic", "needs contact: generic inbox only"),
        ("no founder email", "no address found"),
        ("not a software company", "not software"),
        ("growth/large", "large company"),
        ("too big", "large company (Apollo)"),
        ("scrape failed", "site didn't load"),
        ("not the company's own site", "not the company's site"),
        ("already drafted", "address already drafted"),
        ("already emailed", "already emailed (Gmail)"),
        ("already has a draft", "already emailed (Gmail)"),
    ):
        if key in r:
            return label
    return "other"


def _rate(n: int, d: int) -> str:
    if not d:
        return "-"
    flag = "  (few)" if d < SMALL else ""
    return f"{100 * n / d:.0f}% ({n}/{d}){flag}"


def _group(rows: Iterable[sqlite3.Row], key) -> dict[str, list[sqlite3.Row]]:
    groups: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for r in rows:
        groups[key(r)].append(r)
    return dict(sorted(groups.items(), key=lambda kv: -len(kv[1])))


def _split(rows: list[sqlite3.Row]) -> dict[str, int]:
    sent = sum(_sent(r) for r in rows)
    bounced = sum(r["stage"] == "bounced" for r in rows)
    return {"drafted": len(rows), "sent": sent, "bounced": bounced, "replied": sum(_replied(r) for r in rows),
            "delivered": sent - bounced}


def analyse(db: Path) -> dict[str, Any]:
    # as_uri() percent-encodes "#" and "?" in the path, so read-only mode always applies
    conn = sqlite3.connect(f"{Path(db).resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        columns = {c[1] for c in conn.execute("PRAGMA table_info(companies)")}
        if not {"stage", "sent_at", "replied_at"} <= columns:
            raise SystemExit(f"{db} is from before the tracker. Open it once with seedreach (for example "
                             "`python main.py status` with DB_PATH pointing at it) to upgrade it, then run this again.")
        drafted = conn.execute("SELECT * FROM companies WHERE status = 'drafted'").fetchall()
        skipped = conn.execute("SELECT reason FROM companies WHERE status = 'skipped'").fetchall()
    finally:
        conn.close()
    stages = Counter(r["stage"] or "waiting" for r in drafted)
    by = {
        "address": _group(drafted, lambda r: _confidence(r["email_source"])),
        "lead source": _group(drafted, lambda r: r["source"]),
        # the database keeps the founder's name, not the greeting: a last name alone still gets "Hi <Company> team"
        "founder name known": _group(drafted, lambda r: "yes" if r["founder_name"] else "no (team greeting)"),
        # updated_at is when it was drafted (created_at is when it was queued; a stage change leaves both alone)
        "month drafted": dict(sorted(_group(drafted, lambda r: (r["updated_at"] or "")[:7]).items())),
    }
    return {
        "funnel": {"drafted": len(drafted), **{s: stages[s] for s in
                                                ("sent", "replied", "bounced", "draft gone", "waiting")},
                   **{s: stages[s] for s in LATER_STAGES if stages[s]}},
        "overall": _split(drafted),
        "by": {name: {k: _split(v) for k, v in groups.items()} for name, groups in by.items()},
        "replied": [(r["company_name"] or r["domain"], _confidence(r["email_source"]), r["source"])
                    for r in drafted if _replied(r)],
        "bounced": [(r["company_name"] or r["domain"], _confidence(r["email_source"]))
                    for r in drafted if r["stage"] == "bounced"],
        "skip_reasons": dict(Counter(_reason(r["reason"]) for r in skipped).most_common()),
        "skipped": len(skipped),
    }


def report(a: dict[str, Any]) -> str:
    f = a["funnel"]
    o = a["overall"]
    lines = [
        "Outcomes of every draft (read from the tracker's stages)",
        f"  drafted {f['drafted']}: sent {f['sent']}, replied {f['replied']}, bounced {f['bounced']}, "
        f"draft gone {f['draft gone']}, still a draft {f['waiting']}"
        + "".join(f", {s} {f[s]}" for s in LATER_STAGES if f.get(s)),
        f"  bounce rate  {_rate(o['bounced'], o['sent'])}   of emails that left the mailbox",
        f"  reply rate   {_rate(o['replied'], o['delivered'])}   of emails that were delivered",
    ]
    for name, groups in a["by"].items():
        lines.append(f"\nBy {name}")
        lines.append(f"  {'':34}{'drafted':>8}  {'bounced (of sent)':<22}{'replied (of delivered)'}")
        for key, s in groups.items():
            lines.append(f"  {key[:34]:34}{s['drafted']:>8}  {_rate(s['bounced'], s['sent']):<22}"
                         f"{_rate(s['replied'], s['delivered'])}")
    lines.append("\nReplied: " + ("; ".join(f"{c} ({conf}, {src})" for c, conf, src in a["replied"]) or "none"))
    lines.append("Bounced: " + ("; ".join(f"{c} ({conf})" for c, conf in a["bounced"]) or "none"))
    lines.append(f"\nWhere companies are lost ({a['skipped']} skipped)")
    for reason, n in a["skip_reasons"].items():
        lines.append(f"  {reason:34}{n:>5}  {100 * n / a['skipped']:.0f}%")
    lines.append(f"\nRates marked (few) rest on fewer than {SMALL} emails: read them as hints, not results.")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, default=None, help="database to read (default: DB_PATH from settings)")
    args = parser.parse_args()
    print(report(analyse(args.db or get_settings().db_path)))


if __name__ == "__main__":
    main()
