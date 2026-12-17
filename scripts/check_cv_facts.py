"""Refuse CV claims that the fact sources don't support.

Usage (from the repo root):
  python3 scripts/check_cv_facts.py <cv.md> [--facts FILE ...] [--set A|B] [--root DIR]

Fact sources, by default: profile.md, answers/short.md, and the CV's set short.md (answers/set-a/short.md or
answers/set-b/short.md). The set comes from --set, else the CV's folder (set-a/, set-b/), else a
"Base: Set A|B" line in the README.md next to the CV, else the `set` in the ad.toml of the ad folder that
holds the CV's cv/. --facts replaces the defaults.
Exit 0 when every claim is supported, 1 on any unsupported claim, 2 on a usage error.

What counts as a claim, on each CV line (URLs, emails, link targets and HTML comments are ignored):
  - date ranges ("Mar 2024 – Present", "Apr–Nov 2021", "2014 – 2017", "2012–17") and dates
    ("December 2022", "2022-12-28")
  - durations in parentheses ("(1 y 7 m)", "(10 m)")
  - numbers: integers, decimals, thousands separators, percentages ("40%", "40 percent"), money
    ("€90k", "90000 EUR"), multipliers ("3x", "doubled", "halved"), "10+", numeric ranges ("1–2"),
    number words ("two" to "twenty", "dozen"), scale words ("millions", "thousands"), scale
    suffixes ("108k", "2M", "1.5bn") and unit suffixes ("800ms", "50GB", "500rps", "500req/s")
  - phone numbers
  - employers: the name in an experience heading ("### Acme - Backend Engineer" -> Acme)
  - rank words in titles (senior, staff, principal, lead, head, manager, director, architect,
    chief, cto, vp, founder, co-founder) on headings, the headline under the name, and italic
    role lines ("_Backend Engineer · Mar 2024 – Present_"); on other lines inside an employer
    entry, only when used as a title ("Tech Lead", "Staff Engineer", "Head of", "CTO")
Not claims: "one", versions ("Ext JS 6", "v2"), tokens glued to letters ("B2B", "S3", "GPT-4"), "N+1".

Matching rule. Each source line is split into clauses: table cells, items separated by "·" or ";",
and sentences. Both sides go through the same extractor, so "nine" = "9", "~5.5" = "5.5",
"1,174" = "1174", "108k" = "108000", "2M" = "2 million" = "2,000,000", "800ms" = "800 ms",
"doubled" = "2x", "40 percent" = "40%", "Present" = "now", and "2014–17" = "2014 – 2017". A CV claim is supported when one source clause
  1. holds an equal claim (a year also matches a date or range in that year; a year-only range
     matches a month range with the same years; a date matches a range endpoint), and
  2. shares a keyword with the CV line (stopwords, number words, month names and time units
     removed; "master" = "msc", "bachelor" = "bsc"). A source table row's first cell counts as part
     of each of its clauses.
     A date range or title rank word inside an employer entry must instead share the employer's
     name, so a date range can't be borrowed from another employer.
A duration must equal the months of the date range on its line, counted either end-exclusive or
end-inclusive. An employer's first word must appear in a source clause that holds a date or range.

Ad title. When the README.md next to the CV has a line "Ad title: <exact title>", rank words are
not checked in a headline equal to it, nor in an experience title equal to it (in a
"### Employer - Title" heading or the entry's italic role line). Every other title is checked.
AGENTS.md requires the headline of every sent CV to equal the ad title.

Escape: a line containing <!-- fact-ok: reason --> (non-empty reason) is skipped and counted.
"""
import argparse
import datetime
import os
import re
import sys
from collections import namedtuple

from jobs import ROOT


Claim = namedtuple('Claim', 'kind value text')
Miss = namedtuple('Miss', 'line_no line claim reason nearest')

MONTHS = {m: i + 1 for i, m in enumerate(
    'jan feb mar apr may jun jul aug sep oct nov dec'.split())}
