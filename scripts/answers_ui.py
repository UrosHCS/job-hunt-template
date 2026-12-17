"""Local editor for the answer bank, the two answer sets and the ad folders.

Usage (from anywhere): python3 scripts/answers_ui.py [--port N] [--root DIR]

Serves one self-contained page (scripts/answers_ui.html) on 127.0.0.1 and a small JSON API.
The Markdown files stay the source of truth: the API reads and writes them in place.
Writes are limited to the workspace's answers/ and the ad folders in pipeline/ads/<status dir>/<slug>/
(.md and .txt files that already exist; ad.toml stays with jobs.py). Every save is atomic, keeps the
file's line endings and encoding, and is refused with 409 when the file changed on disk since it was loaded.
Every API call needs the per-run token embedded in the page and a 127.0.0.1/localhost Host.
Python standard library only.
"""
import argparse
import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import urllib.parse

import jobs
from jobs import ROOT

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(SCRIPTS, 'answers_ui.html')
CHECK_SET = os.path.join(SCRIPTS, 'check_set.py')

# First match wins, so each set comes before the shared bank that contains it.
GROUPS = [('answers/set-a', 'Set A'), ('answers/set-b', 'Set B'), ('answers', 'Shared bank'), ('pipeline/ads', 'Ad folders')]
ADS = 'pipeline/ads'
EXTENSIONS = ('.md', '.txt')
SEARCH_LIMIT = 300
TOKEN_HEADER = 'X-Answers-Token'


class PathError(Exception):
    pass


class Conflict(Exception):
    def __init__(self, version):
        super().__init__('file changed on disk since it was loaded')
        self.version = version


# ---------- paths ----------

def resolve(root, rel):
    """Map an API path to an absolute file path inside one of the editable folders."""
    if not isinstance(rel, str) or not rel or '\x00' in rel or '\\' in rel or rel.startswith('/'):
        raise PathError('bad path')
    parts = rel.split('/')
    if any(p in ('', '.', '..') for p in parts):
        raise PathError('bad path')
    if not rel.endswith(EXTENSIONS):
        raise PathError('only .md and .txt files')
    real_root = os.path.realpath(root)
    full = os.path.realpath(os.path.join(real_root, *parts))
    for folder, _ in GROUPS:
        base = os.path.join(real_root, *folder.split('/')) + os.sep
        if full.startswith(base) and (folder != ADS or ad_folder(os.path.relpath(full, real_root).replace(os.sep, '/'))):
            return full
    raise PathError('outside answers/ and the ad folders')


def ad_folder(rel):
    """'pipeline/ads/<dir>/<slug>' for a file inside an ad folder, else None."""
    parts = rel.split('/')
    return '/'.join(parts[:4]) if len(parts) >= 5 and '/'.join(parts[:2]) == ADS else None


def group_of(rel):
    for folder, label in GROUPS:
        if rel.startswith(folder + '/'):
            return label
    return None


# ---------- reading and saving ----------

def version_of(data):
    return hashlib.sha256(data).hexdigest()


def decode(data):
    """Return (text, encoding). UTF-8 with or without BOM; anything else is read as Latin-1."""
    if data.startswith(b'\xef\xbb\xbf'):
        return data[3:].decode('utf-8'), 'utf-8-sig'
    try:
        return data.decode('utf-8'), 'utf-8'
    except UnicodeDecodeError:
        return data.decode('latin-1'), 'latin-1'


def newline_of(text):
    crlf = text.count('\r\n')
    return '\r\n' if crlf and crlf >= text.count('\n') - crlf else '\n'


def read_file(root, rel):
    with open(resolve(root, rel), 'rb') as f:
        data = f.read()
    text, _ = decode(data)
    return text, version_of(data)


def encode_like(original, content):
    """Encode editor text (any line endings) with the original file's line endings and encoding."""
    old_text, encoding = decode(original)
    text = content.replace('\r\n', '\n').replace('\r', '\n')
    if newline_of(old_text) == '\r\n':
        text = text.replace('\n', '\r\n')
    return text.encode(encoding)


def atomic_write(path, data):
    mode = os.stat(path).st_mode & 0o7777
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.' + os.path.basename(path) + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def save_file(root, rel, content, version):
    """Write content over an existing file if it still has `version`. Returns the new version."""
    path = resolve(root, rel)
    with open(path, 'rb') as f:
        original = f.read()
    current = version_of(original)
    if not hmac.compare_digest(current, str(version)):
        raise Conflict(current)
    data = encode_like(original, content)
    if data != original:
        atomic_write(path, data)
    return version_of(data)


