#!/usr/bin/env python3
"""Generate pipeline/board.html, a static board over the ads in pipeline/ads/ and the pipeline CSVs.

Usage: python3 scripts/gen_board.py [--root DIR]
"""
import argparse
import csv
import datetime
import os
from html import escape
from pathlib import Path
from urllib.parse import quote, urlsplit

from jobs import ROOT, age_days, company_key, load_ads, setting

DNA = 'DO NOT APPLY'
COLUMNS = (('open', 'Open'), ('applied', 'Applied'), ('interview', 'Interview'), ('rejected', 'Rejected (company)'))
# Statuses that get a column of their own inside the APPLIED decision; any other APPLIED status is "applied".
OWN_COLUMN = {'interview': 'interview', 'rejected (company)': 'rejected'}
# Display order of status sub-groups; statuses not listed here follow alphabetically.
STATUS_ORDER = ('preparing', 'candidate', 'needs-decision', 'candidate (older, unscreened for batch)',
                'rejected (gate)', 'skipped', 'not-applicable (candidate)')
LANES = ('A', 'B', 'C')
RECENT = 30


def _read(path, **kwargs):
    if not path.exists():
        return []
    with path.open(encoding='utf-8-sig', newline='') as f:
        return [{k: v or '' for k, v in row.items() if k} for row in csv.DictReader(f, **kwargs)]


def _column(row):
    """Board column for a row, or None for DO NOT APPLY."""
    if row['decision'] == DNA:
        return None
    if row['decision'] == 'OPEN':
        return 'open'
    return OWN_COLUMN.get(row['status'], 'applied')


def _status_rank(status):
    return (STATUS_ORDER.index(status) if status in STATUS_ORDER else len(STATUS_ORDER), status)


def _by_status(rows):
    groups = {}
    for row in rows:
        groups.setdefault(row['status'], []).append(row)
    return sorted(groups.items(), key=lambda g: _status_rank(g[0]))


def _sorted(rows, column):
    """Open cards by lane, then newest posted_at first (none last), then company; everything else newest first."""
    if column == 'open':
        rows = sorted(rows, key=lambda r: r['company'].casefold())
        rows = sorted(rows, key=lambda r: r.get('posted_at', ''), reverse=True)
        return sorted(rows, key=lambda r: (LANES.index(r['lane']) if r['lane'] in LANES else len(LANES),
                                           not r.get('posted_at')))
    return sorted(rows, key=lambda r: r['last_checked'], reverse=True)


def _link(url, label):
    """Scraped URLs are untrusted: only http(s) becomes a link."""
    try:
        scheme = urlsplit(url.strip()).scheme
    except ValueError:
        return ''
    if scheme not in ('http', 'https'):
        return ''
    return f'<a href="{escape(url.strip())}" target="_blank" rel="noopener noreferrer">{label}</a>'


def _item(row, careers, locked, age):
    company = company_key(row['company'])
    badges = [age(row)]
    if row['lane']:
        badges.append(f'<span class="badge lane">Lane {escape(row["lane"])}</span>')
    if row['set']:
        badges.append(f'<span class="badge set">Set {escape(row["set"])}</span>')
    elif row['decision'] == 'OPEN' and company in locked:
        badges.append(f'<span class="badge set" title="This company already got this set">'
                      f'Set {escape(locked[company])} only</span>')
    links = [_link(row['url'], 'Ad')]
    if row.get('folder'):
        # Relative to pipeline/board.html.
        links.append(f'<a href="{escape(quote(row["folder"]))}/" target="_blank">Folder</a>')
    links.append(_link(careers.get(company, ''), 'Careers'))
    return (f'<article class="item" data-lane="{escape(row["lane"])}">'
            f'<div class="q co">{escape(row["company"])}</div>'
            f'<div class="q role">{escape(row["role"])}</div>'
            f'<div class="meta">{"".join(badges)}<span class="date">{escape(row["last_checked"])}</span></div>'
            f'<div class="links">{"".join(links)}</div>'
            f'<div class="q note" title="Click to expand">{escape(row["reason_or_open_unknown"])}</div>'
            '</article>')


def _groups(key, rows, column, careers, locked, age):
    """Status sub-groups of one section. Returns (html, [(group key, status, count)])."""
    html, index = [], []
    for i, (status, members) in enumerate(_by_status(rows)):
        sub = f'{key}-{i}'
        index.append((sub, status, len(members)))
        cards = ''.join(_item(r, careers, locked, age) for r in _sorted(members, column))
        html.append(f'<div class="group" data-group="{sub}"><h3>{escape(status)} '
                    f'<span data-count="{sub}">{len(members)}</span></h3>{cards}</div>')
    return ''.join(html), index


