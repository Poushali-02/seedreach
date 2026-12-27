# How seedreach works

A guide for contributors: what happens during a run, where each piece lives, and how to add a new
lead source.

## One run, start to finish

```
python main.py run --limit 5
        │
        ▼
 queued targets (add-target) ──┐
                               ├─▶ lead ─▶ scrape site ─▶ LLM reads it ─▶ find founder email ─▶ write draft ─▶ Gmail draft
 sources take turns ───────────┘          (scraper)      (extractor)      (email_finder)        (generator)    (gmail_client)
 yc · launchhn · hn · producthunt · funding                                                                          │
                                                                                                                     ▼
                                                                                                     SQLite: drafted / skipped
```

1. **Leads.** `Pipeline.run` (in `seedreach/pipeline.py`) first processes companies queued with `add-target`,
   then pulls leads from the sources, one from each in turn (`interleave`). With `PREFER_REGIONS` set,
   `ranked_interleave` takes the best-ranked lead waiting at the front of any source instead (for example
   India first, then remote). Companies already in the database, or already seen in this run, are skipped
   at no cost.
2. **For each lead**, `Pipeline.process` runs two steps. `research` does steps 1 to 6 below and returns a
   `Finding` (or a skip); `draft` does 7 and 8. `Pipeline.find` and `find_leads` run `research` only, for
   callers that write the message themselves (`drafting=False` never signs in to Gmail):
   1. Normalises the URL to a domain and checks the database. A company that was drafted or skipped
      before counts as a `duplicate` and is never contacted twice. With Gmail read access, a company you
      already wrote to yourself is skipped here too, before anything is spent on it, and `draft` asks once more
      when the address and any redirect to another domain are known (`seedreach/outreach/already_emailed.py`: Sent and Drafts, headers only).
   2. With an Apollo key, looks up the company's headcount and skips it if it's over `MAX_EMPLOYEES`,
      before any scraping or LLM call (`seedreach/enrichment/company_facts.py`). Unknown companies are kept.
   3. Scrapes the homepage plus up to three Team, About or Contact pages (`seedreach/intelligence/scraper.py`).
      Optional paid helpers (`seedreach/intelligence/crawlers.py`), each off without a key and capped per run:
      Firecrawl reads the site when the plain scraper failed or got almost no text (blocked, or built by
      JavaScript), through the same parser, and a page the site still refuses is never used; Tavily searches
      the company's own site for a team or about page when the homepage links none, ranked by the same rules
      as homepage links. Both are recorded in the event log. A site that is down (no answer, HTTP 408, 429 or 5xx:
      `SiteDown`) is retried on later runs and skipped after 3 different days; one that can't be read is skipped at once.
   4. Asks the LLM for a structured `CompanyProfile`: name, summary, domain, founder name, what the
      company sells and a one-line technical opener (`seedreach/intelligence/extractor.py`). The output is
      validated with Pydantic and retried once if invalid. A news article or job posting is skipped, and
      so is a company that clearly isn't software (`clearly_not_software`: not software **and** domain
      "Other", unless `SKIP_NON_SOFTWARE=0`). Companies the model reads as clearly past early stage
      (`stage == "growth/large"`) are skipped as well, unless `--include-large` was given. A founder the
      page doesn't actually name is dropped; for a YC lead whose site names none, the founders on its YC
      page are used (`yc_founders`, CEO first).
   5. If the site links to a Greenhouse, Lever or Ashby job board, reads it for open internships and
      picks one in the candidate's kind of work (`seedreach/fields.py`; engineering, AI and data for a technical
      profile) posted in the last `MAX_ROLE_AGE_DAYS` (60) days (`seedreach/enrichment/job_boards.py`). All recent
      ones are kept on `Finding.openings`, so shared research can name a different one per person (`opening_for`). This happens before the email checks, so a company skipped for
      lack of an address still keeps its apply link. A board that can't be read is logged with a reason.
   6. Finds an email, best first: Apollo-verified (if configured), the founder's own address on the
      site, the founder's name in the site's address format, anyone's address on the site, a generic
      inbox (`seedreach/enrichment/email_finder.py`). Support and role inboxes (`refunds@`, `support@`,
      `partnerships@`, ...) are never used (`is_role_inbox`). A bare `{first}@domain` guess is recorded as
      "needs contact" instead of drafted, unless `ALLOW_GUESSED_EMAILS` is set. So is a generic inbox
      (`hello@`, `info@`) when a founder is known, unless `GENERIC_INBOX` says otherwise, and an address in the
      site's format when `DRAFT_PATTERN_EMAILS=0` (by default it is drafted).
      Only a company that passes all of this gets a subject line, from a separate small prompt that sees
      the name, summary and hook, never the site (`seedreach/intelligence/subject.py`). Kept apart from
      step 4 on purpose: inside it, the subject changed the stage judgement. A subject with job-ad wording,
      over 70 characters or missing is dropped and `profile.subject` is used.
      For a candidate who isn't technical (`is_technical`), or always with `PLAIN_OPENERS=1`, a second small
      prompt writes an everyday question and subject (`seedreach/intelligence/plain_opener.py`), from the same
      stored facts, so it can also be written later. The code, not the model, picks what each one asks about.
   7. Writes a plain-text draft from your `profile.json`, choosing the project paragraph that matches
      the company's domain and naming the open internship, if any and if `role_pitch` asks for one
      (`seedreach/outreach/generator.py`).
   8. Saves it to Gmail Drafts (`seedreach/outreach/gmail_client.py`) and records it in SQLite (`seedreach/db.py`).