# ---------- Markdown tables ----------

PIPE = re.compile(r'(?<!\\)\|')
SEPARATOR_CELL = re.compile(r'^\s*:?-+:?\s*$')


def cell_spans(line):
    """(start, end) of each cell's raw text in a `| a | b |` row, split on unescaped pipes."""
    pipes = [m.start() for m in PIPE.finditer(line)]
    if not pipes or line[:pipes[0]].strip():
        return []
    spans = [(a + 1, b) for a, b in zip(pipes, pipes[1:])]
    tail = line[pipes[-1] + 1:]
    if tail.strip():
        spans.append((pipes[-1] + 1, len(line.rstrip('\r\n'))))
    return spans


def cells(line):
    return [line[a:b].strip() for a, b in cell_spans(line)]


def unescape_cell(raw):
    return raw.replace('\\|', '|')


def escape_cell(value):
    return ' '.join(value.splitlines()).strip().replace('|', '\\|')


def is_separator(line):
    cs = cells(line)
    return bool(cs) and all(SEPARATOR_CELL.match(c) for c in cs)


def fields_table(lines):
    """Locate the Fields table: (column index by lowercased header, [row line numbers])."""
    in_fields = False
    for i, line in enumerate(lines):
        if line.startswith('## '):
            in_fields = line[3:].strip() == 'Fields'
            continue
        if not in_fields or not line.lstrip().startswith('|'):
            continue
        if i + 1 >= len(lines) or not is_separator(lines[i + 1]):
            return None, []
        columns = {c.lower(): n for n, c in enumerate(cells(line))}
        rows = []
        for j in range(i + 2, len(lines)):
            if not lines[j].lstrip().startswith('|'):
                break
            rows.append(j)
        return columns, rows
    return None, []


def parse_fields(text):
    """form.md's Fields table as a list of rows; empty if it has none or no Value column."""
    lines = text.splitlines(True)
    columns, rows = fields_table(lines)
    if not columns or 'value' not in columns:
        return []
    out = []
    for index, j in enumerate(rows):
        cs = [unescape_cell(c) for c in cells(lines[j])]
        get = lambda name: cs[columns[name]] if name in columns and columns[name] < len(cs) else ''
        out.append({'index': index, 'line': j, 'field': get('field'), 'type': get('type'),
                    'value': get('value'), 'source': get('source')})
    return out


def set_field_value(text, index, value):
    """Replace one Value cell of the Fields table, leaving every other byte of the file as it was."""
    lines = text.splitlines(True)
    columns, rows = fields_table(lines)
    if not columns or 'value' not in columns:
        raise ValueError('no Fields table with a Value column')
    if not isinstance(index, int) or not 0 <= index < len(rows):
        raise ValueError('no such field row')
    j = rows[index]
    spans = cell_spans(lines[j])
    col = columns['value']
    if col >= len(spans):
        raise ValueError('row has no Value cell')
    a, b = spans[col]
    line = lines[j]
    if unescape_cell(line[a:b].strip()) == ' '.join(value.splitlines()).strip():
        return text
    lines[j] = line[:a] + ' ' + escape_cell(value) + ' ' + line[b:]
    return ''.join(lines)


# ---------- answers and ad metadata ----------

ID_CELL = re.compile(r'^`(#[\w-]+)`$')


def parse_short_ids(text):
    """IDs of a short.md: table rows whose first cell is `#id`."""
    out, section = [], ''
    for n, line in enumerate(text.splitlines()):
        if line.startswith('## '):
            section = line[3:].strip()
            continue
        cs = cells(line) if line.lstrip().startswith('|') else []
        m = ID_CELL.match(cs[0]) if cs else None
        if m:
            out.append({'id': m.group(1), 'line': n, 'section': section,
                        'answer': unescape_cell(cs[1]) if len(cs) > 1 else '',
                        'status': cs[-1] if len(cs) > 2 else ''})
    return out


def ad_meta(root, folder):
    """Title, set and status of an ad folder, from its ad.toml."""
    try:
        data = jobs.read_ad_toml(os.path.join(os.path.realpath(root), *folder.split('/'), 'ad.toml'))
    except (OSError, ValueError):
        data = {}
    title = ': '.join(x for x in (data.get('company', ''), data.get('role', '')) if x)
    return {'folder': folder, 'title': title, 'set': data.get('set', ''), 'status': data.get('status', '')}