def _activity(log):
    if not log:
        return '<p class="empty">No status changes logged yet.</p>'
    # Newest date first; within a date, the line appended last comes first.
    recent = sorted(reversed(log), key=lambda e: e.get('date', ''), reverse=True)[:RECENT]
    body = []
    for entry in recent:
        e = {k: escape(entry.get(k, '')) for k in ('date', 'company', 'role', 'from', 'to', 'source', 'note')}
        name = f'{e["company"]} · {e["role"]}'
        change = f'{e["from"] or "new"} → {e["to"]}'
        body.append(f'<tr><td class="date">{e["date"]}</td><td>{_link(entry.get("url", ""), name) or name}</td>'
                    f'<td>{change}</td><td>{e["source"]}</td><td>{e["note"]}</td></tr>')
    return ('<div class="scroll"><table><thead><tr><th>Date</th><th>Ad</th><th>Change</th><th>Source</th>'
            f'<th>Note</th></tr></thead><tbody>{"".join(body)}</tbody></table></div>')


def _age_badge(today, fresh_days):
    """Days since posted_at as a badge; an OPEN ad posted within fresh_days is marked fresh."""
    day = datetime.date.fromisoformat(today)

    def badge(row):
        days = age_days(row.get('posted_at', ''), day)
        if days is None:
            return ''
        if row['decision'] == 'OPEN' and days <= fresh_days:
            return f'<span class="badge fresh" title="Posted {escape(row["posted_at"])}">fresh · {days} d</span>'
        return f'<span class="badge age" title="Posted {escape(row["posted_at"])}">{days} d</span>'
    return badge


def build_html(ads, companies, log, today, fresh_days=7):
    age = _age_badge(today, fresh_days)
    careers = {c['company'].strip().casefold(): c['careers_url'] for c in companies if c.get('careers_url')}
    locked = {}
    for row in ads:
        if row['set']:
            locked.setdefault(company_key(row['company']), row['set'])

    by_column = {key: [] for key, _ in COLUMNS}
    dna = []
    for row in ads:
        column = _column(row)
        (dna if column is None else by_column[column]).append(row)

    columns = []
    for key, title in COLUMNS:
        rows = by_column[key]
        body, _ = _groups(key, rows, key, careers, locked, age)
        columns.append(f'<section class="column" data-group="{key}" id="col-{key}"><h2>{title} '
                       f'<span data-count="{key}">{len(rows)}</span></h2><div class="cards">{body}</div></section>')

    dna_body, dna_index = _groups('dna', dna, 'dna', careers, locked, age)
    chips = ''.join(f'<span class="chip">{escape(status)} <b data-count="{sub}">{n}</b></span>'
                    for sub, status, n in dna_index)

    decisions = {'OPEN': 0, 'APPLIED': 0, DNA: 0}
    for row in ads:
        decisions[row['decision']] = decisions.get(row['decision'], 0) + 1
    totals = ''.join(f'<span class="chip">{escape(name)} <b>{n}</b></span>' for name, n in decisions.items())
    lanes = ''.join(f'<option value="{lane}">Lane {lane}</option>' for lane in LANES)

    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>Job pipeline</title>
