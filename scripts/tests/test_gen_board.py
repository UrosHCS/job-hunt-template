import csv
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gen_board  # noqa: E402
import jobs  # noqa: E402

AD_COLUMNS = 'company,role,url,status,decision,lane,reason_or_open_unknown,last_checked,set,folder'.split(',')
ADS = [
    ('Acme', '<script>alert(1)</script>', 'https://acme.test/1', 'candidate', 'OPEN', 'A', '', '2026-01-02', '', ''),
    ('Acme', 'Backend', 'https://acme.test/2', 'applied', 'APPLIED', 'B', 'x " y', '2026-01-03', 'B', 'a b'),
    ('Beta', 'Platform', 'javascript:alert(1)', 'needs-decision', 'OPEN', '', '', '2026-01-02', '', ''),
    ('Beta', 'Staff', 'https://beta.test/2', 'interview', 'APPLIED', '', '', '2026-01-02', '', ''),
    ('Gamma', 'Senior', 'https://g.test/1', 'rejected (company)', 'APPLIED', 'C', '', '2026-01-02', '', ''),
    ('Gamma', 'Junior', 'https://g.test/2', 'rejected (gate)', 'DO NOT APPLY', '', 'level', '2026-01-02', '', ''),
    ('Gamma', 'Intern', 'https://g.test/3', 'skipped', 'DO NOT APPLY', '', 'scope', '2026-01-02', '', ''),
]


class Board(HTMLParser):
    """Collects what the page shows: card count per board section, links, script tags."""
    VOID = {'meta', 'input', 'br'}

    def __init__(self):
        super().__init__()
        self.stack, self.cards, self.hrefs, self.scripts, self.text = [], {}, [], 0, []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a':
            self.hrefs.append(attrs['href'])
        if tag == 'script':
            self.scripts += 1
        if 'item' in attrs.get('class', '').split():
            section = next(g for g in self.stack if g)
            self.cards[section] = self.cards.get(section, 0) + 1
        if tag not in self.VOID:
            top = attrs.get('data-group', '')
            self.stack.append(top if '-' not in top else '')

    def handle_endtag(self, tag):
        self.stack.pop()

    def handle_data(self, data):
        self.text.append(data)


class RenderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pipeline = self.root / 'pipeline'
        self.pipeline.mkdir()
        ads = self.pipeline / 'ads'
        (ads / 'declined').mkdir(parents=True)
        files = {'OPEN': ads / 'open.csv', 'DO NOT APPLY': ads / 'declined' / '2026-01.csv'}
        for path in files.values():
            path.write_text(','.join(jobs.AD_COLUMNS) + '\n', encoding='utf-8')
        for values in ADS:
            row = dict(zip(AD_COLUMNS, values))
            if row['decision'] == 'APPLIED':
                folder = ads / jobs.STATUS_DIR[row['status']] / (row['folder'] or row['url'].rsplit('/', 1)[-1])
                folder.mkdir(parents=True)
                (folder / 'ad.toml').write_text(jobs.ad_toml_text(row), encoding='utf-8')
                continue
            with files[row['decision']].open('a', newline='', encoding='utf-8') as f:
                csv.writer(f, lineterminator='\n').writerow([row.get(c, '') for c in jobs.AD_COLUMNS])
        (self.pipeline / 'companies.csv').write_text(
            'company,careers_url\nacme,https://acme.test/careers\n', encoding='utf-8')

    def render(self):
        gen_board.render(str(self.root))
        html = (self.pipeline / 'board.html').read_text(encoding='utf-8')
        board = Board()
        board.feed(html)
        return html, board

    def test_cards_land_in_their_columns(self):
        _, board = self.render()
        self.assertEqual(board.cards, {'open': 2, 'applied': 1, 'interview': 1, 'rejected': 1, 'dna': 2})

    def test_header_counts_per_decision(self):
        _, board = self.render()
        text = ''.join(board.text)
        self.assertIn('OPEN 2APPLIED 3DO NOT APPLY 2ads 7', text)

    def test_data_is_escaped(self):
        html, board = self.render()
        self.assertNotIn('<script>alert', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)
        self.assertEqual(board.scripts, 1)

    def test_links(self):
        _, board = self.render()
        self.assertIn('https://acme.test/1', board.hrefs)
        self.assertIn('https://acme.test/careers', board.hrefs)
        self.assertIn('ads/applied/a%20b/', board.hrefs)
        self.assertFalse([h for h in board.hrefs if h.startswith('javascript:')])

    def test_open_row_shows_company_set_lock(self):
        html, _ = self.render()
        self.assertIn('Set B only', html)

    def test_missing_and_empty_status_log(self):
        log = self.pipeline / 'status-log.tsv'
        self.assertIn('No status changes logged yet', self.render()[0])
        for content in ('', 'date\turl\tcompany\trole\tfrom\tto\tsource\tnote\n'):
            log.write_text(content, encoding='utf-8')
            self.assertIn('No status changes logged yet', self.render()[0])

    def test_activity_shows_newest_thirty(self):
        lines = ['date\turl\tcompany\trole\tfrom\tto\tsource\tnote']
        lines += [f'2026-01-01\thttps://a.test\tAcme\tr\t\tcandidate\tcli\tnote-{i:02d}' for i in range(35)]
        lines.append('2025-12-01\thttps://a.test\tAcme\tr\t\tcandidate\tbackfill\tnote-old')
        (self.pipeline / 'status-log.tsv').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        html, _ = self.render()
        self.assertLess(html.index('note-34'), html.index('note-05'))
        self.assertNotIn('note-04', html)
        self.assertNotIn('note-old', html)


class FreshnessTest(unittest.TestCase):
    def ad(self, company, posted_at, lane='A', status='candidate', decision='OPEN'):
        return dict(zip(AD_COLUMNS + ['posted_at'],
                        (company, 'Engineer', f'https://{company}.test/1', status, decision, lane, '', '2026-01-01',
                         '', '', posted_at)))

    def test_open_cards_sort_newest_first_within_a_lane_and_fresh_ones_are_marked(self):
        ads = [self.ad('Old', '2026-01-01'), self.ad('None', ''), self.ad('New', '2026-03-08'),
               self.ad('LaneB', '2026-03-09', lane='B'), self.ad('Applied', '2026-03-09', 'A', 'applied', 'APPLIED')]
        html = gen_board.build_html(ads, [], [], '2026-03-10', fresh_days=7)
        names = ['New', 'Old', 'None', 'LaneB']
        self.assertEqual(sorted(names, key=lambda n: html.index(f'>{n}<')), names)
        self.assertIn('fresh · 2 d</span>', html)
        self.assertIn('>68 d</span>', html)
        self.assertEqual(html.count('class="badge fresh"'), 2)


if __name__ == '__main__':
    unittest.main()
