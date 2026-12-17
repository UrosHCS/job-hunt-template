#!/usr/bin/env python3
"""Scripted reads and writes for the job-hunt pipeline (CSV/markdown stay the source of truth).

Agents call this instead of hand-editing the ad index under pipeline/ads/, companies.csv and log.md.
An ad lives in exactly one place: pipeline/ads/open.csv (decision OPEN), pipeline/ads/declined/<YYYY-MM>.csv
(DO NOT APPLY, by the month it was first seen), or its own folder pipeline/ads/<STATUS_DIR[status]>/<slug>/
once the candidate prepares it. Every write is atomic, idempotent and serialized by an exclusive lock on
pipeline/.jobs.lock; status transitions are appended to pipeline/status-log.tsv and to the folder's progress.md.
A command that stops partway is finished by its rerun: every write moves each ad to where its status says and
points every link to a moved folder at its new place.
Other scripts import it: load_ads, read_ad_toml, normalize_url, company_key, parent_name, seen, add, prepare,
set_status, set_field, record_applied, log_event, check, load_config, setting, age_days, cli_command.
"""
import argparse
import contextlib
import csv
import datetime
import fcntl
import importlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(SCRIPTS)
ROOT = os.path.join(REPO, 'workspace')  # every script's default workspace root
AD_TEMPLATE = os.path.join(REPO, 'templates', 'ad')

# The only place ad statuses are defined. decision is always derived from status.
STATUS_DECISION = {
    'candidate': 'OPEN',
    'candidate (older, unscreened for batch)': 'OPEN',
    'needs-decision': 'OPEN',
    'preparing': 'OPEN',
    'applied': 'APPLIED',
    'interview': 'APPLIED',
    'offer': 'APPLIED',
    'no-response': 'APPLIED',
    'rejected (company)': 'APPLIED',
    'withdrawn': 'APPLIED',
    'rejected (gate)': 'DO NOT APPLY',
    'skipped': 'DO NOT APPLY',
    'not-applicable (candidate)': 'DO NOT APPLY',
}
# The directory under pipeline/ads/ that holds a folder ad of each status.
STATUS_DIR = {
    'candidate': 'preparing',
    'candidate (older, unscreened for batch)': 'preparing',
    'needs-decision': 'preparing',
    'preparing': 'preparing',
    'applied': 'applied',
    'interview': 'interview',
    'offer': 'offer',
    'no-response': 'no-response',
    'rejected (company)': 'rejected',
    'withdrawn': 'withdrawn',
    'rejected (gate)': 'dropped',
    'skipped': 'dropped',
    'not-applicable (candidate)': 'dropped',
}
# An ad with one of these statuses must have a folder.
NEEDS_FOLDER = {s for s, d in STATUS_DECISION.items() if s == 'preparing' or d == 'APPLIED'}
LANES = ('S', 'A', 'B', 'C', '')  # priority order; strategy.md defines each
SETS = ('A', 'B', '')
COMPANY_STATUSES = ('Eligible', 'Promising-unknowns', 'Watch', 'Rejected', 'Closed')
AD_COLUMNS = ['company', 'role', 'url', 'status', 'decision', 'lane', 'reason_or_open_unknown',
              'last_checked', 'set', 'posted_at', 'seen_at']
# ad.toml: every index column but the derived decision, then what only a prepared ad has.
AD_TOML_KEYS = [c for c in AD_COLUMNS if c != 'decision'] + ['form_url', 'ats', 'prepared', 'submitted', 'batch']
FOLDER_FIELDS = ('form_url', 'ats', 'batch')  # free-text ad.toml keys set-field writes
SET_FIELDS = ('set', 'lane') + FOLDER_FIELDS
COMPANY_COLUMNS = ['company', 'category', 'status', 'current_roles', 'status_reason', 'company_notes',
                   'careers_url', 'last_checked']
STATUS_LOG_COLUMNS = ['date', 'url', 'company', 'role', 'from', 'to', 'source', 'note']
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
SUBMITTED_PLACEHOLDERS = ('', '—', '-', 'YYYY-MM-DD')  # ad.toml "submitted" values that mean "not yet"
# A role suffix made only of these words is a location, not part of the role ("... - EMEA", "..., Remote").
LOCATION_WORDS = {'remote', 'europe', 'emea', 'eu', 'serbia', 'belgrade', 'anywhere', 'worldwide', 'global',
                  'hybrid', 'uk', 'us', 'usa', 'apac', 'latam', 'americas'}


class JobsError(Exception):
    """A refused write. Nothing was written, unless the message says to rerun the command."""


def load_config(root=ROOT):
    """The candidate's preferences: <root>/config.toml, started from templates/config.toml."""
    path = os.path.join(root, 'config.toml')
    if not os.path.isfile(path):
        raise FileNotFoundError(f'no {path}: copy templates/config.toml there and fill it in')
    import tomllib  # here, so scripts that never read TOML still run on Python < 3.11
    with open(path, 'rb') as f:
        return tomllib.load(f)


def setting(root, table, key, default):
    """One value from <root>/config.toml, or `default` when the file, table or key is missing.
    A value of another type than the default stops the script with a message naming the key."""
    try:
        value = load_config(root).get(table, {}).get(key, default)
    except FileNotFoundError:
        return default
    if not isinstance(value, type(default)) or isinstance(value, bool) != isinstance(default, bool):
        kind = {bool: 'true or false', int: 'a whole number', str: 'a string'}.get(type(default), 'a list')
        raise SystemExit(f'{os.path.join(root, "config.toml")}: [{table}] {key} must be {kind}, '
                         f'like {default!r}, not {value!r}')
    return value


def age_days(posted_at, today=None):
    """Whole days since a YYYY-MM-DD date, 0 for a date after today, None when it is empty or not a date."""
    if not isinstance(posted_at, str) or not DATE_RE.match(posted_at):
        return None
    try:
        posted = datetime.date.fromisoformat(posted_at)
    except ValueError:
        return None
    return max(0, ((today or datetime.date.today()) - posted).days)


def cli_command(args, root=ROOT):
    """A shell-quoted `python3 scripts/jobs.py ...` line to print for the candidate; --root unless default."""
    extra = [] if os.path.abspath(root) == ROOT else ['--root', root]
    return ' '.join(shlex.quote(a) for a in ['python3', 'scripts/jobs.py', *extra, *args])


def _paths(root):
    p = os.path.join(root, 'pipeline')
    return {
        'ads': os.path.join(p, 'ads'),
        'companies': os.path.join(p, 'companies.csv'),
        'status_log': os.path.join(p, 'status-log.tsv'),
        'log': os.path.join(root, 'log.md'),
    }


_lock_depth = {}  # lock path -> nesting depth held by this process


@contextlib.contextmanager
def _write_lock(root):
    """Hold the exclusive pipeline lock for one read-modify-write. Re-entrant within a process."""
    path = os.path.join(os.path.abspath(root), 'pipeline', '.jobs.lock')
    if _lock_depth.get(path):
        _lock_depth[path] += 1
        try:
            yield
        finally:
            _lock_depth[path] -= 1
        return
    with open(path, 'a') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        _lock_depth[path] = 1
        try:
            yield
        finally:
            _lock_depth[path] = 0
            fcntl.flock(f, fcntl.LOCK_UN)


def _today():
    return datetime.date.today().isoformat()


def _date(d):
    d = d or _today()
    if not DATE_RE.match(d):
        raise JobsError(f'bad date {d!r}, want YYYY-MM-DD')
    datetime.date.fromisoformat(d)
    return d


def parent_name(name):
    """The company a name stands for: the text before its first '('. A subsidiary, product brand or a
    recruiter's client counts as that company: 'Coinly (Meshpoint)' -> 'Coinly'."""
    return name.split('(')[0].strip() or name


