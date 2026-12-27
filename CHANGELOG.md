# Changelog

All notable changes to seedreach are listed here. Versions follow [semantic versioning](https://semver.org):
`0.1.x` for fixes, `0.x.0` for new features.

## [Unreleased]

### Changed
- `stack` in `profile.json` is optional. Without it, a long email leaves out "My core stack is ..."; short emails
  never used it. `Profile.stack` is then `""`.
- Drafts no longer assume you want an internship (#115). With no `ask`, the short email's last line comes from
  `role_pitch` ("I'd love to join Acme as a backend engineer. Would you be open to a quick chat?"); the default
  `subject` is now "Joining {company}", and the old "Internship inquiry - {company}" is replaced by it when
  you aren't looking for an internship. Intern openings from job boards (including Lever/Ashby roles flagged as
  internships without "intern" in the title) are named in drafts and LinkedIn notes only for profiles asking for
  one; full-time new-grad roles still are.
  New: `wants_internship()`, `matching_role()`, `Role.internship` and `Finding.role_is_internship`.

### Added
- **Emails for any kind of role, not only engineering.** What you ask for in `role_pitch` (else `intro`,
  `experience`, `stack`) decides: an engineering, AI or data profile gets the same emails as before; anyone else
  opens with an everyday question about the people who use the product, with a subject to match, instead of a
  technical one. The question is a separate small prompt that never sees the website, run only when your profile
  isn't technical or `PLAIN_OPENERS=1` (off by default); without one the email opens with a neutral line.
  An opening is named only when it's your kind of work, so a marketing candidate's email never mentions a backend
  opening. New: `seedreach.fields` (`is_technical()`, `title_fits()`, `fit()`, `fields_in()`, `role_sought()`),
  `write_plain_opener()`, `opening_line()`, `opening_for()`, `BoardCheck.best_for()` and `roles_for()`,
  `Role.to_dict()`, `Finding.openings` and `Finding.plain` (`openings`, `plain_question` and `plain_subject` in
  `to_dict()`), and `question=` / `plain_subject=` on `generate_email()` and `question=` on `generate_linkedin()`.
  `matching_role()` also drops an opening in another field.
- **`DRAFT_PATTERN_EMAILS`** (on by default, so nothing changes unless you set it to `0`): whether to draft to an
  address made from the founder's name and the format of the site's other addresses (the site shows `sam.lee@`, so
  `ada.lovelace@`). Nobody has checked that such an address exists. With `0` the company goes under *Needs a
  contact* with its LinkedIn note, like a bare guess, and no subject line is written for it. It applies to
  `find()` and `find_leads()` too. New: `EmailResult.is_pattern`.
- **No second email to a company you already wrote to yourself.** Before researching a company, and again before
  saving a draft, seedreach looks for it in your Gmail Sent and Drafts, so emails written by hand or drafted by
  another tool count too. It needs read access, used only if the saved Gmail token already has it, and reads the
  date and recipients only. If Gmail can't be read, nothing is drafted and the company is retried next run.
  `TRACK_MAILBOX=0` turns it off, and research-only pipelines and dry runs never touch the mailbox.
  New: `seedreach.outreach.already_emailed.already_emailed()` and `AlreadyEmailed`.
- **The founder's LinkedIn profile for YC companies.** The company's public YC page lists each founder's LinkedIn
  profile; `status`, `python main.py linkedin` and the digest now link to it instead of a LinkedIn search. It is
  taken for the YC founder seedreach uses, or, when the site names the founder, for the one YC founder with
  that name (no link when none or several match). Other sources, and founders YC lists no profile for, keep the
  search link. Stored in a new `founder_linkedin` column (database migration 6).
  New: `yc_founder_profiles()`, `YCFounder`, `linkedin_profile()`, `match_founder()`,
  `founder_linkedin_link()`, `Database.save_founder_linkedin()`, and `founder_linkedin` on `Finding` (also in
  `to_dict()`) and `Result`. `yc_founders()` still returns `(name, title)` pairs.
- **Guessed addresses can be verified with Tomba** (`TOMBA_VERIFY_PER_RUN`, 2 a run by default; needs Tomba
  keys). A bare `{first}@domain` guess is checked with Tomba's Email Verifier, and drafted to only when Tomba
  says the mailbox is valid. Rationed because the free plan has 50 checks a month; out of credits or rate
  limited, checks stop for the run, and an address Tomba withholds at its owner's request skips the company.
  Each check may take up to `TOMBA_VERIFY_TIMEOUT` seconds (180): Tomba asks the company's mail server.
- `looking_for` in `profile.json` (optional): the kinds of role you want, one or more of `internship`,
  `full-time`, `part-time` and `junior` (a list, or one as a string). Intern openings are named only when it
  includes `internship`. Any other value is an error. Profiles without it
  are guessed from `role_pitch`: only the role named counts (the words before a comma or "after", "with",
  "once" and the like, with bracketed asides dropped), so "a backend engineer, after my internship at Acme" is
  full-time, while "a (remote) backend intern" is an internship. `Profile.looking_for` (a tuple), `seedreach.profile.LOOKING_FOR`.
- **Startup Chronicle** (`startupchronicle.in/feed/`) is a new funding-news feed, counted as `India`.
- **Funding news has an age limit** (`FUNDING_MAX_AGE_DAYS`, 30 by default; 0 for any age): older articles are
  skipped before they are fetched, so a feed that posts rarely doesn't bring raises from months back. Articles
  with no date are kept. `funding_leads(..., max_age_days=, now=)` and `article_age_days()` take it.
- **Internship lists on GitHub** (`INTERNSHIP_LISTS`, off by default): openings from community lists such as
  `SimplifyJobs/Summer2027-Internships` are listed in the run digest under *From internship lists*, each once,
  filtered by age (`INTERNSHIP_LIST_DAYS`), location (`INTERNSHIP_LIST_REGIONS`) and capped per run
  (`INTERNSHIP_LIST_MAX`). They don't become drafts. `seedreach.sourcing.internship_lists.list_openings()` is a
  plain function for callers without Gmail, and `Pipeline.listed_internships()` records what was listed.
- `build_digest(..., listed=...)` and `build_summary(results, alert_count, listed_count)` take the new openings.
- The scheduled-runs template passes `INTERNSHIP_LISTS`, `INTERNSHIP_LIST_DAYS`, `INTERNSHIP_LIST_REGIONS`,
  `INTERNSHIP_LIST_MAX` and `FUNDING_MAX_AGE_DAYS` from the runner's repo variables.

### Fixed
- **The founder's own address is recognised by whole names.** Any address containing the founder's first name used to
  count as theirs, so `brian@` was drafted to as Ian's and `adam@` as Ada's. Now the name must stand on its own or be
  followed by the surname (`ian@`, `ian.lee@`, `ianl@`, `lee.ian@`). New: `is_theirs()`.
- `partnerships@`, `investors@`, `recruiting@`, `hiring@`, `talent@`, `newsletter@`, `finance@`, `events@` and `ir@` are
  treated as role inboxes, not people: never drafted to, and not used to guess the site's address format.
- **One bad moment no longer rules a company out for good.** A site that timed out, couldn't be reached (your own network
  being down included) or answered HTTP 408, 429 or 5xx was recorded as skipped and never read again. It is now an
  error, retried on the next run, and skipped only after failing on 3 different days. A slow DNS server also gets a
  second try before "no founder email found". New: `SiteDown` (a `ScrapeError`) and `Database.days_logged()`.
