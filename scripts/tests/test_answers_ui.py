"""Tests for scripts/answers_ui.py. Every write runs on a temp copy of the answer folders and ad folders.

Run: python3 -m unittest discover -s scripts/tests
"""
import http.client
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# A fictional candidate's workspace; tests copy it and never read the real workspace/.
WORKSPACE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'workspace')
sys.path.insert(0, SCRIPTS)
import answers_ui as ui  # noqa: E402

JOB = 'pipeline/ads/interview/2026-11-25-nexa9-software-engineer/form.md'
SET_A_JOB = 'pipeline/ads/applied/2026-12-13-loopcast-senior-backend-ai-clips/form.md'


def read(path):
    with open(path, 'rb') as f:
        return f.read()


class TempRepo(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='answers-ui-test-')
        skip = shutil.ignore_patterns('*.pdf')
        for folder in ('answers', 'pipeline/ads'):
            shutil.copytree(os.path.join(WORKSPACE, folder), os.path.join(self.root, folder), ignore=skip)
        for name in ('profile.md', 'config.toml'):
            shutil.copy(os.path.join(WORKSPACE, name), os.path.join(self.root, name))
        self.addCleanup(shutil.rmtree, self.root)

    def path(self, rel):
        return os.path.join(self.root, *rel.split('/'))

    def write(self, rel, data):
        with open(self.path(rel), 'wb') as f:
            f.write(data)


class PathGuard(TempRepo):
    def test_accepts_files_in_the_editable_folders(self):
        for rel in ('answers/short.md', 'answers/long/incident.md', 'answers/set-a/cv.md', 'answers/set-b/long/cover-letter.md', JOB,
                    'pipeline/ads/interview/2026-11-25-nexa9-software-engineer/cover-letter.md'):
            self.assertEqual(ui.resolve(self.root, rel), os.path.realpath(self.path(rel)))

    def test_rejects_everything_else(self):
        bad = ['../profile.md', 'answers/../profile.md', 'answers/./short.md', '/etc/passwd', 'profile.md',
               'log.md', 'pipeline/job-ads.csv', 'pipeline/companies.csv', 'pipeline/to-apply.md',
               'pipeline/jobsx/a.md', 'pipeline/ads/../../log.md', 'pipeline/ads/open.csv', 'pipeline/ads/x.md',
               'pipeline/ads/applied/x.md', JOB.replace('form.md', 'ad.toml'), 'answers\\short.md', 'answers//short.md',
               'answers/short.md\x00.md', 'scripts/answers_ui.py', 'answers/x.py', '', None]
        for rel in bad:
            with self.assertRaises(ui.PathError, msg=repr(rel)):
                ui.resolve(self.root, rel)

    def test_rejects_a_symlink_out_of_the_folders(self):
        os.symlink(self.path('profile.md'), self.path('answers/escape.md'))
        with self.assertRaises(ui.PathError):
            ui.resolve(self.root, 'answers/escape.md')
        with self.assertRaises(ui.PathError):
            ui.save_file(self.root, 'answers/escape.md', 'x', ui.version_of(read(self.path('profile.md'))))
        self.assertEqual(read(self.path('profile.md')), read(os.path.join(WORKSPACE, 'profile.md')))


class Save(TempRepo):
    def test_save_replaces_the_file_and_leaves_no_temp_file(self):
        rel = 'answers/long/incident.md'
        os.chmod(self.path(rel), 0o640)
        text, version = ui.read_file(self.root, rel)
        new_version = ui.save_file(self.root, rel, text + 'Added line.\n', version)
        self.assertEqual(read(self.path(rel)).decode('utf-8'), text + 'Added line.\n')
        self.assertEqual(new_version, ui.version_of(read(self.path(rel))))
        self.assertEqual(stat.S_IMODE(os.stat(self.path(rel)).st_mode), 0o640)
        self.assertEqual([n for n in os.listdir(os.path.dirname(self.path(rel))) if n.startswith('.')], [])

    def test_conflict_when_the_file_changed_on_disk(self):
        rel = 'answers/long/incident.md'
        text, version = ui.read_file(self.root, rel)
        self.write(rel, b'changed elsewhere\n')
        with self.assertRaises(ui.Conflict) as ctx:
            ui.save_file(self.root, rel, 'my edit\n', version)
        self.assertEqual(ctx.exception.version, ui.version_of(b'changed elsewhere\n'))
        self.assertEqual(read(self.path(rel)), b'changed elsewhere\n')

    def test_refuses_to_create_a_file(self):
        with self.assertRaises(FileNotFoundError):
            ui.save_file(self.root, 'answers/new.md', 'x', '')
        self.assertFalse(os.path.exists(self.path('answers/new.md')))

    def test_keeps_crlf_line_endings(self):
        rel = 'answers/long/incident.md'
        self.write(rel, b'# T\r\n\r\nOne\r\n')
        ui.save_file(self.root, rel, '# T\n\nOne\nTwo\n', ui.version_of(read(self.path(rel))))
        self.assertEqual(read(self.path(rel)), b'# T\r\n\r\nOne\r\nTwo\r\n')

    def test_keeps_lf_line_endings_when_the_editor_sends_crlf(self):
        rel = 'answers/long/incident.md'
        self.write(rel, b'# T\nOne\n')
        ui.save_file(self.root, rel, '# T\r\nOne\r\nTwo\r\n', ui.version_of(read(self.path(rel))))
        self.assertEqual(read(self.path(rel)), b'# T\nOne\nTwo\n')

    def test_keeps_bom_and_latin1(self):
        rel = 'answers/long/incident.md'
        self.write(rel, b'\xef\xbb\xbfZo\xc3\xab\n')
        text, version = ui.read_file(self.root, rel)
        self.assertEqual(text, 'Zoë\n')
        ui.save_file(self.root, rel, 'Zoë!\n', version)
        self.assertEqual(read(self.path(rel)), b'\xef\xbb\xbfZo\xc3\xab!\n')
        self.write(rel, b'caf\xe9\n')
        text, version = ui.read_file(self.root, rel)
        ui.save_file(self.root, rel, text.replace('\n', ' au lait\n'), version)
        self.assertEqual(read(self.path(rel)), b'caf\xe9 au lait\n')


