# seedreach: notes for coding agents

seedreach finds early-stage startups that are hiring, reads their sites, finds a founder address it trusts, and
saves a Gmail **draft**. It never sends email: a person reviews and sends every draft. Keep it that way in every
change (see [CONTRIBUTING.md](CONTRIBUTING.md)).

Read [README.md](README.md) for what it does and how to run it, and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
for one run start to finish, where each piece lives and how to add a lead source.

## Layout

`main.py` is the Typer CLI. Everything else is the `seedreach` package:
`sourcing/` (where leads come from), `intelligence/` (scraper, crawlers, LLM extractor, subject lines),
`enrichment/` (email finder, company facts, job boards), `outreach/` (email generator, Gmail client),
`pipeline.py` (find → research → draft), `db.py` (SQLite, migrations through `PRAGMA user_version`),
`tracker.py` / `followups.py` / `briefs.py` (what happens after the draft), `profile.py`, `config.py`.

## Commands

```bash
pip install -r requirements.txt
pytest -q                                              # no keys needed: network and LLM calls are mocked
python main.py target https://example.com --dry-run   # one site, prints the draft, saves nothing
```

CI runs `pytest` on Python 3.10 and 3.13.

## Other projects import this package

seedreach is also a library (`from seedreach.pipeline import Pipeline, Finding`), installed from a pinned commit
or tag by other projects. So:

- New abilities go here as **plain importable functions**, not only as CLI commands.
- `Pipeline(..., drafting=False)` is research-only: use `find()` and `find_leads()`; `process()` and `run()`
  raise once they reach drafting. It skips Gmail sign-in, but research still needs an LLM key (the extractor).
  Keep the parts that need no model (sourcing, scraping, email finding, dedupe) callable on their own, so a
  caller can bring its own model.
- Don't rename or remove public functions without a CHANGELOG note: downstream code pins a commit and upgrades
  on purpose.

## Rules for changes

- **Pull request per change; `main` is protected.** CI and the Proofline review must finish, and every review
  thread must be answered and resolved, before a merge. Merge with a merge commit (`gh pr merge <n> --merge`),
  never squash or rebase, and only with the maintainer's OK.
- **Docs in the same PR:** README (including "How it works" and "Known gaps"), `.env.example`, `CHANGELOG.md`
  under Unreleased, and the pinned Roadmap issue when an issue ships. Grep the docs for the behaviour you change.
- **Versions:** decided at release from what shipped (features → 0.x.0, fixes only → 0.x.y). Don't plan numbers.
- **Evals:** never compare versions on fewer than 5 runs each: `python -m evals.run_evals --live` (5 runs by
  default; without `--live` it only re-scores saved answers). Single runs of the same code have differed by 17
  points. The free Gemini tier allows about 500 requests a day, so budget runs.
- **Founder names come only from the company's own site,** with one deliberate exception: for a YC lead whose
  site names no founder, the company's YC directory page (`yc_founders`). Other third-party pages may help find
  pages, never the founder. Draft only to an address the email finder trusts; never to a role inbox or a
  do-not-contact address.
- **No real people or companies in tests or docs** that aren't already public examples: use Acme, Shiplog, Ada.
- **No secrets in git or output.** `.env`, `credentials.json`, `token.json`, `profile.json` and `outreach.db`
  are git-ignored and stay that way.
- **No AI attribution** in commits or PR descriptions.
