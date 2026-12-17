---
name: apply-batch
description: Run the next job-application batch for the candidate, optionally with a size and an answer set ("apply to 10 jobs using set B"). Picks 5-6 roles by default from the pipeline (running a discovery round if too few remain), gives each ad its folder and writes the final text for every form field into it from the answer bank, asks them what the bank can't answer, then starts one agent per form, on the `[agents].form_filler` model, that fills the browser form and stops. Use when they ask to apply to jobs, find the next batch, or prepare applications. They submit every form themselves.
---

# Apply batch

Orchestrates one batch of applications from the repo root. Follow `AGENTS.md` throughout.

## Request parameters

Read two parameters from the candidate's request:

- **Size:** the number of roles they ask for ("10 jobs"). Default: 5-6.
- **Set:** `A` or `B` ("using set B"); see `workspace/answers/README.md`, "Two sets". With no set named, use the default set it names. The batch set applies to every role. A role whose company already received the other set (`Set` column in `workspace/pipeline/to-apply.md` says `A only` or `B only`) can't take the batch set: leave it out of the batch, or list it separately with its locked set and let the candidate decide.

The **ad folder** (`workspace/pipeline/ads/preparing/<YYYY-MM-DD>-<company>-<role>/`, made by `python3 scripts/jobs.py prepare <url>`) is the batch's central object. You write it; the form agent only copies from it. Each kind of text has its own file:

| File | Holds |
|---|---|
| `ad.toml` | The ad's record, written by `jobs.py` |
| `description.md` | The full ad text, first line `Fetched: <date> from <source>` |
| `form.md` | The Fields table: every live field in form order. A long field's Value names its file |
| `cover-letter.md` | The cover letter |
| `answers/<field-slug>.md` | Each other long answer, first line `# <exact field label>` |
| `cv/` | The adapted CV: `cv.md`, `README.md` and the built `.docx` |
| `attachments/` | Any other file the form uploads |
| `notes.md` | Form quirks, blanks and why, drafts used, reviews |
| `screenshots/` | The form agent's screenshot of the filled form |
| `progress.md` | The dated timeline. `jobs.py` adds a line on every status change; add interview rounds by hand under the line they belong to |

Every answer is a tailored copy of an answer in the **bank** (`workspace/answers/`), whose rules live in [`workspace/answers/README.md`](../../../workspace/answers/README.md). Create only the files an ad needs.

## Hard rules

1. **The candidate submits every form.** Agents stop at the last step before submission: no Submit/Apply/Send click, no submitting Enter, no captcha. A filled form is not an application. Every child brief says this.
2. Every value traces to `workspace/profile.md`, a set's `cv.md` or the bank, via the set's lookup (`workspace/answers/README.md`, "Two sets"). A missing fact is a `[<first name>: ...]` marker, with the candidate's first name, and a blank field.
3. Pay figures come only from the Pay section of `workspace/answers/short.md`. Years of experience follow `workspace/answers/README.md`.

## 1. Choose the batch

1. Read `workspace/README.md`, `workspace/strategy.md` (hard gates), `workspace/pipeline/not-applicable.md`, `workspace/pipeline/to-apply.md` and `workspace/log.md`. Look up single ads with `python3 scripts/jobs.py find <text>`. Roles already applied for, skipped, or in `not-applicable.md` are out.
2. Pick roles up to the requested size, keeping only rows whose `Set` is `any` or matches the batch set, preferring lane S, then lane A, then lane B roles whose blocking gate the application itself can settle. Within a lane, prefer fresh ads (the `Age` column of `to-apply.md`). Before proposing an ad older than 30 days, re-check that it is still open. One role per company unless the roles are clearly different teams and the candidate agrees.
3. Fewer eligible roles than the requested size (or than 5 by default): run the `discovery-round` skill, which owns gate checks and CSV updates.
4. Show the candidate the batch as a table (company, role, set, pay signal, open gates, why now) and get their approval or swaps.

**Done when** the candidate has approved a list of roles.

## 2. Prepare the ad folders

For each approved role:

1. Re-open the ad and confirm it is still open. Keep its full text, unedited, for `description.md`: Ashby `descriptionPlain`, Greenhouse `content`, Workable `description`, else the page text.
2. Read the live application form. What has worked:
   - Ashby: `POST https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting`, query `jobPosting(organizationHostedJobsPageName, jobPostingId) { applicationForm { sections { fieldEntries { ... on FormFieldEntry { isRequired descriptionHtml field } } } } }`. The field descriptions often carry the real question.
   - Workable: `https://apply.workable.com/api/v1/jobs/<shortcode>/form` (fields and choices); `https://apply.workable.com/api/v2/accounts/<account>/jobs/<shortcode>` (ad text, listed countries).
   - Greenhouse: `boards-api.greenhouse.io/v1/boards/<slug>/jobs/<id>?questions=true`.
   - SmartRecruiters, Comeet and LinkedIn Easy Apply hide their screening questions until the form is opened; mark those fields "read live".