class FieldsTable(TempRepo):
    def test_round_trip_on_a_real_form(self):
        text, _ = ui.read_file(self.root, JOB)
        fields = ui.parse_fields(text)
        self.assertEqual(fields[0]['field'], 'First name*')
        self.assertEqual(fields[0]['source'], '`#full-name`')
        for f in fields:
            self.assertEqual(ui.set_field_value(text, f['index'], f['value']), text)

        edited = ui.set_field_value(text, 3, 'a | b\nc')
        after = ui.parse_fields(edited)
        self.assertEqual(after[3]['value'], 'a | b c')
        self.assertEqual([f['value'] for f in after[:3] + after[4:]], [f['value'] for f in fields[:3] + fields[4:]])
        self.assertEqual([(f['field'], f['source']) for f in after], [(f['field'], f['source']) for f in fields])
        old_lines, new_lines = text.splitlines(), edited.splitlines()
        self.assertEqual(len(old_lines), len(new_lines))
        changed = [n for n, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b]
        self.assertEqual(changed, [fields[3]['line']])
        self.assertIn(r'a \| b c', new_lines[fields[3]['line']])

    def test_save_field_through_the_api_on_a_crlf_copy(self):
        data = read(self.path(JOB)).replace(b'\n', b'\r\n')
        self.write(JOB, data)
        with Server(self.root) as s:
            payload = s.call('GET', '/api/file?path=' + JOB)[1]
            status, body = s.call('POST', '/api/save-field',
                                  {'path': JOB, 'version': payload['version'], 'index': 10, 'value': 'EUR 5,000 | net'})
            self.assertEqual(status, 200, body)
            self.assertEqual(body['fields'][10]['value'], 'EUR 5,000 | net')
            status, body = s.call('POST', '/api/save-field',
                                  {'path': JOB, 'version': payload['version'], 'index': 10, 'value': 'stale'})
            self.assertEqual(status, 409)
        saved = read(self.path(JOB))
        self.assertNotIn(b'\n', saved.replace(b'\r\n', b''))
        self.assertIn('| EUR 5,000 \\| net |'.encode('utf-8'), saved)
        self.assertEqual(saved.count(b'\r\n'), data.count(b'\r\n'))


class AnswerIds(TempRepo):
    def test_short_ids_and_references_follow_the_set_lookup(self):
        ids = [i['id'] for i in ui.parse_short_ids(ui.read_file(self.root, 'answers/short.md')[0])]
        self.assertIn('#full-name', ids)
        self.assertIn('#notice-period', ids)

        refs = ui.references(self.root, 'answers/short.md', '#full-name')
        self.assertIn(JOB, [r['path'] for r in refs])
        nexa9 = next(r for r in refs if r['path'] == JOB)
        self.assertEqual(nexa9['fields'], ['First name*', 'Last name*'])

        set_a = ui.references(self.root, 'answers/set-a/short.md', '#resume')
        self.assertTrue(set_a)
        self.assertEqual({r['set'] for r in set_a}, {'A'})
        shared = ui.references(self.root, 'answers/short.md', '#resume')
        self.assertFalse([r for r in shared if r['set'] in ('A', 'B')])

    def test_file_list_groups_and_ad_metadata(self):
        files = ui.list_files(self.root)
        self.assertEqual([f['group'] for f in files[:1]], ['Shared bank'])
        forms = [f for f in files if f['group'] == 'Ad folders' and ui.is_form(f['path'])]
        slugs = [f['path'].split('/')[3] for f in forms]
        self.assertEqual(slugs, sorted(slugs, reverse=True))
        loopcast = next(f for f in files if f['path'] == SET_A_JOB)
        self.assertEqual((loopcast['set'], loopcast['status'], loopcast['title']),
                         ('A', 'applied', 'Loopcast: Senior Software Engineer - Backend - AI Clips Team'))
        nexa9 = [f['path'].split('/')[-1] for f in files if '/2026-11-25-nexa9-software-engineer/' in f['path']]
        self.assertEqual(nexa9, ['form.md', 'cover-letter.md', 'notes.md', 'progress.md'])
        self.assertFalse([f for f in files if not f['path'].endswith(('.md', '.txt'))])
        paths = [f['path'] for f in files]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual({f['group'] for f in files if f['path'].startswith('answers/set-a/')}, {'Set A'})