- Text from a website that looks like formatting (`[/x]`) no longer crashes the printed results or `status`.
- Tomba and Prospeo are no longer switched off for the whole run after too many requests in one second or minute.
  Tomba's free plan allows 2 lookups a minute and 5 a day, so runs stopped using it after 2. The service now rests for
  that second or minute while the run goes on with other companies (nothing waits), and is then asked again. The day's
  limit, used-up credits, a 429 that doesn't say which limit it was, and a refusal right after a rest still turn it off
  for the run. The same goes for Tomba's Email Verifier, and a refused check isn't taken from `TOMBA_VERIFY_PER_RUN`.
  The "lookups are off" log line now names the limit that was hit.
- A newer internship on a company's job board no longer hides a new-grad opening from someone who isn't asking for
  an internship: before, the draft named neither. `wants_internship()` now lives in `seedreach.fields` and can still
  be imported from `seedreach.outreach.generator`.
- A full-time "trainee" opening is named when the board says it isn't an internship: `generate_email()` and
  `generate_linkedin()` take `role_is_internship=`, and the pipeline passes what the board said.
- The scheduled-runs template passes the email-finder keys (`HUNTER_API_KEY`, `PROSPEO_API_KEY`, `TOMBA_API_KEY`,
  `TOMBA_SECRET_KEY`, `SNOV_API_USER_ID`, `SNOV_API_USER_SECRET`, `FINDYMAIL_API_KEY`) from the runner's secrets, as
  the README said it did, and offers `funding` as a source. It is pinned to v0.10.1.