MON = r'(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?'
DASH = r'\s*(?:[–—-]|\bto\b)\s*'
NOW = r'(?:present|now|current|today)'
YEAR = r'(?:19[5-9]\d|20\d\d)'
NUMBER_WORDS = {w: i + 2 for i, w in enumerate(
    'two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen '
    'sixteen seventeen eighteen nineteen twenty'.split())}
NUMBER_WORDS['dozen'] = 12
SCALE = {'thousand': 1e3, 'million': 1e6, 'billion': 1e9, 'k': 1e3, 'm': 1e6, 'b': 1e9, 'bn': 1e9}
SCALE_SUFFIX = r'(?-i:[kKMB])|bn'
UNIT_SUFFIX = r'ms|s|secs?|mins?|h|hrs?|[kmgtp]i?b|req/s|rps|qps|rpm|tps'
MULT_VERBS = {stem + end: value
              for stem, value in (('doubl', 2), ('tripl', 3), ('quadrupl', 4), ('halv', 0.5))
              for end in ('ed', 'ing')}
CURRENCY = {'€': 'EUR', '$': 'USD', '£': 'GBP', 'eur': 'EUR', 'usd': 'USD', 'gbp': 'GBP'}
RANKS = {'senior', 'staff', 'principal', 'lead', 'head', 'manager', 'director', 'architect',
         'chief', 'cto', 'vp', 'founder', 'co-founder'}
STANDALONE_RANKS = {'chief', 'cto', 'vp', 'founder', 'co-founder'}
TITLE_WORDS = RANKS | {
    'engineer', 'developer', 'programmer', 'consultant', 'scientist', 'designer', 'officer',
    'tech', 'team', 'technical', 'engineering', 'software', 'backend', 'frontend', 'full-stack',
    'fullstack', 'platform', 'product', 'project', 'solutions', 'systems', 'data', 'devops',
    'infrastructure', 'mobile', 'web', 'qa', 'delivery', 'development', 'research'}
SYNONYMS = {'master': 'msc', 'bachelor': 'bsc', 'cofounder': 'co-founder'}
# Units go with every number, so sharing one says nothing about the topic.
UNITS = {'year', 'month', 'week', 'day', 'hour', 'time', 'yr', 'per', 'annual', 'monthly', 'yearly',
         'sec', 'secs', 'min', 'mins', 'hrs', 'req', 'rps', 'qps', 'rpm', 'tps'}
STOP = set('''the and for with from that this into onto over under across including include
also when where which while both more most other such than then them they their there these
those was were has have had been being are its it's our out not but any all can may per via
about around after before within without between using used use who whom what why how very
just only some each every like well where etc i'm i've his her him she he you your we us my me
year-old today now present current jan feb mar apr may jun jul aug sep sept oct
nov dec january february march april june july august september october november december
'''.split()) | set(NUMBER_WORDS) | set(MULT_VERBS) | UNITS

IGNORE = [
    r'<!--.*?-->',
    r'\]\([^)]*\)',                      # markdown link target; the link text stays
    r'https?://\S+', r'\b[\w.+-]+@[\w-]+\.[\w.]+\b',
    r'\bN\+1\b',
    # versions ("Ext JS 6", "v2", "version 3"); "PHP7" and "ES6" are already glued to letters
    r'\b(?:JS|v|version)\s?\d+(?:\.\d+)*\b(?!\s*(?:%|years?|months?|percent))',
]
FACT_OK = re.compile(r'<!--\s*fact-ok:\s*\S.*?-->', re.I)
CLAUSE_SPLIT = re.compile(r'\s+[·|]\s+|^\s*\||\|\s*$|;\s+|\.\s+(?=[A-Z*_(\[`"~])|\n')
WORD = re.compile(r"[a-z][a-z0-9.+#'-]*[a-z0-9+#]|[a-z]")


def _month(s):
    return MONTHS[s.lower()[:3]]


def _num(s):
    return float(s.replace(',', ''))


