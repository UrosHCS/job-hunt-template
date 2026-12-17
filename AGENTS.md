# Agent instructions

Always use the `unslop` skill ([`.agents/skills/unslop`](.agents/skills/unslop/SKILL.md)) on every piece of prose you write or edit in this repo, replies to the candidate included.

Read [`README.md`](README.md) first; [`workspace/strategy.md`](workspace/strategy.md) holds the gates and workflow.

Agent configuration lives in [`.agents/`](.agents/). Codex reads `.agents/skills` natively, and Claude Code reads it through `.claude`, a symlink to `.agents`. Add new skills under `.agents/skills/<name>/SKILL.md`.

## Facts and research

- Keep `Confirmed`, `Inferred` and `Unknown` distinct. Never turn an inference into a personal fact.
- [`workspace/profile.md`](workspace/profile.md) is canonical for candidate facts and requirements.
- One company per row in `workspace/pipeline/companies.csv`; one current role per row in `workspace/pipeline/roles.csv`. Time-sensitive claims (role, remote, pay) need a source URL and a check date.
- Create `workspace/pipeline/companies/<company-slug>.md` from `templates/company.md` only when a company gets an ad folder or is selected for deep research or outreach.
- When a CSV and a company file disagree, the company file owns depth. Update the CSV summary and date right away.
- Don't silently delete research. Mark it stale, re-date it, or move it to `workspace/archive/` with a one-line reason.
- [`workspace/pipeline/not-applicable.md`](workspace/pipeline/not-applicable.md) lists roles the candidate ruled out. Read it before choosing, searching or researching roles, and keep every listed role out of proposals.
- The search is confidential. Never publish, send, contact or apply without the candidate's explicit authorization.

## Company status

A company has two statuses:

- `companies.csv` `status` is the screen verdict: `Eligible`, `Promising-unknowns`, `Watch`, `Rejected` or `Closed` (`COMPANY_STATUSES` in `scripts/jobs.py`).
- The company file's `Status:` line is the funnel stage from `workspace/strategy.md`: `Qualified`, `Active`, `Applying`, `Interviewing`, `Offer`, `Closed` or `Watch`.

Before a company file moves to `Qualified`, verify every hard gate in `workspace/strategy.md`, score only the known dimensions, and state the next action.

## Ads and the pipeline

[`workspace/pipeline/ads/`](workspace/pipeline/ads/) logs every job ad ever seen. An ad is one of two things:

- A CSV row, while nobody works on it. [`ads/open.csv`](workspace/pipeline/ads/open.csv) holds the OPEN ads; `ads/declined/<YYYY-MM>.csv` holds the declined ones, filed by the month of `seen_at`, the day the ad was first logged.
- An ad folder, `ads/<status dir>/<slug>/`, from the day the candidate prepares it. "Ad folders" below lists its files.

Its `status` is one of the keys of `STATUS_DECISION` in `scripts/jobs.py`, the one place statuses are defined. `STATUS_DIR` there names each status's folder directory:

| `status` | `decision` | Folder directory |
|---|---|---|
| `preparing` | `OPEN` | `preparing/`, required |
| `candidate`, `candidate (older, unscreened for batch)`, `needs-decision` | `OPEN` | `preparing/` if it has a folder |
| `applied`, `interview`, `offer`, `no-response`, `withdrawn` | `APPLIED` | the one of the same name, required |
| `rejected (company)` | `APPLIED` | `rejected/`, required |
| `rejected (gate)`, `skipped`, `not-applicable (candidate)` | `DO NOT APPLY` | `dropped/` if it has a folder |

`decision` is derived from `status` and never set by hand. "An OPEN ad" means an ad whose decision is `OPEN`.

Never hand-edit the CSVs in `ads/`, an `ad.toml`, the lines `jobs.py` wrote in a `progress.md`, the applied notes in `companies.csv`, or the `workspace/log.md` Applications and Activity tables. [`scripts/jobs.py`](scripts/jobs.py) writes them; `python3 scripts/jobs.py <command> --help` explains each command. When a status change moves a folder, `jobs.py` rewrites every link to it in the `.md` files under `workspace/`, relative links between ad folders included. A command that stopped partway finishes when you run it again. `jobs.py check` reports a link to an ad folder that moved or doesn't exist. While `check` reports a missing index file, an unreadable `ad.toml` or one URL in two folders, `jobs.py` refuses every write.

- Before any search, run `jobs.py seen <url|company>` (exit 0 means tracked) or `jobs.py find <text>` instead of reading the CSVs. Both print the ad's folder when it has one.
- Add every new ad, rejected ones included, with `jobs.py add`, a URL and a reason. A batch goes in with `--from-file`. Give `posted_at` (`--posted-at`, or the column a scan file already has) whenever the source states it.
- Start an application with `jobs.py prepare <url>`. It makes the folder `ads/preparing/<YYYY-MM-DD>-<company>-<role>/` (`--slug` names it differently) with `form.md` from [`templates/ad/`](templates/ad/), `ad.toml` and `progress.md`, sets `prepared` to today and sets status `preparing`. It refuses an ad that was applied to. `jobs.py set-status <url> preparing` does the same.
- Change a status with `jobs.py set-status <url> <status> --note "<reason>"`. It moves the folder to the new status directory and adds a line to its `progress.md`. Every `DO NOT APPLY` ad needs a reason.
- After a submit, run `jobs.py record-applied <url>`. It writes `submitted` into `ad.toml` and moves the folder to `applied/`. Then update the company file and `workspace/README.md` by hand.
- An `applied` ad with no reply after `[followup] no_response_days` (in `workspace/config.toml`) gets a `jobs.py check` warning. Move it to `no-response` with the command the warning prints. A later reply moves it to `interview` or `rejected (company)` as usual.
- Set `set` or `lane` on an existing ad with `jobs.py set-field`. On an ad with a folder, `set-field` also writes `form_url`, `ats` and `batch` into its `ad.toml`, as free text.
- Log any other action with `jobs.py log "<action>" --result "<next>"`.
- Run `jobs.py check` after any batch of writes. Every write regenerates `workspace/pipeline/to-apply.md` and `workspace/pipeline/board.html`. Never edit either file. `board.html` holds confidential data.
- Record stage changes and meaningful actions in [`workspace/log.md`](workspace/log.md) through `jobs.py`. Update the status and next steps in [`workspace/README.md`](workspace/README.md) when priorities change.

