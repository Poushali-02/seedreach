"""Does the text seedreach reads contain the real founder? Compares the saved pages (read when the eval set was
made) with a fresh read through today's scraper, including Firecrawl and Tavily when their keys are set.

    python -m evals.coverage            # fresh read of every labelled company; no LLM call
    python -m evals.coverage --saved    # the saved pages only (free, offline)
    python -m evals.coverage --unnamed 25   # real companies where no founder was found: plain vs with helpers

No model is involved: the answer key's founder names are searched for in the text. If a founder's name is not
in the text, no prompt can find them, so this is the ceiling for "founder correct". It also counts addresses
found on the site, and how many paid calls the fresh read used.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Optional

from evals.run_evals import load_labels
from evals.snapshot import DATA
from seedreach.config import get_settings
from seedreach.intelligence.scraper import ScrapedPage, ScrapeError, Scraper
from seedreach.trace import name_in_text


def _founders(label: dict[str, str]) -> list[tuple[str, str]]:
    """The labelled founder and any other founders listed ("First Last; First Last")."""
    names = []
    if label.get("founder_first_name"):
        names.append((label["founder_first_name"], label.get("founder_last_name", "")))
    for other in (label.get("other_founders") or "").split(";"):
        first, _, last = other.strip().partition(" ")
        if first:
            names.append((first, last))
    return names


def _found(page: Optional[ScrapedPage], founders: list[tuple[str, str]]) -> Optional[bool]:
    """True when a labelled founder's name is in the page text; None when the site names no founder."""
    if not founders:
        return None
    if page is None:
        return False
    return any(name_in_text(first, last or None, page.text) for first, last in founders)


def check(labels: list[dict[str, str]], pages_dir: Path, scraper: Optional[Scraper]) -> list[dict[str, Any]]:
    rows = []
    for label in labels:
        if (label.get("right_website") or "yes").lower() == "no":
            continue  # a news article or posting: there is no company site to read
        snap = json.loads((pages_dir / f"{label['domain']}.json").read_text(encoding="utf-8"))
        saved = ScrapedPage(**snap["page"]) if snap.get("page") else None
        founders = _founders(label)
        row: dict[str, Any] = {"domain": label["domain"], "has_founder": bool(founders),
                               "saved": _found(saved, founders), "saved_emails": len(saved.mailtos) if saved else 0}
        if scraper is not None:
            try:
                fresh: Optional[ScrapedPage] = scraper.fetch(label["url"])
                row["error"] = None
            except ScrapeError as exc:
                fresh, row["error"] = None, str(exc)[:120]
            row.update(fresh=_found(fresh, founders), fresh_emails=len(fresh.mailtos) if fresh else 0,
                       read_with=fresh.read_with if fresh else "failed",
                       searched=fresh.searched_pages if fresh else [])
        rows.append(row)
    return rows


def report(rows: list[dict[str, Any]], scraper: Optional[Scraper]) -> str:
    named = [r for r in rows if r["has_founder"]]
    lines = [f"Founder name present in the text, of {len(named)} companies whose site names a founder"]
    lines.append(f"  saved pages            {sum(bool(r['saved']) for r in named)}")
    if scraper is not None:
        lines.append(f"  fresh read             {sum(bool(r['fresh']) for r in named)}")
        gained = [r["domain"] for r in named if r["fresh"] and not r["saved"]]
        lost = [r["domain"] for r in named if r["saved"] and not r["fresh"]]
        lines += [f"  gained                 {gained or 'none'}", f"  lost                   {lost or 'none'}"]
        lines.append(f"\nAddresses on the site: saved {sum(r['saved_emails'] > 0 for r in rows)} companies, "
                     f"fresh {sum(r['fresh_emails'] > 0 for r in rows)} (of {len(rows)})")
        helped = [f"{r['domain']} ({r['read_with']}{', Tavily: ' + str(len(r['searched'])) if r['searched'] else ''})"
                  for r in rows if r["read_with"] != "scraper" or r["searched"]]
        lines.append(f"Paid helpers used on: {', '.join(helped) or 'none'}")
        lines.append(f"Paid calls: Firecrawl {scraper.firecrawl.budget.used} pages, "
                     f"Tavily {scraper.tavily.budget.used} searches")
        failed = [f"{r['domain']}: {r['error']}" for r in rows if r.get("error")]
        if failed:
            lines.append("Not read: " + "; ".join(failed))
        missing = [r["domain"] for r in named if not r["fresh"]]
        lines.append(f"Founder still not in the text: {missing or 'none'}")
    return "\n".join(lines)


_FOUNDER_LINE = re.compile(r"\b(co-?founders?|founders?|gründer)\b", re.I)


def _mentions_founder(page: Optional[ScrapedPage]) -> bool:
    """The text says who founded the company (a line naming someone as founder), so the model could find them."""
    if page is None:
        return False
    return any(_FOUNDER_LINE.search(line) and re.search(r"\b[A-Z][a-z]+ [A-Z][a-z]+\b", line)
               for line in page.text.splitlines())


def unnamed(db: Path, limit: int) -> list[sqlite3.Row]:
    """Recent companies with no founder found: drafted to the team, or skipped with no address."""
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT domain, url, status, reason FROM companies WHERE founder_name IS NULL AND "
            "(status = 'drafted' OR reason LIKE 'needs contact%' OR reason LIKE 'no founder email%' "
            " OR reason LIKE 'scrape failed%') ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()


def compare_unnamed(rows: list[sqlite3.Row], plain: Scraper, helped: Scraper) -> str:
    out, before, after = [], 0, 0
    for r in rows:
        results = []
        for scraper in (plain, helped):
            try:
                page: Optional[ScrapedPage] = scraper.fetch(r["url"])
            except ScrapeError:
                page = None
            results.append(page)
        a, b = _mentions_founder(results[0]), _mentions_founder(results[1])
        before, after = before + a, after + b
        how = (results[1].read_with + (f", Tavily {len(results[1].searched_pages)}" if results[1].searched_pages else "")
               if results[1] else "not read")
        out.append(f"  {r['domain'][:28]:28} {'yes' if a else ' - ':>5} {'yes' if b else ' - ':>8}   {how}")
    return "\n".join([
        f"Companies where no founder was found ({len(rows)}): does the text name a founder now?",
        f"  {'':28} {'plain':>5} {'helpers':>8}   read with",
        *out,
        f"\n  founder named in the text: plain {before}, with helpers {after}",
        f"  paid calls: Firecrawl {helped.firecrawl.budget.used} pages, Tavily {helped.tavily.budget.used} searches",
    ])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--saved", action="store_true", help="only the saved pages (no network)")
    parser.add_argument("--unnamed", type=int, default=0, metavar="N",
                        help="N real companies from your database where no founder was found")
    args = parser.parse_args()
    if args.unnamed:
        settings = get_settings()
        plain = Scraper(settings.model_copy(update={"firecrawl_api_key": "", "tavily_api_key": ""}))
        print(compare_unnamed(unnamed(settings.db_path, args.unnamed), plain, Scraper(settings)))
        return
    labels = load_labels(DATA / "labels.csv")
    scraper = None if args.saved else Scraper(get_settings())
    print(report(check(labels, DATA / "pages", scraper), scraper))


if __name__ == "__main__":
    main()