def company_key(name):
    """The one company identity: the parent name, case, whitespace and punctuation (any apostrophe) ignored.
    'ELM’S LAB' = "Elm's Lab" = 'ELMS LAB'; 'Coinly (Meshpoint)' = 'Coinly'; 'wisecat.io' != 'Wisecat'."""
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', parent_name(name)).casefold())


def slug_words(text):
    """Lowercase ASCII words of a text, apostrophes dropped: "OAK'S LAB" -> ['oaks', 'lab']."""
    ascii_text = unicodedata.normalize('NFKD', re.sub(r"['’]", '', text)).encode('ascii', 'ignore').decode()
    return re.findall(r'[a-z0-9]+', ascii_text.lower())


def ad_slug(date, company, role):
    """A folder name: <date>-<company words>-<first 6 role words>."""
    return '-'.join([date, *slug_words(parent_name(company)), *slug_words(role)[:6]])


# ---------------------------------------------------------------- CSV tables

class Table:
    """A CSV file whose untouched records are written back byte-for-byte.

    Each entry is [row, original_row, raw_text]. row is None for a malformed record
    (wrong field count), which is kept verbatim and reported by check. A Table made with
    `header` for a file that does not exist yet starts empty and creates the file on save.
    """

    def __init__(self, path, header=None):
        self.path = path
        if header is not None and not os.path.exists(path):
            self.original, text = '', ','.join(header) + '\n'
        else:
            with open(path, encoding='utf-8', newline='') as f:
                text = self.original = f.read()
        lines = re.findall(r'[^\n]*\n|[^\n]+', text)
        consumed = []

        def feed():
            for line in lines:
                consumed.append(line)
                yield line

        reader = csv.reader(feed())
        self.header = next(reader, [])
        self.header_raw = ''.join(consumed)
        consumed.clear()
        self.newline = '\r\n' if self.header_raw.endswith('\r\n') else '\n'
        self.entries = []
        self.malformed = []  # (record number, field count)
        for n, rec in enumerate(reader, start=2):
            raw = ''.join(consumed)
            consumed.clear()
            if len(rec) == len(self.header):
                row = dict(zip(self.header, rec))
                self.entries.append([row, dict(row), raw])
            else:
                self.malformed.append((n, len(rec)))
                self.entries.append([None, None, raw])

    @property
    def rows(self):
        return [e[0] for e in self.entries if e[0] is not None]

    def append(self, row):
        """Add a record. The table holds `row` itself, its missing columns set to ''."""
        for c in self.header:
            row.setdefault(c, '')
        self.entries.append([row, None, None])

    def remove(self, row):
        self.entries = [e for e in self.entries if e[0] is not row]

    def render(self):
        out = [self.header_raw]
        for row, orig, raw in self.entries:
            if raw is not None and (row is None or row == orig):
                out.append(raw)
                continue
            if out and not out[-1].endswith('\n'):
                out.append(self.newline)
            buf = io.StringIO(newline='')
            csv.writer(buf, lineterminator=self.newline).writerow([row[c] for c in self.header])
            out.append(buf.getvalue())
        return ''.join(out)

    def save(self):
        _atomic_write(self.path, self.render())