def _fmt(v):
    return ('%f' % v).rstrip('0').rstrip('.')


def _date(y, m=None):
    return (int(y), m)


N = r'(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)'
MONEY = re.compile(r'([€$£])\s?' + N + r'(\s?(?:thousand|million|billion)\b|(?:%s)(?![A-Za-z]))?'
                   % SCALE_SUFFIX
                   + '|' + N + r'\s?(EUR|USD|GBP)\b', re.I)


def money(m):
    if m[1]:
        cur, value, scale = CURRENCY[m[1]], m[2], m[3]
    else:
        cur, value, scale = CURRENCY[m[5].lower()], m[4], None
    return Claim('money', (cur, _num(value) * SCALE.get((scale or '').strip().lower(), 1)), m[0])


# Each pattern turns a match into a Claim. Order matters: a matched span is blanked before the next
# pattern runs, so "Mar 2024" inside a range never also counts as a date or a number.
def _patterns():
    def r1(m):
        end = 'now' if m[5] else _date(m[4], _month(m[3]))
        return Claim('range', (_date(m[2], _month(m[1])), end), m[0])

    def r2(m):
        return Claim('range', (_date(m[3], _month(m[1])), _date(m[3], _month(m[2]))), m[0])

    def r3(m):
        start = int(m[1])
        if re.fullmatch(NOW, m[2], re.I):
            return Claim('range', (_date(start), 'now'), m[0])
        end = int(m[2]) if len(m[2]) == 4 else start // 100 * 100 + int(m[2])
        if end < start:
            return None
        return Claim('range', (_date(start), _date(end)), m[0])

    def phone(m):
        return Claim('phone', re.sub(r'\D', '', m[0]), m[0])

    def iso(m):
        return Claim('date', _date(m[1], int(m[2])), m[0])

    def mdate(m):
        return Claim('date', _date(m[2], _month(m[1])), m[0])

    def duration(m):
        if not (m[1] or m[2]):
            return None
        return Claim('duration', int(m[1] or 0) * 12 + int(m[2] or 0), m[0])

    def pct(m):
        return Claim('pct', _num(m[1]), m[0])

    def mult(m):
        return Claim('mult', _num(m[1]), m[0])

    def nrange(m):
        return Claim('num', '%s-%s' % (_fmt(_num(m[1])), _fmt(_num(m[2]))), m[0])

    def num(m):
        v = _num(m[1]) * SCALE.get((m[2] or '').strip().lower(), 1)
        return Claim('num', _fmt(v) + ('+' if m[3] else ''), m[0])

    def verb(m):
        return Claim('mult', float(MULT_VERBS[m[1].lower()]), m[0])

    def word(m):
        return Claim('num', _fmt(NUMBER_WORDS[m[1].lower()]), m[0])

    def scale(m):
        return Claim('scale', m[1].lower(), m[0])

    n = N
    glue = r'(?<![A-Za-z0-9.,])(?<![A-Za-z]-)'      # not part of B2B, S3, GPT-4, 1.0.2
    after = r'(?![A-Za-z0-9])'
    return [
        (r'\+\d{1,3}(?:[\s-]?\d{2,4}){2,5}', phone),
        (r'\b(%s)-(\d\d)(?:-\d\d)?\b' % YEAR, iso),
        (r'\b(%s)\s+(%s)%s(?:(%s)\s+(%s)|(%s))\b' % (MON, YEAR, DASH, MON, YEAR, NOW), r1),
        (r'\b(%s)%s(%s)\s+(%s)\b' % (MON, DASH, MON, YEAR), r2),
        (r'\b(%s)%s(%s|\d\d|%s)\b' % (YEAR, DASH, YEAR, NOW), r3),
        (r'\(\s*(?:(\d+)\s*y(?:rs?|ears?)?)?\s*(?:(\d+)\s*m(?:os?|onths?)?)?\s*\)', duration),
        (r'\b(%s)\s+(%s)\b' % (MON, YEAR), mdate),
        (MONEY, money),
        (glue + n + r'\s?(?:%|percent\b|per cent\b)', pct),
        (glue + n + r'\s?[x×]' + after, mult),
        (glue + n + r'\s?[–—-]\s?' + n + after, nrange),
        (glue + n + r'(\s?(?:thousand|million|billion)\b|%s)?(\+)?(?:%s)?' % (SCALE_SUFFIX, UNIT_SUFFIX)
         + after, num),
        (r'\b(%s)\b' % '|'.join(MULT_VERBS), verb),
        (r'\b(%s)\b' % '|'.join(NUMBER_WORDS), word),
        (r'\b(hundred|thousand|million|billion)s?\b', scale),
    ]


