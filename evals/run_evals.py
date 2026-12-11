"""Score seedreach's extraction against the hand-checked answer key in evals/data/labels.csv.

    python -m evals.run_evals                # score the answers saved by evals.snapshot (no API calls)
    python -m evals.run_evals --live -n 3    # re-run the extractor 3 times on each saved page

Only rows with checked = yes are scored. Results are printed and saved under evals/data/results/.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from seedreach.config import get_settings
from seedreach.intelligence.extractor import ExtractionError, Extractor
from seedreach.intelligence.scraper import ScrapedPage
from seedreach.intelligence.subject import write_subject
from seedreach.utils import domain_of

from evals.snapshot import DATA, read_csv

_LEGAL_SUFFIX = re.compile(r"\b(inc|llc|ltd|gmbh|oy|ab|corp|co|technologies)\b\.?", re.I)
_FLATTERY = re.compile(r"\b(i love|impressive|amazing|exciting)\b", re.I)
_SENTENCE_END = re.compile(r"[.!?](\s|$)")
_WORD = re.compile(r"[a-z][a-z0-9+#.-]{3,}")
# words too common to show that a subject and a hook are about the same thing
_COMMON = {"with", "your", "their", "from", "that", "this", "into", "across", "about", "handle", "handles",
           "curious", "noticed", "using", "uses", "while", "when", "which", "what", "they", "them", "were"}


def load_labels(path: Path) -> list[dict[str, str]]:
    """Checked rows of the answer key. Tolerates spreadsheet padding around values."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        rows = [{k.strip(): (v or "").strip() for k, v in r.items() if k} for r in csv.DictReader(f, skipinitialspace=True)]
    return [r for r in rows if r.get("checked", "").lower() == "yes"]