def _atomic_write(path, text):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    mode = os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o644
    fd, tmp = tempfile.mkstemp(dir=d, prefix='.' + os.path.basename(path) + '.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# ---------------------------------------------------------------- ad.toml

def _toml_string(value):
    return json.dumps(value, ensure_ascii=False).replace('\x7f', '\\u007f')


def ad_toml_text(record):
    """An ad.toml: AD_TOML_KEYS in order, then any other key the record holds, one `key = "value"` per line."""
    keys = AD_TOML_KEYS + [k for k in record if k not in AD_TOML_KEYS and k not in ('decision', 'folder')]
    return ''.join(f'{k} = {_toml_string(record.get(k, ""))}\n' for k in keys)


def read_ad_toml(path):
    """An ad.toml as a dict of strings. ValueError names what is wrong with it."""
    import tomllib
    with open(path, 'rb') as f:
        try:
            data = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise ValueError(f'not valid TOML: {e}') from None
    bad = [k for k, v in data.items() if not isinstance(v, str)]
    if bad:
        raise ValueError(f'values must be strings: {", ".join(bad)}')
    return data


# ---------------------------------------------------------------- the ad store

def _csv_home(row):
    """Where a folderless row belongs, relative to pipeline/ads/, or None when no CSV may hold it."""
    decision = STATUS_DECISION.get(row['status'])
    if decision == 'OPEN':
        return 'open.csv'
    if decision == 'DO NOT APPLY':
        month = next((d[:7] for d in (row.get('seen_at', ''), row['last_checked']) if DATE_RE.match(d or '')), None)
        return f'declined/{month}.csv' if month else None
    return None


def _git_tracked(path):
    """True when `path` sits in a git work tree and git tracks a file in it."""
    try:
        out = subprocess.run(['git', 'ls-files', '-z', '--', '.'], cwd=path, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and bool(out.stdout)


def _move_dir(src, dst):
    """Move a folder to a free `dst`: `git mv` when git tracks it, else a rename."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if _git_tracked(src):
        out = subprocess.run(['git', 'mv', src, dst], cwd=os.path.dirname(src), capture_output=True)
        if out.returncode:
            raise JobsError(f'git mv {src} {dst} failed: {out.stderr.decode(errors="replace").strip()}\n'
                            'Fix that, then rerun the command to finish the move.')
    else:
        os.rename(src, dst)
    with contextlib.suppress(OSError):
        os.rmdir(os.path.dirname(src))  # only when the status directory is now empty


# ---------------------------------------------------------------- links to ad folders

STATUS_DIRS = sorted(set(STATUS_DIR.values()))
# A path naming an ad folder: ads/<status dir>/<slug>.
FOLDER_REF = re.compile(r'(?<![\w-])ads/(' + '|'.join(map(re.escape, STATUS_DIRS)) + r')/([a-z0-9][a-z0-9-]*)(?![\w-])')
MD_LINK = re.compile(r'\]\(([^)\s]+)')


def _md_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
        for name in sorted(filenames):
            if name.endswith('.md'):
                yield os.path.join(dirpath, name)


def _read_md(path):
    """A Markdown file's text, or None when it is not UTF-8 (such a file is never rewritten)."""
    with open(path, 'rb') as f:
        data = f.read()
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return None


def _folder_refs(path, text, ads_dir, homes):
    """(start, end, fix) for every reference in `text` to an ad folder that isn't where it points: a path
    holding ads/<dir>/<slug>, or a relative Markdown link that resolves into pipeline/ads/<dir>/<slug>.
    homes maps each slug to its status directory (None when two directories hold it). fix is the corrected
    text, or None when no folder has that slug."""
    def stale(d, slug):
        return slug not in homes or homes[slug] not in (None, d)

    refs = [(m.start(), m.end(), f'ads/{homes[m[2]]}/{m[2]}' if m[2] in homes else None)
            for m in FOLDER_REF.finditer(text) if stale(m[1], m[2])]
    here = os.path.dirname(path)
    for m in MD_LINK.finditer(text):
        target = re.split(r'[#?]', m[1], maxsplit=1)[0]
        if not target or re.match(r'[a-z][a-z0-9+.-]*:|/', target, re.I) or FOLDER_REF.search(target):
            continue  # a URL, an absolute path, an anchor, or a path the pattern above covers
        parts = os.path.relpath(os.path.normpath(os.path.join(here, target)), ads_dir).split(os.sep)
        if len(parts) < 2 or parts[0] not in STATUS_DIRS or not stale(parts[0], parts[1]):
            continue
        fix = None
        if parts[1] in homes:
            fix = os.path.relpath(os.path.join(ads_dir, homes[parts[1]], *parts[1:]), here).replace(os.sep, '/')
            fix += '/' if target.endswith('/') else ''
        refs.append((m.start(1), m.start(1) + len(target), fix))
    return sorted(refs)


def progress_line(entry):
    """One progress.md line for a status-log entry."""
    line = f"- {entry['date']} · {entry['from'] or '—'} → {entry['to']}"
    return line + (f" · {_clean(entry['note'])}" if entry.get('note') else '')


def _latest_status(root):
    """Normalized URL -> the status its latest status-log line moved it to."""
    path = _paths(root)['status_log']
    latest = {}
    if os.path.exists(path):
        with open(path, encoding='utf-8', newline='') as f:
            for line in f.read().split('\n')[1:]:
                fields = line.split('\t')
                if len(fields) == len(STATUS_LOG_COLUMNS):
                    latest[normalize_url(fields[1])] = fields[5]
    return latest


class AdStore:
    """Every ad, from open.csv, declined/*.csv and each folder's ad.toml under pipeline/ads/.

    self.rows holds one dict per ad (AD_COLUMNS; a folder ad's dict also holds its other ad.toml keys).
    self.where maps id(row) to ('csv', <file>) or ('folder', <dir>/<slug>), both relative to pipeline/ads/.
    A URL found in more than one place keeps one copy: a folder beats CSV rows, then the row in the file its
    status names, then the row whose status the status log reached last. The others go to self.stale, and
    save() deletes them. Anything it can't settle, or can't read, goes to self.load_errors, which block writes.
    save() writes what changed and finishes what an earlier run left half done: every ad moves to where
    its status says, and every link to a moved folder follows it.
    """

    def __init__(self, root):
        self.root = root
        self.dir = _paths(root)['ads']
        self.tables, self.folders, self.rows, self.where = {}, {}, [], {}
        self.load_errors = []  # (kind, message)
        self.stale = []  # (row, where): CSV copies of an ad that lives elsewhere
        self.progress = []  # (row, line) for progress.md
        self.new_folders = {}  # id(row) -> True when the folder gets templates/ad/form.md
        if not os.path.isdir(self.dir):
            self.load_errors.append(('index', 'pipeline/ads/ is missing; python3 scripts/setup.py makes it'))
        elif not os.path.isfile(os.path.join(self.dir, 'open.csv')):
            self.load_errors.append(('index', 'pipeline/ads/open.csv is missing; restore it from git, or run '
                                              'python3 scripts/setup.py for an empty one'))
        names = ['open.csv'] + sorted(f'declined/{n}' for n in self._listdir('declined') if n.endswith('.csv'))
        for rel in names:
            if os.path.isfile(os.path.join(self.dir, rel)):
                self.tables[rel] = Table(os.path.join(self.dir, rel))
                for row in self.tables[rel].rows:
                    self._track(row, ('csv', rel))
        order = list(dict.fromkeys(STATUS_DIR.values()))
        dirs = [d for d in self._listdir('') if d != 'declined' and os.path.isdir(os.path.join(self.dir, d))]
        for d in sorted(dirs, key=lambda d: (order.index(d) if d in order else len(order), d)):
            for slug in sorted(self._listdir(d)):
                rel = f'{d}/{slug}'
                if not os.path.isdir(os.path.join(self.dir, rel)):
                    continue
                path = os.path.join(self.dir, rel, 'ad.toml')
                try:
                    data = read_ad_toml(path)
                except (OSError, ValueError) as e:
                    self.load_errors.append(('ad_toml', f'ads/{rel}/ad.toml: {e}'))
                    continue
                row = {**{k: '' for k in AD_TOML_KEYS}, **data}
                row['decision'] = STATUS_DECISION.get(row['status'], '')
                self.folders[id(row)] = ad_toml_text(row)
                self._track(row, ('folder', rel))
        self._settle_duplicates()

    def _listdir(self, rel):
        try:
            return [n for n in os.listdir(os.path.join(self.dir, rel)) if not n.startswith('.')]
        except OSError:
            return []

    def _track(self, row, where):
        self.rows.append(row)
        self.where[id(row)] = where

    def _settle_duplicates(self):
        by_url, latest, drop = {}, None, set()
        for r in self.rows:
            by_url.setdefault(normalize_url(r['url']), []).append(r)
        for key, copies in by_url.items():
            if len(copies) < 2:
                continue
            keep = [r for r in copies if self.where[id(r)][0] == 'folder']
            if not keep:
                keep = [r for r in copies if _csv_home(r) == self.where[id(r)][1]]
                if len(keep) > 1:
                    latest = _latest_status(self.root) if latest is None else latest
                    keep = [r for r in keep if r['status'] == latest.get(key)]
            if len(keep) != 1:
                self.load_errors.append(('duplicate_url', f'{len(copies)} ads share URL {key}: '
                                         + '; '.join(f'ads/{self.where[id(r)][1]}' for r in copies)))
                continue
            for r in copies:
                if r is not keep[0]:
                    self.stale.append((r, self.where[id(r)]))
                    drop.add(id(r))
        self.rows = [r for r in self.rows if id(r) not in drop]

    def folder_of(self, row):
        """The ad's folder relative to pipeline/ ('ads/applied/<slug>'), or ''."""
        kind, rel = self.where[id(row)]
        return f'ads/{rel}' if kind == 'folder' else ''

    def find(self, url):
        key = normalize_url(url)
        hits = [r for r in self.rows if normalize_url(r['url']) == key]
        if not hits:
            raise JobsError(f'no ad for {url}')
        return next((r for r in hits if self.folder_of(r)), hits[0])

    def add(self, row):
        """Track a new folderless ad; save() writes it to the CSV its status names."""
        home = _csv_home(row)
        if home is None:
            raise JobsError(f"status {row['status']!r} needs a folder")
        self._table(home).append(row)
        self._track(row, ('csv', home))

    def _table(self, rel):
        if rel not in self.tables:
            self.tables[rel] = Table(os.path.join(self.dir, rel), header=AD_COLUMNS)
        return self.tables[rel]

    def make_folder(self, row, slug, form=False):
        """Give a folderless ad a folder named `slug`; save() creates it where the status says.
        form=True copies templates/ad/form.md into it."""
        if self.folder_of(row):
            raise JobsError(f'{row["url"]} already has the folder {self.folder_of(row)}')
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', slug):
            raise JobsError(f'bad folder name {slug!r}: lowercase ASCII letters, digits and -')
        taken = [f'ads/{d}/{slug}' for d in STATUS_DIRS if os.path.lexists(os.path.join(self.dir, d, slug))]
        taken += [f'ads/{rel}' for kind, rel in self.where.values()
                  if kind == 'folder' and rel.split('/')[1] == slug and f'ads/{rel}' not in taken]
        if taken:
            raise JobsError(f'a folder named {slug} exists already ({", ".join(taken)}). Name this ad\'s folder '
                            f"with {cli_command(['prepare', row['url'], '--slug', '<name>'], self.root)}")
        kind, rel = self.where[id(row)]
        self.tables[rel].remove(row)
        self.where[id(row)] = ('folder', f"{STATUS_DIR[row['status']]}/{slug}")
        for k in AD_TOML_KEYS:
            row.setdefault(k, '')
        self.folders[id(row)] = None  # not on disk yet
        self.new_folders[id(row)] = form

    def log_progress(self, row, entry):
        if self.folder_of(row):
            self.progress.append((row, progress_line(entry)))

    def _home(self, row, status=None):
        """Where the row's folder belongs for `status` (default: its own), relative to pipeline/ads/."""
        d, slug = self.where[id(row)][1].split('/')
        return f"{STATUS_DIR.get(status or row['status'], d)}/{slug}"

    def refuse_taken(self, row, status=None):
        """Raise JobsError when the row's folder must move, or be made, where another folder sits."""
        kind, rel = self.where[id(row)]
        if kind != 'folder':
            return
        home = self._home(row, status)
        if (home != rel or self.folders[id(row)] is None) and os.path.lexists(os.path.join(self.dir, home)):
            raise JobsError(f"{row['company']} · {row['role']} belongs in ads/{home}, but another folder is there "
                            f'already. Rename or move one of the two by hand, then run jobs.py check.')

    def save(self):
        """Write every change, then finish anything left half done. Returns True if it wrote anything.
        Folders first, so a crash never loses an ad that left a CSV for its folder; a CSV row is written to
        its new file before it leaves the old one, so a crash leaves a copy the next load settles."""
        for row in self.rows:
            self.refuse_taken(row)
        wrote = False
        for name in os.listdir(self.dir):
            if name.startswith('.new-'):  # a folder a crashed run was building
                shutil.rmtree(os.path.join(self.dir, name))
        for row in self.rows:
            if self.folder_of(row):
                wrote |= self._save_folder(row)
        for row, (kind, rel) in self.stale:
            self.tables[rel].remove(row)
        self.stale = []
        moved_in = []
        for row in self.rows:
            kind, rel = self.where[id(row)]
            home = _csv_home(row) if kind == 'csv' else None
            if kind == 'csv' and home and home != rel:
                self.tables[rel].remove(row)
                self._table(home).append(row)
                self.where[id(row)] = ('csv', home)
                moved_in.append(home)
        for rel in sorted(self.tables, key=lambda r: r not in moved_in):  # targets before sources
            table = self.tables[rel]
            text = table.render()
            if text != table.original and (table.original or table.rows):
                _atomic_write(table.path, text)
                table.original = text
                wrote = True
        return self._fix_links() or wrote

    def _save_folder(self, row):
        rel, home = self.where[id(row)][1], self._home(row)
        if self.folders[id(row)] is None:
            self._build_folder(row, home)
            return True
        path = os.path.join(self.dir, rel)
        wrote = self._write_progress(row, path)
        toml = ad_toml_text(row)
        if toml != self.folders[id(row)]:
            _atomic_write(os.path.join(path, 'ad.toml'), toml)
            self.folders[id(row)] = toml
            wrote = True
        if home != rel:
            _move_dir(path, os.path.join(self.dir, home))
            self.where[id(row)] = ('folder', home)
            wrote = True
        return wrote

    def _build_folder(self, row, home):
        """Write a new folder in pipeline/ads/.new-<slug>/, then rename it into place in one step."""
        tmp = os.path.join(self.dir, '.new-' + home.split('/')[1])
        os.makedirs(tmp)
        if self.new_folders.get(id(row)):
            with open(os.path.join(AD_TEMPLATE, 'form.md'), encoding='utf-8') as f:
                form = f.read().replace('<Company>', row['company']).replace('<Role>', row['role'])
            _atomic_write(os.path.join(tmp, 'form.md'), form)
        self._write_progress(row, tmp)
        toml = ad_toml_text(row)
        _atomic_write(os.path.join(tmp, 'ad.toml'), toml)
        os.makedirs(os.path.dirname(os.path.join(self.dir, home)), exist_ok=True)
        os.rename(tmp, os.path.join(self.dir, home))
        self.folders[id(row)] = toml
        self.where[id(row)] = ('folder', home)

    def _write_progress(self, row, path):
        """Append this write's progress lines, unless progress.md already ends with them (a rerun)."""
        lines = [line for r, line in self.progress if r is row]
        if not lines:
            return False
        progress = os.path.join(path, 'progress.md')
        text = ''
        if os.path.exists(progress):
            with open(progress, encoding='utf-8', newline='') as f:
                text = f.read()
        if text.splitlines()[-len(lines):] == lines:
            return False
        if text and not text.endswith('\n'):
            text += '\n'
        _atomic_write(progress, text + ''.join(line + '\n' for line in lines))
        return True

    def homes(self):
        """Slug -> status directory of every folder ad; None for a slug two directories hold."""
        homes = {}
        for kind, rel in (self.where[id(r)] for r in self.rows):
            if kind == 'folder':
                d, slug = rel.split('/')
                homes[slug] = d if slug not in homes else None
        return homes

    def folder_refs(self, path, text):
        return _folder_refs(path, text, self.dir, self.homes())

    def _fix_links(self):
        """Point every link to a moved ad folder, in every UTF-8 .md file under the root, at where it is now."""
        wrote = False
        homes = self.homes()
        for path in _md_files(self.root):
            text = _read_md(path)
            refs = [r for r in _folder_refs(path, text, self.dir, homes) if r[2] is not None] if text else []
            for start, end, fix in reversed(refs):
                text = text[:start] + fix + text[end:]
            if refs:
                _atomic_write(path, text)
                wrote = True
        return wrote


def _store_for_write(root):
    """An AdStore to write through; refuses while jobs.py check would report a load error."""
    store = AdStore(root)
    if store.load_errors:
        raise JobsError('the ad index has problems that block every write; fix them, then rerun:\n'
                        + '\n'.join(msg for _, msg in store.load_errors))
    return store


def load_ads(root=ROOT):
    """Every ad as a dict of AD_COLUMNS plus `folder` (relative to pipeline/, '' for a CSV row), CSVs first."""
    store = AdStore(root)
    return [{**{c: r.get(c, '') for c in AD_COLUMNS}, 'folder': store.folder_of(r)} for r in store.rows]


def normalize_url(url):
    """Comparison key for an ad URL: https, lowercase host, no trailing '/', no utm_* params."""
    url = url.strip()
    if '://' not in url:
        url = 'https://' + url
    u = urlsplit(url)
    query = u.query
    pairs = parse_qsl(query, keep_blank_values=True)
    if any(k.lower().startswith('utm_') for k, _ in pairs):
        query = urlencode([(k, v) for k, v in pairs if not k.lower().startswith('utm_')])
    return urlunsplit(('https', u.netloc.lower(), u.path.rstrip('/'), query, u.fragment))


def _locked_sets(rows, exclude=None):
    """Company key -> first set it got, in load order (same rule as gen_to_apply.py)."""
    locked = {}
    for r in rows:
        if r is not exclude and r.get('set'):
            locked.setdefault(company_key(r['company']), r['set'])
    return locked


# ---------------------------------------------------------------- status log

def _clean(s):
    return re.sub(r'[\t\r\n]+', ' ', s or '').strip()


def _append_status_log(root, entries):
    if not entries:
        return
    path = _paths(root)['status_log']
    new = not os.path.exists(path)
    with open(path, 'a', encoding='utf-8', newline='') as f:
        if new:
            f.write('\t'.join(STATUS_LOG_COLUMNS) + '\n')
        for e in entries:
            f.write('\t'.join(_clean(e[c]) for c in STATUS_LOG_COLUMNS) + '\n')


def _transition(row, to, note, date, source):
    """Move row to status `to` in memory; return its status-log entry, or None if unchanged."""
    frm = row['status']
    if frm == to:
        return None
    row['status'] = to
    row['decision'] = STATUS_DECISION[to]
    row['last_checked'] = date
    if note:
        old = row['reason_or_open_unknown']
        row['reason_or_open_unknown'] = f'{note} | {old}' if old else note
    return {'date': date, 'url': row['url'], 'company': row['company'], 'role': row['role'],
            'from': frm, 'to': to, 'source': source, 'note': note}


def _change_status(store, row, to, note, date, source):
    """Transition, give the ad a folder when the new status needs one, and log. Returns the entry or None."""
    entry = _transition(row, to, note, date, source)
    if entry:
        if to in NEEDS_FOLDER and not store.folder_of(row):
            store.make_folder(row, ad_slug(date, row['company'], row['role']))
        store.refuse_taken(row)
        _append_status_log(store.root, [entry])
        store.log_progress(row, entry)
    return entry


# ---------------------------------------------------------------- regeneration

def regenerate(root=ROOT):
    """Rebuild pipeline/to-apply.md, and pipeline/board.html when scripts/gen_board.py exists."""
    if SCRIPTS not in sys.path:
        sys.path.insert(0, SCRIPTS)
    import gen_to_apply
    with _write_lock(root):
        gen_to_apply.render(root)
        if os.path.exists(os.path.join(SCRIPTS, 'gen_board.py')):
            try:
                importlib.import_module('gen_board').render(root)
            except Exception as e:  # the ad write already landed; a broken board must not undo it
                print(f'warning: gen_board.render failed: {e!r}', file=sys.stderr)


# ---------------------------------------------------------------- reads

def find(text='', status=None, decision=None, company=None, root=ROOT):
    t = text.strip().lower()
    out = []
    for r in load_ads(root):
        if t and t not in f"{r['company']}\n{r['role']}\n{r['url']}".lower():
            continue
        if status and r['status'] != status:
            continue
        if decision and r['decision'] != decision:
            continue
        if company and company.strip().lower() not in r['company'].lower():
            continue
        out.append(r)
    return out


def _looks_like_url(q):
    q = q.strip()
    return bool(re.match(r'^(https?://|www\.)', q, re.I)) or ('/' in q and '.' in q.split('/')[0])


def seen(query, root=ROOT):
    """Matches for an ad URL (normalized) or a company name (ignoring case and punctuation).

    Returns {'ads': [...], 'companies': [...], 'seen': bool}. For a URL, seen means the URL
    is tracked; the companies list then holds that ad's company row as context.
    """
    ads = load_ads(root)
    companies = Table(_paths(root)['companies']).rows
    if _looks_like_url(query):
        key = normalize_url(query)
        hit = [r for r in ads if normalize_url(r['url']) == key]
        names = {company_key(r['company']) for r in hit}
        comp = [c for c in companies if company_key(c['company']) in names]
        return {'ads': hit, 'companies': comp, 'seen': bool(hit)}
    key = company_key(query)
    hit = [r for r in ads if company_key(r['company']) == key]
    comp = [c for c in companies if company_key(c['company']) == key]
    return {'ads': hit, 'companies': comp, 'seen': bool(hit or comp)}


# ---------------------------------------------------------------- writes

def add(rows, root=ROOT, date=None, source='cli'):
    """Append new ads to open.csv or declined/<month>.csv. Refuses the whole batch (JobsError) on any
    duplicate URL, bad enum, set-lock conflict, job_file, or status that needs a folder. Returns the added rows."""
    if isinstance(rows, dict):
        rows = [rows]
    date = _date(date)
    with _write_lock(root):
        store = _store_for_write(root)
        known = {normalize_url(r['url']): r for r in store.rows}
        locked = _locked_sets(store.rows)
        errors, new = [], []
        for i, given in enumerate(rows, start=1):
            r = {k: (v or '').strip() for k, v in given.items() if k}
            if 'reason' in r and not r.get('reason_or_open_unknown'):
                r['reason_or_open_unknown'] = r.pop('reason')
            where = f"row {i} ({r.get('company', '?')} · {r.get('role', '?')})"
            missing = [c for c in ('company', 'role', 'url', 'status') if not r.get(c)]
            if missing:
                errors.append(f'{where}: missing {", ".join(missing)}')
                continue
            if r['status'] not in STATUS_DECISION:
                errors.append(f"{where}: unknown status {r['status']!r}")
            elif r['status'] in NEEDS_FOLDER:
                errors.append(f"{where}: status {r['status']!r} needs a folder; add the ad as candidate, then run "
                              'jobs.py prepare or record-applied')
            if r.get('job_file'):
                errors.append(f'{where}: job_file is gone; an ad gets its folder with jobs.py prepare')
            if r.get('lane', '') not in LANES:
                errors.append(f"{where}: unknown lane {r['lane']!r}")
            if r.get('set', '') not in SETS:
                errors.append(f"{where}: unknown set {r['set']!r}")
            if r.get('posted_at') and not DATE_RE.match(r['posted_at']):
                errors.append(f"{where}: posted_at {r['posted_at']!r} is not YYYY-MM-DD")
            dup = known.get(normalize_url(r['url']))
            if dup:
                errors.append(f"{where}: duplicate URL, already tracked as "
                              f"{dup['company']} · {dup['role']} · {dup['status']} · {dup['url']}")
            ck = company_key(r['company'])
            if r.get('set') and locked.get(ck, r['set']) != r['set']:
                errors.append(f"{where}: set {r['set']} conflicts with {r['company']}'s locked set {locked[ck]}")
            row = {c: r.get(c, '') for c in AD_COLUMNS}
            if r['status'] in STATUS_DECISION:
                row['decision'] = STATUS_DECISION[r['status']]
            row['last_checked'] = row['seen_at'] = date
            known[normalize_url(r['url'])] = row
            if row['set']:
                locked.setdefault(ck, row['set'])
            new.append(row)
        if errors:
            raise JobsError('\n'.join(errors))
        for row in new:
            store.add(row)
        if new:
            _append_status_log(root, [{'date': date, 'url': r['url'], 'company': r['company'], 'role': r['role'],
                                       'from': '', 'to': r['status'], 'source': source, 'note': ''} for r in new])
            store.save()
        regenerate(root)
        return new


def prepare(url, slug=None, date=None, source='cli', root=ROOT):
    """Give an ad its folder, ads/preparing/<slug>/ (form.md from templates/ad/, plus ad.toml and progress.md),
    date it prepared today and move it to status preparing. An ad that has a folder keeps it and moves it
    to preparing/. An applied ad is refused. Returns the folder relative to pipeline/."""
    date = _date(date)
    with _write_lock(root):
        store = _store_for_write(root)
        row = store.find(url)
        _prepare(store, row, date, source, slug=slug)
        store.save()
        regenerate(root)
        return store.folder_of(row)


def _prepare(store, row, date, source, note='', slug=None):
    if row['decision'] == 'APPLIED':
        raise JobsError(f"{row['company']} · {row['role']} is {row['status']}: the application went in, so it "
                        "can't go back to preparing")
    if not store.folder_of(row):
        store.make_folder(row, slug or ad_slug(date, row['company'], row['role']), form=True)
    row['prepared'] = date
    return _change_status(store, row, 'preparing', note, date, source)


def set_status(url, status, note='', source='cli', date=None, root=ROOT):
    """Change an ad's status (decision and location follow). Returns True if it changed, False if it already had it."""
    if status not in STATUS_DECISION:
        raise JobsError(f'unknown status {status!r}; one of: {", ".join(STATUS_DECISION)}')
    date = _date(date)
    with _write_lock(root):
        store = _store_for_write(root)
        row = store.find(url)
        if status == 'preparing':
            entry = _prepare(store, row, date, source, note)
        else:
            entry = _change_status(store, row, status, note, date, source)
        store.save()  # also finishes what an earlier run left half done
        regenerate(root)
        return bool(entry)


def set_field(url, field, value, root=ROOT):
    """Set an existing ad's `set` (A, B or ''), `lane` (one of LANES), or a folder ad's free-text FOLDER_FIELDS.
    Not a status change: no status-log line. Returns True if it changed, False if it already had it."""
    value = (value or '').strip()
    with _write_lock(root):
        store = _store_for_write(root)
        row = store.find(url)
        if field == 'set':
            if value not in SETS:
                raise JobsError(f'unknown set {value!r}')
            if row['decision'] == 'APPLIED' and row['set'] and value != row['set']:
                raise JobsError(f"{row['company']} · {row['role']} is {row['status']} with set {row['set']}; "
                                'an applied row keeps its set')
            lock = _locked_sets(store.rows, exclude=row).get(company_key(row['company']))
            if value and lock and lock != value:
                raise JobsError(f"set {value} conflicts with {row['company']}'s locked set {lock}")
        elif field == 'lane':
            if value not in LANES:
                raise JobsError(f'unknown lane {value!r}')
        elif field in FOLDER_FIELDS:
            if not store.folder_of(row):
                raise JobsError(f'{field} lives in ad.toml, and this ad has no folder; give it one with '
                                + cli_command(['prepare', row['url']], root))
        else:
            raise JobsError(f'unknown field {field!r}; one of: {", ".join(SET_FIELDS)}')
        changed = row[field] != value
        row[field] = value
        store.save()  # also finishes what an earlier run left half done
        regenerate(root)
        return changed


def _md_cell(s):
    return (s or '').replace('|', '/').replace('\n', ' ').strip()


def _section(lines, title):
    """(start, end) line indexes of a '## title' section."""
    start = next((i for i, l in enumerate(lines) if l.rstrip() == f'## {title}'), None)
    if start is None:
        raise JobsError(f'log.md has no "## {title}" section')
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith('## ')), len(lines))
    return start, end


