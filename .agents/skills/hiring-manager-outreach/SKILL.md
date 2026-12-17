---
name: hiring-manager-outreach
description: Find the hiring manager for roles the candidate picks, get their verified work email through Firecrawl (the only paid step), research what they said publicly, and draft a short email for them to send. Use when they ask for hiring-manager outreach, a hiring manager's email, or contact drafts for a company or ad.
---

# Hiring-manager outreach

Works from the repo root. `AGENTS.md` rules apply: the search is confidential, and the candidate sends every message themselves.

**Firecrawl is used for one thing only: turning a LinkedIn profile URL into a verified work email.** Everything else uses free tools (WebSearch, page fetches, ATS feeds), so credits go to emails only. The plan's credit allowance and the cost of a lookup are on the Firecrawl dashboard; check them there before a large run.

The host names Firecrawl's MCP tools with its own prefix (on Claude Code, `mcp__firecrawl__people_company_enrich`). This skill uses the bare names.

## 0. Connector

If `people_company_enrich` isn't available, ask the candidate to run `python3 scripts/setup.py --only firecrawl` in their own terminal and wait. It prints the command that registers the Firecrawl MCP server for each host in `[agents] hosts`, so the API key never enters the chat or `workspace/config.toml`. Then they start a new session.

## 1. Targets

The candidate names the companies or ads. If they ask for suggestions, propose up to 5 ads from `python3 scripts/jobs.py find`: ads in lane S, A or B whose decision is `OPEN`, plus `applied` and `no-response` ads still awaiting a reply (a note to the hiring manager after applying is the strongest use). Leave out `workspace/pipeline/not-applicable.md` and companies that already rejected the candidate, unless they say otherwise. Check the ad is still open first (ATS feed, see `workspace/strategy.md`).

## 2. Find the hiring manager (free)

Per company, aim for the person who runs the team the role sits in. Follow `workspace/strategy.md` "Contact sequence": the hiring manager first, one engineer on that team as an optional second. At a company under ~50 people, the CTO or a technical founder. Never recruiters or TA.

Sources, in order: the ad text (it sometimes names the manager or team), the company's team or about page, the engineering blog's authors, the GitHub org, talks, then `WebSearch` for `site:linkedin.com/in "<Company>" "Engineering Manager" OR "Head of Engineering" OR "CTO"` with the team's area.

For each person: name, title, LinkedIn URL, and how sure you are they own this hire: `Confirmed` (the ad or they say so), `Inferred` (title and team match), `Unknown`. Give the evidence and its date. If a LinkedIn URL can't be found, say so: no URL, no lookup.

Show the candidate the list and wait for them to pick who gets an email lookup.

## 3. Work email (Firecrawl, the only paid call)

For the people they picked, call `people_company_enrich` with each LinkedIn URL, `contact_fields` ["work_email"], `verified_only` true, and `max_credits` set to the number of people. Read the tool's schema before the first call; if its parameter names differ, use the schema's.

- No verified email: report it. Don't guess an address from a name pattern; LinkedIn is the fallback route.
- Don't use `people_company_search` or any other Firecrawl tool. If step 2 found nobody at a company the candidate cares about, ask them before spending credits on a people search (`limit` 5).
- End with credits spent this run.

## 4. What they said recently (free)

For several people, run one subagent per company on the `[agents].outreach` model (`AGENTS.md`, "Subagents").

For each person with an email: their posts, blog articles, talks, podcasts and X posts from the last 90 days, each with a date and URL. LinkedIn post pages usually block fetches; use what WebSearch shows and say what couldn't be read. If there's nothing recent, say so and give the newest item found. Label company news as company news. Flag anyone who asks not to be contacted directly; they get no draft.

## 5. Draft (the candidate sends)

One email per person, from the "Hiring manager, open role" template in `workspace/positioning.md`: under 30 seconds to read, one specific detail, one piece of evidence, one small ask.

- Tie it to one thing they said and give its date in the note to the candidate (not necessarily in the email).
- Name the role and link the ad. If they already applied, say so in one line.
- Use the company's answer set (the ad's `set`, printed by `python3 scripts/jobs.py seen <company>`; the default set from `workspace/answers/README.md` otherwise) and follow that set's README. Never mention pay or the floor.
- A subject line under 8 words.

Show the drafts to the candidate. Never send, connect, or apply.

## 6. Record

- `workspace/pipeline/companies/<slug>.md` (from `templates/company.md` if missing): a Contacts row per person (person, role, email, confidence, path with the source and date), the draft, and a Log row.
- `workspace/log.md` Contacts table, by hand (no `jobs.py` command writes it): one row per person contacted, with "draft ready" as the next action until the candidate says they sent it; then the send date.
- One Activity line: `python3 scripts/jobs.py log "<companies, emails found, credits spent>" --result "<next>"`.