def is_short(rel):
    return rel in ('answers/short.md', 'answers/set-a/short.md', 'answers/set-b/short.md')


def is_form(rel):
    folder = ad_folder(rel)
    return bool(folder) and rel == folder + '/form.md'


def list_files(root):
    out, seen = [], set()
    real_root = os.path.realpath(root)
    for folder, label in GROUPS:
        base = os.path.join(real_root, *folder.split('/'))
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
            for name in filenames:
                if name.startswith('.') or not name.endswith(EXTENSIONS):
                    continue
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, real_root).replace(os.sep, '/')
                if rel in seen or (folder == ADS and not ad_folder(rel)):  # a set file was listed under its set
                    continue
                seen.add(rel)
                out.append({'path': rel, 'group': label, 'mtime': os.path.getmtime(full)})
    bank = sorted((e for e in out if e['group'] != 'Ad folders'), key=lambda e: e['path'])
    ads = [e for e in out if ad_folder(e['path'])]
    for e in ads:
        if is_form(e['path']):
            e.update(ad_meta(root, ad_folder(e['path'])))
    # Newest folder first (the slug starts with its date), form.md first inside a folder.
    ads.sort(key=lambda e: (e['path'].split('/')[4] != 'form.md', e['path']))
    ads.sort(key=lambda e: ad_folder(e['path']).split('/')[3], reverse=True)
    return bank + ads


def file_payload(root, rel):
    text, version = read_file(root, rel)
    payload = {'path': rel, 'content': text, 'version': version, 'group': group_of(rel)}
    if is_short(rel):
        payload['ids'] = parse_short_ids(text)
    if is_form(rel):
        payload['fields'] = parse_fields(text)
    if ad_folder(rel):
        payload.update(ad_meta(root, ad_folder(rel)))
    return payload


def search(root, query):
    q = query.strip().lower()
    if not q:
        return []
    hits = []
    for entry in list_files(root):
        text, _ = read_file(root, entry['path'])
        for n, line in enumerate(text.splitlines()):
            k = line.lower().find(q)
            if k >= 0:
                start = max(0, k - 60)
                hits.append({'path': entry['path'], 'line': n, 'text': line[start:start + 200].strip()})
                if len(hits) >= SEARCH_LIMIT:
                    return hits
    return hits


def id_pattern(answer_id):
    return re.compile(r'(?<![\w-])' + re.escape(answer_id) + r'(?![\w-])')


def references(root, rel, answer_id):
    """Ad folders whose form.md answer for `answer_id` resolves to the short.md at `rel`.

    An ad in set X takes an ID from answers/set-X/short.md when that file defines it, and from
    answers/short.md otherwise (answers/README.md, "Two sets").
    """
    if not is_short(rel) or not re.match(r'^#[\w-]+$', answer_id or ''):
        raise ValueError('need a short.md path and an #id')
    overrides = {}
    for s in ('A', 'B'):
        try:
            overrides[s] = {i['id'] for i in parse_short_ids(read_file(root, 'answers/set-%s/short.md' % s.lower())[0])}
        except OSError:
            overrides[s] = set()
    own_set = {'answers/set-a/short.md': 'A', 'answers/set-b/short.md': 'B'}.get(rel)
    pattern = id_pattern(answer_id)
    out = []
    for entry in list_files(root):
        if not is_form(entry['path']):
            continue
        cv_set = entry.get('set', '')
        if own_set and cv_set != own_set:
            continue
        if not own_set and cv_set and answer_id in overrides[cv_set]:
            continue
        text, _ = read_file(root, entry['path'])
        if not pattern.search(text):
            continue
        fields = [f['field'] for f in parse_fields(text) if pattern.search(f['source'])]
        out.append({'path': entry['path'], 'title': entry.get('title', ''), 'set': cv_set,
                    'status': entry.get('status', ''), 'fields': fields})
    return out


def run_check_set(root, rel):
    resolve(root, rel)
    if not ad_folder(rel):
        raise PathError('check_set.py runs on ad folders only')
    proc = subprocess.run([sys.executable, CHECK_SET, '--root', root, ad_folder(rel)], cwd=root, capture_output=True, text=True, timeout=60)
    return {'code': proc.returncode, 'output': (proc.stdout + proc.stderr).strip()}


# ---------- request guard ----------

def allowed_hosts(port):
    return {'127.0.0.1:%d' % port, 'localhost:%d' % port}


