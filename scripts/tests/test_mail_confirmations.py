"""Tests for scripts/mail_confirmations.py. Fixtures are fictional .eml files; writes run on a temp copy of the
fixture workspace.

Run: python3 -m unittest discover -s scripts/tests
"""
import contextlib
import datetime
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# A fictional candidate's workspace; tests copy it and never read the real workspace/.
WORKSPACE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'workspace')
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'mail')
sys.path.insert(0, SCRIPTS)
import jobs  # noqa: E402
import mail_confirmations as mc  # noqa: E402

os.environ['TZ'] = 'Europe/Berlin'  # mail dates are read in the candidate's local time (CET)
time.tzset()


def fixture(name):
    with open(os.path.join(FIXTURES, name), 'rb') as f:
        return mc.parse(f.read())


def read(path):
    with open(path, 'rb') as f:
        return f.read()


# url, fixture -> the row each exact confirmation must pick
EXACT = {
    '01-ashby-brightdesk.eml': 'https://jobs.ashbyhq.com/brightdesk/e6a1b93c-cba0-7be8-cdc8-9e9374cde6a1',
    '03-generic-loopcast.eml': 'https://jobs.ashbyhq.com/loopcast/cb482d7e-9fb3-0450-0024-23abd0b7c74e',
    '04-greenhouse-ferro.eml': 'https://job-boards.eu.greenhouse.io/ferro30/jobs/5268582675',
    '05-lever-vectorine.eml': 'https://jobs.lever.co/vectorine/8bd1effc-220c-9a5b-b42a-8607b1000bdf',
    '06-workable-stylo.eml': 'https://apply.workable.com/j/C4226C54E6',
    '07-linkedin-easyapply-paylo.eml': 'https://www.linkedin.com/jobs/view/6827307012/',
    '09-teamtailor-flagly.eml': 'https://flagly-amby.teamtailor.com/jobs/3505818-team-lead-engineering',
    '11-recruitee-coinly.eml': 'https://coinly.recruitee.com/o/p2p-nodejs-engineer-meshpoint-100-remote-worldwide-3',
    '16-html-qp-sendwellio.eml': 'https://job-boards.greenhouse.io/sendwellio/jobs/1100202',
    '17-rfc2047-subject-pod.eml': 'https://jobs.ashbyhq.com/pod/a2dde503-8407-2deb-0718-4ea239728cd5',
}
RAVENPATH = 'https://jobs.ashbyhq.com/ravenpath-ml/6ebf7505-7038-395a-a93d-48eaf62c98b1'
FERRO = EXACT['04-greenhouse-ferro.eml']
TRACEWELL = 'https://www.linkedin.com/jobs/view/2267751722/'  # rejected (gate)
# Crafted by an independent review; each one used to record a wrong ad as applied.
REVIEW = ['19-linkedin-similar-untracked.eml', '20-interest-webinar.eml', '21-corvane-untracked-role.eml',
          '22-linkedin-finish-reminder.eml', '23-rejection-not-proceed.eml', '24-talent-community.eml']
# Crafted by a second independent review; each one used to record an unsent application or a wrong row.
INCOMPLETE = ['25-incomplete-pod.eml', '26-started-linkedin-pod.eml', '27-draft-pod.eml',
              '28-one-more-step-pod.eml', '29-not-submitted-pod.eml']
REVIEW2 = INCOMPLETE + sorted(n for n in os.listdir(FIXTURES) if n.endswith('.eml') and '30' <= n[:2] <= '43')
POD = EXACT['17-rfc2047-subject-pod.eml']
SENDWELLIO = EXACT['16-html-qp-sendwellio.eml']
ELM_SENIOR = 'https://jobs.ashbyhq.com/elmslab/2fc0cdb3-2822-6356-ca18-6a95639e4560'
ELM_TECH_LEAD = 'https://jobs.ashbyhq.com/elmslab/6babbbf6-f5ed-8ca6-d3f7-e611beb51507'  # applied
HMIS4_BACKEND = 'https://jobs.smartrecruiters.com/HMIS4/114375349922850'
NEXA9 = 'https://teamtailor.rs.nexa9.com/jobs/3661956-software-engineer'  # interview
FERRO_BACKOFFICE = 'https://job-boards.eu.greenhouse.io/ferro30/jobs/7064733454'


def eml(subject, html, sender='LinkedIn <jobs-noreply@linkedin.com>'):
    return mc.parse((f'From: {sender}\nSubject: {subject}\nDate: Fri, 12 Dec 2026 10:00:00 +0000\n'
                     f'Message-ID: <{abs(hash(html))}@example.test>\nMIME-Version: 1.0\n'
                     f'Content-Type: text/html; charset="utf-8"\n\n{html}\n').encode())


class Parse(unittest.TestCase):
    def test_reads_headers_and_plain_body(self):
        m = fixture('01-ashby-brightdesk.eml')
        self.assertEqual((m.sender_name, m.sender_addr), ('Brightdesk Hiring Team', 'no-reply@ashbyhq.com'))
        self.assertEqual((m.subject, m.date, m.message_id),
                         ('Thanks for applying to Brightdesk!', '2026-12-13', '0a1b2c3d-brightdesk@ashbyhq.com'))
        self.assertIn('Senior FullStack Engineer (Belgrade) role at Brightdesk', m.body)
        self.assertNotIn('<', m.body)

    def test_html_only_quoted_printable_becomes_text(self):
        m = fixture('16-html-qp-sendwellio.eml')
        self.assertIn('We’ve received your application for Senior Software Engineer, Product/AI', m.body)
        self.assertNotIn('font-family', m.body)
        self.assertNotIn('<p>', m.body)
        self.assertIn('https://sendwell.io/careers/', m.links)

    def test_rfc2047_subject_and_base64_body(self):
        m = fixture('17-rfc2047-subject-pod.eml')
        self.assertEqual(m.subject, 'Alex, thanks for applying to Pod – Senior Software Engineer II, Agentic Apps')
        self.assertEqual(m.sender_name, 'Pod')
        self.assertIn("We've received your application", m.body)