3. The run stops after `--limit` drafts, or after `limit × 6` attempts to cap LLM spend.
4. **With `JOB_ALERTS=1`**, the run then reads your job-alert emails from the last `JOB_ALERT_DAYS`
   (`seedreach/sourcing/job_alerts.py`, one parser per sender; Gmail read-only scope). New internships go into
   the digest with their apply links and are remembered in the `alert_jobs` table so each is listed
   once. They don't enter the pipeline above: an alert names a company, not its website.
5. **The tracker** (`seedreach/tracker.py`, unless `TRACK_MAILBOX=0`) checks every drafted company still in
   play: a draft that left Drafts was sent or deleted; with Gmail read access (only if the token already
   has it), a message in Sent to that address marks it `sent`, then a "Re:" message from the company's domain
   that isn't automatic or bulk mail `replied`, and a delivery failure naming it `bounced`. Stages set with `mark` (interview, offer, closed) are never
   changed. `track` runs the same check on its own.
   **Reply alerts** (`seedreach/briefs.py`, `deliver_replies`) run after the tracker on every real `run` and
   `track`, for each company with `replied_at` set and no `reply_alerted_at` (from the database, not this
   run's changes, so a failed alert is retried). The site is scraped again and `Extractor.ask` fills a
   `CompanyBrief` schema (what they build, up to 5 stack signals, up to 3 recent items, your closest
   project, exactly five questions; out-of-bounds answers are refused and retried once). The brief is saved
   as JSON only when generation worked; otherwise the alert goes out without it. With `--briefs DIR` the
   alert is written as `<domain>.md` first; if that fails nothing is sent and it stays due. Then it's
   printed and sent with `send_summary` (cut to Telegram's and Discord's limits in UTF-16 units), and the
   company is marked alerted. The scheduled-runs template keeps `<domain>.md` in the state branch until its
   GitHub issue opens. Briefs never read email text; addresses and `@` mentions are taken out.
6. **Follow-ups** (`seedreach/followups.py`): for companies in the `sent` stage for `FOLLOW_UP_AFTER_DAYS`
   with no follow-up yet, one short draft (`generate_followup`) joins the first email's Gmail thread
   (the thread id, `In-Reply-To`/`References`, and the same subject), at most `FOLLOW_UPS_PER_RUN` a run.
7. **After the run**, `run --digest FILE` writes the digest (`seedreach/digest.py`): roles to apply for,
   founders to reach on LinkedIn, drafts to review, and each named founder's LinkedIn note and after-accept
   message (folded), with no email addresses; the scheduled-runs
   template posts it as a GitHub issue comment. If Telegram or Discord is configured, a one-line summary
   is sent too (`seedreach/notify.py`).

### What gets recorded

| Outcome | When | Recorded? |
|---|---|---|
| `drafted` | A draft was saved to Gmail | Yes, never processed again |
| `skipped` | Site unreachable, or no email found | Yes, never retried (unless `target --force`) |
| `duplicate` | Already in the database | No, nothing to do |
| `error` | LLM or Gmail outage, or any unexpected exception in that company (logged as an `ERROR` event; the run moves on to the next company) | **No**, so it's retried next run |

`--dry-run` prints drafts and records nothing.

A drafted company also has a **stage** (columns `stage`, `stage_source`, `stage_at`, `sent_at`,
`replied_at`): empty while the draft is in Drafts, then `sent`, `replied` or `bounced` from the mailbox,
`draft gone` when the draft left Drafts with no sent copy found, or `interview`/`offer`/`closed` set with
`mark`. Schema changes to existing tables go in `MIGRATIONS` in `seedreach/db.py`, counted by
`PRAGMA user_version`, so older databases (the runner's included) catch up when opened. Migration 2 adds
`followup_draft_id` and `followed_up_at`, which keep follow-ups to one per company. Migration 3 adds
`linkedin_note` and `linkedin_message` (`generate_linkedin`, saved on real runs for companies with a named
founder and shown by `linkedin`). Migration 4 adds `reply_brief` and `briefed_at`; migration 5 adds `replied_by` (the sender's
display name) and `reply_alerted_at`, marking replies seen before it as already alerted.

## Where things live

All the code is in the `seedreach` package, so other projects can install and import it. `main.py` stays
at the top as the CLI. Settings and files are read from the clone, or, for an installed package, from the
current folder or `SEEDREACH_HOME` (`find_root` in `seedreach/config.py`).

| Path | Responsibility |
|---|---|
| `main.py` | Typer CLI: `run`, `target`, `add-target`, `status`, `track`, `brief`, `mark`, `export`, `followups`, `linkedin` |
| `seedreach/config.py` | Settings from `.env` (Pydantic `BaseSettings`) |
| `seedreach/profile.py` | Loads and validates `profile.json` (your details) |
| `seedreach/db.py` | SQLite: companies, statuses, event log, dedupe, run traces |
| `seedreach/trace.py` | `Trace`: one company's run, step by step (time, tokens, pages read, text cut, founder on the page) |
| `seedreach/pipeline.py` | Orchestration, source registry (`build_providers`), `interleave` |
| `seedreach/digest.py` | The run digest (`run --digest`): roles to apply for, founders to reach, drafts to review |
| `seedreach/notify.py` | The optional one-line run summary to Telegram or Discord |
| `seedreach/tracker.py` | Where each drafted company stands after the draft (sent, replied, bounced), read from the mailbox |
| `seedreach/briefs.py` | The company brief sent when a founder replies (#16), to Telegram/Discord and a GitHub issue |
| `seedreach/followups.py` | One follow-up draft per quiet company, in the same Gmail thread as the first email |
| `seedreach/sourcing/` | Lead sources: one module per source |
| `seedreach/intelligence/` | `scraper.py` (HTML to text) and `extractor.py` (LLM to `CompanyProfile`) |
| `seedreach/net.py` | The HTTP client the scraper uses: public addresses only, checked at every redirect |
| `seedreach/enrichment/` | `email_finder.py`, `job_boards.py` (open internships on public job boards) and `company_facts.py` (company size from Apollo) |
| `seedreach/outreach/` | `generator.py` (email, follow-up and LinkedIn note text) and `gmail_client.py` (creates drafts, never sends; reads job-alert emails only with `JOB_ALERTS=1`, and message dates for the tracker only if the token already allows reading) |
| `tests/test_core.py`, `tests/test_job_boards.py` | Tests; every network and LLM call is faked (job-board fixtures are recorded real responses) |

## Adding a lead source

Every source turns some public listing into `Lead`s that point at a **company's own website**. The
rest of the pipeline is shared. `seedreach/sourcing/launch_hn.py` and `seedreach/sourcing/yc_directory.py` are
short, complete examples.

1. **Create `seedreach/sourcing/<name>.py`** with a subclass of `BaseSourcingProvider`:

   ```python
   class ExampleProvider(BaseSourcingProvider):
       name = "example"

       def __init__(self, settings: Settings, client: Optional[httpx.Client] = None) -> None:
           self.settings = settings
           self.client = client or httpx.Client(timeout=settings.http_timeout)

       def iter_leads(self) -> Iterator[Lead]:
           try:
               resp = self.client.get(API)
               resp.raise_for_status()
               items = resp.json()
           except (httpx.HTTPError, ValueError) as exc:
               log.warning("Example source unavailable: %s", exc)
               return                      # never raise: other sources keep going
           for item in items:
               if item.get("website"):     # only leads with the company's own site
                   yield Lead(url=item["website"], source=self.name,
                              name_hint=item.get("name"), context=item.get("tagline"))
   ```

   Rules:
   - **Yield lazily**, best leads first. The pipeline may read far past the first few to find
     companies it hasn't handled.
   - **Never raise** on network or parsing problems: log a warning and stop.
   - **Only yield company websites**, never job boards, GitHub, social networks or news articles.
     `is_company_host` in `seedreach/utils.py` filters common non-company hosts (job boards, news,
     investors, socials, app stores). `seedreach/sourcing/funding_news.py` shows how to find a company's
     link inside a news article.
   - Use official APIs or feeds. Don't scrape sites whose terms forbid it (LinkedIn, Wellfound, X).
2. **Register it** in `build_providers` in `seedreach/pipeline.py`, and add its name to the `--source`
   help text in `main.py`.
3. **Make it configurable** if it needs settings: add a field to `seedreach/config.py` and a line to
   `.env.example`.
4. **Test it** with a fake client instead of the network. See `_FakeResponse` and the YC and Launch HN
   tests in `tests/test_core.py`.
5. **Try it for real:** `python main.py run --limit 2 --dry-run --source <name>`.
6. **Document it** in the README's "How it works" list and in `CHANGELOG.md` under Unreleased.