def guard(headers, token, port, api):
    """Return None if the request may proceed, or a reason to refuse it."""
    if headers.get('Host', '') not in allowed_hosts(port):
        return 'bad Host'
    origin = headers.get('Origin')
    if origin is not None and origin not in {'http://' + h for h in allowed_hosts(port)}:
        return 'bad Origin'
    if api and not hmac.compare_digest(headers.get(TOKEN_HEADER, ''), token):
        return 'bad token'
    return None


# ---------- HTTP shell ----------

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = 'answers-ui'

    def log_message(self, fmt, *args):
        if self.server.verbose:
            super().log_message(fmt, *args)

    def send(self, status, body, content_type='application/json; charset=utf-8'):
        data = body if isinstance(body, bytes) else json.dumps(body).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy',
                         "default-src 'none'; script-src 'nonce-%s'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'" % self.server.nonce)
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self, method):
        url = urllib.parse.urlsplit(self.path)
        api = url.path.startswith('/api/')
        refused = guard(self.headers, self.server.token, self.server.server_port, api)
        if refused:
            return self.send(403, {'error': refused})
        if not api:
            if method == 'GET' and url.path == '/':
                return self.send(200, self.server.page, 'text/html; charset=utf-8')
            return self.send(404, {'error': 'not found'})
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        body = {}
        if method == 'POST':
            if self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
                return self.send(415, {'error': 'JSON only'})
            length = int(self.headers.get('Content-Length') or 0)
            try:
                body = json.loads(self.rfile.read(length).decode('utf-8') or '{}')
            except ValueError:
                return self.send(400, {'error': 'bad JSON'})
            if not isinstance(body, dict):
                return self.send(400, {'error': 'bad JSON'})
        route = self.server.routes.get((method, url.path))
        if not route:
            return self.send(404, {'error': 'not found'})
        try:
            return self.send(200, route(self.server.root, query, body))
        except Conflict as e:
            return self.send(409, {'error': str(e), 'version': e.version})
        except PathError as e:
            return self.send(403, {'error': str(e)})
        except (FileNotFoundError, IsADirectoryError):
            return self.send(404, {'error': 'no such file'})
        except ValueError as e:
            return self.send(400, {'error': str(e)})

    def do_GET(self):
        self.handle_any('GET')

    def do_POST(self):
        self.handle_any('POST')


def api_save(root, query, body):
    save_file(root, body.get('path'), str(body.get('content', '')), body.get('version', ''))
    return file_payload(root, body['path'])


def api_save_field(root, query, body):
    rel = body.get('path')
    text, version = read_file(root, rel)
    if not hmac.compare_digest(version, str(body.get('version', ''))):
        raise Conflict(version)
    save_file(root, rel, set_field_value(text, body.get('index'), str(body.get('value', ''))), version)
    return file_payload(root, rel)


ROUTES = {
    ('GET', '/api/files'): lambda root, q, b: list_files(root),
    ('GET', '/api/file'): lambda root, q, b: file_payload(root, q.get('path')),
    ('GET', '/api/search'): lambda root, q, b: search(root, q.get('q', '')),
    ('GET', '/api/refs'): lambda root, q, b: references(root, q.get('path'), q.get('id')),
    ('POST', '/api/save'): api_save,
    ('POST', '/api/save-field'): api_save_field,
    ('POST', '/api/check-set'): lambda root, q, b: run_check_set(root, b.get('path')),
}


def make_server(root=ROOT, port=8765, verbose=False):
    server = http.server.ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    server.root = os.path.realpath(root)
    server.token = secrets.token_urlsafe(32)
    server.nonce = secrets.token_urlsafe(16)
    server.routes = ROUTES
    server.verbose = verbose
    with open(PAGE, encoding='utf-8') as f:
        page = f.read()
    server.page = (page.replace('__TOKEN__', server.token).replace('__NONCE__', server.nonce)).encode('utf-8')
    return server


def main(argv=None):
    p = argparse.ArgumentParser(description='Local editor for the workspace\'s answers/ and ad folders.')
    p.add_argument('--port', type=int, default=8765, help='port on 127.0.0.1 (default 8765, 0 = any free port)')
    p.add_argument('--root', default=ROOT, help='workspace root to serve (default: workspace/ in this repo)')
    p.add_argument('--verbose', action='store_true', help='log every request')
    args = p.parse_args(argv)
    server = make_server(args.root, args.port, args.verbose)
    print('Answers UI, root %s. Ctrl+C stops it.\nOpen: http://127.0.0.1:%d/' % (server.root, server.server_port),
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
