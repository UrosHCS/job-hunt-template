# Job hunt template

A repo for running a confidential job search with AI coding agents such as Claude Code and Codex. You keep your profile, gates, answers and pipeline in plain files. The agents find and screen roles, track every ad, write your form answers and CVs from your own facts, and fill application forms up to the submit button. You submit every form yourself.

## Features

- **Pipeline tracking.** `scripts/jobs.py` logs every job ad you see, with a status, a reason and the posting date. Ads nobody works on stay as CSV rows. An ad you prepare or apply to gets its own folder with the ad text, the form answers, the cover letter, the adapted CV, notes and a progress log. Status changes move the folder and fix every link to it.
- **Board and to-apply list.** Every pipeline write regenerates `workspace/pipeline/to-apply.md` and `workspace/pipeline/board.html`, a read-only board you open in a browser.
- **ATS scanning.** `scripts/scan_ats.py` reads the public Ashby, Greenhouse, Lever and Workable boards of the companies you track and writes new leads that pass your title, location and stack filters. `scan_ats.py watch` runs on a schedule and sends a desktop notification for each new lead.
- **Discovery rounds.** The `discovery-round` skill sweeps job sources for roles you don't track yet, screens each lead against your hard gates and records a verdict for every lead, rejected ones included.
- **Application batches.** The `apply-batch` skill picks 5 to 6 roles, writes the final text of every form field from your answer bank, asks you what the bank can't answer, then starts one agent per form to fill it in the browser. The agent stops before Submit.
- **Answer bank with two sets.** `workspace/answers/` holds every answer once. Two sets, A and B, each have their own CV and answers, so you can show different versions of your story. A company that got one set keeps it, and `scripts/check_set.py` refuses text that a set bans.
- **Adapted CVs.** Each application gets a CV adapted to that ad. `scripts/check_cv_facts.py` refuses claims your profile doesn't support. `scripts/build_cv_docx.py` builds the `.docx` and refuses a headline that differs from the ad title. A second agent reviews the CV before it goes into the form.
- **Gmail confirmations.** `scripts/mail_confirmations.py` reads Gmail read-only, records the confirmation and rejection emails it can match to one ad, and prints proposals for the rest.
- **Hiring-manager outreach.** The `hiring-manager-outreach` skill finds the hiring manager for a role, gets their work email through Firecrawl, and drafts a short email for you to send.
- **Answers editor.** `scripts/answers_ui.py` is a local web editor for the answer bank and the ad folders.
- **Privacy check.** `scripts/check_private.py` lists every line outside `workspace/` that contains one of your private terms.

The scripts use the Python standard library only.

## Setup

1. Create your own private repo from this template. Your workspace will hold your CVs, contact details and applications, so don't push it to a public repo.
2. Install Python 3.11 or later. Node is needed only to build a PDF of a base CV with `scripts/build_cv.js`, which also needs `md-to-pdf`.
3. Run `python3 scripts/setup.py`. It creates `workspace/` with empty files, copies `templates/config.toml` to `workspace/config.toml`, and asks which model each agent role uses. It also sets up the Gmail password store, the Firecrawl MCP server and the scan schedule, which are optional. Rerun it to change a value. `--only <step>` runs one step, and `--non-interactive` takes every default.
4. Fill in your workspace:
   - `workspace/profile.md`: your facts, achievements and requirements. Agents treat it as the source of truth and never invent facts.
   - `workspace/strategy.md`: your hard gates, the fast-screen order, the lanes and the scorecard.
   - `workspace/positioning.md`: your narrative and outreach templates.
   - `workspace/answers/`: the README with the rules for the two sets, `short.md`, and a `cv.md` in each set folder.
   - `workspace/config.toml`: replace the example `[scan]` filters and `[sets.A] banned` patterns with your own titles, locations, stack and set rules before the first scan.
   - `workspace/private-terms.txt`: your name, contact details, employers and side projects, one per line.

## Usage

Open the repo in your agent and ask in plain language. The agent reads `AGENTS.md` first.

- "Run a discovery round" starts the `discovery-round` skill.
- "Apply to 10 jobs using set B" starts the `apply-batch` skill. With no size it picks 5 to 6 roles, and with no set it uses your default set.
- "Find the hiring manager for the Acme role" starts the `hiring-manager-outreach` skill.

You can also run the scripts yourself:

```sh
python3 scripts/jobs.py --help                     # the pipeline commands: seen, find, add, prepare, set-status, record-applied, check, ...
python3 scripts/jobs.py check                      # report broken links, missing files and overdue replies
python3 scripts/scan_ats.py detect                 # find the public ATS board of each tracked company
python3 scripts/scan_ats.py scan                   # write today's new leads to workspace/pipeline/scans/
python3 scripts/mail_confirmations.py --since 2026-01-01
python3 scripts/answers_ui.py                      # then open the printed 127.0.0.1 URL
python3 scripts/check_private.py                   # run before you publish anything outside workspace/
```

Run the tests with `python3 -m unittest discover -s scripts/tests`. They use synthetic fixtures and never read `workspace/`.

## Notes

- **You stay in control.** Agents never submit a form, send an email or contact anyone without your explicit go-ahead.
- **Don't edit generated files by hand.** `jobs.py` owns the CSVs in `workspace/pipeline/ads/`, each `ad.toml`, `to-apply.md`, `board.html` and the tables in `workspace/log.md`. `AGENTS.md` lists the rules.
- **Each agent role has its own model.** `[agents]` in `workspace/config.toml` names the model for `form_filler`, `cv_reviewer`, `discovery_workers` and `outreach`. Pick a different model for `cv_reviewer` than the one that writes your CVs.
- **Skills live in `.agents/skills/`.** Codex reads that directory, and Claude Code reads it through `.claude`, a symlink to `.agents`.
- **The `unslop` skill runs on all prose.** It calls the `t3-pstack` plugin's unslop skill when it is installed and falls back to its own rules when it isn't.
- **Gmail needs an app password.** That requires 2-Step Verification on the account. `setup.py --only mail` picks where the password lives: the macOS Keychain, libsecret on Linux, or the `JOB_HUNT_GMAIL_PASSWORD` variable. The password never goes into a file.
- **Firecrawl is the only paid service, and it is optional.** Only outreach uses it, to look up work emails. The free plan gives 1,000 credits a month with no card. A found work email costs between 2 and 34 credits, depending on which email provider Firecrawl reaches first, and a miss costs nothing. So the free credits cover a few dozen lookups a month, which is enough for outreach on a handful of roles a week. Check the current prices on the [Firecrawl pricing page](https://www.firecrawl.dev/pricing). `setup.py --only firecrawl` prints the command that registers Firecrawl, so the API key stays out of the repo.
- **The scan schedule is off by default.** Set `[watch] hours` or run `setup.py --only watch`. On macOS it installs a launchd agent; on Linux it prints a crontab line.