def _compiled():
    return [(p if hasattr(p, 'sub') else re.compile(p, re.I), fn) for p, fn in _patterns()]


PATTERNS = _compiled()


def strip_ignored(text):
    for pat in IGNORE:
        text = re.sub(pat, lambda m: ' ' * len(m[0]), text, flags=re.I)
    return re.sub(r'[_*`]', ' ', text)           # markdown emphasis glues words to dates


def extract(text):
    """Every number-bearing claim in text, in pattern order."""
    text = strip_ignored(text)
    claims = []
    for pat, fn in PATTERNS:
        def take(m):
            c = fn(m)
            if c is None:
                return m[0]
            claims.append(c)
            return ' ' * len(m[0])
        text = pat.sub(take, text)
    return claims


def keywords(text):
    out = set()
    for w in WORD.findall(strip_ignored(text).lower()):
        w = w.strip(".'-")
        if w.endswith("'s"):
            w = w[:-2]
        if len(w) > 4 and w.endswith('s') and not w.endswith('ss'):
            w = w[:-1]
        w = SYNONYMS.get(w, w)
        if len(w) >= 3 and w not in STOP:
            out.add(w)
    return out


def _years(claim):
    if claim.kind == 'date':
        return {claim.value[0]}
    if claim.kind == 'range':
        return {e[0] for e in claim.value if e != 'now'}
    return set()


def _coarse(endpoint):
    return endpoint if endpoint == 'now' else (endpoint[0], None)


def supports(src, cv):
    """Does source claim src state the same fact as CV claim cv?"""
    if src.kind == cv.kind and src.value == cv.value:
        return True
    if cv.kind == 'num' and re.fullmatch(YEAR, cv.value):
        return int(cv.value) in _years(src)
    if cv.kind == 'range' and src.kind == 'range':
        exact = all(e == 'now' or e[1] is None for e in cv.value)
        return exact and tuple(map(_coarse, src.value)) == cv.value
    if cv.kind == 'date' and src.kind == 'range':
        return cv.value in src.value
    return False


def _months_between(start, end):
    if end == 'now':
        today = datetime.date.today()
        end = (today.year, today.month)
    return (end[0] - start[0]) * 12 + (end[1] - start[1])


class Facts:
    """The fact sources, split into clauses with their claims, keywords and rank words."""

    def __init__(self, paths):
        self.clauses = []          # (path, line_no, text, claims, keywords)
        for path in paths:
            with open(path, encoding='utf-8') as f:
                for i, line in enumerate(f, 1):
                    # A table row's first cell labels every clause in the row ("#phone", "Article").
                    label = line.split('|')[1] if line.lstrip().startswith('|') else ''
                    for part in CLAUSE_SPLIT.split(line):
                        if part and part.strip():
                            self.clauses.append((path, i, part.strip(), extract(part),
                                                 keywords(part) | keywords(label)))

    def supported(self, claim, context, anchor):
        need = {anchor} if anchor else context
        for _, _, _, claims, kws in self.clauses:
            if kws & need and any(supports(s, claim) for s in claims):
                return True
        return False

    def rank_supported(self, rank, context, anchor):
        need = {anchor} if anchor else context
        return any(rank in kws and kws & need for *_, kws in self.clauses)

    def employer_known(self, first_word):
        return any(first_word in kws and any(c.kind in ('range', 'date') for c in claims)
                   for _, _, _, claims, kws in self.clauses)

    def nearest(self, context, anchor=None):
        anchored = [c for c in self.clauses if anchor in c[4]]
        best = max(anchored or self.clauses, key=lambda c: len(c[4] & context), default=None)
        if not best or not (anchored or best[4] & context):
            return None
        path, line_no, text = best[:3]
        return '%s:%d: %s' % (shown(path), line_no, text[:160])


