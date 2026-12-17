---
name: discovery-round
description: Run a discovery round for the candidate's job hunt: sweep sources for roles outside the tracked universe, screen every lead against the hard gates, record verdicts in the pipeline CSVs, and present the survivors. Use when they ask for a discovery round or new roles, or when apply-batch has fewer than 5 eligible unapplied roles.
---

# Discovery round

Orchestrates one sweep for new roles from the repo root. Follow `AGENTS.md`: facts come from `workspace/profile.md`, `Confirmed`/`Inferred`/`Unknown` stay distinct, the search is confidential.

A round ends with every lead carrying a verdict, and a short table of survivors for the candidate. Applying is `apply-batch`'s job.

## 1. Build the seen set

Read `workspace/pipeline/not-applicable.md`. A role in it stays out of every later step, including the report.

A lead is **seen** when one of these holds:

- Its ad URL is tracked: `python3 scripts/jobs.py seen <url>` exits 0.
- The role is listed in `workspace/pipeline/roles.csv` or `not-applicable.md`.
- Its company is `Rejected` in `companies.csv` for a company-level gate, such as a location gate. `python3 scripts/jobs.py seen <company>` prints the company row.

A tracked company alone does not make a lead seen. New roles at tracked companies are what the scanner finds.

Read the hard gates in `workspace/strategy.md` (fast-screen order) and the requirements in `workspace/profile.md`. They are the only gate definitions; this skill adds none.

**Done when** you can say, for any lead, whether it is seen.

## 2. Sweep

Start with the ATS scanner:

1. Run `python3 scripts/scan_ats.py detect`. It adds a board row to `workspace/pipeline/ats-boards.csv` for each tracked company that has none.
2. Run `python3 scripts/scan_ats.py scan`. It reads every board and writes new ads, filtered by the `[scan]` settings in `workspace/config.toml` (title, language, stack and location), to `workspace/pipeline/scans/<date>.csv`. A config without the language rules has no language gate; when it has them, pass `--no-ts-filter` only when the candidate turns the gate off for a round.
3. Every row of the scan file goes to step 3. A row that is never recorded comes back in the next scan. When `scan_ats.py watch` runs on a schedule (`python3 scripts/setup.py --only watch`), the day's scan file may already exist; screen its rows the same way.
4. A board that belongs to another company: set its `ats` cell in `workspace/pipeline/ats-boards.csv` to `none`. The scanner then skips it.

Then collect leads from the sources named in `workspace/strategy.md` ("Discovery sources", "Quick ATS checks"). Check a tracked company's ATS by hand only when it has no row in `workspace/pipeline/ats-boards.csv`. The rest of this section is what those lines don't tell you:

- `WebSearch` is thin and US-leaning. Treat its output as leads, and read the ATS feed before believing a snippet.
- Ashby: `api.ashbyhq.com/posting-api/job-board/<slug>?includeCompensation=true` returns location, workplace type, pay tiers and `descriptionPlain`. Print only the fields you screen on, because large boards (an agency or recruiter board can list hundreds of roles) flood the output.
- A board that mostly lists on-site or per-city postings, or markets other companies' jobs, is noise; drop it after one look.
- Sweeping many boards fans out well. Run each parallel subagent on the `[agents].discovery_workers` model (`AGENTS.md`, "Subagents"), and give it one source family, this skill's step 3 gates, and a return format of one row per lead (company, role, URL, location, language, pay, posting date, verdict, source URL, date checked).

**Done when** the scan has run, every source family in `workspace/strategy.md` has been swept, and every lead that is not seen has a row waiting for step 3.

## 3. Screen

Screen each lead in the fast-screen order of `workspace/strategy.md`, reading the live ad's responsibilities and must-haves. Leads fail early; stop at the first failed gate and note it.

The candidate's rulings on the language gate and on must-haves they lack live in `workspace/strategy.md` (fast-screen order and the paragraphs after it) and `workspace/profile.md` (requirements). A lead whose ad requires something the candidate lacks goes to them flagged `must-have gap: <what>`, and they decide.

Verdicts:

| Verdict | Meaning |
|---|---|
| `Eligible` | Every gate satisfied by evidence |
| `Promising-unknowns` | Plausible; name the decisive unknown and what resolves it |
| `Rejected` | Fails a gate; write the gate and the evidence |

Every time-sensitive claim (role open, remote scope, pay) carries a source URL and a check date. Re-open the ad for each survivor to confirm it is still listed.

**Done when** every lead has a verdict, and every `Eligible` or `Promising-unknowns` lead has a confirmed-open ad, a pay signal (or `Unpublished`), and a named decisive unknown.

## 4. Record

- Every screened lead → the ad index in `workspace/pipeline/ads/` through `python3 scripts/jobs.py add --from-file <leads.csv>`, **rejected ones included**. `jobs.py` puts open leads in `ads/open.csv` and rejected ones in `ads/declined/<YYYY-MM>.csv`. The file has the columns `company,role,url,status,lane,set,reason_or_open_unknown,posted_at`; other columns are ignored, so a copy of the scan file with `status`, `lane` and `reason_or_open_unknown` added works. Fill `posted_at` for leads from other sources when the ad states its date. Survivors get `needs-decision`, failures `rejected (gate)`. The reason starts `Discovery <date> (<source>): <verdict>.` and names the failed gate or the decisive unknown.
- New roles → `workspace/pipeline/roles.csv`, one row per role, with `lane` as `workspace/strategy.md` defines it.
- New companies → `workspace/pipeline/companies.csv`, one row per company, **including `Rejected` ones with the failed gate**, so the next round doesn't re-screen them.
- Re-date rows you re-checked. Mark stale rows stale or move them to `workspace/archive/` with a one-line reason.
- One Activity line: `python3 scripts/jobs.py log "<date, sources swept, leads screened, survivors>" --result "<next>"`.

**Done when** every verdict from step 3 is in a CSV row, `python3 scripts/jobs.py check` exits 0, and the `workspace/README.md` counts match the CSVs.

## 5. Present

Show the candidate a table of survivors: company, role, pay signal, open gates, flags (must-have gap), why now. Follow with one line on how many leads were screened and the main rejection reasons. Wait for their choice. They may rule roles out; record those in `workspace/pipeline/not-applicable.md` immediately.

Applying, contacting and sending are the candidate's call. A round ends at the table.
