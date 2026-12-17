"""Tests for scripts/jobs.py. Every write runs on a temp copy of the fixture workspace.

Run: python3 -m unittest discover -s scripts/tests
"""
import datetime
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# A fictional candidate's workspace; tests copy it and never read the real workspace/.
WORKSPACE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'workspace')
sys.path.insert(0, SCRIPTS)
import jobs  # noqa: E402

DAY = '2026-12-14'


def read(path):
    with open(path, 'rb') as f:
        return f.read()


def text(path):
    with open(path, encoding='utf-8', newline='') as f:
        return f.read()


class TempRepo(unittest.TestCase):
    """A temp copy of the fixture pipeline/ and log.md, with the to-apply/board regeneration left real."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='jobs-test-')
        shutil.copytree(os.path.join(WORKSPACE, 'pipeline'), os.path.join(self.root, 'pipeline'),
                        ignore=shutil.ignore_patterns('board.html', 'to-apply.md'))
        shutil.copy(os.path.join(WORKSPACE, 'log.md'), os.path.join(self.root, 'log.md'))
        log = os.path.join(self.root, 'pipeline', 'status-log.tsv')
        with open(log, 'w', encoding='utf-8') as f:
            f.write('\t'.join(jobs.STATUS_LOG_COLUMNS) + '\n')
        p = os.path.join(self.root, 'pipeline')
        self.ads_dir = os.path.join(p, 'ads')
        self.open_csv = os.path.join(self.ads_dir, 'open.csv')
        self.companies = os.path.join(p, 'companies.csv')
        self.status_log = log
        self.log = os.path.join(self.root, 'log.md')

    def tearDown(self):
        shutil.rmtree(self.root)

    def status_log_lines(self):
        return text(self.status_log).splitlines()[1:]

    def row(self, url):
        return next(r for r in jobs.load_ads(self.root) if jobs.normalize_url(r['url']) == jobs.normalize_url(url))

    def folder(self, url, *parts):
        return os.path.join(self.root, 'pipeline', self.row(url)['folder'], *parts)

    def new_ad(self, company='Brightdesk', set_='', role='Senior Test Engineer', url=None, status='candidate'):
        url = url or f'https://jobs.example.com/{company.lower()}/test-role-123'
        jobs.add({'company': company, 'role': role, 'url': url, 'status': status,
                  'lane': 'A', 'set': set_, 'reason_or_open_unknown': 'test lead'},
                 root=self.root, date=DAY)
        return url

    def prepared_ad(self, cv_set='A', submitted=None, **kw):
        """A new ad prepared on DAY with its set; `submitted` goes into ad.toml as written."""
        url = self.new_ad(**kw)
        jobs.prepare(url, date=DAY, root=self.root)
        if cv_set:
            jobs.set_field(url, 'set', cv_set, root=self.root)
        if submitted is not None:
            self.edit_toml(url, submitted=submitted)
        return url

    def edit_toml(self, url, **values):
        path = self.folder(url, 'ad.toml')
        data = jobs.read_ad_toml(path)
        data.update(values)
        self.write(path, jobs.ad_toml_text(data))

    def snapshot(self):
        """Bytes of every file a write could touch (to-apply.md and board.html excluded)."""
        paths = [self.companies, self.log, self.status_log]
        paths += [os.path.join(d, f) for d, _, fs in os.walk(self.ads_dir) for f in sorted(fs)]
        return {p: read(p) for p in paths}

    def write(self, path, content):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8', newline='') as f:
            f.write(content)

    def add_applications_row(self, company, role):
        hand = f'| {company} | {role} | 2026-12-10 | Applied | — | — | — | — |\n'
        self.write(self.log, text(self.log).replace('\n## Contacts', hand + '\n## Contacts', 1))

    def crash_on_ads_save(self):
        def save(store):
            raise OSError('simulated crash')
        return mock.patch.object(jobs.AdStore, 'save', save)


class RoundTrip(TempRepo):
    def test_load_save_without_change_is_byte_identical(self):
        csvs = [os.path.join(d, f) for d, _, fs in os.walk(self.ads_dir) for f in fs if f.endswith('.csv')]
        self.assertGreater(len(csvs), 1)
        for path in csvs + [self.companies]:
            before = read(path)
            jobs.Table(path).save()
            self.assertEqual(read(path), before, path)
        before = self.snapshot()
        jobs.AdStore(self.root).save()
        self.assertEqual(self.snapshot(), before)

    def test_one_change_touches_exactly_one_line(self):
        before = text(self.open_csv).splitlines(True)
        url = next(r['url'] for r in jobs.load_ads(self.root) if r['status'] == 'needs-decision')
        jobs.set_field(url, 'lane', 'S', root=self.root)
        after = text(self.open_csv).splitlines(True)
        self.assertEqual(len(after), len(before))
        changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
        self.assertEqual(len(changed), 1)
        self.assertTrue(after[changed[0]].endswith('\r\n'))

    def test_ad_toml_round_trips_any_text(self):
        record = {k: '' for k in jobs.AD_TOML_KEYS}
        record.update(role='Staff "Edge" Engineer \\ ünïcode\ttab\x7f', reason_or_open_unknown='a\nb', extra='kept')
        path = os.path.join(self.root, 'ad.toml')
        self.write(path, jobs.ad_toml_text(record))
        self.assertEqual(jobs.read_ad_toml(path), record)

    def test_ad_template_holds_every_key(self):
        data = jobs.read_ad_toml(os.path.join(jobs.AD_TEMPLATE, 'ad.toml'))
        self.assertEqual(list(data), jobs.AD_TOML_KEYS)


class Add(TempRepo):
    def test_add_derives_decision_dates_row_and_logs_transition(self):
        url = self.new_ad()
        r = self.row(url)
        self.assertEqual((r['status'], r['decision'], r['last_checked'], r['seen_at'], r['folder']),
                         ('candidate', 'OPEN', DAY, DAY, ''))
        self.assertIn(url, text(self.open_csv))
        self.assertEqual(self.status_log_lines(), [f'{DAY}\t{url}\tBrightdesk\tSenior Test Engineer\t\tcandidate\tcli\t'])
        self.assertTrue(os.path.exists(os.path.join(self.root, 'pipeline', 'to-apply.md')))

    def test_a_declined_ad_goes_to_the_month_it_was_seen(self):
        url = self.new_ad(status='rejected (gate)', url='https://example.com/gated')
        self.assertIn(url, text(os.path.join(self.ads_dir, 'declined', '2026-12.csv')))
        self.assertNotIn(url, text(self.open_csv))

    def assert_refused(self, row):
        before = self.snapshot()
        with self.assertRaises(jobs.JobsError):
            jobs.add(row, root=self.root, date=DAY)
        self.assertEqual(self.snapshot(), before)

    def test_refuses_duplicate_url_even_when_spelled_differently(self):
        for existing in (jobs.load_ads(self.root)[0]['url'], next(r['url'] for r in jobs.load_ads(self.root) if r['folder'])):
            variant = existing.replace('https://', 'HTTPS://').rstrip('/') + '/?utm_source=linkedin'
            self.assert_refused({'company': 'X', 'role': 'Y', 'url': variant, 'status': 'candidate'})

    def test_refuses_bad_enums_a_job_file_and_statuses_that_need_a_folder(self):
        base = {'company': 'X', 'role': 'Y', 'url': 'https://example.com/new', 'status': 'candidate'}
        self.assert_refused({**base, 'status': 'maybe'})
        self.assert_refused({**base, 'lane': 'D'})
        self.assert_refused({**base, 'set': 'C'})
        self.assert_refused({**base, 'job_file': '2026-12-14-x.md'})
        for status in ('preparing', 'applied', 'interview', 'offer', 'withdrawn'):
            self.assert_refused({**base, 'status': status})

    def test_refuses_set_lock_conflict(self):
        locked = next(r for r in jobs.load_ads(self.root) if r['set'] == 'B')
        self.assert_refused({'company': locked['company'].upper(), 'role': 'Y', 'url': 'https://example.com/new',
                             'status': 'candidate', 'set': 'A'})

    def test_set_lock_ignores_case_punctuation_and_curly_apostrophes(self):
        self.new_ad(company="Quill's Forge", set_='B')
        for spelling in ('QUILLS FORGE', 'QUILL’S FORGE', 'quill s-forge'):
            self.assert_refused({'company': spelling, 'role': 'Y', 'url': 'https://example.com/new',
                                 'status': 'candidate', 'set': 'A'})

    def test_set_lock_spans_a_company_and_its_brands_and_recruiter_clients(self):
        self.new_ad(company='Quill Forge (Inkpot)', set_='B')
        for spelling in ('Quill Forge', 'Quill Forge (Nibs)', 'QUILL FORGE (recruiter)'):
            self.assert_refused({'company': spelling, 'role': 'Y', 'url': 'https://example.com/new',
                                 'status': 'candidate', 'set': 'A'})

    def test_set_lock_keeps_a_differently_named_company_apart(self):
        self.new_ad(company='quillcat.io', set_='B')
        added = jobs.add({'company': 'Quillcat', 'role': 'Y', 'url': 'https://example.com/new',
                          'status': 'candidate', 'set': 'A'}, root=self.root, date=DAY)
        self.assertEqual(len(added), 1)

    def test_open_brand_row_inherits_the_parent_set_in_to_apply(self):
        self.new_ad(company='Quill Forge', set_='B')
        self.new_ad(company='Quill Forge (Inkpot)', role='Inkpot Engineer', url='https://example.com/inkpot')
        line = next(l for l in text(os.path.join(self.root, 'pipeline', 'to-apply.md')).splitlines()
                    if l.startswith('| Quill Forge (Inkpot) |'))
        self.assertIn('| B only |', line)

    def test_failed_save_leaves_a_log_line_that_a_rerun_completes(self):
        row = {'company': 'X', 'role': 'Y', 'url': 'https://example.com/new', 'status': 'candidate'}
        with self.crash_on_ads_save(), self.assertRaises(OSError):
            jobs.add(row, root=self.root, date=DAY)
        self.assertEqual(len(self.status_log_lines()), 1)
        jobs.add(row, root=self.root, date=DAY)
        self.assertEqual(self.row(row['url'])['status'], 'candidate')
        self.assertEqual([e for e in jobs.check(self.root)[0] if e[0] == 'status_log'], [])

    def test_batch_with_one_bad_row_writes_nothing(self):
        good = {'company': 'X', 'role': 'Y', 'url': 'https://example.com/a', 'status': 'candidate'}
        dup = {'company': 'X', 'role': 'Z', 'url': 'https://example.com/a/', 'status': 'candidate'}
        self.assert_refused([good, dup])


class SetStatus(TempRepo):
    def test_twice_is_one_transition(self):
        url = self.new_ad()
        self.assertTrue(jobs.set_status(url, 'skipped', note='Candidate: not now', date=DAY, root=self.root))
        after_first = self.snapshot()
        self.assertFalse(jobs.set_status(url, 'skipped', note='Candidate: not now', date=DAY, root=self.root))
        self.assertEqual(self.snapshot(), after_first)
        r = self.row(url)
        self.assertEqual((r['status'], r['decision']), ('skipped', 'DO NOT APPLY'))
        self.assertEqual(r['reason_or_open_unknown'], 'Candidate: not now | test lead')
        self.assertEqual([l.split('\t')[4:6] for l in self.status_log_lines()], [['', 'candidate'], ['candidate', 'skipped']])

    def test_a_folderless_ad_moves_between_open_and_its_declined_month(self):
        url = self.new_ad()
        declined = os.path.join(self.ads_dir, 'declined', '2026-12.csv')
        jobs.set_status(url, 'skipped', note='x', date=DAY, root=self.root)
        self.assertNotIn(url, text(self.open_csv))
        self.assertIn(url, text(declined))
        jobs.set_status(url, 'candidate', note='y', date=DAY, root=self.root)
        self.assertIn(url, text(self.open_csv))
        self.assertNotIn(url, text(declined))
        self.assertEqual(jobs.check(self.root)[0], [])

    def test_failed_save_leaves_a_log_line_that_a_rerun_completes(self):
        url = self.new_ad()
        with self.crash_on_ads_save(), self.assertRaises(OSError):
            jobs.set_status(url, 'skipped', note='x', date=DAY, root=self.root)
        self.assertEqual([l.split('\t')[5] for l in self.status_log_lines()], ['candidate', 'skipped'])
        self.assertIn('status_log', {k for k, _ in jobs.check(self.root)[0]})
        self.assertTrue(jobs.set_status(url, 'skipped', note='x', date=DAY, root=self.root))
        self.assertEqual(self.row(url)['status'], 'skipped')
        self.assertEqual([e for e in jobs.check(self.root)[0] if e[0] == 'status_log'], [])

    def test_a_folder_moves_to_its_status_directory_and_logs_progress(self):
        url = self.prepared_ad()
        slug = os.path.basename(self.row(url)['folder'])
        company = os.path.join(self.root, 'pipeline', 'companies', 'brightdesk.md')
        self.write(company, f'- [form](../ads/preparing/{slug}/form.md), `pipeline/ads/preparing/{slug}/`\n')
        jobs.set_status(url, 'interview', note='Recruiter call', date='2026-12-15', root=self.root)
        self.assertEqual(self.row(url)['folder'], f'ads/interview/{slug}')
        self.assertFalse(os.path.exists(os.path.join(self.ads_dir, 'preparing', slug)))
        self.assertEqual(text(self.folder(url, 'progress.md')).splitlines(),
                         [f'- {DAY} · candidate → preparing', '- 2026-12-15 · preparing → interview · Recruiter call'])
        self.assertEqual(text(company), f'- [form](../ads/interview/{slug}/form.md), `pipeline/ads/interview/{slug}/`\n')
        jobs.set_status(url, 'skipped', note='Withdrew', date='2026-12-16', root=self.root)
        self.assertEqual(self.row(url)['folder'], f'ads/dropped/{slug}')
        self.assertEqual(jobs.check(self.root)[0], [])

    def test_a_status_that_needs_a_folder_makes_one(self):
        url = self.new_ad()
        jobs.set_status(url, 'applied', note='Applied by hand', date=DAY, root=self.root)
        self.assertEqual(self.row(url)['folder'], f'ads/applied/{DAY}-brightdesk-senior-test-engineer')
        self.assertEqual(sorted(os.listdir(self.folder(url))), ['ad.toml', 'progress.md'])
        self.assertNotIn(url, text(self.open_csv))

    def test_a_move_left_half_done_is_finished_by_the_next_write(self):
        url = self.prepared_ad()
        self.edit_toml(url, status='interview')  # a crash after ad.toml, before the folder move
        self.assertIn('folder_status', {k for k, _ in jobs.check(self.root)[0]})
        self.assertFalse(jobs.set_status(url, 'interview', date=DAY, root=self.root))
        self.assertTrue(self.row(url)['folder'].startswith('ads/interview/'))
        self.assertNotIn('folder_status', {k for k, _ in jobs.check(self.root)[0]})

    def test_no_op_still_regenerates_outputs(self):
        url = self.new_ad()
        to_apply = os.path.join(self.root, 'pipeline', 'to-apply.md')
        os.remove(to_apply)
        self.assertFalse(jobs.set_status(url, 'candidate', date=DAY, root=self.root))
        self.assertTrue(os.path.exists(to_apply))
        os.remove(to_apply)
        self.assertFalse(jobs.set_field(url, 'set', '', root=self.root))
        self.assertTrue(os.path.exists(to_apply))

    def test_unknown_url_and_status_are_refused(self):
        with self.assertRaises(jobs.JobsError):
            jobs.set_status('https://example.com/never-seen', 'skipped', root=self.root)
        with self.assertRaises(jobs.JobsError):
            jobs.set_status(jobs.load_ads(self.root)[0]['url'], 'maybe', root=self.root)


class Prepare(TempRepo):
    def test_makes_the_folder_and_takes_the_ad_out_of_its_csv(self):
        url = self.new_ad(role='Senior Test Engineer, Platform & Data (Remote)')
        folder = jobs.prepare(url, date=DAY, root=self.root)
        slug = f'{DAY}-brightdesk-senior-test-engineer-platform-data-remote'
        self.assertEqual(folder, f'ads/preparing/{slug}')
        self.assertEqual(sorted(os.listdir(self.folder(url))), ['ad.toml', 'form.md', 'progress.md'])
        data = jobs.read_ad_toml(self.folder(url, 'ad.toml'))
        self.assertEqual((data['status'], data['prepared'], data['url'], data['seen_at']),
                         ('preparing', DAY, url, DAY))
        self.assertTrue(text(self.folder(url, 'form.md')).startswith(
            '# Brightdesk: Senior Test Engineer, Platform & Data (Remote)\n'))
        self.assertEqual(text(self.folder(url, 'progress.md')), f'- {DAY} · candidate → preparing\n')
        self.assertNotIn(url, text(self.open_csv))
        self.assertEqual(self.row(url)['decision'], 'OPEN')
        self.assertEqual(jobs.check(self.root)[0], [])

    def test_twice_is_a_no_op_and_a_later_day_only_dates_it_again(self):
        url = self.new_ad()
        jobs.prepare(url, date=DAY, root=self.root)
        before = self.snapshot()
        jobs.prepare(url, date=DAY, root=self.root)
        self.assertEqual(self.snapshot(), before)
        jobs.prepare(url, date='2026-12-20', root=self.root)
        after = self.snapshot()
        self.assertEqual([p for p in before if before[p] != after[p]], [self.folder(url, 'ad.toml')])
        self.assertEqual(jobs.read_ad_toml(self.folder(url, 'ad.toml'))['prepared'], '2026-12-20')

    def test_slug_override_and_collisions(self):
        url = self.new_ad()
        self.assertEqual(jobs.prepare(url, slug='brightdesk-test', date=DAY, root=self.root),
                         'ads/preparing/brightdesk-test')
        other = self.new_ad(url='https://example.com/other')
        before = self.snapshot()
        for slug in ('brightdesk-test', 'Bad Name', '../escape'):
            with self.assertRaises(jobs.JobsError, msg=slug):
                jobs.prepare(other, slug=slug, date=DAY, root=self.root)
        self.assertEqual(self.snapshot(), before)

    def test_a_dropped_folder_comes_back_to_preparing(self):
        url = self.prepared_ad()
        jobs.set_status(url, 'skipped', note='Not now', date=DAY, root=self.root)
        self.assertTrue(self.row(url)['folder'].startswith('ads/dropped/'))
        jobs.prepare(url, date='2026-12-20', root=self.root)
        self.assertTrue(self.row(url)['folder'].startswith('ads/preparing/'))
        self.assertEqual(jobs.read_ad_toml(self.folder(url, 'ad.toml'))['prepared'], '2026-12-20')


class RecordApplied(TempRepo):
    def test_twice_converges(self):
        url = self.prepared_ad('A')
        first = jobs.record_applied(url, date=DAY, source='email:<abc@x>', root=self.root)
        self.assertTrue(first.changed)
        snapshot = self.snapshot()
        second = jobs.record_applied(url, date='2026-12-20', root=self.root)
        self.assertFalse(second.changed)
        self.assertEqual([n for n in second if not n.startswith('warning')], [])
        self.assertEqual(self.snapshot(), snapshot)

        r = self.row(url)
        self.assertEqual((r['status'], r['decision'], r['set']), ('applied', 'APPLIED', 'A'))
        self.assertEqual(r['folder'], f'ads/applied/{DAY}-brightdesk-senior-test-engineer')
        self.assertEqual(r['reason_or_open_unknown'], f'Submitted by candidate {DAY} | test lead')
        log = text(self.log)
        self.assertEqual(log.count(f'| Brightdesk | Senior Test Engineer | {DAY} | Applied |'), 1)
        self.assertEqual(log.count('Recorded application: Brightdesk, Senior Test Engineer'), 1)
        activity = log.split('## Activity')[1].splitlines()
        sep = next(i for i, l in enumerate(activity) if l.startswith('|---'))
        self.assertIn('Recorded application: Brightdesk', activity[sep + 1])
        brightdesk = next(c for c in jobs.Table(self.companies).rows if c['company'] == 'Brightdesk')
        self.assertEqual(brightdesk['status_reason'].count(f'Applied {DAY} (Senior Test Engineer)'), 1)
        self.assertEqual(jobs.read_ad_toml(self.folder(url, 'ad.toml'))['submitted'], DAY)
        self.assertEqual(text(self.folder(url, 'progress.md')).splitlines()[-1],
                         f'- {DAY} · preparing → applied · Submitted by candidate {DAY}')
        transitions = [l.split('\t') for l in self.status_log_lines()]
        self.assertEqual([t[4:7] for t in transitions],
                         [['', 'candidate', 'cli'], ['candidate', 'preparing', 'cli'],
                          ['preparing', 'applied', 'email:<abc@x>']])

    def test_rerun_after_a_crash_converges_without_duplicates(self):
        url = self.prepared_ad('A')
        with mock.patch.object(jobs, '_append_status_log', side_effect=OSError('simulated crash')):
            with self.assertRaises(OSError):
                jobs.record_applied(url, date=DAY, root=self.root)
        self.assertEqual(self.row(url)['status'], 'preparing')
        jobs.record_applied(url, date='2026-12-20', source='email:<later@x>', root=self.root)
        r = self.row(url)
        self.assertEqual((r['status'], r['reason_or_open_unknown']), ('applied', f'Submitted by candidate {DAY} | test lead'))
        log = text(self.log)
        self.assertEqual(log.count(f'| Brightdesk | Senior Test Engineer | {DAY} | Applied |'), 1)
        self.assertEqual(log.count('Recorded application: Brightdesk, Senior Test Engineer'), 1)
        self.assertNotIn('2026-12-20', log)
        brightdesk = next(c for c in jobs.Table(self.companies).rows if c['company'] == 'Brightdesk')
        self.assertIn(f'Applied {DAY} (Senior Test Engineer)', brightdesk['status_reason'])
        self.assertNotIn('2026-12-20', brightdesk['status_reason'])
        self.assertEqual(jobs.read_ad_toml(self.folder(url, 'ad.toml'))['submitted'], DAY)

    def test_an_ad_without_a_folder_gets_one(self):
        url = self.new_ad(set_='A')
        notes = jobs.record_applied(url, date=DAY, root=self.root)
        self.assertIn('warning: this ad had no folder; made one', notes)
        self.assertEqual(self.row(url)['folder'], f'ads/applied/{DAY}-brightdesk-senior-test-engineer')
        self.assertNotIn(url, text(self.open_csv))
        self.assertEqual(jobs.check(self.root)[0], [])

    def test_already_applied_row_without_a_recorded_date_is_left_alone(self):
        url = self.prepared_ad('A', submitted='between 2026-12-04 and 2026-12-09 (date not recorded)')
        jobs.set_status(url, 'applied', note='Applied (hand-recorded)', date='2026-12-09', root=self.root)
        before = self.snapshot()
        for day in (DAY, '2026-12-20'):
            result = jobs.record_applied(url, date=day, root=self.root)
            self.assertFalse(result.changed)
            self.assertEqual([n for n in result if not n.startswith('warning')], [])
        self.assertEqual(self.snapshot(), before)

    def test_already_applied_row_gets_only_a_missing_set(self):
        url = self.prepared_ad(cv_set='')
        jobs.set_status(url, 'interview', note='Recruiter call booked', date='2026-12-10', root=self.root)
        before = self.snapshot()
        result = jobs.record_applied(url, date=DAY, cv_set='A', root=self.root)
        self.assertTrue(result.changed)
        self.assertEqual(list(result), ['set: A'])
        after = self.snapshot()
        self.assertEqual([p for p in before if before[p] != after[p]], [self.folder(url, 'ad.toml')])
        r = self.row(url)
        self.assertEqual((r['status'], r['set'], r['last_checked']), ('interview', 'A', '2026-12-10'))

    def test_every_applied_row_converges(self):
        applied = [r for r in jobs.load_ads(self.root) if r['decision'] == 'APPLIED']
        self.assertGreater(len(applied), 10)
        before = self.snapshot()
        for r in applied:
            for day in (DAY, '2026-12-20'):
                jobs.record_applied(r['url'], date=day, root=self.root)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(jobs.load_ads(self.root), jobs.load_ads(self.root))
        self.assertEqual([r for r in jobs.load_ads(self.root) if r['decision'] == 'APPLIED'], applied)

    def test_existing_applications_row_is_matched_by_company_and_similar_role(self):
        url = self.prepared_ad('A')
        hand = '| brightdesk | Senior Test-Engineer (Remote, EU) | 2026-12-10 | Applied | — | — | — | — |\n'
        self.write(self.log, text(self.log).replace('\n## Contacts', hand + '\n## Contacts', 1))
        notes = jobs.record_applied(url, date=DAY, root=self.root)
        self.assertNotIn('log.md: Applications row', notes)
        self.assertNotIn('| Brightdesk | Senior Test Engineer |', text(self.log))

    def test_other_role_at_same_company_still_gets_an_applications_row(self):
        url = self.prepared_ad('A')
        hand = '| Brightdesk | Senior Product Designer | 2026-12-10 | Applied | — | — | — | — |\n'
        self.write(self.log, text(self.log).replace('\n## Contacts', hand + '\n## Contacts', 1))
        notes = jobs.record_applied(url, date=DAY, root=self.root)
        self.assertIn('log.md: Applications row', notes)

    def test_shorter_role_at_same_company_is_not_the_same_application(self):
        url = self.prepared_ad('A', company='Ninetest', role='Senior Software Engineer')
        self.add_applications_row('Ninetest', 'Software Engineer')
        notes = jobs.record_applied(url, date=DAY, root=self.root)
        self.assertIn('log.md: Applications row', notes)
        self.assertIn(f'| Ninetest | Senior Software Engineer | {DAY} | Applied |', text(self.log))

    def test_role_spelling_and_location_variants_are_the_same_application(self):
        for i, (logged, ad_role) in enumerate((
                ('Senior/Staff Fullstack Engineer (Europe)', 'Senior / Staff Fullstack Engineer'),
                ('Senior Full-Stack Engineer - EMEA', 'Senior Fullstack Engineer'),
                ('Staff/Senior Backend Engineer', 'Senior Staff Backend Engineer, Remote'))):
            company = f'Varco{i}'
            url = self.prepared_ad('A', company=company, role=ad_role)
            self.add_applications_row(company, logged)
            notes = jobs.record_applied(url, date=DAY, root=self.root)
            self.assertNotIn('log.md: Applications row', notes, (logged, ad_role))

    def test_free_text_submitted_value_is_kept_and_not_replaced_by_a_date(self):
        when = 'between 2026-12-04 and 2026-12-09 (date not recorded)'
        url = self.prepared_ad('A', submitted=when)
        notes = jobs.record_applied(url, date=DAY, root=self.root)
        self.assertEqual(jobs.read_ad_toml(self.folder(url, 'ad.toml'))['submitted'], when)
        self.assertTrue(any(n.startswith('warning') and when in n for n in notes), notes)
        r = self.row(url)
        self.assertEqual((r['status'], r['last_checked']), ('applied', DAY))
        self.assertEqual(r['reason_or_open_unknown'], f'Submitted by candidate {when} | test lead')
        self.assertIn(f'| Brightdesk | Senior Test Engineer | {when} | Applied |', text(self.log))
        brightdesk = next(c for c in jobs.Table(self.companies).rows if c['company'] == 'Brightdesk')
        self.assertIn(f'Applied {when} (Senior Test Engineer)', brightdesk['status_reason'])
        self.assertEqual(self.status_log_lines()[-1].split('\t')[0], DAY)

    def test_placeholder_submitted_value_gets_the_date(self):
        for i, placeholder in enumerate(('—', '-', 'YYYY-MM-DD', '')):
            url = self.prepared_ad('A', company=f'Ph{i}', submitted=placeholder)
            jobs.record_applied(url, date=DAY, root=self.root)
            self.assertEqual(jobs.read_ad_toml(self.folder(url, 'ad.toml'))['submitted'], DAY, placeholder)

    def test_no_change_rerun_still_regenerates_outputs(self):
        url = self.prepared_ad('A')
        jobs.record_applied(url, date=DAY, root=self.root)
        to_apply = os.path.join(self.root, 'pipeline', 'to-apply.md')
        os.remove(to_apply)
        self.assertFalse(jobs.record_applied(url, date=DAY, root=self.root).changed)
        self.assertTrue(os.path.exists(to_apply))

    def test_broken_log_is_refused_before_any_write(self):
        url = self.prepared_ad('A')
        log = text(self.log)
        start, end = log.index('## Applications'), log.index('## Contacts')
        no_table = log[:start] + '## Applications\n\nNothing yet.\n\n' + log[end:]
        a = log.index('## Activity')
        no_activity_table = log[:a] + '## Activity\n\nNothing yet.\n'
        for broken in (log.replace('## Applications', '## Apps', 1), no_table, no_activity_table):
            self.write(self.log, broken)
            before = self.snapshot()
            with self.assertRaises(jobs.JobsError):
                jobs.record_applied(url, date=DAY, root=self.root)
            self.assertEqual(self.snapshot(), before)

    def test_application_recorded_by_hand_gets_no_activity_row(self):
        url = self.prepared_ad('A')
        jobs.set_status(url, 'applied', note=f'Submitted by candidate {DAY}', date=DAY, root=self.root)
        log = text(self.log).replace('## Contacts', f'| Brightdesk | Senior Test Engineer | {DAY} | Applied | — | — | — | — |\n\n## Contacts', 1)
        with open(self.log, 'w', encoding='utf-8') as f:
            f.write(log)
        notes = jobs.record_applied(url, date=DAY, root=self.root)
        self.assertNotIn('log.md: Activity row', notes)
        self.assertNotIn('Recorded application: Brightdesk', text(self.log))

    def test_only_the_touched_company_line_changes(self):
        before = text(self.companies).splitlines(True)
        url = self.prepared_ad('A')
        jobs.record_applied(url, date=DAY, root=self.root)
        after = text(self.companies).splitlines(True)
        self.assertEqual(sum(a != b for a, b in zip(before, after)), 1)

    def test_set_conflicting_with_company_lock_is_refused_before_any_write(self):
        locked = next(r for r in jobs.load_ads(self.root) if r['set'] == 'B')
        url = self.new_ad(company=locked['company'])
        snapshot = self.snapshot()
        with self.assertRaises(jobs.JobsError):
            jobs.record_applied(url, date=DAY, cv_set='A', root=self.root)
        self.assertEqual(self.snapshot(), snapshot)


class SetField(TempRepo):
    def test_sets_set_without_a_status_log_line(self):
        url = self.new_ad()
        log_before = self.status_log_lines()
        self.assertTrue(jobs.set_field(url, 'set', 'A', root=self.root))
        r = self.row(url)
        self.assertEqual((r['set'], r['status'], r['last_checked']), ('A', 'candidate', DAY))
        self.assertEqual(self.status_log_lines(), log_before)

    def test_sets_a_folder_ads_set_in_its_ad_toml(self):
        url = self.prepared_ad(cv_set='')
        self.assertTrue(jobs.set_field(url, 'set', 'A', root=self.root))
        self.assertEqual(jobs.read_ad_toml(self.folder(url, 'ad.toml'))['set'], 'A')

    def test_unchanged_value_is_a_no_op(self):
        url = self.new_ad(set_='A')
        before = self.snapshot()
        self.assertFalse(jobs.set_field(url, 'set', 'A', root=self.root))
        self.assertEqual(self.snapshot(), before)

    def test_sets_a_lane_and_lists_lane_s_first(self):
        self.new_ad(company='Alderway', url='https://example.com/alderway')
        url = self.new_ad(company='Zephyrine', url='https://example.com/zephyrine')
        self.assertTrue(jobs.set_field(url, 'lane', 'S', root=self.root))
        self.assertEqual(self.row(url)['lane'], 'S')
        listing = text(os.path.join(self.root, 'pipeline', 'to-apply.md'))
        self.assertLess(listing.index('Zephyrine'), listing.index('Alderway'))

    def test_applied_row_keeps_its_set(self):
        url = self.prepared_ad('A')
        jobs.record_applied(url, date=DAY, root=self.root)
        before = self.snapshot()
        for value in ('', 'B'):
            with self.assertRaises(jobs.JobsError, msg=value):
                jobs.set_field(url, 'set', value, root=self.root)
        self.assertEqual(self.snapshot(), before)

    def test_set_lock_ignores_curly_apostrophes(self):
        self.new_ad(company="Quill's Forge", set_='B')
        url = self.new_ad(company='QUILL’S FORGE', url='https://example.com/other')
        with self.assertRaises(jobs.JobsError):
            jobs.set_field(url, 'set', 'A', root=self.root)

    def test_refusals_write_nothing(self):
        locked = next(r for r in jobs.load_ads(self.root) if r['set'] == 'B')
        url = self.new_ad(company=locked['company'])
        before = self.snapshot()
        for field, value in (('set', 'A'), ('set', 'C'), ('job_file', 'x.md'), ('lane', 'D'),
                             ('posted_at', '2026-01-01'), ('status', 'applied')):
            with self.assertRaises(jobs.JobsError, msg=(field, value)):
                jobs.set_field(url, field, value, root=self.root)
        with self.assertRaises(jobs.JobsError):
            jobs.set_field('https://example.com/never-seen', 'set', 'A', root=self.root)
        self.assertEqual(self.snapshot(), before)


class LogEvent(TempRepo):
    def test_inserts_at_top_once(self):
        self.assertTrue(jobs.log_event('Ran a test', result='ok', date=DAY, root=self.root))
        self.assertFalse(jobs.log_event('Ran a test', result='ok', date=DAY, root=self.root))
        activity = text(self.log).split('## Activity')[1].splitlines()
        sep = next(i for i, l in enumerate(activity) if l.startswith('|---'))
        self.assertEqual(activity[sep + 1], f'| {DAY} | Ran a test | ok |')
        self.assertEqual(text(self.log).count('| Ran a test |'), 1)


class Check(TempRepo):
    def test_fixture_data(self):
        errors, _, stats = jobs.check(self.root)
        self.assertEqual(stats['ads'], len(jobs.load_ads(self.root)))
        self.assertEqual(errors, [])
        self.assertEqual(sum(stats['csv'].values()) + sum(stats['folders'].values()), stats['ads'])

    def test_flags_broken_rows(self):
        t = jobs.Table(self.open_csv)
        rows = t.rows
        rows[0]['status'] = 'maybe'
        rows[1]['decision'] = 'APPLIED'
        rows[2]['url'] = rows[3]['url'] + '/'
        rows[5]['lane'] = 'Z'
        rows[6].update(status='applied', decision='APPLIED')
        rows[7].update(status='skipped', decision='DO NOT APPLY')
        rows[8]['seen_at'] = 'yesterday'
        t.save()
        kinds = {k for k, _ in jobs.check(self.root)[0]}
        self.assertTrue({'status', 'decision', 'duplicate_url', 'lane', 'needs_folder', 'wrong_file', 'date'} <= kinds,
                        kinds)

    def test_flags_broken_folders(self):
        folders = [r['folder'] for r in jobs.load_ads(self.root) if r['folder']]
        pipeline = os.path.join(self.root, 'pipeline')
        shutil.copytree(os.path.join(pipeline, folders[1]),
                        os.path.join(pipeline, 'ads', 'offer', os.path.basename(folders[1])))
        self.write(os.path.join(pipeline, folders[2], 'ad.toml'), 'status = 1\n')
        os.makedirs(os.path.join(pipeline, 'ads', 'applied', 'empty-folder'))
        kinds = {k for k, _ in jobs.check(self.root)[0]}
        self.assertTrue({'duplicate_slug', 'duplicate_url', 'folder_status', 'ad_toml'} <= kinds, kinds)

    def test_header_of_a_csv_must_be_the_index_columns(self):
        self.write(os.path.join(self.ads_dir, 'declined', '2026-10.csv'), 'company,role,url,job_file\n')
        self.assertIn('header', {k for k, _ in jobs.check(self.root)[0]})


class NoResponse(TempRepo):
    def applied_ad(self, day):
        url = self.new_ad()
        jobs.set_status(url, 'applied', note='test', date=day, root=self.root)
        return url

    def no_reply_warnings(self, today):
        _, warnings, _ = jobs.check(self.root, today=today)
        return [w for w in warnings if w.startswith('no reply')]

    def test_applied_row_older_than_the_follow_up_window_warns_with_the_command(self):
        url = self.applied_ad('2026-11-01')
        [w] = [w for w in self.no_reply_warnings(datetime.date(2026, 11, 23)) if url in w]
        self.assertIn('22 days', w)
        self.assertIn(f'set-status {url} no-response', w)
        self.assertFalse([w for w in self.no_reply_warnings(datetime.date(2026, 11, 22)) if url in w])

    def test_suggested_command_is_shell_quoted_and_names_the_root(self):
        url = self.new_ad(url="https://jobs.example.com/brightdesk/apply?id=7&src=x")
        jobs.set_status(url, 'applied', note='test', date='2026-11-01', root=self.root)
        [w] = [w for w in self.no_reply_warnings(datetime.date(2026, 11, 23)) if 'id=7' in w]
        command = w.split('If none came, run ', 1)[1]
        self.assertEqual(shlex.split(command), ['python3', 'scripts/jobs.py', '--root', self.root, 'set-status', url,
                                                'no-response', '--note', 'No reply after 22 days'])
        self.assertEqual(jobs.cli_command(['check'], jobs.ROOT), 'python3 scripts/jobs.py check')

    def test_window_comes_from_the_config(self):
        url = self.applied_ad('2026-11-01')
        with open(os.path.join(self.root, 'config.toml'), 'w', encoding='utf-8') as f:
            f.write('[followup]\nno_response_days = 5\n')
        self.assertTrue([w for w in self.no_reply_warnings(datetime.date(2026, 11, 7)) if url in w])

    def test_no_response_is_an_applied_decision_and_stops_the_warning(self):
        url = self.applied_ad('2026-11-01')
        jobs.set_status(url, 'no-response', note='No reply after 30 days', date='2026-12-01', root=self.root)
        self.assertEqual(self.row(url)['decision'], 'APPLIED')
        self.assertTrue(self.row(url)['folder'].startswith('ads/no-response/'))
        self.assertFalse([w for w in self.no_reply_warnings(datetime.date(2026, 12, 14)) if url in w])
        jobs.set_status(url, 'rejected (company)', note='Rejection email', date='2026-12-10', root=self.root)
        self.assertEqual(self.row(url)['status'], 'rejected (company)')
        self.assertTrue(self.row(url)['folder'].startswith('ads/rejected/'))


class PostedAt(TempRepo):
    def test_add_keeps_posted_at_and_refuses_a_bad_one(self):
        url = 'https://jobs.example.com/brightdesk/posted-1'
        jobs.add({'company': 'Brightdesk', 'role': 'Engineer', 'url': url, 'status': 'candidate',
                  'posted_at': '2026-12-10'}, root=self.root, date=DAY)
        self.assertEqual(self.row(url)['posted_at'], '2026-12-10')
        with self.assertRaisesRegex(jobs.JobsError, 'posted_at'):
            jobs.add({'company': 'Brightdesk', 'role': 'Engineer', 'url': url + '2', 'status': 'candidate',
                      'posted_at': '3 days ago'}, root=self.root, date=DAY)

    def test_cli_reads_posted_at_from_a_flag_and_from_a_scan_file(self):
        cli = [sys.executable, os.path.join(SCRIPTS, 'jobs.py'), '--root', self.root]
        r = subprocess.run(cli + ['add', '--company', 'Brightdesk', '--role', 'Engineer', '--url',
                                  'https://jobs.example.com/brightdesk/flag', '--status', 'candidate',
                                  '--posted-at', '2026-12-01'], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        leads = os.path.join(self.root, 'leads.csv')
        with open(leads, 'w', encoding='utf-8') as f:
            f.write('company,role,url,location,pay,source_api,posted_at,status\n'
                    'Brightdesk,Engineer,https://jobs.example.com/brightdesk/file,Europe,,ashby,2026-12-02,candidate\n')
        r = subprocess.run(cli + ['add', '--from-file', leads], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.row('https://jobs.example.com/brightdesk/flag')['posted_at'], '2026-12-01')
        self.assertEqual(self.row('https://jobs.example.com/brightdesk/file')['posted_at'], '2026-12-02')

    def test_cli_from_file_blanks_a_bad_posted_at_with_a_warning_and_keeps_the_batch(self):
        leads = os.path.join(self.root, 'leads.csv')
        with open(leads, 'w', encoding='utf-8') as f:
            f.write('company,role,url,posted_at,status\n'
                    'Brightdesk,Engineer,https://jobs.example.com/brightdesk/bad,3 days ago,candidate\n'
                    'Brightdesk,Engineer 2,https://jobs.example.com/brightdesk/good,2026-12-02,candidate\n')
        r = subprocess.run([sys.executable, os.path.join(SCRIPTS, 'jobs.py'), '--root', self.root,
                            'add', '--from-file', leads], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("line 2: posted_at '3 days ago' is not YYYY-MM-DD; left empty", r.stderr)
        self.assertEqual(self.row('https://jobs.example.com/brightdesk/bad')['posted_at'], '')
        self.assertEqual(self.row('https://jobs.example.com/brightdesk/good')['posted_at'], '2026-12-02')

    def test_age_days_needs_a_full_date_and_counts_a_future_date_as_zero(self):
        today = datetime.date(2026, 12, 15)
        self.assertEqual(jobs.age_days('2026-12-10', today), 5)
        self.assertEqual(jobs.age_days('2026-12-17', today), 0)
        for bad in ('', None, '2026-12', '20261210', '2026-12-10T09:00', '2026-13-01'):
            self.assertIsNone(jobs.age_days(bad, today), bad)

    def test_setting_of_the_wrong_type_names_the_key(self):
        with open(os.path.join(self.root, 'config.toml'), 'w', encoding='utf-8') as f:
            f.write('[pipeline]\nfresh_days = "7"\n[followup]\nno_response_days = true\n')
        with self.assertRaisesRegex(SystemExit, r'\[pipeline\] fresh_days must be a whole number, like 7, not \'7\''):
            jobs.setting(self.root, 'pipeline', 'fresh_days', 7)
        with self.assertRaisesRegex(SystemExit, r'\[followup\] no_response_days'):
            jobs.setting(self.root, 'followup', 'no_response_days', 21)
        self.assertEqual(jobs.setting(self.root, 'mail', 'user', ''), '')

    def test_to_apply_lists_preparing_first_and_fresh_ads_first_within_a_lane(self):
        today = datetime.date.today()
        for i, days in enumerate((40, None, 2)):
            jobs.add({'company': f'Fresh{i}', 'role': 'Engineer', 'url': f'https://jobs.example.com/fresh/{i}',
                      'status': 'candidate', 'lane': 'A',
                      'posted_at': (today - datetime.timedelta(days=days)).isoformat() if days else ''},
                     root=self.root, date=DAY)
        jobs.prepare('https://jobs.example.com/fresh/1', date=DAY, root=self.root)
        md = text(os.path.join(self.root, 'pipeline', 'to-apply.md'))
        preparing = md[md.index('## OPEN: being prepared'):md.index('## OPEN: candidates')]
        self.assertIn(f'| [`{DAY}-fresh1-engineer`](ads/preparing/{DAY}-fresh1-engineer/) |', preparing)
        section = md[md.index('## OPEN: candidates'):md.index('## OPEN: need')]
        order = [n for n in ('Fresh2', 'Fresh0') if n in section]
        self.assertEqual(sorted(order, key=section.index), ['Fresh2', 'Fresh0'])
        self.assertIn('| 2 d · fresh |', section)
        self.assertIn('| 40 d |', section)


class CheckCompanyKey(TempRepo):
    def edit_ads(self, *changes):
        t = jobs.Table(self.open_csv)
        for row, fields in zip(t.rows, changes):
            row.update(fields)
        t.save()

    def test_set_lock_conflict_across_spellings_is_an_error(self):
        self.edit_ads({'company': "Quill's Forge", 'set': 'B'}, {'company': 'QUILL’S FORGE', 'set': 'A'})
        self.assertIn('set_lock', {k for k, _ in jobs.check(self.root)[0]})

    def test_near_duplicate_company_rows_warn_and_exact_ones_fail(self):
        t = jobs.Table(self.companies)
        base = {c: '' for c in jobs.COMPANY_COLUMNS}
        for name in ('Formulatest', 'Formulatest.', 'Acmetest', 'ACMETEST', 'Acmetest (Brandtest)'):
            t.append({**base, 'company': name, 'status': 'Watch'})
        t.save()
        errors, warnings, _ = jobs.check(self.root)
        dup = [m for k, m in errors if k == 'duplicate_company']
        self.assertEqual(len(dup), 1)
        self.assertIn('ACMETEST', dup[0])
        self.assertTrue(any('Formulatest.' in w for w in warnings), warnings)
        self.assertTrue(any('Acmetest (Brandtest)' in w for w in warnings), warnings)

    def test_company_key_drops_parenthetical_qualifiers(self):
        for name, parent in [('Coinly (Meshpoint)', 'Coinly'), ('Coinly (Pell)', 'Coinly'),
                             ('stack.group (Planora)', 'stack.group'), ('QueryHouse (Tracefuse)', 'QueryHouse'),
                             ('Bridge To DATA (recruiter)', 'Bridge To DATA'), ('The Bend (Core360.ai)', 'The Bend'),
                             ('Chainsys (KeyMask)', 'Chainsys'), ('Mingle (via QZ)', 'Mingle'),
                             ('Keystone Global Partners (KGP Group) for unnamed AI recruitment platform',
                              'Keystone Global Partners'), ("ELM’S LAB", "Elm's Lab")]:
            with self.subTest(name):
                self.assertEqual(jobs.company_key(name), jobs.company_key(parent))
        self.assertNotEqual(jobs.company_key('wisecat.io'), jobs.company_key('Wisecat'))
        self.assertEqual(jobs.company_key('(stealth)'), 'stealth')

    def test_ad_slug(self):
        self.assertEqual(jobs.ad_slug(DAY, "ELM’S LAB (via QZ)", 'Senior Full-Stack Engineer – Node.js, React & Ünïcode'),
                         f'{DAY}-elms-lab-senior-full-stack-engineer-node-js')

    def test_seen_finds_a_company_by_its_parent_name(self):
        self.new_ad(company='Quill Forge (Inkpot)')
        self.assertTrue(jobs.seen('Quill Forge', root=self.root)['seen'])

    def test_seen_matches_curly_apostrophe(self):
        self.new_ad(company="Quill's Forge")
        self.assertTrue(jobs.seen('QUILL’S FORGE', root=self.root)['seen'])


class Cli(TempRepo):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, os.path.join(SCRIPTS, 'jobs.py'), '--root', self.root, *args],
                              capture_output=True, text=True)

    def test_seen_exit_codes_and_the_folder(self):
        r = jobs.load_ads(self.root)[0]
        hit = self.run_cli('seen', r['url'] + '/')
        self.assertEqual(hit.returncode, 0, hit.stderr)
        self.assertIn(r['role'], hit.stdout)
        self.assertEqual(self.run_cli('seen', 'https://example.com/nope').returncode, 1)
        self.assertEqual(self.run_cli('seen', 'dial com').returncode, 0)
        folder = next(r for r in jobs.load_ads(self.root) if r['folder'])
        self.assertIn(f"pipeline/{folder['folder']}", self.run_cli('seen', folder['url']).stdout)

    def test_set_field(self):
        url = self.new_ad()
        ok = self.run_cli('set-field', url, 'set', 'A')
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(self.row(url)['set'], 'A')
        self.assertEqual(self.run_cli('set-field', url, 'set', 'B').returncode, 1)
        self.assertNotEqual(self.run_cli('set-field', url, 'job_file', 'x.md').returncode, 0)

    def test_prepare(self):
        url = self.new_ad()
        res = self.run_cli('prepare', url, '--date', DAY)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, f'folder: pipeline/ads/preparing/{DAY}-brightdesk-senior-test-engineer\n')
        self.assertEqual(self.run_cli('prepare', 'https://example.com/nope').returncode, 1)

    def test_parallel_writes_all_land(self):
        urls = [r['url'] for r in jobs.load_ads(self.root) if r['decision'] == 'OPEN' and not r['folder']][:12]
        self.assertEqual(len(urls), 12)
        cmd = [sys.executable, os.path.join(SCRIPTS, 'jobs.py'), '--root', self.root]
        procs = [subprocess.Popen(cmd + ['set-status', u, 'skipped', '--note', f'parallel {i}', '--date', DAY],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i, u in enumerate(urls)]
        procs += [subprocess.Popen(cmd + ['log', f'parallel event {i}', '--date', DAY],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(6)]
        for p in procs:
            _, err = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, err)
        rows = {jobs.normalize_url(r['url']): r for r in jobs.load_ads(self.root)}
        self.assertEqual([u for u in urls if rows[jobs.normalize_url(u)]['status'] != 'skipped'], [])
        self.assertEqual(len(self.status_log_lines()), 12)
        log = text(self.log)
        self.assertEqual([i for i in range(6) if f'| parallel event {i} |' not in log], [])
        self.assertEqual(jobs.check(self.root)[0], [])

    def test_add_from_file_refuses_a_job_file(self):
        leads = os.path.join(self.root, 'leads.csv')
        self.write(leads, 'company,role,url,status,job_file\nX,Y,https://example.com/new,candidate,x.md\n')
        before = self.snapshot()
        res = self.run_cli('add', '--from-file', leads)
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertEqual(self.snapshot(), before)

    def test_add_refusal_exits_nonzero(self):
        res = self.run_cli('add', '--company', 'X', '--role', 'Y', '--url', jobs.load_ads(self.root)[0]['url'],
                           '--status', 'candidate')
        self.assertEqual(res.returncode, 1)
        self.assertIn('duplicate URL', res.stderr)

    def test_check_prints_where_the_ads_live(self):
        res = self.run_cli('check')
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertIn('csv: 18 open.csv', res.stdout)
        self.assertIn('folders: 1 preparing · 3 applied · 1 interview · 9 rejected', res.stdout)

class Durability(TempRepo):
    """A write either completes or a rerun of the same command finishes it; the index never loses or
    duplicates an ad."""

    def git_init(self):
        git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com']
        subprocess.run(['git', 'init', '-q'], cwd=self.root, check=True)
        subprocess.run(git + ['add', '-A'], cwd=self.root, check=True)
        subprocess.run(git + ['commit', '-qm', 'fixture'], cwd=self.root, check=True)

    def crash_writing(self, predicate):
        """Make the first _atomic_write whose path matches `predicate` raise, then write normally."""
        real, fired = jobs._atomic_write, []

        def write(path, content):
            if not fired and predicate(path):
                fired.append(path)
                raise OSError('simulated crash')
            real(path, content)
        return mock.patch.object(jobs, '_atomic_write', write)

    def csv_copies(self, url):
        return sum(text(os.path.join(d, f)).count(url) for d, _, fs in os.walk(self.ads_dir)
                   for f in fs if f.endswith('.csv'))

    def other_folder(self, slug, status, url='https://example.com/someone-else'):
        """A folder of another ad at ads/<status dir>/<slug>/."""
        record = {k: '' for k in jobs.AD_TOML_KEYS}
        record.update(company='Elsewhere', role='Engineer', url=url, status=status, last_checked=DAY)
        self.write(os.path.join(self.ads_dir, jobs.STATUS_DIR[status], slug, 'ad.toml'), jobs.ad_toml_text(record))

    # bug 1
    def test_a_move_onto_an_existing_folder_is_refused_before_any_write(self):
        for use_git in (False, True):
            with self.subTest(git=use_git):
                url = self.prepared_ad(company=f'Mover{int(use_git)}')
                slug = os.path.basename(self.row(url)['folder'])
                self.other_folder(slug, 'interview', url=f'https://example.com/other-{int(use_git)}')
                if use_git:
                    self.git_init()
                before = self.snapshot()
                with self.assertRaisesRegex(jobs.JobsError, f'ads/interview/{slug}'):
                    jobs.set_status(url, 'interview', note='call', date=DAY, root=self.root)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(len(jobs.load_ads(self.root)), len({r['url'] for r in jobs.load_ads(self.root)}))
                self.assertTrue(self.row(url)['folder'].startswith('ads/preparing/'))

    # bug 2
    def test_record_applied_rerun_finishes_a_failed_folder_move(self):
        url = self.prepared_ad('A')
        with mock.patch.object(jobs, '_move_dir', side_effect=OSError('simulated crash')), \
                self.assertRaises(OSError):
            jobs.record_applied(url, date=DAY, root=self.root)
        self.assertEqual(self.row(url)['status'], 'applied')
        jobs.record_applied(url, date=DAY, root=self.root)
        self.assertTrue(self.row(url)['folder'].startswith('ads/applied/'), self.row(url)['folder'])
        self.assertEqual(jobs.check(self.root)[0], [])

    # bug 3
    def test_a_crash_while_building_a_new_folder_is_finished_by_a_rerun(self):
        url = self.new_ad()
        with self.crash_writing(lambda p: p.endswith('ad.toml')), self.assertRaises(OSError):
            jobs.prepare(url, date=DAY, root=self.root)
        self.assertEqual(jobs.prepare(url, date=DAY, root=self.root),
                         f'ads/preparing/{DAY}-brightdesk-senior-test-engineer')
        self.assertEqual(sorted(os.listdir(self.folder(url))), ['ad.toml', 'form.md', 'progress.md'])
        self.assertEqual([n for n in os.listdir(self.ads_dir) if n.startswith('.new')], [])
        self.assertEqual(jobs.check(self.root)[0], [])

    def test_a_slug_collision_names_a_command_that_exists(self):
        url = self.prepared_ad()
        other = self.new_ad(url='https://example.com/same-role-elsewhere')
        for call in (lambda: jobs.set_status(other, 'applied', date=DAY, root=self.root),
                     lambda: jobs.record_applied(other, date=DAY, root=self.root)):
            with self.assertRaises(jobs.JobsError) as e:
                call()
            self.assertNotIn('pass another with --slug', str(e.exception))
            self.assertIn(f'prepare {other} --slug', str(e.exception))
        self.assertTrue(self.row(url)['folder'])

    # bug 4
    def test_a_crash_moving_a_row_between_csvs_leaves_one_copy_after_a_rerun(self):
        for to, frm in (('candidate', 'skipped'), ('skipped', 'candidate')):
            with self.subTest(to=to):
                url = self.new_ad(url=f'https://example.com/move-{to}')
                if frm == 'skipped':
                    jobs.set_status(url, 'skipped', note='x', date=DAY, root=self.root)
                source = 'declined' if frm == 'skipped' else 'open.csv'
                with self.crash_writing(lambda p: source in p), self.assertRaises(OSError):
                    jobs.set_status(url, to, note='y', date=DAY, root=self.root)
                self.assertEqual(self.csv_copies(url), 2)
                self.assertIn('duplicate_url', {k for k, _ in jobs.check(self.root)[0]})
                jobs.set_status(url, to, note='y', date=DAY, root=self.root)
                self.assertEqual(self.csv_copies(url), 1)
                self.assertEqual(self.row(url)['status'], to)
                self.assertEqual(jobs.check(self.root)[0], [])

    # bug 5
    def test_a_crash_before_the_link_rewrite_is_finished_by_a_rerun(self):
        url = self.prepared_ad()
        slug = os.path.basename(self.row(url)['folder'])
        company = os.path.join(self.root, 'pipeline', 'companies', 'brightdesk.md')
        self.write(company, f'- [form](../ads/preparing/{slug}/form.md)\n')
        with self.crash_writing(lambda p: p == company), self.assertRaises(OSError):
            jobs.set_status(url, 'interview', note='call', date=DAY, root=self.root)
        self.assertIn('stale_link', {k for k, _ in jobs.check(self.root)[0]})
        jobs.set_status(url, 'interview', note='call', date=DAY, root=self.root)
        self.assertEqual(text(company), f'- [form](../ads/interview/{slug}/form.md)\n')
        self.assertEqual(jobs.check(self.root)[0], [])

    def test_check_reports_links_to_folders_that_do_not_exist(self):
        company = os.path.join(self.root, 'pipeline', 'companies', 'brightdesk.md')
        self.write(company, '- [gone](../ads/applied/2026-01-01-nobody-engineer/form.md)\n')
        [msg] = [m for k, m in jobs.check(self.root)[0] if k == 'dead_link']
        self.assertIn('2026-01-01-nobody-engineer', msg)

    # bug 6
    def test_a_file_that_is_not_utf8_is_left_alone_and_the_move_completes(self):
        url = self.prepared_ad()
        slug = os.path.basename(self.row(url)['folder'])
        latin1 = os.path.join(self.root, 'notes-latin1.md')
        with open(latin1, 'wb') as f:
            f.write(f'caf\xe9 ads/preparing/{slug}\n'.encode('latin-1'))
        utf8 = os.path.join(self.root, 'notes.md')
        self.write(utf8, f'see ads/preparing/{slug}\n')
        raw = read(latin1)
        jobs.set_status(url, 'interview', note='call', date=DAY, root=self.root)
        self.assertTrue(self.row(url)['folder'].startswith('ads/interview/'))
        self.assertEqual(read(latin1), raw)
        self.assertEqual(text(utf8), f'see ads/interview/{slug}\n')
        self.assertTrue(any('notes-latin1.md' in w for w in jobs.check(self.root)[1]))

    # bug 7
    def test_relative_links_between_ad_folders_follow_a_move(self):
        a = self.prepared_ad(company='Alpha', url='https://example.com/alpha')
        b = self.prepared_ad(company='Beta', url='https://example.com/beta')
        slug_a, slug_b = (os.path.basename(self.row(u)['folder']) for u in (a, b))
        self.write(self.folder(a, 'notes.md'), f'Same team as [Beta](../{slug_b}/form.md).\n')
        self.write(self.folder(b, 'notes.md'), f'See [Alpha](../{slug_a}/notes.md#why).\n')
        jobs.set_status(b, 'interview', note='call', date=DAY, root=self.root)
        self.assertEqual(text(self.folder(a, 'notes.md')), f'Same team as [Beta](../../interview/{slug_b}/form.md).\n')
        self.assertEqual(text(self.folder(b, 'notes.md')), f'See [Alpha](../../preparing/{slug_a}/notes.md#why).\n')
        jobs.set_status(a, 'interview', note='call', date=DAY, root=self.root)
        self.assertEqual(text(self.folder(a, 'notes.md')), f'Same team as [Beta](../../interview/{slug_b}/form.md).\n')
        self.assertEqual(text(self.folder(b, 'notes.md')), f'See [Alpha](../{slug_a}/notes.md#why).\n')
        self.assertEqual(jobs.check(self.root)[0], [])

    # bug 8
    def test_prepare_refuses_an_applied_ad(self):
        url = self.prepared_ad('A')
        jobs.record_applied(url, date=DAY, root=self.root)
        before = self.snapshot()
        with self.assertRaisesRegex(jobs.JobsError, 'applied'):
            jobs.prepare(url, date=DAY, root=self.root)
        self.assertEqual(self.snapshot(), before)

    def test_check_tells_a_folderless_applied_row_to_run_record_applied(self):
        t = jobs.Table(self.open_csv)
        row = t.rows[0]
        row.update(status='applied', decision='APPLIED')
        t.save()
        [msg] = [m for k, m in jobs.check(self.root)[0] if k == 'needs_folder']
        self.assertIn(f"record-applied {row['url']}", msg)
        self.assertNotIn('prepare', msg)
        jobs.record_applied(row['url'], date=DAY, root=self.root)
        self.assertTrue(self.row(row['url'])['folder'].startswith('ads/applied/'))
        self.assertEqual(jobs.check(self.root)[0], [])

    # bug 9
    def test_set_status_preparing_gives_the_folder_prepare_would(self):
        url = self.new_ad()
        self.assertTrue(jobs.set_status(url, 'preparing', note='go', date=DAY, root=self.root))
        self.assertEqual(sorted(os.listdir(self.folder(url))), ['ad.toml', 'form.md', 'progress.md'])
        self.assertEqual(jobs.read_ad_toml(self.folder(url, 'ad.toml'))['prepared'], DAY)

    # risks
    def test_a_missing_index_is_an_error(self):
        os.remove(self.open_csv)
        self.assertIn('index', {k for k, _ in jobs.check(self.root)[0]})
        shutil.rmtree(self.ads_dir)
        self.assertIn('index', {k for k, _ in jobs.check(self.root)[0]})

    def test_an_unreadable_ad_toml_blocks_writes_and_shows_in_check(self):
        url = self.prepared_ad()
        self.write(self.folder(url, 'ad.toml'), 'status = \n')
        self.assertIn('ad_toml', {k for k, _ in jobs.check(self.root)[0]})
        before = self.snapshot()
        with self.assertRaisesRegex(jobs.JobsError, 'ad.toml'):
            jobs.add({'company': 'Brightdesk', 'role': 'Again', 'url': url, 'status': 'candidate'},
                     root=self.root, date=DAY)
        with self.assertRaisesRegex(jobs.JobsError, 'ad.toml'):
            jobs.set_status(jobs.load_ads(self.root)[0]['url'], 'skipped', note='x', date=DAY, root=self.root)
        self.assertEqual(self.snapshot(), before)

    def test_a_failed_git_mv_shows_gits_message(self):
        url = self.prepared_ad()
        self.git_init()
        real = subprocess.run

        def run(cmd, *args, **kw):
            if cmd[:2] == ['git', 'mv']:
                return subprocess.CompletedProcess(cmd, 128, b'', b'fatal: index.lock exists')
            return real(cmd, *args, **kw)
        with mock.patch.object(jobs.subprocess, 'run', run), \
                self.assertRaisesRegex(jobs.JobsError, 'index.lock exists'):
            jobs.set_status(url, 'interview', note='call', date=DAY, root=self.root)
        jobs.set_status(url, 'interview', note='call', date=DAY, root=self.root)
        self.assertTrue(self.row(url)['folder'].startswith('ads/interview/'))

    def test_set_field_sets_form_url_ats_and_batch_on_a_folder_ad(self):
        url = self.prepared_ad()
        for field, value in (('form_url', ' https://example.com/apply '), ('ats', 'Ashby'), ('batch', '2026-12-14 #3')):
            self.assertTrue(jobs.set_field(url, field, value, root=self.root))
            self.assertEqual(jobs.read_ad_toml(self.folder(url, 'ad.toml'))[field], value.strip())
        with self.assertRaises(jobs.JobsError):
            jobs.set_field(self.new_ad(url='https://example.com/no-folder'), 'ats', 'Ashby', root=self.root)

    def test_a_repeated_transition_on_one_day_keeps_both_progress_lines(self):
        url = self.prepared_ad()
        for _ in range(2):
            jobs.set_status(url, 'skipped', note='Not now', date=DAY, root=self.root)
            jobs.prepare(url, date=DAY, root=self.root)
        self.assertEqual(text(self.folder(url, 'progress.md')).count(f'- {DAY} · preparing → skipped · Not now'), 2)


if __name__ == '__main__':
    unittest.main()
