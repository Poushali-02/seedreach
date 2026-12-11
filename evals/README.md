# Evals

An answer key of real startups, so a change to seedreach can be measured instead of guessed at.

The dataset lives in `evals/data/`, which is git-ignored: it holds real founder names, email
addresses and copies of company websites, so it never goes in the public repo. Only these scripts
and the final scores are public.

## 1. List the companies

Create `evals/data/companies.csv`:

```csv
url,source,case,name_hint
https://useshiplog.com,hacker_news,normal,Shiplog
```

- `url`: the page seedreach scraped (the same URL a run would use, even if it's a careers page).
- `source`: where the lead came from (`hacker_news`, `yc`, `launchhn`, `producthunt`).
- `case`: why it's in the set, e.g. `normal`, `no-founder`, `wrong-website`.
- `name_hint`: the company name the source gave, as a run would pass it. Can be blank.

## 2. Save the pages and pre-fill the answer key

```bash
python -m evals.snapshot
```

Each website is scraped once and saved to `evals/data/pages/<domain>.json`, with the model's answer.
Later runs read the saved copy, so a score only changes when the code changes. Use `--refresh` to
download the pages again.

## 3. Correct the answer key

Open `evals/data/labels.csv` (Excel or Google Sheets is fine). Each row starts with the model's
answer; visit the site and fix what's wrong:

| Column | Put the true value |
|---|---|
| `right_website` | `yes` if this is the company's own site, `no` if it's a news article, job board, etc. |
| `company_name` | The company's name |
| `core_domain` | `DevTools`, `AI Agents`, `Fintech`, `B2B SaaS` or `Other`. Two allowed if both fit: `DevTools\|AI Agents` |
| `founder_first_name`, `founder_last_name` | Only if the site calls the person a founder or co-founder (a CEO who isn't called a founder doesn't count). Leave blank if it doesn't |
| `other_founders` | Any other founders the site names, separated by `;` (e.g. `Sam Bobb; Max`). Naming any of them also counts as correct |
| `large` | `yes` if the company is clearly past early stage: public, Series C or later, or about 200+ people (Apollo, LinkedIn or Crunchbase). Blank or `no` for a startup. Scores the large-company skip (#2): **startups skipped as large** must stay 0 |
| `hook_ok` | `yes` if every claim in `model_hook` is true and on the site, `no` otherwise |
| `checked` | `yes` once you've checked the row |

`emails_on_site` lists the addresses found on the pages, for reference. Re-running the script keeps
every row you've edited.

## 4. Score, and compare versions

```bash
python -m evals.run_evals            # scores the saved answers you checked
python -m evals.run_evals --live     # re-runs the model on the saved pages, 5 times
```

**One run is not a measurement.** The model's answers vary from run to run: on 15 Nov 2026 the same code
scored 70% and then 53% "ready to send" on two single runs. So:

- Compare two versions on the **mean across at least 5 runs each** (the "Across N runs" lines), run on
  the same day. A difference smaller than the ranges overlap is not a difference.
- The lists are steadier than the percentages and matter more, because a skip is permanent:
  **software skipped** and **startups skipped large** must stay empty.
- Five runs of 30 pages is 150 model calls. Gemini's free tier allows 500 a day, shared with your real runs.

## 5. Outcomes: what happened after the drafts

```bash
python -m evals.outcomes             # reads your outreach.db (or --db PATH), never changes it
```

The other evals score the model against an answer key. This one needs none: the mailbox is the answer key.
It reads the stages the tracker (`track`) recorded and reports:

- **Bounce rate** (of emails that left the mailbox) and **reply rate** (of emails that were delivered),
  overall and split by **where the address came from** (on site, pattern from site, guess, generic inbox),
  **lead source**, whether a **founder name was known** and **month drafted**. (The database keeps the
  name, not the greeting: a founder's last name alone still gets the team greeting.)
- **Where companies are lost**: skip reasons grouped and counted, which shows the stage worth improving next.

Run it on the runner's database for the full history (copy it from the runner's `state` branch first). Rates
on fewer than 10 emails are marked `(few)`: read them as hints, not results. "Draft gone" counts as neither
sent nor bounced, since without read access the tracker can't tell a deleted draft from a sent one.