3. Make the folder with `python3 scripts/jobs.py prepare <url>`; it prints the folder's path. A new ad first goes in with `python3 scripts/jobs.py add ... --status candidate --posted-at <date>`. Record the role's set with `python3 scripts/jobs.py set-field <url> set <A|B>`.
4. Write `description.md` with the ad text from step 1 under the line `Fetched: <date> from <source>`. Fill `form.md` with every field in form order. A long field's Value is `see cover-letter.md` or `see answers/<field-slug>.md`. Create `workspace/pipeline/companies/<slug>.md` if missing and link the folder's `form.md` under `## Jobs`.
5. Adapt the CV for every role by the procedure in `AGENTS.md`, "CVs". In the CV's `README.md`, list what changed and why. Run the `unslop` skill on the changed text before the build.
6. Review each adapted CV with one reviewer per CV on the `[agents].cv_reviewer` model (`AGENTS.md`, "Subagents"), titled `CV review: <Company> <Role>`. The reviewer's model must differ from the model that wrote the CV; if they match, pick another and say so. Brief:
   > You review ONE adapted CV for the candidate. Inspect only, change no file. Project dir: <absolute path of the repo root>. Read AGENTS.md ("CVs"), then <ad folder>/cv/README.md and cv.md, and workspace/profile.md. Open the live ad at <URL>.
   > 1. Is the README's `Ad title` the ad's job title, character for character (case, spacing, punctuation, no added or dropped words)?
   > 2. Is the CV's headline, the first line under `# Name`, equal to that title? Run `python3 scripts/build_cv_docx.py <ad folder>/cv --out /tmp/cv-review.docx`; it must exit 0.
   > 3. Do the changed experience titles and descriptions fit the ad's title and main requirements, and do they still read as the same person's real career? Name any title or bullet that doesn't.
   > 4. Does any changed line claim something workspace/profile.md doesn't support?
   > Report PASS, or FAIL with each problem and the line it is on.

   On FAIL, fix the CV, rebuild, and start a fresh reviewer. On PASS, add `Title review: PASS <date> (<reviewer model>)` to the CV's README and name the `.docx` path in the resume field of `form.md`.

**Done when** every role has an ad folder whose `form.md` lists every live field (or "read live" for a hidden screening step), and an adapted `.docx` CV in `cv/` whose README records `Title review: PASS`.

## 3. Answer every field

1. Short fields: take the value from `workspace/answers/short.md` and name its ID as the source.
2. Long fields: follow `workspace/answers/README.md` (match → fill the gap → tailor). Use the set's files first (`workspace/answers/set-X/short.md`, `workspace/answers/set-X/long/`), then the shared ones. A new `why/` file follows its set's README (`workspace/answers/set-X/README.md`). The final tailored text goes into `answers/<field-slug>.md`, its first line `# <exact field label>`, following the rules in `workspace/answers/README.md`. Finish each folder with `python3 scripts/check_set.py <ad folder>`, which must print OK.
3. Cover letter, for every form with a cover-letter, message or "anything else" field: pick the tier and write the letter by `workspace/answers/set-X/long/cover-letter.md`, "How to write a cover letter". Then review each letter with one reviewer per letter on the `[agents].cv_reviewer` model, titled `Cover letter review: <Company> <Role>`, on a model other than the one that wrote it. Brief:
   > You review ONE cover letter for the candidate. Inspect only, change no file. Project dir: <absolute path of the repo root>. Read workspace/answers/set-<X>/long/cover-letter.md ("How to write a cover letter"), cover-letter.md and notes.md in <ad folder>, and workspace/profile.md. Open the live ad at <URL>.
   > 1. Does the tier match the rule, given the company's size and the Notes?
   > 2. Does the hook or first paragraph name something concrete from this ad, and would it be false or meaningless at another company? Flag mission-statement quotes and phrases like "excited" or "passionate".
   > 3. Does any sentence claim something workspace/profile.md or workspace/answers/set-b/cv.md doesn't support? Is any gap the ad requires left out, or any stated gap untrue?
   > 4. Is the tier 1 standard text word for word, and is a tier 2 letter 200 words or fewer with the video line at the end?
   > Report PASS, or FAIL with each problem and the sentence it is in.

   The letter goes into the folder's `cover-letter.md`. Run `python3 scripts/check_set.py <ad folder>` again after the letter is in. On FAIL, fix the letter and start a fresh reviewer. On PASS, add `Cover letter review: PASS <date> (<reviewer model>)` to the folder's `notes.md`.