def ranks_in_title_phrases(line):
    """Rank words used as a job title in running text: "Tech Lead", "Staff Engineer", "Head of",
    "CTO", but not "Secret Manager" or "senior engineers"."""
    words = re.findall(r'[a-z][a-z-]*', strip_ignored(line).lower())
    found = set()
    for i, w in enumerate(words):
        if w not in RANKS:
            continue
        neighbours = words[max(i - 1, 0):i] + words[i + 1:i + 2]
        if (w in STANDALONE_RANKS or words[i + 1:i + 2] == ['of']
                or any(n in TITLE_WORDS for n in neighbours)):
            found.add(w)
    return found


def title_ranks(stripped, entry, title_line, employer):
    if title_line:
        title = stripped.lstrip('#').strip()
        if stripped.startswith('### '):
            title = entry.split(' - ', 1)[1] if ' - ' in entry else ''
        return keywords(title) & RANKS
    return ranks_in_title_phrases(stripped) if employer else set()


GENERIC_ENTRIES = re.compile(r'^(earlier|other|previous|selected)\b', re.I)


def check(cv_text, facts, ad_title=None):
    """Return (misses, claims_checked, fact_ok_lines) for a CV's markdown text."""
    misses, checked, skipped = [], 0, 0
    entry, employer, headline_due = '', None, False
    for line_no, line in enumerate(cv_text.split('\n'), 1):
        stripped = line.strip()
        if FACT_OK.search(line):
            skipped += 1
            continue
        if stripped.startswith('# '):
            headline_due = True
            continue
        title_line = stripped.startswith('#') or stripped.startswith('_')
        is_headline = bool(headline_due and stripped)
        if is_headline:
            title_line, headline_due = True, False
        if stripped.startswith('## '):
            entry, employer = stripped[3:], None
        elif stripped.startswith('### '):
            entry = stripped[4:]
            name = entry.split(' - ')[0].strip()
            employer = None if GENERIC_ENTRIES.match(name) else name
            if employer:
                checked += 1
                first = keywords(employer.split()[0])
                if not first or not facts.employer_known(next(iter(first))):
                    misses.append(Miss(line_no, stripped, Claim('employer', employer, employer),
                                       'employer not in any dated source clause',
                                       facts.nearest(keywords(employer))))
        context = keywords(line)
        anchor = next(iter(keywords(employer.split()[0])), None) if employer else None
        claims = extract(line)
        ranges = [c for c in claims if c.kind == 'range']
        for c in claims:
            checked += 1
            if c.kind == 'duration':
                span = ranges[0].value if ranges else None
                ok = bool(span and span[0][1] and (span[1] == 'now' or span[1][1]))
                if ok:
                    months = _months_between(*span)
                    ok = c.value in (months, months + 1)
                if not ok:
                    misses.append(Miss(line_no, stripped, c,
                                       'duration does not match the date range on this line',
                                       None))
                continue
            claim_anchor = anchor if c.kind == 'range' else None
            if not facts.supported(c, context, claim_anchor):
                misses.append(Miss(line_no, stripped, c, 'no source clause states it',
                                   facts.nearest(context, anchor)))
        rank_line, rank_entry = stripped, entry
        if ad_title and is_headline and re.sub(r'[*_`]', '', stripped).strip() == ad_title:
            rank_line = ''
        elif ad_title and employer and title_line:
            rank_line, rank_entry = stripped.replace(ad_title, ''), entry.replace(ad_title, '')
        for rank in sorted(title_ranks(rank_line, rank_entry, title_line, employer)):
            checked += 1
            if not facts.rank_supported(rank, context, anchor):
                misses.append(Miss(line_no, stripped, Claim('title', rank, rank),
                                   'title rank word not in a source clause'
                                   + (' with ' + employer if employer else ''),
                                   facts.nearest(context, anchor)))
    return misses, checked, skipped