class Server:
    def __init__(self, root):
        self.server = ui.make_server(root, 0)
        self.port = self.server.server_port

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def call(self, method, url, body=None, token=True, host=None, origin=None, content_type='application/json'):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        headers = {'Host': host or '127.0.0.1:%d' % self.port}
        if token:
            headers[ui.TOKEN_HEADER] = self.server.token if token is True else token
        if origin:
            headers['Origin'] = origin
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = content_type
        conn.request(method, url, body=data, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        try:
            return res.status, json.loads(raw)
        except ValueError:
            return res.status, raw.decode('utf-8')


class Http(TempRepo):
    def test_page_embeds_the_token_and_loads_nothing_external(self):
        with Server(self.root) as s:
            status, page = s.call('GET', '/', token=False)
        self.assertEqual(status, 200)
        self.assertIn(s.server.token, page)
        self.assertNotIn('__TOKEN__', page)
        for external in ('src="http', "src='http", 'href="http', '@import', 'url(http'):
            self.assertNotIn(external, page)

    def test_csrf_guard(self):
        rel = 'answers/long/incident.md'
        before = read(self.path(rel))
        version = ui.version_of(before)
        save = {'path': rel, 'version': version, 'content': 'pwned\n'}
        with Server(self.root) as s:
            evil = 'evil.example:%d' % s.port
            self.assertEqual(s.call('POST', '/api/save', save, token=False)[0], 403)
            self.assertEqual(s.call('POST', '/api/save', save, token='wrong')[0], 403)
            self.assertEqual(s.call('POST', '/api/save', save, origin='http://evil.example')[0], 403)
            self.assertEqual(s.call('POST', '/api/save', save, host=evil)[0], 403)
            self.assertEqual(s.call('GET', '/', token=False, host=evil)[0], 403)
            self.assertEqual(s.call('GET', '/api/file?path=' + rel, token=False)[0], 403)
            self.assertEqual(s.call('POST', '/api/save', save, content_type='text/plain')[0], 415)
            self.assertEqual(read(self.path(rel)), before)
            ok = s.call('POST', '/api/save', save, origin='http://localhost:%d' % s.port,
                        host='localhost:%d' % s.port)
        self.assertEqual(ok[0], 200, ok[1])
        self.assertEqual(read(self.path(rel)), b'pwned\n')

    def test_api_refuses_paths_outside_the_folders_and_reports_conflicts(self):
        with Server(self.root) as s:
            self.assertEqual(s.call('GET', '/api/file?path=../profile.md')[0], 403)
            self.assertEqual(s.call('GET', '/api/file?path=pipeline/ads/open.csv')[0], 403)
            self.assertEqual(s.call('POST', '/api/save', {'path': 'log.md', 'version': '', 'content': 'x'})[0], 403)
            status, body = s.call('POST', '/api/save', {'path': 'answers/short.md', 'version': 'old', 'content': 'x'})
            self.assertEqual(status, 409)
            self.assertEqual(body['version'], ui.version_of(read(self.path('answers/short.md'))))

    def test_check_set_runs_on_a_set_a_ad_folder(self):
        os.makedirs(self.path('pipeline/ads/preparing/2026-12-14-x-y'))
        self.write('pipeline/ads/preparing/2026-12-14-x-y/ad.toml', b'set = "A"\nstatus = "preparing"\n')
        self.write('pipeline/ads/preparing/2026-12-14-x-y/form.md',
                   b'# X: Y\n\n## Fields\n\n| Field | Type | Value | Source |\n'
                   b'|---|---|---|---|\n| Why* | long | My side project taught me this | `long/x.md` |\n')
        with Server(self.root) as s:
            status, ok = s.call('POST', '/api/check-set', {'path': SET_A_JOB})
            self.assertEqual(status, 200)
            self.assertEqual(ok['code'], 0, ok['output'])
            status, bad = s.call('POST', '/api/check-set', {'path': 'pipeline/ads/preparing/2026-12-14-x-y/form.md'})
            self.assertEqual(bad['code'], 1)
            self.assertIn('side project', bad['output'])
            self.assertEqual(s.call('POST', '/api/check-set', {'path': 'answers/short.md'})[0], 403)


if __name__ == '__main__':
    unittest.main()