def norm_name(name: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", _LEGAL_SUFFIX.sub("", (name or "").casefold()))


def domain_ok(truth: str, pred: Optional[str]) -> bool:
    """The answer key may allow several domains, written as 'DevTools|AI Agents'."""
    return (pred or "") in {d.strip() for d in truth.split("|")}


def founder_outcome(truth: tuple[str, str], pred: tuple[Optional[str], Optional[str]],
                    others: str = "") -> str:
    """correct | partial (right first name only) | missed | invented | wrong_person.

    `others` lists the site's other founders ("Sam Bobb; Max"): naming any of them is also correct.
    """
    t_first, t_last = (norm_name(x) for x in truth)
    p_first, p_last = (norm_name(x) for x in pred)
    if not t_first:
        return "correct" if not p_first else "invented"
    if not p_first:
        return "missed"
    for other in filter(None, (o.strip() for o in others.split(";"))):
        o_first, _, o_last = other.partition(" ")
        if p_first == norm_name(o_first) and p_last == norm_name(o_last):
            return "correct"
    if p_first != t_first:
        return "wrong_person"
    return "correct" if p_last == t_last else "partial"


def hook_rule_problems(hook: str) -> list[str]:
    """Checks the prompt's rules that need no judgement: one sentence, no flattery, no markdown."""
    problems = []
    if len(_SENTENCE_END.findall(hook.strip())) > 1:
        problems.append("more than one sentence")
    if _FLATTERY.search(hook):
        problems.append("flattery")
    if re.search(r"[*#`]", hook):
        problems.append("markdown")
    return problems


def subject_rule_problems(subject: Optional[str], company: str) -> list[str]:
    """The subject rules that need no judgement. None means the model gave none the extractor would keep,
    so the email falls back to profile.subject."""
    if not subject:
        return ["none usable (falls back to profile.subject)"]
    problems = []
    words = subject.split()
    if not 3 <= len(words) <= 8:
        problems.append(f"{len(words)} words (3 to 8 wanted)")
    if norm_name(subject) == norm_name(company):
        problems.append("only the company name")
    if subject.isupper():
        problems.append("all capitals")
    return problems


def _content_words(text: str, company: str) -> set[str]:
    skip = _COMMON | set(_WORD.findall(company.lower()))
    return {w.rstrip(".") for w in _WORD.findall(text.lower())} - skip


def subject_on_topic(subject: Optional[str], hook: str, summary: str, company: str) -> Optional[bool]:
    """A rough check that the subject is about what the hook asks (or what the company does): they share at
    least one content word. None when there is no subject to check."""
    if not subject:
        return None
    return bool(_content_words(subject, company) & (_content_words(hook, company) | _content_words(summary, company)))


def score_row(label: dict[str, str], pred: Optional[dict[str, Any]], hook_ok: Optional[bool]) -> dict[str, Any]:
    """Compare one model answer with the answer key. hook_ok is the human verdict when it applies."""
    if pred is None:
        return {"domain": label["domain"], "failed": True}
    right_site = label.get("right_website", "yes").lower() != "no"
    result = {
        "domain": label["domain"],
        "failed": False,
        "right_website": right_site,
        "name_ok": norm_name(pred.get("company_name")) == norm_name(label["company_name"]),
        "domain_ok": domain_ok(label["core_domain"], pred.get("core_domain")),
        "founder": founder_outcome(
            (label.get("founder_first_name", ""), label.get("founder_last_name", "")),
            (pred.get("founder_first_name"), pred.get("founder_last_name")),
            label.get("other_founders", ""),
        ),
        "hook_rule_problems": hook_rule_problems(pred.get("personalized_hook", "")),
        "hook_ok": hook_ok,
        # #106: the per-company subject line (not part of "sendable": a fallback subject still sends).
        # Answers saved before #106 have no subject_line at all; they are left out of the subject metrics.
        "subject_scored": "subject_line" in pred,
        "subject": pred.get("subject_line"),
        "subject_problems": subject_rule_problems(pred.get("subject_line"), label["company_name"]),
        "subject_on_topic": subject_on_topic(pred.get("subject_line"), pred.get("personalized_hook", ""),
                                             pred.get("one_line_summary", ""), label["company_name"]),
        "flagged_not_company": pred.get("page_type", "company") != "company",
        # labels.csv may have a business_type column; blank means software, like the model's default
        "is_software": (label.get("business_type") or "software").lower() == "software",
        # the pipeline's rule (#46): skipped only when the type isn't software AND the domain is "Other"
        "pred_software": not (pred.get("business_type", "software") != "software"
                              and pred.get("core_domain") == "Other"),
        "pred_domain": pred.get("core_domain"),
        "true_domain": label["core_domain"],
        # #2: labels.csv may have a "large" column (yes/no); blank counts as a startup
        "is_large": (label.get("large") or "").strip().lower() == "yes",
        "pred_large": pred.get("stage") == "growth/large",
    }
    result["sendable"] = bool(
        right_site and not result["flagged_not_company"] and result["name_ok"] and result["domain_ok"] and result["founder"] == "correct"
        and not result["hook_rule_problems"] and hook_ok is not False
    )
    return result


def pct(n: int, d: int) -> Optional[float]:
    return round(100 * n / d, 1) if d else None


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Field scores count only pages on the company's own site; 'sendable' counts every page."""
    scored = [r for r in results if not r["failed"]]
    on_site = [r for r in scored if r["right_website"]]
    founders = Counter(r["founder"] for r in on_site)
    judged = [r for r in on_site if r["hook_ok"] is not None]
    subj = [r for r in on_site if r.get("subject_scored")]  # answers that had a subject to score
    return {
        "rows": len(results),
        "failed_calls": len(results) - len(scored),
        "wrong_website_rows": len(scored) - len(on_site),
        "wrong_website_caught": pct(sum(r["flagged_not_company"] for r in scored if not r["right_website"]),
                                    len(scored) - len(on_site)),
        "company_site_flagged": sum(r["flagged_not_company"] for r in on_site),
        "company_name": pct(sum(r["name_ok"] for r in on_site), len(on_site)),
        "core_domain": pct(sum(r["domain_ok"] for r in on_site), len(on_site)),
        "founder_correct": pct(founders["correct"], len(on_site)),
        "founder_outcomes": dict(founders),
        "invented_founder": pct(founders["invented"], len(on_site)),
        "hook_rules_ok": pct(sum(not r["hook_rule_problems"] for r in on_site), len(on_site)),
        "hook_grounded": pct(sum(r["hook_ok"] for r in judged), len(judged)),
        "subject_given": pct(sum(bool(r["subject"]) for r in subj), len(subj)),
        "subject_rules_ok": pct(sum(not r["subject_problems"] for r in subj), len(subj)),
        "subject_on_topic": pct(sum(bool(r["subject_on_topic"]) for r in subj if r["subject"]),
                                sum(bool(r["subject"]) for r in subj)),
        "subject_off": [f"{r['domain']}: {r['subject']!r} ({'; '.join(r['subject_problems']) or 'off topic'})"
                        for r in subj if r["subject_problems"] or r["subject_on_topic"] is False],
        "sendable": pct(sum(r["sendable"] for r in scored), len(scored)),
        # #46: software startups the model would skip (must stay 0), and non-software ones it catches
        "software_skipped": [r["domain"] for r in on_site if r["is_software"] and not r["pred_software"]],
        "non_software_caught": f"{sum(not r['pred_software'] for r in on_site if not r['is_software'])}"
                               f" of {sum(not r['is_software'] for r in on_site)}",
        # #2: startups the model would skip as large (must stay 0), and large companies it catches
        "startups_skipped_as_large": [r["domain"] for r in on_site if r.get("pred_large") and not r.get("is_large")],
        "large_caught": f"{sum(r.get('pred_large', False) for r in on_site if r.get('is_large'))}"
                        f" of {sum(r.get('is_large', False) for r in on_site)}",
        "domain_confusions": dict(Counter(
            f"{r['true_domain']} -> {r['pred_domain']}" for r in on_site if not r["domain_ok"]
        )),
    }


def score_saved(labels: list[dict[str, str]], pages_dir: Path) -> list[dict[str, Any]]:
    """Score the answers evals.snapshot saved: the ones a human read, so hook_ok applies."""
    results = []
    for label in labels:
        snap = json.loads((pages_dir / f"{label['domain']}.json").read_text(encoding="utf-8"))
        pred = snap.get("prediction")
        # the verdict is about the hook the human read; a re-scraped page has a new one
        same_hook = pred is not None and pred.get("personalized_hook") == label.get("model_hook")
        verdict = label.get("hook_ok", "").lower() if same_hook else ""
        results.append(score_row(label, pred, {"yes": True, "no": False}.get(verdict)))
    return results


def score_live(labels: list[dict[str, str]], pages_dir: Path, extractor: Extractor, repeats: int,
               hints: dict[str, str], echo: Optional[Callable[[str], None]] = print) -> list[list[dict[str, Any]]]:
    """Re-run the extractor on every saved page. Fresh hooks have no human verdict yet."""
    runs: list[list[dict[str, Any]]] = [[] for _ in range(repeats)]
    for i, label in enumerate(labels, 1):
        snap = json.loads((pages_dir / f"{label['domain']}.json").read_text(encoding="utf-8"))
        page = ScrapedPage(**snap["page"])
        for run in runs:
            try:
                company = extractor.extract(page, hints.get(label["domain"]))
                pred: Optional[dict[str, Any]] = company.model_dump()
                # the subject comes from its own small prompt (#106), asked here for every company so it can be scored
                pred["subject_line"] = write_subject(extractor, company)
            except ExtractionError:
                pred = None
            run.append(score_row(label, pred, None))
        if echo:
            echo(f"[{i:2}/{len(labels)}] {label['domain']}")
    return runs


def stability(runs: list[list[dict[str, Any]]]) -> dict[str, Any]:
    """Rows whose domain or founder verdict changed between repeats."""
    unstable = []
    for rows in zip(*runs):
        if any(r["failed"] for r in rows):
            unstable.append(rows[0]["domain"])
        elif len({(r["pred_domain"], r["founder"]) for r in rows}) > 1:
            unstable.append(rows[0]["domain"])
    return {"unstable_rows": unstable, "stable": round(100 * (1 - len(unstable) / len(runs[0])), 1)}


def print_report(summary: dict[str, Any], title: str) -> None:
    lines = [
        f"\n{title}",
        f"  rows scored            {summary['rows']}  (failed calls: {summary['failed_calls']},"
        f" wrong-website pages: {summary['wrong_website_rows']})",
        f"  company name           {summary['company_name']}%",
        f"  core domain            {summary['core_domain']}%",
        f"  founder correct        {summary['founder_correct']}%   {summary['founder_outcomes']}",
        f"  invented founder       {summary['invented_founder']}%",
        f"  hook follows rules     {summary['hook_rules_ok']}%",
        f"  hook grounded (human)  {summary['hook_grounded']}%" if summary["hook_grounded"] is not None else "",
        f"  subject given          {summary['subject_given']}%" if summary["subject_given"] is not None else "",
        f"  subject follows rules  {summary['subject_rules_ok']}%" if summary["subject_rules_ok"] is not None else "",
        f"  subject on topic       {summary['subject_on_topic']}%" if summary["subject_on_topic"] is not None else "",
        f"  wrong website caught   {summary['wrong_website_caught']}%   "
        f"(company sites wrongly flagged: {summary['company_site_flagged']})",
        f"  software skipped       {len(summary['software_skipped'])}   {summary['software_skipped'] or ''}",
        f"  non-software caught    {summary['non_software_caught']}",
        f"  startups skipped large {len(summary['startups_skipped_as_large'])}   "
        f"{summary['startups_skipped_as_large'] or ''}",
        f"  large caught           {summary['large_caught']}",
        f"  READY TO SEND          {summary['sendable']}%",
    ]
    if summary["domain_confusions"]:
        lines.append(f"  domain mix-ups         {summary['domain_confusions']}")
    if summary["subject_off"]:
        lines.append("  subjects to look at    " + "\n                         ".join(summary["subject_off"]))
    print("\n".join(line for line in lines if line))


def spread(runs: list[dict[str, Any]]) -> str:
    """Mean and range across repeats. One run is not a measurement: the same code can differ by 15+ points."""
    def line(label: str, values: list[float], unit: str = "%") -> str:
        return f"  {label:22} mean {sum(values) / len(values):.1f}{unit}   range {min(values):g}-{max(values):g}{unit}"
    return "\n".join([
        f"\nAcross {len(runs)} runs (compare versions on these, never on a single run)",
        line("READY TO SEND", [r["sendable"] for r in runs]),
        line("founder correct", [r["founder_correct"] for r in runs]),
        line("invented founders", [r["founder_outcomes"].get("invented", 0) for r in runs], unit=""),
        line("core domain", [r["core_domain"] for r in runs]),
    ] + ([line("subject follows rules", [r["subject_rules_ok"] or 0 for r in runs])]  # runs from before #106 have none
         if all(r.get("subject_rules_ok") is not None for r in runs) else []))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--labels", type=Path, default=DATA / "labels.csv")
    parser.add_argument("--pages", type=Path, default=DATA / "pages", help="saved pages to score against")
    parser.add_argument("--live", action="store_true", help="re-run the extractor instead of using saved answers")
    parser.add_argument("-n", "--repeats", type=int, default=5, help="runs per page with --live")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    labels = load_labels(args.labels)
    out: dict[str, Any] = {"when": datetime.now(timezone.utc).isoformat(timespec="seconds"), "labels": len(labels)}
    if args.live:
        settings = get_settings()
        out["model"] = settings.gemini_model if settings.llm_provider == "gemini" else settings.anthropic_model
        hints = {domain_of(r["url"]): r.get("name_hint") or None for r in read_csv(DATA / "companies.csv")}
        runs = score_live(labels, args.pages, Extractor(settings), args.repeats, hints)
        out["runs"] = [summarize(r) for r in runs]
        out["stability"] = stability(runs)
        for i, summary in enumerate(out["runs"], 1):
            print_report(summary, f"Live run {i}/{args.repeats} ({out['model']})")
        print(spread(out["runs"]))
        print(f"\nSame domain and founder verdict in every run: {out['stability']['stable']}%"
              f"  unstable: {', '.join(out['stability']['unstable_rows']) or 'none'}")
    else:
        results = score_saved(labels, args.pages)
        out["summary"], out["rows"] = summarize(results), results
        print_report(out["summary"], "Saved answers (the ones you checked)")

    results_dir = DATA / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    path = results_dir / f"{datetime.now():%Y-%m-%d-%H%M}-{'live' if args.live else 'saved'}.json"
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved {path}")


if __name__ == "__main__":
    main()