def _activity_insert(lines, row_line):
    """Insert row_line under the Activity table's separator unless an identical row exists."""
    start, end = _section(lines, 'Activity')
    if any(l.rstrip('\r\n') == row_line for l in lines[start:end]):
        return False
    sep = next((i for i in range(start, end) if lines[i].startswith('|---')), None)
    if sep is None:
        raise JobsError('log.md Activity section has no table')
    lines.insert(sep + 1, row_line + '\n')
    return True


def _read_lines(path):
    with open(path, encoding='utf-8', newline='') as f:
        return f.read().splitlines(keepends=True)


def log_event(action, result='', date=None, root=ROOT):
    """Insert one Activity row at the top of log.md's Activity table. Returns False if that exact row exists."""
    date = _date(date)
    path = _paths(root)['log']
    with _write_lock(root):
        lines = _read_lines(path)
        if not _activity_insert(lines, f'| {date} | {_md_cell(action)} | {_md_cell(result) or "—"} |'):
            return False
        _atomic_write(path, ''.join(lines))
        return True


class Changes(list):
    """record_applied's notes, 'warning: ...' lines included. .changed is True if any file was written."""
    changed = False


def _role_key(role):
    """(word set, words joined) of a role, without parentheticals or a trailing location suffix."""
    parts = re.split(r'\s+[-–—]\s+|,', re.sub(r'\([^)]*\)', ' ', role.casefold()))
    while len(parts) > 1 and set(re.findall(r'\w+', parts[-1])) <= LOCATION_WORDS:
        parts.pop()
    words = re.findall(r'[^\W_]+', ' '.join(parts))
    return frozenset(words), ''.join(words)


