<p align="left">
  <img src="docs/logo.png" alt="SeedReach" width="96">
</p>

# seedreach

[![tests](https://github.com/Poushali-02/seedreach/actions/workflows/tests.yml/badge.svg)](https://github.com/Poushali-02/seedreach/actions/workflows/tests.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-orange.svg)](LICENSE)
[![XERJ Corpus Hub contributor](https://hub.xerj.org/contributors/Poushali-02/badge.svg)](https://hub.xerj.org/contributors/Poushali-02)

Finds early-stage startups that are hiring, reads what they build, finds a founder's email, and saves a
personalised cold email to your **Gmail Drafts**. You review it and press Send. It never sends anything itself.

![seedreach live run: leads stream through the terminal while drafts land in Gmail](docs/demo.gif)

[Watch the full 80-second demo with sound (MP4)](https://github.com/Poushali-02/seedreach/releases/download/v0.1.0/seedreach-demo.mp4)

> **Status:** early (v0.10). Built for my own internship search and maintained in my spare time.
> Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md).

A CLI that finds early-stage startups, reads their website with an LLM, finds a founder's email, and
saves a personalized plain-text cold email to your **Gmail Drafts** for you to review and send yourself.

It is built for people looking for internships or early jobs at small startups. You describe yourself once
in `profile.json`, and every draft picks the project of yours that best matches the company's domain.

**It never sends email.** The Gmail client only calls `drafts().create`, and a test fails if a `send`
call is ever added. Every message waits in your Drafts until you read it and press Send.

```
sources (YC / HN / Product Hunt / funding news / manual) -> scraper -> LLM extractor -> email finder
        -> email generator -> Gmail draft -> SQLite (dedupe + status)
```

## Responsible use

This tool writes email to real people, so please use it with care:
- Read every draft before sending, and fix anything the model got wrong (founder names especially).
- Keep volume low and relevant. Send to people you have a real reason to contact, not to everyone you can find.
- Guessed addresses (`{first}@domain`) are unverified. Check them.
- You are responsible for following email and privacy laws where you and your recipients live
  (for example CAN-SPAM, GDPR). Honour any request to stop contacting someone.

## Requirements

- Python 3.10 or newer
- A Gmail account
- A Google Cloud project (free) for Gmail access
- An LLM API key: Gemini (free tier available) or Anthropic

## Setup

### 1. Install

```bash
git clone <your-fork-url>
cd seedreach
python -m venv .venv
# Windows PowerShell:  .venv\Scripts\Activate.ps1
# macOS / Linux:       source .venv/bin/activate
pip install -r requirements.txt
```

On Windows, keep the project in a short path such as `C:\dev\seedreach`. Very long folder
paths make `pip` fail inside the venv.

### 2. Describe yourself in `profile.json`

```bash
cp profile.example.json profile.json     # Windows: copy profile.example.json profile.json
```

Edit `profile.json`. It is git-ignored, so your details stay on your machine.

| Field | Required | What it is |
|---|---|---|
| `name` | yes | Your full name. The first word is used in the intro. |
| `intro` | yes | Completes "I'm Alex, ..." e.g. `a Computer Science student (graduating 2028) based in Lisbon`. |
| `role_pitch` | yes | Completes "I'd love to join Company as ..." e.g. `a remote Backend intern.`, `a backend engineer.` or `a marketing intern.` Also the short email's ask when `ask` is unset, and what decides whether your emails ask an engineering question or an everyday one (see *Any kind of role* under How it works). |
| `looking_for` | no | The kinds of role you want, one or more of `internship`, `full-time`, `part-time` and `junior` (an entry-level full-time role): `["internship", "part-time"]`, or one as a plain string. Intern openings on a company's job board are named in a draft only when it includes `internship`; new-grad and junior openings always are. Without `internship`, the old *Internship inquiry* subject is replaced. Left out, it is guessed from `role_pitch`: only the role you name counts (the words before a comma or "after", "with", "once" and the like; bracketed asides are ignored), so `a backend engineer, after my internship at Acme` is full-time. |
| `experience` | yes | One or two sentences about your most relevant experience. (long emails) |
| `stack` | no | Your core technologies, as a phrase. Left out, a long email has no stack sentence. (long emails) |
| `projects` | no | Paragraphs per company domain: `DevTools`, `Fintech`, `AI Agents`, `B2B SaaS`, and an `Other` fallback. Short emails use the **first sentence of the first paragraph**, so make that sentence your strongest proof (e.g. `I built ExampleCRM, ...`). Without a matching topic or `Other`, a short email quotes the first sentence of `experience` and a long one leaves the projects paragraph out. |
| `keywords` | no | Your own topics, e.g. `{"Sports": ["sport", "cricket"]}` with a `"Sports"` entry under `projects`. When one of the words is in what the company does (whole words, plurals too), that entry is used instead of the domain's, and the company is never skipped as "not software". Use it where your experience beats a project, e.g. an internship in that field. |
| `portfolio`, `github`, `linkedin`, `resume`, `phone` | no | Shown at the bottom. Blank ones are left out. |
| `subject` | no | Fallback subject line, used only when the model gives no usable subject for a company (each company normally gets its own, about their product); `{company}` is replaced with the company name. Default: *Joining {company}*. The old default, *Internship inquiry - {company}*, is replaced by it when you're not looking for an internship (`looking_for`). |
| `closing` | no | The closing line before your links. (long emails) |
| `email_style` | no | `short` (default, about 100–130 words: opener, who you are, one project, one ask, two links and your resume) or `long` (every section above). |
| `ask` | no | The short email's last line; `{company}` is replaced. Default: built from `role_pitch`, *I'd love to join {company} as <role_pitch>. Would you be open to a quick chat?*, or *Would you be open to a quick chat about joining {company}?* when `role_pitch` is empty or has Markdown characters. |

Plain text only: emails must not contain `*`, `#` or backticks, and the generator refuses to build a draft
that does.

### 3. Add an LLM API key

```bash
cp .env.example .env                     # Windows: copy .env.example .env
```

**Option A: Gemini (free tier).** Create a key at https://aistudio.google.com/apikey and set
`GEMINI_API_KEY=` in `.env`. This is the default (`LLM_PROVIDER=gemini`).

**Option B: Anthropic.** Create a key at https://console.anthropic.com (prepaid credits), then set
`LLM_PROVIDER=anthropic` and `ANTHROPIC_API_KEY=`.

| Variable | Default | Notes |
|---|---|---|
| `LLM_PROVIDER` | `gemini` | `gemini` or `anthropic` |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | A named model, so drafts and eval scores don't change when Google moves its `-latest` aliases (on 15 Nov 2026, `gemini-flash-lite-latest` answered as this model). When Google retires it, or requests keep failing as "busy", set another model id from AI Studio. |
| `ANTHROPIC_MODEL` | `claude-haiku-5-5` | Any Claude model id |
| `APOLLO_API_KEY` | empty | Optional. Apollo's person lookup is a paid-plan API, so most people leave it blank. |
| `HUNTER_API_KEY` | empty | Optional. Hunter finds a founder address the site doesn't show. Free plan: 50 a month; a miss costs nothing. |
| `PROSPEO_API_KEY`, `TOMBA_API_KEY` + `TOMBA_SECRET_KEY`, `SNOV_API_USER_ID` + `SNOV_API_USER_SECRET`, `FINDYMAIL_API_KEY` | empty | Optional. More finder services, tried after Hunter in this order. Free plans: about 25 to 100 lookups a month each; a miss costs nothing. |
| `TOMBA_VERIFY_PER_RUN` | `2` | With Tomba keys: how many guessed `{first}@domain` addresses a run checks with Tomba's Email Verifier (free plan: 50 a month, 10 a day). Only a mailbox Tomba calls valid is drafted to. `0` turns it off. |
| `TOMBA_VERIFY_TIMEOUT` | `180` | Seconds to wait for one of those checks. They are slow because Tomba asks the company's mail server; its docs say to allow 180. |
| `FIRECRAWL_API_KEY` | empty | Optional ([firecrawl.dev](https://www.firecrawl.dev), free tier about 1,000 credits a month). Reads a site the plain scraper couldn't (blocked, or built by JavaScript); a readable site never uses it. |
| `FIRECRAWL_PAGES_PER_RUN` | `20` | Most Firecrawl page reads in one run (1 credit each) |
| `TAVILY_API_KEY` | empty | Optional ([tavily.com](https://tavily.com), free tier about 1,000 credits a month). When a homepage links no team or about page, searches the company's own site for one. Only pages on that site are read. |
| `TAVILY_SEARCHES_PER_RUN` | `3` | Most Tavily searches in one run (low until it shows results) |

### 4. Set up Gmail access (`credentials.json`)

1. Go to https://console.cloud.google.com and create a project (any name).
2. Open **APIs & Services > Library**, search for **Gmail API**, and click **Enable**.
3. Open **Google Auth Platform** (or APIs & Services > OAuth consent screen) and click **Get started**:
   - Enter an app name and your email, choose **External**, finish the wizard.
4. **Audience > Test users > Add users**: add the Gmail address you will draft from.
5. **Data access > Add or remove scopes**: add `https://www.googleapis.com/auth/gmail.compose`
   (paste it under "Manually add scopes" if the list is empty), then **Update** and **Save**.
6. **Clients > Create client**: choose **Desktop app**, create it, and click **Download JSON**.
7. Save the file as `credentials.json` in the project folder, next to `main.py`.

On the first real run, a browser opens for consent. Google warns the app is unverified because it is your
own test app. Choose **Advanced > Go to (app name)**. A `token.json` is saved so you are not asked again.

While the consent screen is in **Testing** mode, Google expires the login after 7 days. If you see an
auth error later, delete `token.json` and run again. Do not click "Publish app": you do not need it for
personal use.

`profile.json`, `.env`, `credentials.json`, `token.json` and `outreach.db` are all git-ignored.

## Usage

```bash
# Try one site without Gmail or the database: prints the draft
python main.py target https://example-startup.com --dry-run

# Try many: finds leads and prints drafts, saving nothing
python main.py run --limit 10 --dry-run

# Real run: saves drafts to Gmail and records each company so it is never drafted twice
python main.py run --limit 5
python main.py run --limit 5 --source yc          # all | yc | launchhn | hn | producthunt | funding
python main.py run --limit 5 --digest digest.md   # also write a short summary: roles to apply for, founders to reach

# Queue your own list; the next `run` processes these before sourced leads
python main.py add-target site1.com site2.io
python main.py add-target --csv companies.csv   # reads a url or website column (see examples/targets.example.csv)

# One specific startup, start to finish
python main.py target https://example-startup.com

# Totals, the tracker, recent companies, recent job alerts, recent runs (tokens, cost, time) and the event log
python main.py status

# The tracker: check now which drafts you sent and which got a reply or bounced (every real `run` does this too)
python main.py track
python main.py brief example-startup.com            # the company brief written when they replied
python main.py mark example-startup.com interview   # stages the mailbox can't see: interview, offer, closed
python main.py export --csv tracker.csv              # every draft and its stage, for a spreadsheet
python main.py followups --dry-run                   # preview the follow-ups due (every real `run` drafts them too)

# LinkedIn: connection notes to paste yourself, and the message to send once they accept
python main.py linkedin
python main.py linkedin example-startup.com
```

Then open Gmail > Drafts, review each draft, and send the ones you like yourself.

### Track what happens after the draft

After every real `run`, and whenever you run `python main.py track`, seedreach looks at your mailbox for
each company it drafted to and records where it stands:

| Stage | How it's known |
|---|---|
| (drafted) | The draft is still in Gmail > Drafts |
| `sent` | The draft left Drafts, and Sent has a message to that address since the draft was made |
| `replied` | Someone at the company answered: a "Re:" message from their domain after you sent yours. Auto-replies and product newsletters don't count |
| `bounced` | Gmail's delivery-failure notice names that address |
| `draft gone` | The draft left Drafts, but no sent copy was found (you deleted it, or seedreach can't read mail) |
| `interview`, `offer`, `closed` | You set these yourself with `mark`; the tracker never changes them |

- **Reading mail is optional.** Gmail deletes a draft once it's sent, so "the draft is gone" needs only the
  draft permission seedreach already has. Seeing Sent, replies and bounces needs Gmail's read-only
  permission. The tracker uses it **only if your saved Gmail token already has it** (turning on
  `JOB_ALERTS=1` once gives it), so it never asks you to sign in again. It reads message dates only, never
  the text of your emails.
- **It also stops second emails.** With the same read permission, seedreach looks in Sent and Drafts before it
  researches a company, and again before it saves a draft. If you already wrote to someone there, by hand or
  with another tool, the company is skipped ("already emailed on 2026-12-01"). It reads the date and recipients
  only. If Gmail can't be read at that moment, nothing is drafted and the company is tried again next run.
- `mark` takes any of the stages above, for example to record a reply that came from a different address.
- `status` shows how many companies are at each stage, plus the ones that replied or moved on.
- `export --csv` writes every draft with its stage and dates. The file holds email addresses, so keep it
  out of git.
- `TRACK_MAILBOX=0` turns the tracker and the check for earlier emails off.

### Follow-ups

A week after you send an email with no reply, seedreach drafts one short follow-up in the **same Gmail
conversation**, so the founder sees it under your first email:

```text
Re: Remote Backend/AI engineering internship - Acme

Hi Ada,

Following up on my email from 14 November, in case it got buried. <your ask from profile.json>

Resume: https://...

Thanks,
Your Name
```

- **Only for the tracker's `sent` stage**: a reply, a bounce, or a stage you set with `mark` (interview,
  closed...) means no follow-up. So it needs the tracker's read access.
- **Once per company**, oldest first, at most `FOLLOW_UPS_PER_RUN` (5) per run, after `FOLLOW_UP_AFTER_DAYS`
  (7) days. `FOLLOW_UP_AFTER_DAYS=0` turns follow-ups off.
- It's a draft like everything else: read it, edit it, and send it yourself, or delete it.
- `python main.py followups --dry-run` shows what would be drafted; `followups` drafts them now.

### When a founder replies: a company brief on your phone

The moment the tracker sees a new reply, seedreach reads the company's site again and writes a short
brief to prepare with:

- what they build, and for whom
- signs of their stack and architecture, only as the site shows them
- anything recent on the site (launches, releases, funding)
- which of your projects is closest to their work, and why
- five specific questions to ask

It reaches you right away:

- **Telegram or Discord**, if you set them up (see "Run it on a schedule"), as one message.
- **A new GitHub issue** in your runner repo, titled e.g. *Ada at Shiplog replied*, which @-mentions
  you so the GitHub mobile app notifies you. The scheduled-runs template checks for replies every 2 hours
  from 09:30 to 21:30 IST, and once more with the 09:00 daily run. If the issue can't be opened, it's
  tried again on the next run.
- On your computer, `python main.py brief <domain>` shows it again; `--new` writes a fresh one.

If the brief can't be written (the site is down or the LLM fails; with `track`, also no LLM key or an
unreadable `profile.json`), the alert still goes out, saying so, and `python main.py brief <domain>` writes
the brief later. `run` needs the key and `profile.json` to start at all, so it sends nothing without them. An alert is tried
again on the next run until it reaches you somewhere: its GitHub issue file is written (the issue itself is
retried until it opens), or Telegram/Discord accepted it. If you have neither set up, printing it in the
terminal counts.

Each company gets one brief. It's built from the company's public website and your profile only: seedreach
never reads the reply itself, and the brief contains no email addresses. It never answers for you, either:
reply from Gmail. Afterwards, `mark <domain> interview` (or offer, closed) keeps the tracker up to date.

### LinkedIn connection notes

When the site names a founder, seedreach also writes a LinkedIn **connection note** and a longer message to
send **once they accept**. It never logs in to LinkedIn or sends anything there: you paste them yourself.

```text
Hi Ada, I'm Alex, a Computer Science student based in Lisbon. I was curious how Shiplog diffs release
notes across monorepo packages. Would love to connect.
```

- The note is at most `LINKEDIN_NOTE_MAX` characters (200, a free account's limit; 300 with Premium). It
  shortens the email's opening line to a whole clause rather than cutting a word, and drops it when it
  doesn't fit. `LINKEDIN_NOTE_MAX=0` turns notes off.
- The after-accept message is the short email as a message: "thanks for connecting", the opener, one
  project, your ask and links, signed with your first name.
- It's written for every company that passes the filters and names a founder, drafted or not (no address
  found, or *Needs a contact*), on real runs only: a dry run shows it without saving it.
- **On your phone:** with scheduled runs, the digest comment on GitHub has a *LinkedIn notes* section:
  each founder's LinkedIn link, the note to copy, and the after-accept message folded underneath. No laptop
  needed.
- **The link to each founder:** for a YC company, the founder's own LinkedIn profile from the company's public YC
  page (when the site names a founder, only if exactly one YC founder has that name). Otherwise, and when YC lists
  no profile, a LinkedIn people search by name and company.
- On your computer, `python main.py linkedin` lists the latest notes with that link to each founder;
  `python main.py linkedin <domain>` adds the after-accept message.

## How it works

- **YC directory** (`yc`): Y Combinator companies marked as hiring, active and small (25 people or fewer,
  `YC_MAX_TEAM_SIZE`), remote-friendly ones first, then the newest batches. Data comes from the
  community-maintained [yc-oss](https://github.com/yc-oss/api) mirror of YC's public directory.
  To keep only some regions, set `YC_REGIONS`, for example `YC_REGIONS=India,Remote`. Use YC's own
  region names: `India`, `South Asia`, `Remote`, `Fully Remote`, `Partly Remote`, `America / Canada`,
  `Europe` and so on. A name that no company uses is reported as a warning, so typos don't go unnoticed.
- **Launch HN** (`launchhn`): startups announcing their launch on Hacker News in the last 120 days
  (`LAUNCHHN_LOOKBACK_DAYS`), using the company link from the post.
- **Mixing** (`all`, the default): sources take turns, so one run draws on all of them, and no company is
  processed twice in a run.
- **Ranking by region** (`PREFER_REGIONS`, off by default): list regions most wanted first, for example
  `PREFER_REGIONS=India,Remote`. Companies listing the first come first, then the second, then the rest;
  nothing is dropped (use `YC_REGIONS` to drop). Only YC lists regions, using the names above; Hacker News
  roles are remote-only, so they count as `Remote`; funding news from Inc42, Entrackr and Startup Chronicle counts as `India`;
  Launch HN, Product Hunt and TechCrunch leads count as the rest.
  A YC company listing both `India` and `Remote` ranks as `India`.
- **Hacker News** (`hn`): finds the latest two "Ask HN: Who is hiring?" threads, then searches their comments for
  remote roles mentioning backend, Python, AI/ML, intern, forward-deployed or systems. Links to job boards
  are ignored; only the company's own site is used. (The `whoishiring` account only posts the thread, so
  searching its own comments returns nothing; the job posts are replies by other users.)
- **Product Hunt**: reads the public feed and follows each post's outbound link. Best effort: Product Hunt
  sometimes blocks scrapers, in which case this source yields nothing.
- **Funding news** (`funding`, first written by `amit-dev01`): startups that just raised, from the RSS feeds of
  TechCrunch (startups), Inc42, Entrackr and Startup Chronicle. Only items whose headline announces a raise are read (funding,
  seed or Series A, or "raises", "bags", "secures" or "nabs" with an amount), and only where the site's
  `robots.txt` allows it, checked again at every redirect, and only articles published in the last
  `FUNDING_MAX_AGE_DAYS` (30; 0 for any age; an undated item is kept), checked before the article is fetched; a site whose `robots.txt` can't be read is left
  alone. The company's site is a link **inside the article text** whose name or domain the headline mentions,
  and only the one who raised when it says who ("Acme raises $5M from Shiplog Capital": Acme, never
  Shiplog Capital), so the site's menus,
  newsletters and events, the investors and quoted sources are not taken for it; news sites, social networks,
  app stores and well-known investors never count. An article with no such link is dropped, not guessed.
  With `PREFER_REGIONS=India`, the Inc42, Entrackr and Startup Chronicle feeds are read first. YourStory's
  funding feed was tried and left out: its articles don't link the companies' sites. Google News feeds can't
  be used either: their `robots.txt` disallows the article links.
- **Extraction**: the LLM must return JSON matching a Pydantic schema (company, summary, domain, founder
  name, one-sentence technical hook). A company worth writing to then gets its own subject line from a
  separate small prompt. Invalid output is retried once, and busy errors are retried with
  backoff. Founder names are only taken if the site states them (About and Team pages are fetched too).
- **Company size (optional, with an Apollo key)**: before reading a site, seedreach asks Apollo how many
  people the company has and skips anything over `MAX_EMPLOYEES` (100 by default), so a large company costs
  no LLM call. Companies Apollo doesn't know are kept. The funding stage and headcount it finds are shown
  next to each draft ("Seed, ~7 people"). This uses Apollo's organization lookup, which the free plan
  allows. `MAX_EMPLOYEES=0` turns it off.
- **Email finding**, best first: Apollo-verified (if you set a key; this needs a paid Apollo plan, and on
  the free plan seedreach notices the refusal once and stops asking), the founder's own address on the site,
  then email-finder services in order: Hunter, Prospeo, Tomba, Snov, Findymail (each only with its key; only
  an address the service verified counts, except Findymail, whose results are labelled `found`; a service that
  says its key is wrong or its credits are used up is skipped for the rest of the run; Tomba and Prospeo, when asked
  too often in a second or a minute, rest that long while the run goes on, and are asked again; when Hunter says the founder
  asked it not to process their data, nothing further is tried and the company is skipped), the founder's name in the format the site's addresses use (`first.last@`), anyone's address on the site,
  then a generic inbox (`hello@`). With Tomba keys, a bare `{first}@domain` guess is first checked with Tomba's
  Email Verifier, at most `TOMBA_VERIFY_PER_RUN` (2) a run since its free plan has 50 checks a month; when the
  mailbox exists it counts as verified. Otherwise the guess is **not drafted**: the company is listed
  under *Needs a contact* in `status` so you can find an address and retry with `target <url> --force`
  (`ALLOW_GUESSED_EMAILS=1` restores the old behaviour). An address in the site's format is likelier but just as
  unchecked: it is drafted by default, and `DRAFT_PATTERN_EMAILS=0` puts those companies under *Needs a contact*
  too, with their LinkedIn note, if you'd rather have fewer drafts and fewer bounces. A founder the model
  names is only used if the site itself names them. For YC companies whose site names no founder, the founders listed on the
  company's YC page are used instead (the CEO first). That page also gives the founder's LinkedIn profile,
  which `status`, `linkedin` and the digest link to. It never shows their email: YC only says whether it
  holds one, and shows the address to signed-in users of Work at a Startup, which seedreach doesn't use.
- **Support inboxes are never drafted to**: addresses like `refunds@`, `loansupport@`, `billing@`,
  `customercare@`, `support@`, `partnerships@` or `investors@` reach a desk, not a founder, so they're ignored even when they're the
  only address on the site.
- **Generic inboxes**: when the site names a founder but the only address is a generic one (`hello@`,
  `info@`, `contact@`, `team@`), the company goes under *Needs a contact* instead of being drafted, because
  those inboxes rarely reach the founder. `status` lists the founder with a LinkedIn link (their profile for YC companies, else a search), so you can
  reach them directly. Without a named founder, the generic inbox is still drafted ("Hi Acme team,").
  `founders@` always counts as the founders' own. `GENERIC_INBOX=always` restores the old behaviour, and
  `GENERIC_INBOX=never` never drafts to one.
- **Open internships**: if the company's site links to a public Greenhouse, Lever or Ashby job board (on any
  page read, or on its careers page), seedreach reads the board and, when an internship in your kind of work
  is open, names it in the draft ("I saw your Backend Engineering Intern opening."). For a technical profile that
  is engineering, AI and data; for a marketing one, marketing. Openings in other fields aren't mentioned. Set `CHECK_JOB_BOARDS=0` to turn this off.
  Boards only list open postings, but an opening can stay up for months or years after anyone reads
  applications, so internships first posted more than 60 days ago (`MAX_ROLE_AGE_DAYS`, 0 for no limit)
  aren't named. Among the rest the newest wins (new-grad openings before internships if you aren't asking for one), and the
  digest shows when it was posted. A role whose
  board gives no date is kept. "Open" means the company hasn't taken the posting down, not that it's
  still reading applications.
- **Any kind of role**: `role_pitch` decides what your emails talk about (then `intro`, `experience` and `stack`,
  when it only says "an intern"). An engineering, AI or data candidate opens with a technical question about the
  product. Anyone else (marketing, design, psychology, finance, operations, writing...) opens with an everyday
  question about the people who use it, from one small extra LLM call, and gets a subject to match; if that call
  fails, the email opens with a neutral line, never a technical one. The startups are the same for everyone:
  small software companies.
- **Email copy**: short by default (about 100–130 words): the opener, who you are, the first sentence of your
  project for the company's domain, one ask, two links and your resume link (always included when `resume`
  is set). `"email_style": "long"` adds your role pitch, every
  matching project, experience, stack, closing and all links.
- **Wrong pages**: a lead that points at a news article or a job-board posting is skipped, not drafted. Known
  hosts are skipped before scraping; the model labels the rest. The reason names the company, so you can add
  its real site with `target`.
- **Not software**: while reading the site, the model also says what the company mainly sells. A company is
  skipped, before any email lookup, only when it clearly doesn't sell software (a laundry service, a clinic,
  a reactor maker) **and** fits none of the software domains; the reason says what it does. A company that
  sells software to any industry counts as software, and so does an AI device filed under AI Agents or one
  the model isn't sure about. `SKIP_NON_SOFTWARE=0` keeps them all.
- **Growth and large companies**: seedreach is aimed at early-stage startups, so companies the model reads
  as clearly past early stage (public companies, Series C or later, or hundreds of employees, such as Discord
  or Datadog) are skipped before any email lookup. When clues are thin or the model is unsure, the company is kept.
  Pass `--include-large` to `run` or `target` to process them anyway.
- **Job-alert emails** (`JOB_ALERTS=1`, off by default): portals such as Naukri forbid scraping, but they
  email you the roles matching the alerts you set up there. With this on, each `run` reads those emails
  from the last 3 days (`JOB_ALERT_DAYS`) and lists every new internship in the digest under *From your
  job alerts*, with the company, role, place and apply link. Each opening is listed once.
  - It needs Gmail's **read-only** permission on top of drafts, so the first run after you turn it on
    opens the browser to sign in again. Only emails from the alert senders are searched for, in your own
    inbox; nothing else is opened and nothing is sent anywhere except your digest. In Google Cloud
    Console, first add `https://www.googleapis.com/auth/gmail.readonly` next to the compose scope (step 5
    of *Set up Gmail access* above). You don't need to delete `token.json`: seedreach notices it can't
    read mail and signs you in again.
  - Read today: Naukri job alerts (`naukrialerts@naukri.com`) and LinkedIn's job emails
    (`jobs-noreply@linkedin.com`, e.g. "New jobs similar to ..."). Other portals and senders need one
    small parser each, written from a real email (`seedreach/sourcing/job_alerts.py`).
  - These openings are for you to apply to. They don't become drafts, because an alert names a company
    but not its website. To also write to one, add its site: `python main.py add-target <url>`.
  - Only titles that say intern, internship, new grad or co-op are kept. `JOB_ALERT_INTERNSHIPS_ONLY=0`
    keeps every role the portal sent.
  - Apply links are saved without their tracking part, which carries your portal user id.
  - Alert emails often land in Spam, which is searched too. A Gmail filter with "Never send it to Spam"
    for the sender keeps them where you can see them.
- **Internship lists on GitHub** (`INTERNSHIP_LISTS`, off by default): community lists such as
  `SimplifyJobs/Summer2027-Internships` keep their openings in `.github/scripts/listings.json`. Set
  `INTERNSHIP_LISTS=SimplifyJobs/Summer2027-Internships` (comma-separated `owner/name`, `@branch` to pick a
  branch; `dev`, then `main`, is tried) and each `run` lists new openings in the digest under *From internship
  lists*, like job alerts: each once, at most `INTERNSHIP_LIST_MAX` (20) a run.
  - Kept: open internships (intern, co-op, new grad in the title) posted in the last `INTERNSHIP_LIST_DAYS` (7).
  - `INTERNSHIP_LIST_REGIONS=India,Remote` keeps only openings whose location names one of them as a whole word
    ("Bengaluru, India" and "Remote in India" match India; "Indianapolis" doesn't).
  - These lists are mostly large US and Canadian companies, and few openings are in India (3 of about 5,000
    open ones in December 2026). Most apply links go to Workday or Greenhouse rather than the company's site, so
    these openings don't become drafts. The lists are renamed each year (`Summer2027-…`), so update the setting
    when a new one starts.
- **Dedupe**: one row per registrable domain, plus a unique index on drafted emails, plus your own Gmail Sent and
  Drafts when seedreach may read them (see the tracker above). Drafted and skipped
  companies are never processed again (use `target <url> --force` to retry a skipped one). LLM or Gmail
  outages, and any unexpected error in one company, are not recorded as skips, so those companies are
  retried next time; the run carries on with the next company. A site that is down is retried too, and skipped once it
  has failed on 3 different days.

## How well it works

Measured on 30 real startups that seedreach found, each checked by hand against its website (company
name, domain, every founder the site names, and whether every claim in the opening line is true).
Model: `gemini-3.5-flash-lite`, 5 runs, 2026-11-18 (v0.7.0). Mean, with the range across runs.

| Metric | Score | What it means |
|---|---|---|
| Company name | 96% | Right name for the company |
| Domain | 91% (89–93%) | Right category, so the right project of yours gets pitched |
| Founder correct | 84% (82–89%) | One of the site's founders, or correctly none when the site names no founder |
| Invented founder | 7.5% (0–12%) | Named someone the site doesn't call a founder (the worst mistake: a wrong name in the greeting) |
| Opening line follows the rules | 99% | One sentence, no flattery, no markdown |
| Wrong website caught | 2–3 of 3 | A news article or job posting is recognised and skipped, not drafted |
| Software startups skipped | 1 in 5 runs | Real software startups wrongly skipped as "not software" (should be 0) |
| Large companies caught | 4–6 of 7 | Public, Series C or later, or 200+ people: skipped, as intended (#2) |
| Startups skipped as large | 1–2 | Close (seed-funded, 120 people) in every run, SentiLink in one |
| Same answers on every run | 70% | Same domain and founder each time on the same page |
| Ready to send | 65% (63–67%) | Everything above right at once, on the right website |

The same 5 runs on the code before the large-company skip scored 68% ready to send (67–70%) and 89%
founder correct, but caught none of the large companies. Most of the difference is two startups whose
founder the model now gets wrong more often (Netbird, SentiLink).

The opening lines in these runs haven't been checked by hand (the last check found every claim true in
93% of them), so "ready to send" counts only the rule checks and is a little high. With 30 startups, one
company is about 3–4 points. Single runs also vary a lot on their own (the same code scored 70% and 53%
on two runs on 15 Nov), so versions are compared on the mean of at least 5 runs each.

How it got here, on the same 30 startups:

| Change | Founder correct | Invented founder | Ready to send |
|---|---|---|---|
| Baseline | 63% | 11% | 43% |
| Count only people the site calls a founder | 74% | 0% | 53–57% |
| Scraper reads team and leadership pages first | 93–100% | 0–4% | 63–70% |
| Skip large companies (#2), new model, 5 runs instead of 2 | 84% | 7.5% | 65% |

Known gaps, each the subject of a follow-up:

- **Board members**: one site lists a real co-founder only under "Board of Directors", and the model
  sometimes names him anyway.
- **Company fit**: companies that clearly don't build software (#46) and companies clearly past early stage
  (#2) are skipped before lookups, though early-stage startups with sparse websites are kept by default to
  avoid false skips. A bootstrapped company that says it has thousands of customers and has been profitable
  for years (Close) is read as large; telling the model to ignore those clues made it miss most real large
  companies instead, so it was left as is.
- **Other fields of work**: the leads come from startup lists (YC, Hacker News, Product Hunt), and Hacker News is
  searched for backend, Python and AI posts, so organisations such as clinics, NGOs, schools or publishers aren't
  found. Job boards are only read for internships and new-grad roles.
- **Domains**: reading more pages made the domain slightly less accurate and less stable; consumer and
  health companies are sometimes filed as B2B SaaS or AI Agents.
- **Funding news from India**: Inc42, Entrackr and Startup Chronicle articles rarely link the company's own
  site, so these feeds give few leads, while TechCrunch's nearly always do. In December 2026, one of 31 Inc42
  and Entrackr funding articles did: an interview with an investment banker whose headline mentioned
  "funding", so the filter let it through and it yielded the bank's site, which the software check then
  skipped. Startup Chronicle posts rarely (its feed's funding articles were 6 to 7 months old that month), so
  with the 30-day limit it gives leads only after it publishes new funding news.

To run the evals on your own set of startups, see [evals/README.md](evals/README.md). The dataset itself
isn't in the repo, because it holds real founder names.

## Run it on a schedule (free, GitHub Actions)

Your laptop does not need to be on. A small **private** repo runs seedreach on a schedule, pulls this
code at run time, and keeps `outreach.db` on a `state` branch so nobody is drafted twice.
It must be private: Actions logs and the database contain founder email addresses.

1. **Stop the Gmail token expiring.** In Google Cloud > Google Auth Platform > Audience, click
   **Publish app** (status "In production"). You stay the only user and no verification is needed for
   personal use. Tokens issued while the app was in Testing still expire after 7 days, so delete
   `token.json` and run `python main.py run --limit 1` once locally: it opens the browser to sign in
   again and writes a fresh, long-lived `token.json`.
2. **Create the private repo** with the workflow:
   ```bash
   gh repo create seedreach-runner --private
   ```
   Copy [`examples/github-actions-runner.yml`](examples/github-actions-runner.yml) to
   `.github/workflows/seedreach.yml` in it, and push to `main`.
3. **Create the `state` branch** holding your current database (or an empty one):
   ```bash
   git switch --orphan state
   cp /path/to/seedreach/outreach.db .
   git add outreach.db && git commit -m "initial state" && git push -u origin state
   ```
4. **Add secrets** (Settings > Secrets and variables > Actions), from your local files:
   ```bash
   gh secret set GMAIL_TOKEN       -R you/seedreach-runner < token.json
   gh secret set GMAIL_CREDENTIALS -R you/seedreach-runner < credentials.json
   gh secret set PROFILE_JSON      -R you/seedreach-runner < profile.json
   gh secret set GEMINI_API_KEY    -R you/seedreach-runner      # paste the key when prompted
   ```
   Optional: `ANTHROPIC_API_KEY`, `APOLLO_API_KEY`, the finder-service keys (`HUNTER_API_KEY` and the rest), `FIRECRAWL_API_KEY`, `TAVILY_API_KEY`, and repo variables `LLM_PROVIDER` / `GEMINI_MODEL` /
   `YC_REGIONS` / `PREFER_REGIONS` (for example `gh variable set PREFER_REGIONS -R you/seedreach-runner
   --body "India,Remote"`), `INTERNSHIP_LISTS` / `INTERNSHIP_LIST_DAYS` / `INTERNSHIP_LIST_REGIONS` /
   `INTERNSHIP_LIST_MAX` and `FUNDING_MAX_AGE_DAYS`.
5. **Test it:** Actions tab > seedreach > Run workflow, with "dry run" ticked.

The template pins `SEEDREACH_REF` to a release's commit ID (with the version as a comment) rather than
running `main` or a tag. The job holds your Gmail token, so it should only ever run code you have reviewed,
and a tag can be moved to different code while a commit can't. The GitHub Actions it uses are pinned by
commit too. To upgrade, read the new release's notes, get its commit with `git rev-parse vX.Y.Z^{commit}`,
put that in `SEEDREACH_REF`, push, and do a dry run.

**On your phone:** each run posts a short digest as a comment on one issue in the runner repo, titled
*seedreach: apply and reach out*, and @-mentions you, so the GitHub mobile app notifies you. It lists open
internships with apply links, founders to reach on LinkedIn (when only a generic or guessed address was
found), drafts to review, and a LinkedIn connection note and after-accept message for each named founder,
ready to copy. It never contains email addresses. Nothing to report
means no comment.

**When a founder replies**, a separate new issue is opened with the company brief (see "When a founder
replies" above), and it @-mentions you too. Besides the daily run, the template runs `track` alone every 2
hours from 09:30 to 21:30 IST. A reply during that time reaches you within about 2 hours; one that comes
in after the 21:30 check waits until the 09:00 run next morning (up to about 11.5 hours). Each check takes a minute or
two, about 400 of the 2,000 free Actions minutes a month for a private repo; delete its `cron` line to check
once a day. Seeing replies needs a `GMAIL_TOKEN` with read access (`JOB_ALERTS=1` at sign-in gives it).

For a one-line summary on Telegram or Discord as well ("3 new drafts: HillStar, Alter · 2 skipped · 4 new
from job alerts"), add the secrets `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, and/or `DISCORD_WEBHOOK_URL`.
It lists company names and counts only, including the count of new job-alert openings when there are any;
it never includes email addresses, apply links or draft text. It's sent after real runs, not dry runs.
A founder's reply also sends its company brief there, as its own message.

- **Telegram**: message [@BotFather](https://t.me/BotFather), send `/newbot` and follow the prompts; it
  replies with the bot token. Send any message to your new bot, then open
  `https://api.telegram.org/bot<token>/getUpdates` in a browser: the number after `"chat":{"id":` is your
  chat ID.
- **Discord**: in your server, Server Settings > Integrations > Webhooks > New Webhook, then Copy Webhook URL.

Save each one as a secret (paste the value when prompted; don't put it in a file in the repo):

```bash
gh secret set TELEGRAM_BOT_TOKEN -R you/seedreach-runner
gh secret set TELEGRAM_CHAT_ID -R you/seedreach-runner
gh secret set DISCORD_WEBHOOK_URL -R you/seedreach-runner
```

Control: change the `cron:` line for timing, use **Run workflow** for an on-demand run with its own
limit and source, and **Disable workflow** to pause. GitHub emails you when a run fails (for example,
a Gmail token that needs renewing: the run fails fast with `HEADLESS` in the error, never hangs).

Once the runner is live, do your real runs there rather than locally, or your local `outreach.db` and the
runner's copy drift apart and could draft the same founder twice.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `profile.json not found` | Copy `profile.example.json` to `profile.json` and edit it. |
| `GEMINI_API_KEY is not set` | Add the key to `.env`, or switch `LLM_PROVIDER`. |
| Gemini `404 ... no longer available` | Google retired that model. Set `GEMINI_MODEL` to a current id. |
| Gemini `503` or timeouts | Google is overloaded. The tool retries; try again later or use a lite model. |
| `no founder email found` for most sites | Normal without a paid lookup API. Run more companies, or use `add-target` for sites that name their founders. |
| Google "access denied" at sign-in | Add your Gmail under Audience > Test users. |
| Auth error after a week | Delete `token.json` and run again. |
| `pip install` fails on Windows | Move the project to a shorter folder path and recreate `.venv`. |

## Development

```bash
pytest
```

### Use seedreach from another project

seedreach is also a Python package (`seedreach`), so another project can import its sources, scraper,
extractor and email finder instead of copying them. Install it from a release tag:

```bash
pip install "seedreach @ git+https://github.com/Poushali-02/seedreach@<tag>"
```

```python
from seedreach.config import get_settings
from seedreach.db import Database
from seedreach.pipeline import Finding, Pipeline

settings = get_settings()
pipe = Pipeline(settings, Database(settings.db_path), drafting=False)  # research only: no Gmail sign-in
for found in pipe.find_leads(3, "yc"):
    if isinstance(found, Finding):  # skips and errors come back as Result
        print(found.to_dict())  # company, summary, founder, address and how far to trust it, open role...
```

`Pipeline.find(url)` does the same for one company. Nothing is drafted and a found company is not marked
drafted, so the caller keeps track of what it has used.

The package looks for `.env`, `profile.json`, `credentials.json`, `token.json` and `outreach.db` in the
current folder. Set the `SEEDREACH_HOME` environment variable to use another folder (it can't go in `.env`,
because `.env` is found through it). Inside a clone, nothing changes: they stay in the clone, and
`python main.py` works as before.

Tests use `profile.example.json` and mock all network and LLM calls, so they need no keys. CI runs them on
Python 3.10 and 3.13. Pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md) for the ground
rules (drafts only, a human always sends) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for how the code
fits together. The pinned Roadmap issue lists what's planned. Security reports go through
[SECURITY.md](SECURITY.md).

```
main.py                      Typer CLI
profile.example.json         template for your personal details
seedreach/config.py          Pydantic settings (.env)
seedreach/profile.py         loads and validates profile.json
seedreach/db.py              SQLite dedupe + status + event log + run traces
seedreach/trace.py           per-company record of each step: time, tokens, what it saw
seedreach/net.py             HTTP client for lead websites: public addresses only
seedreach/pipeline.py        orchestration
seedreach/sourcing/          hacker_news.py, product_hunt.py (BaseSourcingProvider)
seedreach/intelligence/      scraper.py, extractor.py
seedreach/enrichment/        email_finder.py
seedreach/outreach/          generator.py, gmail_client.py
tests/
```

## License

MIT. See [LICENSE](LICENSE).