class Classify(unittest.TestCase):
    def test_every_fixture_gets_its_kind(self):
        want = {n: mc.CONFIRMATION for n in os.listdir(FIXTURES) if n.endswith('.eml')}
        want.update({'13-rejection-nexa9.eml': mc.REJECTION, '14-interview-mingle-qz.eml': mc.INTERVIEW,
                     '15-newsletter-linkedin-alert.eml': mc.OTHER, '20-interest-webinar.eml': mc.OTHER,
                     '22-linkedin-finish-reminder.eml': mc.INCOMPLETE, '23-rejection-not-proceed.eml': mc.REJECTION,
                     '24-talent-community.eml': mc.OTHER})
        want.update({n: mc.INCOMPLETE for n in INCOMPLETE})
        got = {n: mc.classify(fixture(n)) for n in want}
        self.assertEqual(got, want)

    def test_confirmation_that_mentions_a_future_interview_stays_a_confirmation(self):
        m = mc.Mail('Acme', 'jobs@acme.com', 'Thanks for applying', '2026-12-01', 'x',
                    "We received your application. If there's a match we'll be in touch to schedule an interview. "
                    "Unfortunately, we can't reply to every applicant individually.")
        self.assertEqual(mc.classify(m), mc.CONFIRMATION)

    def test_receipt_with_a_copy_of_the_application_stays_a_confirmation(self):
        # Workable echoes the form; the cover letter in the copy must not read as an invite.
        m = mc.Mail('Acme', 'noreply@candidates.workablemail.com', 'Thanks for applying to Acme', '2026-12-09', 'x',
                    "Your application for the Lead Engineer job was submitted successfully. Here's a copy of your "
                    "application data for safekeeping. Education: PhD studies, not finished. Cover letter: "
                    "I would love to have a chat and see if we are a good fit.")
        self.assertEqual(mc.classify(m), mc.CONFIRMATION)

    def test_ambiguous_confirmation_claims_one_applied_row_per_mail(self):
        applied = {'url': 'u1', 'decision': 'APPLIED', 'reason_or_open_unknown': 'Outcome: x | Submitted by candidate 2026-11-20'}
        other = {'url': 'u2', 'decision': 'OPEN', 'reason_or_open_unknown': ''}
        old = {'url': 'u3', 'decision': 'APPLIED', 'reason_or_open_unknown': 'Applied 2026-11-10'}
        mail = mc.Mail('Tramline', 'no-reply@ashbyhq.com', 'Thanks for applying', '2026-11-21', 'x', '')
        claimed = set()
        self.assertEqual(mc._claim_applied_row(mail, [other, old, applied], claimed), applied)
        # A second mail that day may be a second application: it stays a proposal.
        self.assertIsNone(mc._claim_applied_row(mail, [other, old, applied], claimed))

    def test_rejection_phrasings(self):
        for line in ['We have decided not to proceed with your application.',
                     'We will not be proceeding with your application at this time.',
                     'We will not be moving forward with your candidacy.',
                     'We have decided to move forward with other candidates.',
                     'The position has been filled.',
                     'We have chosen to pursue other candidates whose experience is a closer match.',
                     'We have experienced significant interest for the position and have shortlisted other '
                     'candidates, that we feel best matches our requirements.',
                     "We've made the difficult decision to not progress with your application at this time."]:
            with self.subTest(line):
                m = mc.Mail('Acme', 'jobs@acme.com', 'Your application to Acme', '2026-12-01', 'x',
                            f'Thank you for applying to Acme. {line}')
                self.assertEqual(mc.classify(m), mc.REJECTION)

    def test_interest_without_an_application_is_not_a_confirmation(self):
        for subject, body in [('Thanks for your interest in our webinar', 'Thank you for your interest in Acme Live.'),
                              ('Welcome', 'Thanks for your interest in the Senior Engineer role at Acme! '
                                          'Join our talent community.')]:
            with self.subTest(subject):
                self.assertEqual(mc.classify(mc.Mail('Acme', 'a@acme.com', subject, None, 'x', body)), mc.OTHER)

    def test_unfinished_application_reminders_are_incomplete(self):
        for verb in ['Finish', 'Complete', 'Continue', 'Resume', 'You started']:
            with self.subTest(verb):
                m = mc.Mail('LinkedIn', 'jobs-noreply@linkedin.com', f'{verb} your application to Surf', None, 'x',
                            f'{verb} your application to Surf before the posting closes.')
                self.assertEqual(mc.classify(m), mc.INCOMPLETE)
        for body in ['Thank you for applying to Surf. Your application is incomplete.',
                     'Thanks for your application to Surf! It has not yet been submitted.',
                     'Your application to Surf was saved as a draft.',
                     'Thank you for starting your application to Surf.',
                     'Your application to Surf needs one more step: please complete the assessment.',
                     'We received your application details. Pick up where you left off.']:
            with self.subTest(body):
                self.assertEqual(mc.classify(mc.Mail('Surf', 'jobs@surf.co', 'Your application', None, 'x', body)),
                                 mc.INCOMPLETE)

    def test_saved_seat_without_an_application_is_not_incomplete(self):
        self.assertEqual(mc.classify(fixture('20-interest-webinar.eml')), mc.OTHER)

    def test_serbian_confirmations(self):
        for subject, body in [('Hvala na prijavi', 'Poštovani, javićemo vam se.'),
                              ('Prijava', 'Vašu prijavu smo primili.'),
                              ('Prijava za posao', 'Vaša prijava je primljena.')]:
            with self.subTest(subject):
                self.assertEqual(mc.classify(mc.Mail('Acme', 'posao@acme.rs', subject, None, 'x', body)),
                                 mc.CONFIRMATION)