def _has_application_row(lines, company, role):
    """An Applications row for this company whose role is the same: equal word sets ('Senior/Staff Fullstack
    Engineer (Europe)' = 'Senior / Staff Fullstack Engineer') or equal joined words ('Full-Stack' = 'Fullstack').
    'Software Engineer' is not 'Senior Software Engineer'."""
    want = _role_key(role)
    for line in lines:
        cells = line.split('|')[1:3]
        if len(cells) < 2 or company_key(cells[0]) != company_key(_md_cell(company)):
            continue
        have = _role_key(cells[1])
        if want[1] and (have[0] == want[0] or have[1] == want[1]):
            return True
    return False


def record_applied(url, date=None, source='cli', cv_set=None, root=ROOT):
    """Record that the candidate submitted the application for `url`.

    A row already APPLIED before the call gets only a missing set: the caller's date says nothing about
    an earlier application. Otherwise every target is validated, then ad.toml gets `submitted`, then
    companies.csv and log.md are written, and the status change lands last, moving the folder to applied/,
    so a rerun after a crash finishes the job; the date a crashed run wrote to ad.toml wins over `date`.
    An ad with no folder gets one first. A free-text `submitted` value is kept and quoted as the submission
    time; `date` then only dates the records. Returns Changes (notes with .changed)."""
    with _write_lock(root):
        paths = _paths(root)
        store = _store_for_write(root)
        row = store.find(url)
        company, role = row['company'], row['role']
        notes = Changes()

        want = cv_set or ''
        if want not in SETS:
            raise JobsError(f'unknown set {want!r}')
        if want and row['set'] and row['set'] != want:
            raise JobsError(f"set {want} conflicts with this ad's recorded set {row['set']}")
        lock = _locked_sets(store.rows, exclude=row).get(company_key(company))
        if want and lock and lock != want:
            raise JobsError(f'set {want} conflicts with {company}\'s locked set {lock}')
        set_changed = bool(want and not row['set'])

        if row['decision'] == 'APPLIED':
            if not store.folder_of(row):
                day = row['last_checked'] if DATE_RE.match(row['last_checked']) else _date(date)
                store.make_folder(row, ad_slug(day, company, role))
                notes.append('warning: this ad had no folder; made one')
            if set_changed:
                row['set'] = want
                notes.append(f'set: {want}')
            notes.changed = store.save()  # also finishes what an earlier run left half done, such as the move
            regenerate(root)
            return notes

        # `day` dates the records; `when` is what they claim about the submission. A free-text submitted
        # value ("between 2026-12-04 and 2026-12-09 (date not recorded)") stays as written everywhere.
        submitted = row.get('submitted', '').strip()
        dated = bool(DATE_RE.match(submitted[:10]))
        free_text = not dated and submitted not in SUBMITTED_PLACEHOLDERS
        if free_text:
            notes.append(f"warning: ad.toml submitted {submitted!r} is not a date; left as is")
        day = submitted[:10] if dated else _date(date)
        when = submitted if free_text else day

        lines = _read_lines(paths['log'])
        start, end = _section(lines, 'Applications')
        app_rows = [i for i in range(start, end) if lines[i].startswith('|')]
        if not app_rows:
            raise JobsError('log.md Applications section has no table')
        a0, a1 = _section(lines, 'Activity')
        if not any(lines[i].startswith('|---') for i in range(a0, a1)):
            raise JobsError('log.md Activity section has no table')
        comps = Table(paths['companies'])

        # 1. the folder and its ad.toml
        if not store.folder_of(row):
            store.make_folder(row, ad_slug(day, company, role))
            notes.append('warning: this ad had no folder; made one')
        store.refuse_taken(row, 'applied')
        if not dated and not free_text:
            row['submitted'] = day
            notes.append(f'ad.toml: submitted {day}')
        store.save()

        # 2. companies.csv status_reason
        crow = next((c for c in comps.rows if c['company'] == company), None) or \
            next((c for c in comps.rows if company_key(c['company']) == company_key(company)), None)
        if crow is None:
            notes.append(f'warning: {company} has no companies.csv row')
        else:
            sr = crow['status_reason']
            mark = f'Applied {when} ({role})'
            if mark not in sr and not re.search(rf'Applied {re.escape(when)}(?! \()', sr):
                crow['status_reason'] = f'{sr} | {mark}' if sr else mark
                comps.save()
                notes.append(f'companies.csv: + {mark}')

        # 3. log.md: Applications row unless one exists, and one Activity row, in one write
        log_changed = False
        if not _has_application_row(lines[start:end], company, role):
            lines.insert(app_rows[-1] + 1,
                         f'| {_md_cell(company)} | {_md_cell(role)} | {_md_cell(when)} | Applied | — | — | — | — |\n')
            notes.append('log.md: Applications row')
            log_changed = True
        marker = f'| {day} | Recorded application: {_md_cell(company)}, {_md_cell(role)} '
        a0, a1 = _section(lines, 'Activity')
        if not any(l.startswith(marker) for l in lines[a0:a1]):
            _activity_insert(lines, f'{marker}({_md_cell(source)}) | Applied → wait for reply |')
            notes.append('log.md: Activity row')
            log_changed = True
        if log_changed:
            _atomic_write(paths['log'], ''.join(lines))

        # 4. the status log, then the status in ad.toml and the folder move, last
        if set_changed:
            row['set'] = want
            notes.append(f'set: {want}')
        entry = _change_status(store, row, 'applied', f'Submitted by candidate {when}', day, source)
        notes.append(f"status: {entry['from']} → applied")
        store.save()
        notes.append(f'folder: {store.folder_of(row)}')
        notes.changed = True
        regenerate(root)
        return notes