AD_TITLE = re.compile(r'^\W*Ad title:\s*`?(.+?)`?\s*$', re.M)


def ad_title_of(cv_dir):
    """The "Ad title:" line of the README.md next to an adapted cv.md (an ad folder's cv/), or None."""
    readme = os.path.join(cv_dir, 'README.md')
    if not os.path.exists(readme):
        return None
    with open(readme, encoding='utf-8') as f:
        m = AD_TITLE.search(f.read())
    return m[1].strip() if m else None


def default_facts(cv_path, root, set_name=None):
    paths = [os.path.join(root, 'profile.md'), os.path.join(root, 'answers', 'short.md')]
    cv_dir = os.path.dirname(os.path.abspath(cv_path))
    if not set_name:
        base = os.path.basename(cv_dir)
        if base in ('set-a', 'set-b'):
            set_name = base[-1]
        else:
            readme = os.path.join(cv_dir, 'README.md')
            if os.path.exists(readme):
                with open(readme, encoding='utf-8') as f:
                    m = re.search(r'Base:\s*Set ([AB])\b', f.read())
                set_name = m[1] if m else None
        ad_toml = os.path.join(os.path.dirname(cv_dir), 'ad.toml')
        if not set_name and os.path.basename(cv_dir) == 'cv' and os.path.exists(ad_toml):
            import jobs
            set_name = jobs.read_ad_toml(ad_toml).get('set') or None
    if set_name:
        short = os.path.join(root, 'answers', 'set-' + set_name.lower(), 'short.md')
        if os.path.exists(short):
            paths.append(short)
    return paths


def shown(path):
    rel = os.path.relpath(path)
    return path if rel.startswith('..') else rel


def describe(claim):
    if claim.kind in ('employer', 'title'):
        return '%s "%s"' % (claim.kind, claim.text)
    return '%s "%s"' % (claim.kind, claim.text.strip())


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('cv')
    p.add_argument('--facts', nargs='+', help='fact sources (replace the defaults)')
    p.add_argument('--set', choices=['A', 'B', 'a', 'b'], help='answer set of the CV')
    p.add_argument('--root', default=ROOT, help='workspace root (default: workspace/ in this repo)')
    args = p.parse_args(argv)
    cv = args.cv if os.path.exists(args.cv) else os.path.join(args.root, args.cv)
    if not os.path.exists(cv):
        print('No such CV: %s' % args.cv, file=sys.stderr)
        return 2
    paths = args.facts or default_facts(cv, args.root, args.set)
    missing = [f for f in paths if not os.path.exists(f)]
    if missing:
        print('No such fact source: %s' % ', '.join(missing), file=sys.stderr)
        return 2
    with open(cv, encoding='utf-8') as f:
        ad_title = ad_title_of(os.path.dirname(os.path.abspath(cv)))
        misses, checked, skipped = check(f.read(), Facts(paths), ad_title)
    for m in misses:
        print('%s:%d: unsupported %s (%s)' % (shown(cv), m.line_no, describe(m.claim), m.reason))
        print('    line:    %s' % m.line[:200])
        if m.nearest:
            print('    nearest: %s' % m.nearest)
    print('%s: %d claims checked against %s; %d unsupported; %d line(s) skipped by fact-ok'
          % (shown(cv), checked, ', '.join(shown(x) for x in paths), len(misses), skipped))
    return 1 if misses else 0


if __name__ == '__main__':
    sys.exit(main())