4. Collect everything the bank can't answer into one numbered question list for the candidate: new short facts, new long answers (drafted as `draft` in the bank, with the exact question and what a good answer needs), and draft answers they haven't approved. Leave consent checkboxes out of the list.
5. Wait for their answers. Add new facts to `workspace/profile.md` or `workspace/answers/short.md`, update the bank, then the ad folders. If they say to fill with your best guess, drafts go in and each folder's `notes.md` lists the drafts it used.

**Done when** every field in every `form.md` holds a final value, the candidate's first name (left for them), or a blank with its reason, every long answer names a bank source, and every cover letter has `Cover letter review: PASS` in its folder's `notes.md`.

## 4. Fill the forms

Start one agent per ad folder, all in the same turn, on the `[agents].form_filler` model (`AGENTS.md`, "Subagents"), titled `Apply: <Company> <Role>`. On T3 Code, call `orchestrator_capabilities` once, then `delegate_task` per ad folder with role `general` and a shared checkout; completion wakes you, so skip polling. On another host, use its own subagent tool.

Child brief (fill the angle brackets):

> You fill ONE job application form for the candidate in a browser. Project dir: <absolute path of the repo root>. Read AGENTS.md and your ad folder, workspace/pipeline/ads/preparing/<slug>/. Its form.md holds the exact value for every field, and a long field's Value names the file that holds its text (cover-letter.md or answers/<field-slug>.md). The folder is your only source of answers.
> 1. Open your own browser tab that a human can see: the Claude in Chrome tools if available, otherwise the T3 preview_* tools; on Codex, whatever browser tool it has. Other sessions have tabs open: work only in yours, and open one form tab. Open the ad, confirm the role is still open, open the form.
> 2. Paste each value exactly as written in form.md: for a long field, the text of the file its Value names, without the `# <label>` first line of an answers/ file. Upload the `.docx` CV the resume field names (in the folder's `cv/`) and any other upload from `attachments/`. With none named, leave the resume field empty and report it; never upload a base CV from `workspace/answers/set-a/` or `workspace/answers/set-b/`. Upload it where the form asks for a resume, even when the site offers a CV saved from an earlier application: the project file is always the current version.
> 3. A live field form.md lacks: fill it only when an `workspace/answers/short.md` value answers it word for word; otherwise leave it blank and report its exact wording, type and options.
> 4. HARD RULE: stop before submission. Never click Submit/Apply/Send and never trigger submission. The candidate reviews and submits. Leave the tab open. Contact no one.
> 5. When every field is filled, save a full-page screenshot of the filled form as `screenshots/filled-<YYYY-MM-DD>.png` in your ad folder. Leave every other project file unedited.
> 6. Report briefly: tab and URL; the screenshot path; fields filled; fields left blank and why; live fields that differ from form.md; anything to check (captcha, uploads, length limits, paragraph breaks, dropdowns). <Form-specific notes from the list below.>

Form-specific notes, add the matching ones to the brief:

- Workable, Breezy and SmartRecruiters parse an uploaded CV and overwrite fields (Workable can change the city): re-check every prefilled value after the upload.
- Ashby long answers can lose paragraph breaks: check them after pasting.
- Comeet embeds its form in a cross-site iframe: load `https://www.comeet.co/jobs/<company_uid>/<position_uid>/apply` directly.
- LinkedIn Easy Apply runs in the T3 preview browser, where the candidate is logged in. LinkedIn preselects an old CV (switch to the current one) and ticks "Follow company" (leave it for the candidate to untick).
- Country and location dropdowns: pick, then read back what was selected.

**Done when** every ad folder has an agent running.

## 5. Report and close out

1. As each agent finishes, relay a short summary to the candidate: where the tab is, what is blank, what they must check before submitting. Copy the agent's findings into the folder's `notes.md`, and add newly seen fields to `form.md`. Check that the screenshot is in `screenshots/`.
2. An agent that reported unanswered "read live" fields: answer them per step 3, add them to the ad folder, and start a new agent to finish that form.
3. Record the submitted forms:
   1. Run `python3 scripts/mail_confirmations.py --since <batch date>`. It records each confirmation email that matches one ad exactly, through `jobs.py record-applied`.
   2. Compare its `Recorded` and `Already applied` lists with the batch. For each form missing from both, ask the candidate whether they submitted it; for each yes, run `python3 scripts/jobs.py record-applied <url> --date <date>`. Run a command the script proposes only after the candidate confirms it.
   3. By hand, update the company file (status, next action, log row) and the status and next steps in `workspace/README.md`.
   4. If they say they changed an answer substantially, update the answer's file in the ad folder, and the bank answer too when the change improves the story.
4. Next steps after a batch: watch for replies; on any reply, verify the hard gates in `workspace/strategy.md` before going further.

**Done when** every submitted form is recorded everywhere in step 3, and every unsubmitted ad has moved with `python3 scripts/jobs.py set-status <url> skipped --note "<reason>"`, which puts its folder in `ads/dropped/` and the reason in its `progress.md`.