class Match(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ads = jobs.load_ads(WORKSPACE)

    def test_exact_matches(self):
        for name, url in EXACT.items():
            with self.subTest(name):
                m = mc.match(fixture(name), self.ads)
                self.assertEqual(m.verdict, 'exact', m.why)
                self.assertEqual([r['url'] for r in m.rows], [url])

    def test_company_with_two_ads_and_no_role_is_ambiguous(self):
        m = mc.match(fixture('12-two-ads-voxmetric.eml'), self.ads)
        self.assertEqual(m.verdict, 'ambiguous')
        self.assertEqual({r['role'] for r in m.rows}, {'Software Engineer, Belgrade', 'Growth Engineer'})

    def test_role_named_word_for_word_picks_its_row(self):
        # 'Senior Software Engineer, Backend' vs '... - Web Platform & Extensibility': the mail names the first.
        m = mc.match(fixture('08-smartrecruiters-hmis4.eml'), self.ads)
        self.assertEqual((m.verdict, [r['url'] for r in m.rows]), ('exact', [HMIS4_BACKEND]), m.why)

    def test_role_with_fewer_words_than_every_row_is_ambiguous(self):
        m = mc.Mail('HMIS4', 'no-reply@smartrecruiters.com', 'Your application to HMIS4', '2026-12-12', 'x',
                    'Thank you for your application for the position of Senior Software Engineer.')
        self.assertEqual(mc.match(m, self.ads).verdict, 'ambiguous')

    def test_role_named_in_the_mail_must_match_the_row_both_ways(self):
        # ELM'S LAB: 'Tech Lead (Node&React) - Serbia' (applied) and 'Senior Software Engineer (Node&React)' (open).
        for name in ['30-elm-techlead.eml', '31-elm-techlead-short.eml']:
            with self.subTest(name):
                m = mc.match(fixture(name), self.ads)
                self.assertEqual((m.verdict, [r['url'] for r in m.rows]), ('exact', [ELM_TECH_LEAD]), m.why)
        for name in ['32-swl-other-role-blurb.eml', '33-swl-techlead.eml', '34-swl-engmgr.eml']:
            with self.subTest(name):
                m = mc.match(fixture(name), self.ads)
                self.assertEqual(m.verdict, 'ambiguous', m.why)

    def test_role_words_without_a_readable_role_are_ambiguous(self):
        for body in ['Thanks for applying to Pod! Tech Lead, Data Pipelines: we will be in touch.',
                     'Thanks for applying to Pod! Our engineering manager will review your profile.']:
            with self.subTest(body):
                m = mc.Mail('Pod', 'no-reply@ashbyhq.com', 'Thanks for applying to Pod', '2026-12-01', 'x', body)
                self.assertEqual(mc.match(m, self.ads).verdict, 'ambiguous')
        for name in ['36-agency-hays.eml', '38-serbian-nexa9.eml', '39-digest-linkedin.eml', '43-digest-ashby.eml']:
            with self.subTest(name):
                self.assertNotEqual(mc.match(fixture(name), self.ads).verdict, 'exact')

    def test_company_with_only_ruled_out_rows_is_never_exact(self):
        m = mc.match(fixture('10-personio-terrava.eml'), self.ads)
        self.assertEqual(m.verdict, 'ambiguous')
        self.assertTrue(all(r['decision'] == 'DO NOT APPLY' for r in m.rows))

    def test_untracked_company_is_none(self):
        self.assertEqual(mc.match(fixture('18-untracked-company.eml'), self.ads).verdict, 'none')

    def test_recruiter_alias_in_sender_name(self):
        m = mc.match(fixture('14-interview-mingle-qz.eml'), self.ads)
        self.assertEqual((m.verdict, m.rows[0]['company']), ('exact', 'Mingle (via QZ)'))

    def test_aliases_start_with_the_parent_company(self):
        for name in ('Coinly (Meshpoint)', 'Bridge To DATA (recruiter)', 'Mingle (via QZ)', 'wisecat.io',
                     'Keystone Global Partners (KGP Group) for unnamed AI recruitment platform'):
            with self.subTest(name):
                self.assertEqual(mc._aliases(name)[0], jobs.parent_name(name))

    def test_ats_name_is_not_a_company(self):
        m = mc.Mail('Ashby', 'no-reply@ashbyhq.com', 'Thank you for applying', '2026-12-01', 'x',
                    'Your application was received.\n\nPowered by Ashby · LinkedIn · Greenhouse')
        self.assertEqual(mc.match(m, self.ads).verdict, 'none')

    def test_single_row_with_a_different_named_role_is_ambiguous(self):
        m = mc.Mail('Pod', 'no-reply@ashbyhq.com', 'Thanks for applying to Pod', '2026-12-01', 'x',
                    'We received your application for Staff Data Platform Engineer.')
        self.assertEqual(mc.match(m, self.ads).verdict, 'ambiguous')

    def test_similar_jobs_link_is_not_the_ad(self):
        m = mc.match(fixture('19-linkedin-similar-untracked.eml'), self.ads)
        self.assertEqual((m.verdict, m.rows), ('none', []))

    def test_similar_jobs_link_to_an_open_row_is_ignored(self):
        m = eml('Your application was sent to Zorblax',
                '<h2>Your application was sent to Zorblax</h2><p>Platform Engineer, Zorblax</p>'
                f'<h3>Jobs similar to Platform Engineer at Zorblax</h3><a href="{FERRO}?ref=x">Software Engineer</a>')
        self.assertNotIn(FERRO, [r['url'] for r in mc.match(m, self.ads).rows])

    def test_ad_id_inside_a_longer_number_is_not_a_match(self):
        flagly = EXACT['09-teamtailor-flagly.eml']  # id 3505818
        m = eml('Your application was sent to Zorblax', '<p>Your application was sent to Zorblax.</p>'
                '<a href="https://zorblax.example/track?ref=1350581820">View</a>', sender='Zorblax <hi@zorblax.example>')
        self.assertNotIn(flagly, [r['url'] for r in mc.match(m, self.ads).rows])

    def test_ids_of_two_tracked_ads_are_not_an_id_match(self):
        m = eml('Your application was sent', f'<p>Your application was sent.</p><a href="{FERRO}">Ferro</a>'
                f'<a href="{EXACT["17-rfc2047-subject-pod.eml"]}">Pod</a>', sender='Jobs <hi@board.example>')
        self.assertNotEqual(mc.match(m, self.ads).why, 'ad URL in the mail')
        self.assertNotEqual(mc.match(m, self.ads).verdict, 'exact')

    def test_ruled_out_row_by_id_is_never_exact(self):
        m = eml('Your application was sent to Tracewell',
                f'<p>Your application was sent to Tracewell</p><a href="{TRACEWELL}?trackingId=x">View job</a>')
        self.assertNotEqual(mc.match(m, self.ads).verdict, 'exact')

    def test_untracked_role_at_tracked_company_is_ambiguous(self):
        # Generic words (senior, software, engineer) must not tie 'Perchix Pro' to 'QUAY'.
        m = mc.match(fixture('21-corvane-untracked-role.eml'), self.ads)
        self.assertEqual(m.verdict, 'ambiguous', m.why)


class TempRepo(unittest.TestCase):
    """A temp copy of pipeline/ and log.md. The fixture's target rows start OPEN; Ravenpath stays applied."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='mail-test-')
        shutil.copytree(os.path.join(WORKSPACE, 'pipeline'), os.path.join(self.root, 'pipeline'),
                        ignore=shutil.ignore_patterns('board.html', 'to-apply.md'))
        shutil.copy(os.path.join(WORKSPACE, 'log.md'), os.path.join(self.root, 'log.md'))
        self.status_log = os.path.join(self.root, 'pipeline', 'status-log.tsv')
        with open(self.status_log, 'w', encoding='utf-8') as f:
            f.write('\t'.join(jobs.STATUS_LOG_COLUMNS) + '\n')
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for url in EXACT.values():
                jobs.set_status(url, 'candidate', date='2026-12-01', root=self.root)
            jobs.set_status(RAVENPATH, 'applied', date='2026-12-01', root=self.root)
        for name, url in EXACT.items():
            mailed = datetime.date.fromisoformat(fixture(name).date)
            self.prepare(url, prepared=(mailed - datetime.timedelta(days=1)).isoformat())
        with open(self.status_log, 'w', encoding='utf-8') as f:
            f.write('\t'.join(jobs.STATUS_LOG_COLUMNS) + '\n')

    def prepare(self, url, status='preparing', prepared='2026-12-11'):
        """Give the ad a folder (jobs.py prepare, as apply-batch does before a submit) whose ad.toml says
        prepared = <prepared>, then the status <status>. prepared=None leaves the date empty. An applied ad
        goes back to candidate first, since prepare refuses it."""
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            if self.row(url)['decision'] == 'APPLIED':
                jobs.set_status(url, 'candidate', date='2026-12-01', root=self.root)
            jobs.prepare(url, date='2026-12-01', root=self.root)
            if status != 'preparing':
                jobs.set_status(url, status, date='2026-12-01', root=self.root)
        path = os.path.join(self.root, 'pipeline', self.row(url)['folder'], 'ad.toml')
        data = jobs.read_ad_toml(path)
        data['prepared'] = prepared or ''
        with open(path, 'w', encoding='utf-8') as f:
            f.write(jobs.ad_toml_text(data))

    def drop_folder(self, url):
        """Make the ad folderless again, as if it was never prepared."""
        row = self.row(url)
        shutil.rmtree(os.path.join(self.root, 'pipeline', row['folder']))
        table = jobs.Table(os.path.join(self.root, 'pipeline', 'ads', 'open.csv'))
        table.append({**{c: row[c] for c in jobs.AD_COLUMNS}, 'status': 'candidate', 'decision': 'OPEN'})
        table.save()

    def ads(self):
        """Every byte under pipeline/ads/, to show that nothing was written."""
        top = os.path.join(self.root, 'pipeline', 'ads')
        return sorted((os.path.relpath(os.path.join(d, n), top), read(os.path.join(d, n)))
                      for d, _, names in os.walk(top) for n in names)

    def tearDown(self):
        shutil.rmtree(self.root)

    def row(self, url):
        return next(r for r in jobs.load_ads(self.root) if jobs.normalize_url(r['url']) == jobs.normalize_url(url))

    def run_dir(self, dry_run=False, names=None):
        mails = [mc.parse(raw) for raw in mc.read_eml_dir(FIXTURES)] if names is None else [fixture(n) for n in names]
        with contextlib.redirect_stderr(io.StringIO()):
            return mc.process(mails, self.root, dry_run)


class Process(TempRepo):
    def test_records_exact_confirmations_once(self):
        out = self.run_dir()
        groups = {}
        for o in out:
            groups.setdefault(o.group, []).append(o)
        self.assertEqual({o.mail.message_id: o.match.rows[0]['url'] for o in groups['recorded']},
                         {fixture(n).message_id: url for n, url in EXACT.items()})
        # 30/31 name ELM'S LAB's applied Tech Lead row; 35 comes after 16 recorded Sendwell.io.
        self.assertEqual({o.mail.message_id: o.match.rows[0]['url'] for o in groups['already']},
                         {fixture('02-ashby-ravenpath.eml').message_id: RAVENPATH,
                          '30-elm-techlead@example.test': ELM_TECH_LEAD,
                          '31-elm-techlead-short@example.test': ELM_TECH_LEAD,
                          '35-swl-no-role@example.test': SENDWELLIO})
        self.assertEqual(len(groups['proposal']), 17)
        self.assertEqual(len(groups['incomplete']), 6)
        self.assertEqual([o.match.rows[0]['url'] for o in groups['rejected']], [NEXA9])
        self.assertEqual(len(groups['rejection']), 1)
        self.assertEqual(len(groups['interview']), 1)
        self.assertEqual(len(groups['ignored']), 3)

        ferro = self.row(EXACT['04-greenhouse-ferro.eml'])
        self.assertEqual((ferro['status'], ferro['decision'], ferro['last_checked']), ('applied', 'APPLIED', '2026-12-10'))
        self.assertTrue(ferro['reason_or_open_unknown'].startswith('Submitted by candidate 2026-12-10 | '))
        log = read(self.status_log).decode().splitlines()[1:]
        self.assertEqual(len(log), len(EXACT) + 1)
        self.assertIn('\temail:greenhouse.5268582675.ferro@greenhouse.io\t', '\n'.join(log))

        snapshot = self.ads(), read(self.status_log), read(os.path.join(self.root, 'log.md'))
        again = self.run_dir()
        self.assertEqual([o for o in again if o.group == 'recorded'], [])
        self.assertEqual(len([o for o in again if o.group == 'already']), len(EXACT) + 4)
        self.assertEqual(len([o for o in again if o.group == 'already-rejected']), 1)
        self.assertEqual((self.ads(), read(self.status_log), read(os.path.join(self.root, 'log.md'))), snapshot)

    def test_review_mails_write_nothing(self):
        before = self.ads(), read(self.status_log), read(os.path.join(self.root, 'log.md'))
        out = {o.mail.subject: o.group for o in self.run_dir(names=REVIEW)}
        self.assertEqual(out, {
            'Alex, your application was sent to Zorblax': 'proposal',
            'Thanks for your interest in our Journeys webinar': 'ignored',
            'Thank you for applying to Corvane': 'proposal',
            'Alex, finish your application to Surf': 'incomplete',
            'Your application to Ferro': 'rejection',
            'Welcome to the Ledgerly talent community': 'ignored',
        })
        self.assertEqual((self.ads(), read(self.status_log), read(os.path.join(self.root, 'log.md'))), before)

    def test_exact_match_needs_an_ad_being_prepared(self):
        for case, setup, why in [('no folder', lambda: self.drop_folder(FERRO), 'has no folder'),
                                 ('candidate', lambda: self.prepare(FERRO, status='candidate'), 'not preparing')]:
            with self.subTest(case):
                setup()
                before = self.ads()
                [o] = self.run_dir(names=['04-greenhouse-ferro.eml'])
                self.assertEqual((o.group, o.match.verdict), ('proposal', 'exact'), o.match.why)
                self.assertIn(why, o.match.why)
                self.assertEqual(self.ads(), before)
                self.assertIn(f'record-applied {FERRO}', mc.render([o], self.root))

    def test_second_review_mails_write_nothing(self):
        # Every ad they could hit is being prepared, its folder made a day or two before the mails.
        self.prepare(POD, prepared='2026-12-12')
        self.prepare(SENDWELLIO, prepared='2026-12-11')
        self.prepare(ELM_SENIOR, prepared='2026-12-11')
        before = self.ads(), read(self.status_log), read(os.path.join(self.root, 'log.md'))
        names = [n for n in REVIEW2 if n != '35-swl-no-role.eml']  # a plain confirmation; see the next test
        out = {o.mail.message_id.split('@')[0]: o.group for o in self.run_dir(names=names)}
        self.assertEqual(out, {
            '25-incomplete-pod': 'incomplete', '26-started-linkedin-pod': 'incomplete', '27-draft-pod': 'incomplete',
            '28-one-more-step-pod': 'incomplete', '29-not-submitted-pod': 'incomplete',
            '30-elm-techlead': 'already', '31-elm-techlead-short': 'already',
            '32-swl-other-role-blurb': 'proposal', '33-swl-techlead': 'proposal', '34-swl-engmgr': 'proposal',
            '36-agency-hays': 'proposal', '37-forwarded-swl': 'proposal', '38-serbian-nexa9': 'proposal',
            '39-digest-linkedin': 'proposal', '40-podly': 'proposal', '41-pod-word-in-body': 'proposal',
            '42-agency-jobgether-pod': 'proposal', '43-digest-ashby': 'proposal',
        })
        self.assertEqual((self.ads(), read(self.status_log), read(os.path.join(self.root, 'log.md'))), before)

    def test_confirmation_naming_no_role_against_a_stale_folder_writes_nothing(self):
        # Sendwell.io's folder was prepared 2026-11-19 (setUp); the mail is dated 2026-12-12.
        before = self.ads()
        [o] = self.run_dir(names=['35-swl-no-role.eml'])
        self.assertEqual((o.group, o.match.verdict), ('proposal', 'exact'), o.match.why)
        self.assertIn('more than 7 days', o.match.why)
        self.assertEqual(self.ads(), before)

    def test_incomplete_mails_get_their_own_report_group(self):
        self.prepare(POD, prepared='2026-12-12')
        out = self.run_dir(names=INCOMPLETE)
        report = mc.render(out, self.root)
        self.assertIn('Unfinished applications (5)', report)
        self.assertNotIn('Proposals', report)

    def test_stale_or_undated_prepared_folder_is_a_proposal(self):
        # The Ferro mail is dated 2026-12-10.
        for prepared, why in [('2026-11-20', 'more than 7 days'), ('2026-12-02', 'more than 7 days'),
                              ('2026-12-11', 'before the ad was prepared'), (None, 'no prepared date'),
                              ('soon', 'no prepared date')]:
            with self.subTest(prepared):
                self.prepare(FERRO, prepared=prepared)
                before = self.ads()
                [o] = self.run_dir(names=['04-greenhouse-ferro.eml'])
                self.assertEqual((o.group, o.match.verdict), ('proposal', 'exact'), o.match.why)
                self.assertIn(why, o.match.why)
                self.assertEqual(self.ads(), before)

    def test_prepared_up_to_7_days_before_the_mail_records(self):
        for prepared in ['2026-12-03', '2026-12-10']:
            with self.subTest(prepared):
                self.prepare(FERRO, prepared=prepared)
                [o] = self.run_dir(names=['04-greenhouse-ferro.eml'], dry_run=True)
                self.assertEqual(o.group, 'would-record', o.match.why)

    def test_forwarded_and_agency_mails_are_proposals(self):
        self.prepare(SENDWELLIO, prepared='2026-12-11')
        self.prepare(POD, prepared='2026-12-12')
        for name, why in [('37-forwarded-swl.eml', 'forwarded'), ('42-agency-jobgether-pod.eml', 'agency')]:
            with self.subTest(name):
                [o] = self.run_dir(names=[name], dry_run=True)
                self.assertEqual(o.group, 'proposal', o.match.why)
                self.assertIn(why, o.match.why)
        on_behalf = mc.Mail('Talent Partners', 'jobs@talentpartners.example', 'Thanks for applying', '2026-12-12',
                            'x', 'Thank you for applying to Sendwell.io, our client. We received your application '
                                 'for Senior Software Engineer, Product/AI.')
        with contextlib.redirect_stderr(io.StringIO()):
            [o] = mc.process([on_behalf], self.root, dry_run=True)
        self.assertEqual(o.group, 'proposal', o.match.why)
        self.assertIn('agency', o.match.why)

    def test_exact_match_on_a_ruled_out_row_is_a_proposal(self):
        with contextlib.redirect_stdout(io.StringIO()):
            jobs.set_status(FERRO, 'skipped', note='test', date='2026-12-01', root=self.root)
        before = self.ads()
        [o] = self.run_dir(names=['04-greenhouse-ferro.eml'])
        self.assertEqual(o.group, 'proposal')
        self.assertEqual(self.ads(), before)

    def test_interview_invites_are_never_applied(self):
        mingle = 'https://jobs.ashbyhq.com/qz-hq/81c13773-768f-6a8b-f31c-fe3f2bde316b'
        before = self.row(mingle)['status']
        [o] = self.run_dir(names=['14-interview-mingle-qz.eml'])
        self.assertEqual(o.group, 'interview')
        self.assertEqual(self.row(mingle)['status'], before)

    def test_dry_run_writes_nothing(self):
        before = self.ads(), read(self.status_log)
        out = self.run_dir(dry_run=True)
        self.assertEqual(len([o for o in out if o.group == 'would-record']), len(EXACT))
        self.assertEqual(len([o for o in out if o.group == 'would-reject']), 1)
        self.assertEqual((self.ads(), read(self.status_log)), before)


class Rejections(TempRepo):
    """Nexa9's row is at interview; 13-rejection-nexa9 names its role and comes from its own ATS mail."""

    def snapshot(self):
        return self.ads(), read(self.status_log), read(os.path.join(self.root, 'log.md'))

    def nexa9_rejection(self, subject='Your application for Software Engineer', date='2026-12-11', sender='Nexa9 Recruitment',
                        addr='no-reply@mail.teamtailor.com', body=''):
        return mc.Mail(sender, addr, subject, date, f'rej-{date}-{abs(hash(body))}@example.test',
                       body + 'Thank you for taking the time to interview with us for the Software Engineer position. '
                              'Unfortunately, after careful consideration, we have decided not to move forward.')

    def process(self, mails, dry_run=False):
        with contextlib.redirect_stderr(io.StringIO()):
            return mc.process(mails, self.root, dry_run)

    def test_clear_rejection_of_an_applied_row_is_recorded_once(self):
        [o] = self.run_dir(names=['13-rejection-nexa9.eml'])
        self.assertEqual((o.group, o.match.verdict), ('rejected', 'exact'), o.match.why)
        row = self.row(NEXA9)
        self.assertEqual((row['status'], row['decision'], row['last_checked']),
                         ('rejected (company)', 'APPLIED', '2026-12-11'))
        self.assertTrue(row['reason_or_open_unknown'].startswith('Rejection email 2026-12-11 | Outcome: interview'))
        [line] = read(self.status_log).decode().splitlines()[1:]
        self.assertIn('	interview	rejected (company)	email:tt-3661956-nexa9-rej@teamtailor.com	', line)
        self.assertIn('Rejections recorded (1)', mc.render([o], self.root))

        before = self.snapshot()
        [again] = self.run_dir(names=['13-rejection-nexa9.eml'])
        self.assertEqual(again.group, 'already-rejected')
        self.assertEqual(self.snapshot(), before)

    def test_rejection_of_a_no_response_row_is_recorded(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            jobs.set_status(NEXA9, 'no-response', date='2026-12-05', root=self.root)
        [o] = self.run_dir(names=['13-rejection-nexa9.eml'])
        self.assertEqual((o.group, o.match.verdict), ('rejected', 'exact'), o.match.why)
        self.assertEqual(self.row(NEXA9)['status'], 'rejected (company)')

    def test_interview_invite_for_a_no_response_row_proposes_interview(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            jobs.set_status(NEXA9, 'no-response', date='2026-12-05', root=self.root)
        mail = mc.Mail('Nexa9 Recruitment', 'no-reply@mail.teamtailor.com', 'Interview for Software Engineer',
                       '2026-12-11', 'invite-nexa9@example.test',
                       "We'd love to invite you to a technical interview for the Software Engineer position.")
        [o] = self.process([mail])
        self.assertEqual((o.group, o.match.verdict), ('interview', 'exact'), o.match.why)
        self.assertIn(f'set-status {NEXA9} interview', mc.render([o], self.root))

    def test_rejection_of_an_open_row_is_a_proposal(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            jobs.set_status(NEXA9, 'candidate', date='2026-12-01', root=self.root)
        before = self.snapshot()
        [o] = self.run_dir(names=['13-rejection-nexa9.eml'])
        self.assertEqual((o.group, o.match.verdict), ('rejection', 'exact'))
        self.assertIn('the row is candidate', o.match.why)
        self.assertIn(f"set-status {NEXA9} 'rejected (company)'", mc.render([o], self.root))
        self.assertEqual(self.snapshot(), before)

    def test_ambiguous_rejection_is_a_proposal(self):
        # 23 names Ferro and no role; both Ferro rows are applied.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for url in (FERRO, FERRO_BACKOFFICE):
                jobs.set_status(url, 'applied', date='2026-12-01', root=self.root)
        before = self.snapshot()
        [o] = self.run_dir(names=['23-rejection-not-proceed.eml'])
        self.assertEqual((o.group, o.match.verdict), ('rejection', 'ambiguous'))
        self.assertEqual(self.snapshot(), before)

    def test_forwarded_agency_or_stale_rejection_is_a_proposal(self):
        before = self.snapshot()
        for mail, why in [
                (self.nexa9_rejection(subject='Fwd: news from Nexa9', sender='Alex', addr='me@gmail.com',
                                      body='---------- Forwarded message ---------\n'), 'forwarded'),
                (self.nexa9_rejection(subject='Your application to Nexa9', sender='Talent Partners',
                                      addr='jobs@talentpartners.example', body='We write on behalf of our client. '),
                 'agency'),
                (self.nexa9_rejection(date='2026-11-01'), 'older than the application')]:
            with self.subTest(why):
                [o] = self.process([mail])
                self.assertEqual((o.group, o.match.verdict), ('rejection', 'exact'), o.match.why)
                self.assertIn(why, o.match.why)
        self.assertEqual(self.snapshot(), before)

    def test_rejection_of_rows_all_already_rejected_needs_nothing(self):
        # The mail names no role, so the match is ambiguous; every Ferro row is already rejected.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for url in (FERRO, FERRO_BACKOFFICE):
                jobs.set_status(url, 'rejected (company)', date='2026-12-01', root=self.root)
        before = self.snapshot()
        [o] = self.run_dir(names=['23-rejection-not-proceed.eml'])
        self.assertEqual((o.group, o.match.verdict), ('already-rejected', 'ambiguous'))
        self.assertEqual(self.snapshot(), before)

    def test_dry_run_rejection_writes_nothing(self):
        before = self.snapshot()
        [o] = self.run_dir(names=['13-rejection-nexa9.eml'], dry_run=True)
        self.assertEqual(o.group, 'would-reject')
        report = mc.render([o], self.root)
        self.assertIn('Would record rejections (dry run) (1)', report)
        self.assertIn(f"set-status {NEXA9} 'rejected (company)' --note 'Rejection email 2026-12-11'", report)
        self.assertEqual(self.snapshot(), before)


class Cli(TempRepo):
    def test_eml_dir_report(self):
        res = subprocess.run([sys.executable, os.path.join(SCRIPTS, 'mail_confirmations.py'),
                              '--eml-dir', FIXTURES, '--root', self.root], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(f'Recorded ({len(EXACT)})', res.stdout)
        self.assertIn('Already applied (4)', res.stdout)
        self.assertIn('Unfinished applications (6)', res.stdout)
        self.assertIn('Rejections recorded (1)', res.stdout)
        self.assertIn('Ignored: 3 mails not about an application', res.stdout)

    def test_since_filters_eml_dir(self):
        res = subprocess.run([sys.executable, os.path.join(SCRIPTS, 'mail_confirmations.py'), '--dry-run',
                              '--eml-dir', FIXTURES, '--root', self.root, '--since', '2026-12-14'],
                             capture_output=True, text=True)
        self.assertIn('· 2 mails ·', res.stdout)


def fake_security(password=None):
    def run(args, **kw):
        if password is None:
            return subprocess.CompletedProcess(args, 44, '', 'The specified item could not be found in the keychain.')
        out = password + '\n' if '-w' in args else 'keychain: "login.keychain-db"\n    "acct"<blob>="me@example.com"\n'
        return subprocess.CompletedProcess(args, 0, out, '')
    return run


class Credentials(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        shutil.copytree(os.path.join(WORKSPACE, 'pipeline'), os.path.join(self.root, 'pipeline'))
        shutil.copy(os.path.join(WORKSPACE, 'config.toml'), self.root)

    def use_store(self, store, user=''):
        with open(os.path.join(self.root, 'config.toml'), 'a', encoding='utf-8') as f:
            f.write(f'\n[mail]\nstore = "{store}"\nuser = "{user}"\n')

    def run_main(self, argv=()):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = mc.main(['--root', self.root, *argv])
        return code, err.getvalue()

    def test_missing_keychain_item_explains_setup(self):
        with mock.patch.object(mc.subprocess, 'run', fake_security(None)):
            code, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn('security add-generic-password -U -s job-hunt-gmail -a <gmail address> -w', err)
        self.assertIn('scripts/setup.py --only mail', err)

    def test_keychain_is_the_default_store(self):
        with mock.patch.object(mc.subprocess, 'run', fake_security('pw')), \
                mock.patch.dict(os.environ, {mc.USER_ENV: ''}):
            self.assertEqual(mc.credentials(self.root), ('me@example.com', 'pw'))

    def test_keychain_looks_up_the_configured_account(self):
        self.use_store('keychain', 'me@example.com')
        calls = []

        def run(args, **kw):
            calls.append(args)
            return fake_security('pw')(args, **kw)
        with mock.patch.object(mc.subprocess, 'run', run), mock.patch.dict(os.environ, {mc.USER_ENV: ''}):
            self.assertEqual(mc.credentials(self.root), ('me@example.com', 'pw'))
        find = ['security', 'find-generic-password', '-s', 'job-hunt-gmail', '-a', 'me@example.com']
        self.assertEqual(calls, [find, find + ['-w']])

    def test_env_store_reads_the_password_variable(self):
        self.use_store('env', 'me@example.com')
        with mock.patch.dict(os.environ, {mc.PASSWORD_ENV: 'pw', mc.USER_ENV: ''}):
            self.assertEqual(mc.credentials(self.root), ('me@example.com', 'pw'))
        with mock.patch.dict(os.environ, {mc.PASSWORD_ENV: '', mc.USER_ENV: ''}):
            with self.assertRaisesRegex(mc.MailError, 'JOB_HUNT_GMAIL_PASSWORD'):
                mc.credentials(self.root)

    def test_secret_tool_store_looks_up_the_account(self):
        self.use_store('secret-tool', 'me@example.com')
        calls = []

        def run(args, **kw):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, 'pw\n', '')
        with mock.patch.object(mc.subprocess, 'run', run), mock.patch.dict(os.environ, {mc.USER_ENV: ''}):
            self.assertEqual(mc.credentials(self.root), ('me@example.com', 'pw'))
        self.assertEqual(calls, [['secret-tool', 'lookup', 'service', 'job-hunt-gmail', 'account', 'me@example.com']])

    def test_unknown_store_is_refused(self):
        self.use_store('notes-app')
        with self.assertRaisesRegex(mc.MailError, 'unknown \\[mail\\] store'):
            mc.credentials(self.root)

    def test_password_never_printed_on_login_failure(self):
        class FailingIMAP:
            def __init__(self, *a, **kw):
                pass

            def login(self, user, password):
                raise mc.imaplib.IMAP4.error(b'[AUTHENTICATIONFAILED] Invalid credentials (Failure)')

            def logout(self):
                pass

        with mock.patch.object(mc.subprocess, 'run', fake_security('hunter2-app-password')), \
                mock.patch.object(mc.imaplib, 'IMAP4_SSL', FailingIMAP), \
                mock.patch.dict(os.environ, {mc.USER_ENV: ''}):
            code, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn('me@example.com', err)
        self.assertNotIn('hunter2', err)

if __name__ == '__main__':
    unittest.main()