# ---------------------------------------------------------------- check

def check(root=ROOT, today=None):
    """Validate the pipeline. Returns (errors, warnings, stats); errors are (kind, message) tuples."""
    paths = _paths(root)
    errors, warnings = [], []
    store = AdStore(root)
    errors += store.load_errors
    comps = Table(paths['companies'])
    named = [(f'ads/{rel}', t, AD_COLUMNS) for rel, t in store.tables.items()]
    for name, t, cols in named + [('companies.csv', comps, COMPANY_COLUMNS)]:
        if t.header != cols:
            errors.append(('header', f'{name}: header {t.header} != {cols}'))
        for n, k in t.malformed:
            errors.append(('malformed', f'{name}: record {n} has {k} fields, want {len(t.header)}'))

    by_url, sets, slugs = {}, {}, {}
    for r in store.rows:
        kind, rel = store.where[id(r)]
        where = f"ads/{rel}: {r['company']} · {r['role']} · {r['url']}"
        if r['status'] not in STATUS_DECISION:
            errors.append(('status', f"{where}: unknown status {r['status']!r}"))
        elif r['decision'] != STATUS_DECISION[r['status']]:
            errors.append(('decision', f"{where}: decision {r['decision']!r}, status {r['status']!r} "
                                       f"implies {STATUS_DECISION[r['status']]!r}"))
        elif kind == 'folder' and rel.split('/')[0] != STATUS_DIR[r['status']]:
            errors.append(('folder_status', f"{where}: status {r['status']!r} belongs in "
                                            f"ads/{STATUS_DIR[r['status']]}/; any jobs.py write moves it"))
        elif kind == 'csv' and r['status'] in NEEDS_FOLDER:
            fix = 'prepare' if r['status'] == 'preparing' else 'record-applied'
            errors.append(('needs_folder', f"{where}: status {r['status']!r} needs a folder; run "
                                           + cli_command([fix, r['url']], root)))
        elif kind == 'csv' and _csv_home(r) not in (None, rel):
            errors.append(('wrong_file', f"{where}: belongs in ads/{_csv_home(r)}; any jobs.py write moves it"))
        if r['lane'] not in LANES:
            errors.append(('lane', f"{where}: unknown lane {r['lane']!r}"))
        if r['set'] not in SETS:
            errors.append(('set', f"{where}: unknown set {r['set']!r}"))
        if not DATE_RE.match(r['last_checked']):
            errors.append(('date', f"{where}: last_checked {r['last_checked']!r} is not YYYY-MM-DD"))
        for col in ('posted_at', 'seen_at'):
            if r.get(col) and not DATE_RE.match(r[col]):
                errors.append(('date', f"{where}: {col} {r[col]!r} is not YYYY-MM-DD"))
        if not r['url']:
            errors.append(('url', f'{where}: empty url'))
        else:
            by_url.setdefault(normalize_url(r['url']), []).append(r)
        if r['set']:
            sets.setdefault(company_key(r['company']), {}).setdefault(r['set'], []).append(r['role'])
        if kind == 'folder':
            slugs.setdefault(rel.split('/')[1], []).append(rel)
    for r, (kind, rel) in store.stale:
        errors.append(('duplicate_url', f"ads/{rel}: an old copy of {r['url']}, which lives in "
                                        f"ads/{store.where[id(store.find(r['url']))][1]}; any jobs.py write deletes it"))
    for path in _md_files(root):
        name = os.path.relpath(path, root)
        text = _read_md(path)
        if text is None:
            warnings.append(f'{name} is not UTF-8, so jobs.py neither checks nor rewrites its links to ad folders')
            continue
        for start, end, fix in store.folder_refs(path, text):
            if fix:
                errors.append(('stale_link', f'{name}: {text[start:end]} moved to {fix}; any jobs.py write '
                                             'rewrites the link'))
            else:
                errors.append(('dead_link', f'{name}: {text[start:end]} names no ad folder'))
    for key, by_set in sets.items():
        if len(by_set) > 1:
            errors.append(('set_lock', f'company {key!r} has more than one set: '
                                       + '; '.join(f'{s}: {", ".join(roles)}' for s, roles in by_set.items())))
    for slug, rels in slugs.items():
        if len(rels) > 1:
            errors.append(('duplicate_slug', f'folder {slug} is in more than one status directory: '
                                             + ', '.join(f'ads/{r}' for r in rels)))

    seen_companies = {}
    for c in comps.rows:
        k = company_key(c['company'])
        same = seen_companies.setdefault(k, [])
        if any(o['company'].strip().casefold() == c['company'].strip().casefold() for o in same):
            errors.append(('duplicate_company', f"companies.csv: {c['company']!r} appears more than once"))
        same.append(c)
        if c['status'] not in COMPANY_STATUSES:
            errors.append(('company_status', f"companies.csv: {c['company']}: unknown status {c['status']!r}"))
    near = ['; '.join(sorted({c['company'] for c in cs})) for cs in seen_companies.values()
            if len({c['company'].strip().casefold() for c in cs}) > 1]
    if near:
        warnings.append(f'{len(near)} companies.csv names may be one company (the set lock treats them as one): '
                        + ' | '.join(near))

    missing = sorted({r['company'] for r in store.rows if company_key(r['company']) not in seen_companies})
    if missing:
        warnings.append(f'{len(missing)} ad companies have no companies.csv row: '
                        + ', '.join(missing[:15]) + (' …' if len(missing) > 15 else ''))

    applied_on = {}  # normalized URL -> date of its latest move to applied
    if os.path.exists(paths['status_log']):
        with open(paths['status_log'], encoding='utf-8', newline='') as f:
            log_lines = f.read().split('\n')
        if log_lines[0] != '\t'.join(STATUS_LOG_COLUMNS):
            errors.append(('status_log', f'status-log.tsv: bad header {log_lines[0]!r}'))
        latest = {}
        for n, line in enumerate(log_lines[1:], start=2):
            if line and line.count('\t') != len(STATUS_LOG_COLUMNS) - 1:
                errors.append(('status_log', f'status-log.tsv: line {n} has {line.count(chr(9)) + 1} fields'))
            elif line:
                fields = dict(zip(STATUS_LOG_COLUMNS, line.split('\t')))
                latest[normalize_url(fields['url'])] = (n, fields['to'])
                if fields['to'] == 'applied':
                    applied_on[normalize_url(fields['url'])] = fields['date']
        # A crash between the log append and the ad write leaves the latest line ahead of the ad.
        for key, (n, to) in latest.items():
            rs = by_url.get(key)
            if rs and rs[0]['status'] != to:
                errors.append(('status_log', f"status-log.tsv: line {n} moves {rs[0]['url']} to {to!r} but "
                                             f"the ad says {rs[0]['status']!r}; rerun the command"))
    else:
        warnings.append('pipeline/status-log.tsv does not exist yet')

    days = setting(root, 'followup', 'no_response_days', 21)
    today = today or datetime.date.today()
    for r in store.rows:
        if r['status'] != 'applied':
            continue
        waited = age_days(applied_on.get(normalize_url(r['url']), r['last_checked']), today)
        if waited is not None and waited > days:
            command = cli_command(['set-status', r['url'], 'no-response', '--note', f'No reply after {waited} days'],
                                  root)
            warnings.append(f"no reply {waited} days after applying: {r['company']} · {r['role']}. "
                            f"If none came, run {command}")

    stats = {'ads': len(store.rows), 'companies': len(comps.rows), 'decision': {}, 'status': {},
             'csv': {rel: len(t.rows) for rel, t in store.tables.items()}, 'folders': {}}
    for r in store.rows:
        stats['decision'][r['decision']] = stats['decision'].get(r['decision'], 0) + 1
        stats['status'][r['status']] = stats['status'].get(r['status'], 0) + 1
        kind, rel = store.where[id(r)]
        if kind == 'folder':
            stats['folders'][rel.split('/')[0]] = stats['folders'].get(rel.split('/')[0], 0) + 1
    return errors, warnings, stats