- In the scheduled-runs template, the run step has its own 20-minute limit, under the job's (now 25), so a slow run
  is stopped in time for the state (`outreach.db`) to be saved and no draft is written twice on the next run.
- **Websites are only read from public addresses.** A lead's site, a page it links to or a redirect that leads to a
  private, loopback, link-local or reserved address is refused before anything is requested from it. New:
  `seedreach.net` (`public_client()`, `is_public()`) and `NotPublic`, a `ScrapeError`.
- A `*`, `#` or backtick in `profile.json` no longer stops every email with "Email contains markdown characters".
  "C#", "F#", "#1" and links such as `https://ada.dev/#/work` are kept as written, and real markdown (`**bold**`,
  `# Heading`, `* bullet`, code marks) loses its marks. A `role_pitch` such as "a C# engineer" is now named in the
  default ask, where the generic one was used before.

## [0.10.1] - 2026-12-21

A founder who opted out of Hunter is no longer reached another way.

### Fixed
- A founder who asked Hunter not to process their data (HTTP 451, `claimed_email`) is no longer reached another
  way. Hunter's answer was treated as a miss, so a later finder service, an address built from the site's format
  or a guess could still find them. Now the search stops for that company and it is skipped ("the founder asked
  an email-finder service not to process their data"), with no LinkedIn note and not listed under *Needs a contact*.
  `EmailFinder.opted_out` holds the domains this happened to in a run. An address the founder published on their
  own site is still found first, as before.

## [0.10.0] - 2026-12-17

More ways to reach a founder and more startups to find: email-finder services, optional crawlers, funding news,
a subject line per company, and seedreach as an installable package.

### Added
- Funding news as a lead source (`--source funding`, also in `all`), first written by `amit-dev01` (#102, closes
  #14): startups that just raised, from the TechCrunch startups, Inc42 and Entrackr RSS feeds. Only headlines
  announcing a raise are read, `robots.txt` is respected (RFC 9309 wildcards, checked at every redirect, and
  an unreadable one means stay away), and the company's site is a link inside the article text that the
  headline names (only the one who raised, when it says who). Inc42 and Entrackr leads count as `India` for `PREFER_REGIONS`,
  and their feeds are read first when it prefers India. Also importable: `funding_leads()`,
  `extract_company_url()`, `is_funding_title()` and `RobotRules` in `seedreach.sourcing.funding_news`.
- Investors' sites (`INVESTOR_HOSTS` in `seedreach.utils`), app-store pages, Facebook, Instagram, WhatsApp, Google
  News and Entrackr are no longer taken for a company's own site; `non_company_kind()` can now return `"investor"`.
- Email-finder services, tried in order: Hunter, Prospeo, Tomba, Snov, Findymail (each optional, by key:
  `HUNTER_API_KEY`, `PROSPEO_API_KEY`, `TOMBA_API_KEY` + `TOMBA_SECRET_KEY`, `SNOV_API_USER_ID` +
  `SNOV_API_USER_SECRET`, `FINDYMAIL_API_KEY`). Only a verified address counts (Findymail shows no verification,
  so its results are labelled `found`). Hunter was first; its notes follow.
- Hunter as an email-finder service (`HUNTER_API_KEY`, optional). It runs after the founder's own address on the
  site and before the site-format guess, and only an address Hunter verified (`valid`) is used. A 401, 403 or 429
  (bad key, rate limit, credits used up) turns it off for the rest of the run. `EmailFinder.finders` is the
  ordered list of services, so more can follow.
- A subject line for each company: a few words about their product or the engineering question in the hook
  (for example "Timeline sync with coding agents"), never job-ad wording. It comes from a separate small
  prompt that sees only the name, summary and hook, and runs only for a company with a trusted address, so
  it can't change any skip (inside the extraction prompt it made the model call more startups large). A
  subject that mentions an internship, job or role, runs over 70 characters or is missing is dropped, and
  `profile.subject` is used instead. The evals score it.
- Optional crawlers next to the scraper, each off without a key and capped per run. **Firecrawl**
  (`FIRECRAWL_API_KEY`) reads a site the plain scraper couldn't (blocked, or built by JavaScript) through the
  same parser, and never uses a page the site still refused. **Tavily** (`TAVILY_API_KEY`) finds a company's
  own team or about page when its homepage links none; results from other sites are dropped, so founder names
  still come only from the company's site. A readable site with a team link uses neither.
- `python -m evals.coverage`: whether the founder's name is in the text seedreach reads, with no model;
  `--unnamed N` compares the plain scraper with Firecrawl/Tavily on real companies where no founder was found.
- `python -m evals.outcomes`: what happened after the drafts, read from the tracker's stages in your own
  database. Bounce rate (of emails that left the mailbox) and reply rate (of emails delivered), split by where
  the address came from, lead source, whether a founder name was known, and month, plus where skipped companies are lost. Read-only; no
  answer key needed.
- Research without drafting, for programs that write the message themselves: `Pipeline.find(url)` and
  `Pipeline.find_leads(limit, source)` return a `Finding` (company, summary, hook, founder, the address and
  how far to trust it, open role, size, LinkedIn note) with the same checks as `run`, and draft nothing.
  `Pipeline(..., drafting=False)` never signs in to Gmail. `run` works exactly as before: it is now
  `research` followed by `draft`.

### Changed
- seedreach is now an installable Python package: the code moved from `src/` to `seedreach/`, and
  `pyproject.toml` has the build setup and dependencies. Other projects can
  `pip install "seedreach @ git+https://github.com/Poushali-02/seedreach@<tag>"` and import it. Inside a
  clone nothing changes: `python main.py` and `pip install -r requirements.txt` work as before.
- An installed package reads `.env`, `profile.json` and the database from the current folder, or from
  `SEEDREACH_HOME` when set. A clone keeps using its own folder.
- Contributors with open branches: change `from src.` imports to `from seedreach.`.
- `projects` in `profile.json` is optional, and so is its `Other` entry. A profile with no matching topic quotes the
  first sentence of `experience` in a short email and leaves the projects paragraph out of a long one.
  `Profile.projects` defaults to `{}` and `projects_for()` can now return `[]`. Entries that exist still need a
  paragraph, and every `keywords` topic still needs a `projects` entry.

## [0.9.0] - 2026-11-20

Replies reach your phone: a company brief when a founder answers, and your LinkedIn notes in the digest.

### Added
- A company brief when a founder replies (#16). The moment the tracker sees a new reply, seedreach reads the
  company's site and writes a short brief: what they build, stack signals, anything recent, which of your
  projects fits and why, and five questions to ask. It's sent to Telegram/Discord when set up, and
  `run`/`track --briefs DIR` writes it for the scheduled-runs template, which opens a GitHub issue that
  @-mentions you. The template now also checks for replies every 2 hours from 09:30 to 21:30 IST.
  `python main.py brief <domain>` shows it again. One alert per company, retried until it's delivered
  (and the GitHub issue until it opens); if the brief can't be written, the alert still goes out without
  it. Built from the public site only, never from your email, and with no email addresses.
- Show recent job openings from alert emails in `python main.py status` (#83).
- LinkedIn connection notes (#20). When the site names a founder, seedreach writes a connection note
  within LinkedIn's limit (`LINKEDIN_NOTE_MAX`, 200 by default; 0 turns it off) and a longer message to
  send once they accept. Both are in the run digest, so with scheduled runs they reach your phone in the
  GitHub comment; `python main.py linkedin [domain]` shows them on your computer. You paste them yourself:
  seedreach never logs in to LinkedIn.

## [0.8.0] - 2026-11-20

After the email: seedreach now sees which drafts you sent and who replied or bounced, and drafts one
follow-up for those that went quiet.

### Added
- Telegram and Discord run summaries now include the count of new job-alert openings when there are any.
  The summary contains no email addresses or apply links.
- An application tracker (#18). After every real run, and with `python main.py track`, seedreach checks your
  mailbox for each draft: still in Drafts, `sent` (a copy in Sent), `replied`, `bounced`, or `draft gone`
  (deleted, or no read access). Only a person's answer counts as a reply: a "Re:" message
  from the company's domain, not an auto-reply or a newsletter. `mark <domain> <stage>` sets stages the mailbox can't see (interview, offer,
  closed), `status` shows the counts and who replied, and `export --csv` writes it all for a spreadsheet.
  Reading Sent and the inbox uses Gmail's read-only permission only if your token already has it, so it
  never asks you to sign in again; `TRACK_MAILBOX=0` turns it off. Existing databases are upgraded in
  place when opened.
- Follow-up drafts (#17). A week after you send an email with no reply, seedreach drafts one short
  follow-up in the same Gmail conversation: a reminder, your ask and your resume. Once per company, at
  most 5 per run (`FOLLOW_UP_AFTER_DAYS`, `FOLLOW_UPS_PER_RUN`), never after a reply, a bounce or a stage
  you set yourself, and never sent. `python main.py followups --dry-run` previews them.

### Fixed
- One bad lead no longer stops a run. An unexpected error in one company is recorded as an error for
  that company (and retried next run), and the run moves on. Before, it ended the whole run, and a
  queued company that kept failing stopped every later run too. A site that redirects to an address
  that isn't a real website (such as `http://intranet/`) is now skipped as a scrape failure.
- `profile.json` with an empty entry under `"projects"` is rejected when it's loaded, instead of making
  every draft fail.
- A website can no longer add recipients to your draft. A `mailto:` link that lists several addresses
  (`mailto:someone@elsewhere.example,hello@company.com`) used to become the draft's whole To line, labelled
  "on site". Each address in a `mailto:` link is now read on its own (encoded ones like `%40` included), and
  only a single address at the company's own domain can be used.

## [0.7.0] - 2026-11-19

Fewer wasted drafts: big companies are skipped, LinkedIn job emails are read, and targets can come from a CSV.

### Added
- LinkedIn's job emails are read too (#36): with `JOB_ALERTS=1`, new internships from emails such as
  "New jobs similar to ..." (`jobs-noreply@linkedin.com`) are listed in the digest with the company,
  role, place and a plain link to the job page, without LinkedIn's tracking parts.
- Skip growth and large stage companies in leads (#2). The extractor now classifies company stage
  (`pre-seed/seed`, `early`, `growth/large`, `unknown`) while reading the site. Companies clearly past
  early stage (public companies, Series C or later, or hundreds of employees) are recorded as skipped
  before any email lookup. If the model is unsure, the company is kept. `--include-large` on `run` and
  `target` allows processing them when desired.
- `keywords` in `profile.json`: your own topics, picked by words and not by the model. With
  `"keywords": {"Sports": ["sport", "cricket"]}` and a `"Sports"` entry under `projects`, a company whose
  description has one of those words gets that paragraph (say, your internship at a sports startup)
  instead of its domain's, and is never skipped as "not software". The model's instructions are
  unchanged, so the eval scores are too.
- Import target companies from a CSV file (`main.py add-target --csv companies.csv`): reads a `url` or `website` column, dedupes against already tracked companies, skips invalid rows with a message, and prints a summary (#4).

### Changed
- The default Gemini model is now the named `gemini-3.5-flash-lite`, not the `gemini-flash-lite-latest` alias. It is the model
  the alias answered as on 15 Nov 2026, so nothing changes today; it stops the model changing silently,
  which would shift drafts and make eval scores impossible to compare. If you set `GEMINI_MODEL`
  yourself, nothing changes for you.

### Fixed
- A Gemini timeout or dropped connection stopped the whole run with a traceback. It is now retried like
  a busy server (3 times), and if it lasts, that company is reported as an error and the run moves on.

## [0.6.0] - 2026-11-14

Job portals that can't be scraped still email you: seedreach now reads those alerts.

### Added
- Job-alert emails (#36): with `JOB_ALERTS=1`, each run reads the alert emails a job portal sent you
  (Naukri so far) and lists every new internship in the digest under *From your job alerts*, with the
  company, role, place and apply link. Each opening is listed once. Off by default.
  - Needs Gmail's read-only permission, asked for only when the setting is on; the first run after
    turning it on signs you in again. On a server, replace the saved `token.json` afterwards.
  - Apply links are saved without their tracking part (it carries your portal user id).
  - These openings don't become drafts: an alert names a company, not its website.
  - `JOB_ALERT_DAYS` (3) sets how far back to look; `JOB_ALERT_INTERNSHIPS_ONLY=0` keeps every role.

## [0.5.2] - 2026-11-14

No more drafts to help desks: support inboxes are ignored, and YC companies get their founders from YC.

### Fixed
- No more drafts to support inboxes. Only a few exact names (`support@`, `billing@`, ...) were ignored, so
  addresses like `refunds@` and `loansupport@` counted as a person's own: real runs drafted to xPay's
  refunds inbox and ClickPe's loan-support inbox. Any address whose name contains a support or role word
  (support, refund, billing, customer, grievance, privacy, ...) is now ignored.
- YC companies whose site names no founder now use the founders listed on their YC page (CEO first), so
  they land under *Needs a contact* with the founder's name and a LinkedIn link instead of getting a
  draft to a team inbox.

## [0.5.1] - 2026-11-14

Your resume link is now in every draft.

### Fixed
- Short emails (the default style) now include your resume link. They showed only the first two of
  portfolio, GitHub, LinkedIn and resume, so the resume was always cut. The resume is now added after the
  two links whenever `resume` is set in `profile.json`.

## [0.5.0] - 2026-11-14

Fewer wrong companies: no drafts to companies that don't build software.

### Added
- Companies that clearly don't sell software are skipped (#46). The model already reads each site, so it
  now also says what the company mainly sells (software, hardware, services or other). A company is
  recorded as skipped, before the job board and email lookups, only when that answer isn't software
  **and** its domain is "Other", with the reason ("not a software company: sells a service (Laundry
  pickup and delivery.)"). Both must agree because the model sometimes calls an AI device "hardware"
  while filing it under AI Agents. Software sold to any industry counts as software, and when the model
  is unsure it answers software. `SKIP_NON_SOFTWARE=0` turns it off. The evals report software startups
  that would be skipped, which must stay at zero.

## [0.4.0] - 2026-11-13

The right companies: Indian and remote startups first, open internships with fresh apply links, no
drafts to generic inboxes when there's a founder to reach, and a digest of each run on your phone.

### Added
- `PREFER_REGIONS` ranks leads from every source by region, most wanted first, for example
  `PREFER_REGIONS=India,Remote` (#35): companies listing India come first, then remote ones, then the
  rest. Nothing is dropped. YC companies carry their YC regions, Hacker News roles count as `Remote`
  (that source only keeps remote roles), and Launch HN and Product Hunt leads count as the rest. Empty
  (the default) keeps the old order. The scheduled-runs template passes `YC_REGIONS` and
  `PREFER_REGIONS` from repository variables.
- `YC_REGIONS` keeps only YC companies that list one of the given regions, for example
  `YC_REGIONS=India,Remote` (#35). Names match YC's own region names whole and ignore case, so `Remote`
  doesn't also pick up `Partly Remote`. A name no company uses is logged as a warning. Empty (the
  default) keeps every region, as before.
- Drafts name an open internship when the company has one (#13). If the site links to a public Greenhouse,
  Lever or Ashby job board (on the pages already read, or once on its careers page), seedreach reads the
  board's public API and names an engineering, AI or data internship in the draft: "I saw your Backend
  Engineering Intern opening." Finance or sales internships aren't mentioned, "Internal Tools" and
  "International" don't count as internships, and a board that can't be read never stops the draft.
  `CHECK_JOB_BOARDS=0` turns it off.
- Internships first posted more than 60 days ago aren't named (`MAX_ROLE_AGE_DAYS`, 0 for no limit).
  Job boards list every posting the company hasn't taken down, and some stay up for years: Palantir's
  Lever board still lists openings from 2024. seedreach now reads each posting's date (Greenhouse
  `first_published`, Lever `createdAt`, Ashby `publishedAt`), prefers the newest, and shows the date in
  the digest and the run log. A role whose board gives no date is kept.
- `run --digest FILE` writes a short Markdown summary of the run: open internships with apply links,
  founders to reach on LinkedIn when only a generic or guessed address was found, and drafts to review.
  It holds no email addresses. The scheduled-runs template posts it as a comment on an issue titled
  "seedreach: apply and reach out" and @-mentions you, so it reaches your phone through the GitHub app
  (the workflow now needs `issues: write`). Companies skipped for lack of a good address keep their apply
  link: the job board is now read before the email checks.
- Optional run summary to Telegram and/or Discord after `run` ("3 new drafts: HillStar, Alter, Rhem Labs
  · 2 skipped"), so scheduled runs are easy to review later (#19, by @musmanghani13). Set
  `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, or `DISCORD_WEBHOOK_URL`. It lists company names and counts
  only, never founder addresses, draft text or skip reasons. Not sent on `--dry-run`; a failed send only
  logs a warning.
- With an Apollo key, companies with more than `MAX_EMPLOYEES` people (100 by default) are skipped
  before any scraping or LLM call, using Apollo's organization lookup, which the free plan allows.
  Companies Apollo doesn't know are kept, and each draft shows the stage and size it found ("Seed, ~7
  people"). Headcount is used rather than funding stage, because Apollo labels Ramp, Vercel and Stripe
  all "Venture (Round not Specified)".

### Changed
- If Apollo refuses the key (a paid-only endpoint on the free plan, or a bad key), seedreach logs it once
  and stops asking for the rest of the run, instead of failing on every company.
- No more drafts to `hello@`, `info@`, `contact@` or `team@` when the site names a founder: those
  inboxes rarely reach the founder. The company goes under *Needs a contact* instead, and `status` shows
  the founder with a LinkedIn search link so you can reach them directly. In the scheduled runner's first
  108 drafts, 41% went to such generic inboxes. Without a named founder the generic inbox is still drafted,
  and `founders@` always counts as the founders' own. `GENERIC_INBOX=always` restores the old behaviour;
  `GENERIC_INBOX=never` never drafts to one.
- Tests no longer read your `.env` or shell settings, so a personal setting such as `PREFER_REGIONS`
  can't make them fail locally.

## [0.3.2] - 2026-11-06

Gemini works again on fresh installs, and the scheduled-runs template runs only pinned code.

### Fixed
- Every Gemini call failed with `404 NOT_FOUND` on new installs. `google-genai` 3.0.0 (released
  2026-11-06) changed its default API version from `v1beta` to `v1`, where `gemini-flash-lite-latest`
  isn't available. `requirements.txt` now caps it at `<3`. If you're stuck on 3.x, set
  `GOOGLE_GENAI_API_VERSION=v1beta`.

### Changed
- GitHub Actions in `tests.yml` and the scheduled-runs template are pinned to commit IDs (with the
  version as a comment), and the template pins `SEEDREACH_REF` to the release's commit instead of its
  tag. A tag can be moved to different code; a commit can't, and the runner job holds your Gmail token.
  The template also moves to `actions/checkout` and `actions/setup-python` v7, matching `tests.yml`.

## [0.3.1] - 2026-11-03

Reach real people: no drafts to blind email guesses or to founders the site doesn't name, shorter
first emails, and no drafts for news articles or job-board pages.

### Changed
- No more drafts to bare guesses. Every address now has a confidence (`verified`, `on site`,
  `pattern from site`, `generic`, `guess`), and a `{first}@domain` guess with nothing behind it is
  recorded as "needs contact" instead of drafted; `status` lists these with the guessed address
  (#3). In v0.3.0's runs, 54% of drafts went to such guesses. `ALLOW_GUESSED_EMAILS=1` restores the
  old behaviour.
- If the site shows someone's address in a `first.last@` or `first@` format, the founder's address
  follows that format instead of being a blind guess.
- A founder the model names is only used if the site names them too; otherwise the draft greets the
  team (#32).
- Greetings and subjects drop legal endings: "Hi Vernius Systems team", not "Vernius Systems, Inc." (#32).
- Drafts are short by default (#31): the opener, who you are, the first sentence of your best-matching
  project, one ask and two links, about 100–130 words (they were about 190–220 words in 8–9
  paragraphs). `"email_style": "long"` in `profile.json` keeps the previous email; `"ask"` changes the
  last line.
- News articles and job-board pages are skipped instead of drafted (#30). Known job-board and news hosts
  (Teamtailor, Factorial, Lever, Greenhouse, TechCrunch, …) are skipped before any scraping or LLM call,
  and the model now labels every other page (`page_type`: company, news, job board, other). The skip
  reason names the company so you can add its real website with `target`. The evals report how many
  wrong-website leads are caught and how many company sites are wrongly flagged.

## [0.3.0] - 2026-11-01

Measured, then fixed: on 30 hand-checked startups, ready-to-send drafts went from 43% to 63–70% and
drafts naming a made-up founder from 11% to 0–4%.

### Added
- Evals: `python -m evals.snapshot` saves company pages and pre-fills an answer key to check by hand;
  `python -m evals.run_evals` scores extraction against it (see `evals/README.md`). Current scores are
  in the README under "How well it works". The answer key's `other_founders` column lists every other
  founder a site names (naming any of them counts as correct), and `--pages` scores another set of saved
  pages, for before/after comparisons.
- Run traces: every real run records, per company, the time each step took, LLM tokens and retries,
  pages read, whether the text was cut at the length limit, and whether a named founder appears on
  the page. `run` prints a summary at the end; `status` shows recent runs. Set
  `LLM_PRICE_INPUT_PER_M` / `LLM_PRICE_OUTPUT_PER_M` to see cost.

### Changed
- A person counts as the founder only if the site calls them a founder or co-founder; a CEO or CTO
  alone no longer does. More drafts now greet the team instead of a person.
- The scraper finds founders more often:
  - It ranks same-site links by how likely they are to name the founders: team, founders,
    leadership, "about us", "Über uns" first, then about/company/vision, then contact.
  - It matches whole words, so "how teams use X" no longer counts as a team page.
  - It skips careers, blog, press and legal pages, and reads up to 3 extra pages instead of 2.
  - Each extra page keeps its own 3,000 characters, starting at the first mention of a founder, so a
    long homepage can't push the team page out. The total limit is now 16,000 characters (was 12,000).

### For contributors
- A CLI smoke test: CI fails if `main.py` can't start.
- CONTRIBUTING and the PR template ask you to wait to be assigned before opening a PR for an issue,
  and to paste the output of a dry run.

## [0.2.0] - 2026-10-31

More places to find startups, and a project that's ready for contributors.

### Added
- Two new lead sources: the **YC directory** (`--source yc`: hiring, active YC companies of 25 people or
  fewer, remote-friendly first) and **Launch HN** (`--source launchhn`: recent launches on Hacker News).
- `--source all` (the default) now takes turns between sources instead of draining one before the next,
  and never processes the same company twice in a run.
- Dependabot: weekly grouped update PRs for Python packages and GitHub Actions. For Python it only
  changes a requirement when its `>=` range would block a new release, never just to raise minimums.
- This changelog.
- Contributor docs: `docs/ARCHITECTURE.md` (how a run works, how to add a source), a pull-request
  template and a code of conduct.

### Changed
- The scheduled-runs template (`examples/github-actions-runner.yml`) pins `SEEDREACH_REF` to a release
  instead of running `main`, because the job holds your Gmail token, and defaults to `all` sources.
- CI uses `actions/checkout` and `actions/setup-python` v7 (off the deprecated Node 20 runtime).

## [0.1.0] - 2026-10-28

First public release.

### Added
- Lead sourcing from Hacker News "Who is hiring?" threads, Product Hunt (best effort) and your own list
  (`add-target`). Sources are read lazily, so runs keep going past companies already handled.
- LLM extraction with Gemini (default, free tier) or Claude, validated against a Pydantic schema, with
  retries and timeouts for busy or slow APIs.
- Founder email discovery: Apollo (optional), `mailto:` links on the site, then an MX-checked
  `{first}@domain` guess. The source and confidence are stored for every company.
- Plain-text drafts whose project paragraph matches the company's domain, built from your `profile.json`.
- Gmail drafts only: a test fails if any code ever tries to send.
- SQLite dedupe by domain and email, so nobody is contacted twice.
- `HEADLESS` mode and a GitHub Actions template for scheduled runs from a private repo.
- Contributing guide, security policy, issue templates and CI on Python 3.10 and 3.13.

[Unreleased]: https://github.com/Poushali-02/seedreach/compare/v0.10.1...HEAD
[0.10.1]: https://github.com/Poushali-02/seedreach/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/Poushali-02/seedreach/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/Poushali-02/seedreach/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/Poushali-02/seedreach/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/Poushali-02/seedreach/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/Poushali-02/seedreach/compare/v0.5.2...v0.6.0
[0.5.2]: https://github.com/Poushali-02/seedreach/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/Poushali-02/seedreach/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/Poushali-02/seedreach/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/Poushali-02/seedreach/compare/v0.3.2...v0.4.0
[0.3.2]: https://github.com/Poushali-02/seedreach/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/Poushali-02/seedreach/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/Poushali-02/seedreach/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Poushali-02/seedreach/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Poushali-02/seedreach/releases/tag/v0.1.0