An application counts as applied when the candidate says they submitted it or the company's confirmation email arrived. `python3 scripts/mail_confirmations.py --since <date>` reads Gmail read-only, records the confirmations and rejections it can match to one ad, and prints proposals for the rest. Run a proposed command only after the candidate confirms it.

## Ad folders

Every application gets an ad folder, made by `jobs.py prepare`. Each kind of text has its own file, and a folder holds only the files its ad needs:

| File | Holds |
|---|---|
| `ad.toml` | The ad's record: the index columns plus `form_url`, `ats`, `prepared`, `submitted` and `batch`. `jobs.py` writes it |
| `description.md` | The full ad text, first line `Fetched: <date> from <source>` |
| `form.md` | The Fields table: the exact text of every form field, in form order. A long field's Value says `see cover-letter.md` or `see answers/<field-slug>.md` |
| `cover-letter.md` | The cover letter |
| `answers/<field-slug>.md` | Each other long answer, first line `# <exact field label>` |
| `cv/` | The adapted CV; see "CVs" |
| `attachments/` | Any other file the form uploads |
| `screenshots/` | Screenshots of the filled form |
| `notes.md` | Form quirks, blanks and why, reviews, the reason an ad was skipped |
| `progress.md` | One line per event, `- YYYY-MM-DD · <from> → <to> · <note>`. `jobs.py` adds a line on every status change; add other events, such as interview rounds, by hand |

## Answers

- Every form answer comes from [`workspace/answers/`](workspace/answers/README.md): a generic answer lives there once, and the ad folder holds the copy tailored for that ad. A question the bank doesn't cover gets a new generic answer in `workspace/answers/` first; follow `workspace/answers/README.md`. The candidate can also edit answers and ad-folder files through `python3 scripts/answers_ui.py`, a local editor that writes the same Markdown files.
- Two answer sets, in [`workspace/answers/set-a/`](workspace/answers/set-a/README.md) and [`workspace/answers/set-b/`](workspace/answers/set-b/README.md): each has its own CV, set-specific short answers and long answers; everything else is shared in `workspace/answers/`. The set READMEs say what each set contains; `workspace/answers/README.md`, "Two sets", names the default set and holds the lookup and choice rules. Each ad's `set` sits in its `ad.toml`; a company that got one set keeps it. Run `python3 scripts/check_set.py <ad folder>` before forms are filled; it refuses the regexes `workspace/config.toml` bans for the ad's set (`[sets.<X>] banned`).
- Fill optional cover-letter and free-text fields too. Exceptions: consent checkboxes and fields with no honest answer.

## CVs

Every CV sent to a company is adapted to that one ad and sent as a `.docx`. The base CVs in `workspace/answers/set-a/` and `workspace/answers/set-b/` are never uploaded.

1. Copy the set's `cv.md` to the ad folder's `cv/` and write `- Ad title: <title>` in a `README.md` there, with the title exactly as the ad writes it.
2. Set the headline, the first line under `# Name`, to the `Ad title` character for character. An ad for "Staff Engineer" gets "Staff Engineer", not "Staff Developer" or "Staff Fullstack Engineer".
3. Adapt the rest to the ad. Retitle and rewrite one or more experience entries so their titles and descriptions match the ad's title and description fully or in part, and open the Summary with what the ad asks for. An experience title need not equal the ad title. Every changed title and line must stay supported by `workspace/profile.md`, because reference checks verify past titles.
4. Run `python3 scripts/check_cv_facts.py <cv.md>` after every CV edit. It skips rank words in a headline or experience title equal to the `Ad title` and checks every other title. Fix a miss by adding the confirmed fact to `workspace/profile.md` (from the candidate only, never invented) or a `<!-- fact-ok: reason -->` comment on the line.
5. Build with `python3 scripts/build_cv_docx.py <ad folder>/cv`. It runs the fact check, refuses a headline that differs from the `Ad title`, and writes `<Name> CV.docx` in Arial, with no images or tables, the sections Summary, Experience, Skills and Education, and dates as "Mar 2024 – Present". `--skip-fact-check` needs the candidate's OK.
6. Review, as in apply-batch step 2.6: a second agent that didn't write the CV checks the title against the live ad and reads every changed entry. The README records `Title review: PASS <date> (<model>)` before the Resume field in `form.md` names the `.docx`.

`node scripts/build_cv.js set-a|set-b` builds a base CV's PDF for reading. It is not sent.

## Subagents

Each agent role runs on the model that `[agents].<role>` in `workspace/config.toml` names. A workspace without `[agents]` uses the defaults in `templates/config.toml`; run `python3 scripts/setup.py --only agents` to write them. The roles are `form_filler`, `cv_reviewer`, `discovery_workers` and `outreach`. On T3 Code, start the agent with `delegate_task` and pass the entry as its `target` (`provider` as `providerInstanceId`, plus `model` and `options`). On another host, use the host's own subagent tool with that model; when the host can't run it, use the host's default model and say so.