# ---------------------------------------------------------------- CLI

def _line(r):
    parts = [r['company'], r['role'], r['status'], r['lane'] or '-', r['set'] or '-', r['url']]
    return ' · '.join(parts + ([f"pipeline/{r['folder']}"] if r.get('folder') else []))


def _company_line(c):
    return ' · '.join([c['company'], c['status'], c['careers_url'] or '-', c['last_checked'] or '-'])


def main(argv=None):
    ap = argparse.ArgumentParser(prog='jobs.py', description=__doc__.split('\n')[0])
    ap.add_argument('--root', default=ROOT, help='workspace root (default: workspace/ in this repo)')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('find', help='list ads matching text in company, role or URL')
    p.add_argument('text', nargs='?', default='')
    p.add_argument('--status', choices=list(STATUS_DECISION))
    p.add_argument('--decision', choices=['OPEN', 'APPLIED', 'DO NOT APPLY'])
    p.add_argument('--company')

    p = sub.add_parser('seen', help='is this ad URL or company tracked? exit 0 yes, 1 no')
    p.add_argument('query')

    p = sub.add_parser('add', help='add one ad, or a batch with --from-file')
    p.add_argument('--from-file', help='CSV with the ad index columns minus decision, last_checked and seen_at '
                                       '(a scan file plus status, lane and reason works)')
    p.add_argument('--company')
    p.add_argument('--role')
    p.add_argument('--url')
    p.add_argument('--status', choices=[s for s in STATUS_DECISION if s not in NEEDS_FOLDER])
    p.add_argument('--lane', default='', choices=list(LANES))
    p.add_argument('--set', default='', choices=list(SETS))
    p.add_argument('--reason', default='')
    p.add_argument('--posted-at', default='', help='YYYY-MM-DD the ad was published')
    p.add_argument('--source', default='cli')

    p = sub.add_parser('prepare', help='give an ad its folder in pipeline/ads/preparing/ and status preparing',
                       description='Create pipeline/ads/preparing/<slug>/ with form.md from templates/ad/, plus '
                                   'ad.toml and progress.md, take the ad out of its CSV, set prepared to the date '
                                   'and status preparing. The slug is <date>-<company>-<first 6 role words>. An ad '
                                   'that has a folder keeps it, and the folder moves to preparing/. An ad that was '
                                   'applied to is refused.')
    p.add_argument('url')
    p.add_argument('--slug', help='folder name instead of the generated one')
    p.add_argument('--date')
    p.add_argument('--source', default='cli')

    p = sub.add_parser('set-status', help="change an ad's status; no-op if unchanged",
                       description="Change an ad's status. A folderless ad moves between open.csv and "
                                   'declined/<month>.csv; a folder moves to its status directory, with a line '
                                   'in its progress.md. preparing and every APPLIED status need a folder, so an '
                                   'ad without one gets it. preparing works as the prepare command does.')
    p.add_argument('url')
    p.add_argument('status', choices=list(STATUS_DECISION))
    p.add_argument('--note', default='')
    p.add_argument('--source', default='cli')
    p.add_argument('--date')

    p = sub.add_parser('set-field', help="set an existing ad's set, lane, form_url, ats or batch; no-op if unchanged",
                       description="Set an existing ad's set or lane, or the form_url, ats or batch in a folder "
                                   "ad's ad.toml. A set must match the company's locked set: company names are "
                                   "compared by the part before any parenthesis, ignoring case and punctuation, so "
                                   "'Acme (Labs)' is Acme. An applied ad's set can't change. A lane is one of S, A, "
                                   "B, C or ''. form_url, ats and batch take any text.")
    p.add_argument('url')
    p.add_argument('field', choices=list(SET_FIELDS))
    p.add_argument('value', help="A, B or '' for set; S, A, B, C or '' for lane; any text for the others")

    p = sub.add_parser('record-applied', help='record a submitted application everywhere it belongs',
                       description='Record a submitted application: ad.toml gets the submitted date, companies.csv '
                                   'an "Applied <date>" note, log.md an Applications and an Activity row, and the ad '
                                   'goes to applied, its folder to pipeline/ads/applied/. An ad without a folder '
                                   'gets one. An ad already applied gets only a missing set. The company file and '
                                   'workspace/README.md stay manual.')
    p.add_argument('url')
    p.add_argument('--date')
    p.add_argument('--source', default='cli')
    p.add_argument('--set', choices=['A', 'B'])

    p = sub.add_parser('log', help='insert one row at the top of the log.md Activity table')
    p.add_argument('action')
    p.add_argument('--result', default='')
    p.add_argument('--date')

    sub.add_parser('check', help='validate the pipeline; exit 1 on hard errors')
    sub.add_parser('regen', help='regenerate pipeline/to-apply.md (and board.html)')

    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)
    try:
        if a.cmd == 'find':
            rows = find(a.text, a.status, a.decision, a.company, root)
            for r in rows:
                print(_line(r))
            print(f'{len(rows)} rows', file=sys.stderr)
        elif a.cmd == 'seen':
            res = seen(a.query, root)
            for r in res['ads']:
                print('ad:      ' + _line(r))
            for c in res['companies']:
                print('company: ' + _company_line(c))
            if not res['seen']:
                print(f'not seen: {a.query}')
            return 0 if res['seen'] else 1
        elif a.cmd == 'add':
            if a.from_file:
                with open(a.from_file, encoding='utf-8-sig', newline='') as f:
                    rows = list(csv.DictReader(f))
                for n, r in enumerate(rows, 2):
                    if r.get('posted_at') and not DATE_RE.match(r['posted_at']):
                        print(f"warning: {a.from_file} line {n}: posted_at {r['posted_at']!r} is not YYYY-MM-DD; "
                              'left empty', file=sys.stderr)
                        r['posted_at'] = ''
            else:
                rows = [{'company': a.company, 'role': a.role, 'url': a.url, 'status': a.status, 'lane': a.lane,
                         'set': a.set, 'reason_or_open_unknown': a.reason, 'posted_at': a.posted_at}]
            added = add(rows, root, source=a.source)
            for r in added:
                print('added: ' + _line(r))
        elif a.cmd == 'prepare':
            print(f'folder: pipeline/{prepare(a.url, a.slug, a.date, a.source, root)}')
        elif a.cmd == 'set-status':
            changed = set_status(a.url, a.status, a.note, a.source, a.date, root)
            print(f'status → {a.status}' if changed else f'unchanged: already {a.status}')
        elif a.cmd == 'set-field':
            changed = set_field(a.url, a.field, a.value, root)
            print(f'{a.field} → {a.value!r}' if changed else f'unchanged: {a.field} already {a.value!r}')
        elif a.cmd == 'record-applied':
            notes = record_applied(a.url, a.date, a.source, a.set, root)
            for n in notes:
                print(n)
            if not notes.changed:
                print('already recorded: no change')
        elif a.cmd == 'log':
            print('logged' if log_event(a.action, a.result, a.date, root) else 'already logged: no change')
        elif a.cmd == 'check':
            errors, warnings, stats = check(root)
            print(f"ads: {stats['ads']} · " + ' · '.join(f'{v} {k}' for k, v in stats['decision'].items()))
            print('status: ' + ' · '.join(f'{v} {k}' for k, v in sorted(stats['status'].items(), key=lambda x: -x[1])))
            print('csv: ' + ' · '.join(f'{v} {k}' for k, v in stats['csv'].items()))
            print('folders: ' + (' · '.join(f'{v} {k}' for k, v in stats['folders'].items()) or 'none'))
            print(f"companies.csv: {stats['companies']} companies")
            for w in warnings:
                print('warning: ' + w)
            for kind, msg in errors:
                print(f'ERROR [{kind}] {msg}')
            print(f'{len(errors)} errors, {len(warnings)} warnings')
            return 1 if errors else 0
        elif a.cmd == 'regen':
            regenerate(root)
            print('regenerated')
    except JobsError as e:
        print(f'refused: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