<style>{CSS}</style>
</head>
<body>
<header>
<h1>Job pipeline</h1>
<div id="totals">{totals}<span class="chip">ads <b>{len(ads)}</b></span></div>
<span class="date">generated {today}</span>
<div id="filters">
<input id="q" type="search" placeholder="Filter by company, role or note" autocomplete="off" autofocus>
<select id="lane" aria-label="Lane"><option value="">All lanes</option>{lanes}<option value="-">No lane</option></select>
</div>
</header>
<main>
<div id="board">{''.join(columns)}</div>
<details id="activity" class="panel"><summary>Recent activity</summary>{_activity(log)}</details>
<details id="dna" class="panel" data-group="dna"><summary>{DNA} <b data-count="dna">{len(dna)}</b> {chips}</summary>
<div class="rows">{dna_body}</div></details>
</main>
<script>{JS}</script>
</body>
</html>
'''


def render(root):
    pipeline = Path(root) / 'pipeline'
    html = build_html(load_ads(root),
                      _read(pipeline / 'companies.csv'),
                      _read(pipeline / 'status-log.tsv', delimiter='\t'),
                      datetime.date.today().isoformat(),
                      setting(root, 'pipeline', 'fresh_days', 7))
    tmp = pipeline / f'.board.html.{os.getpid()}.tmp'
    try:
        tmp.write_bytes(html.encode('utf-8'))
        os.replace(tmp, pipeline / 'board.html')
    finally:
        tmp.unlink(missing_ok=True)


CSS = '''
:root{color-scheme:light dark;--bg:#f4f5f7;--panel:#fff;--line:#d9dce1;--text:#1b1f24;--dim:#66707c;--accent:#2563c9;--tag:#e8edf5}
@media (prefers-color-scheme:dark){:root{--bg:#14161a;--panel:#1d2026;--line:#31363f;--text:#e6e8eb;--dim:#98a1ad;--accent:#7aabf5;--tag:#2a303a}}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--text);font:13px/1.4 system-ui,-apple-system,sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
header{position:sticky;top:0;z-index:1;display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;padding:10px 14px;background:var(--panel);border-bottom:1px solid var(--line)}
h1{margin:0;font-size:16px}
h2{margin:0;padding:8px 10px;font-size:13px;border-bottom:1px solid var(--line)}
h3{margin:4px 0 6px;font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--dim)}
.chip{display:inline-block;margin-right:6px;padding:2px 8px;border-radius:10px;background:var(--tag);font-weight:400}
#filters{margin-left:auto;display:flex;gap:8px}
input,select{font:inherit;color:inherit;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:6px 8px}
#q{width:300px;max-width:60vw}
main{padding:12px}
#board{display:grid;grid-template-columns:repeat(4,minmax(230px,1fr));gap:10px;overflow-x:auto;align-items:start}
.column,.panel{background:var(--panel);border:1px solid var(--line);border-radius:8px}
.cards{max-height:calc(100vh - 150px);overflow-y:auto;padding:8px}
.cards .item{margin-bottom:8px;padding:8px;border:1px solid var(--line);border-radius:6px;background:var(--bg)}
.co{font-weight:600}
.meta,.links{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:4px}
.links{gap:12px}
.badge{padding:0 6px;border-radius:4px;background:var(--tag);font-size:11px}
.badge.set{border:1px solid var(--accent)}
.badge.fresh{background:var(--accent);color:var(--panel)}
.date{color:var(--dim);font-size:11px;white-space:nowrap}
.note{margin-top:4px;color:var(--dim);font-size:12px;cursor:pointer;overflow:hidden;overflow-wrap:anywhere;display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2}
.note.full{display:block}
.note:empty{display:none}
.panel{margin-top:12px}
summary{padding:10px;cursor:pointer;font-weight:600}
.rows{padding:0 10px 10px}
.rows h3{margin-top:12px}
.rows .item{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,3fr) minmax(0,2fr) minmax(0,2fr) minmax(0,4fr);gap:10px;padding:5px 0;border-top:1px solid var(--line);content-visibility:auto;contain-intrinsic-size:auto 46px}
.rows .item>*{margin-top:0;align-content:start}
.scroll{overflow-x:auto;padding:0 10px 10px}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;vertical-align:top;padding:4px 8px 4px 0;border-top:1px solid var(--line)}
.empty{padding:0 10px;color:var(--dim)}
'''

JS = '''
const q = document.getElementById('q');
const lane = document.getElementById('lane');
const items = [...document.querySelectorAll('.item')];
for (const item of items)
  item.dataset.q = [...item.querySelectorAll('.q')].map(e => e.textContent).join(' ').toLowerCase();

function apply() {
  const terms = q.value.toLowerCase().split(/\\s+/).filter(Boolean);
  const want = lane.value;
  for (const item of items) {
    const laneOk = !want || item.dataset.lane === (want === '-' ? '' : want);
    item.hidden = !(laneOk && terms.every(t => item.dataset.q.includes(t)));
  }
  const filtering = terms.length > 0 || want !== '';
  for (const group of document.querySelectorAll('[data-group]')) {
    const key = group.dataset.group;
    const all = group.querySelectorAll('.item');
    const shown = [...all].filter(i => !i.hidden).length;
    for (const count of document.querySelectorAll(`[data-count="${key}"]`))
      count.textContent = filtering ? `${shown}/${all.length}` : all.length;
    if (group.classList.contains('group')) group.hidden = shown === 0;
  }
}
q.addEventListener('input', apply);
lane.addEventListener('change', apply);
document.addEventListener('click', e => {
  if (e.target.classList.contains('note')) e.target.classList.toggle('full');
});
apply();
'''


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--root', default=ROOT)
    root = Path(parser.parse_args(argv).root)
    render(root)
    print(root / 'pipeline' / 'board.html')


if __name__ == '__main__':
    main()
