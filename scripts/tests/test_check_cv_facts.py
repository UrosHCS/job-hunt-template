import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), 'check_cv_facts.py')

PROFILE = """# Profile

- **Roles:** Acme (Jan 2020–now, backend) · Globex (Mar 2017–Dec 2019, PHP)
- **Acme:** cut p95 API latency by ~40% with a cache layer. Team of five engineers.
- About 5.5 years of TypeScript; served 1,200 customers at Globex.
- **Acme search:** indexed 2,000,000 candidate profiles and 50 GB of documents at 800 ms p95.
- **Acme pooling:** doubled API throughput with connection pooling.
- **Globex:** tech lead for the payments team.

| Field | Value |
|---|---|
| Phone | +381 11 222 3333 |
"""

CV_HEAD = """# Jane Doe

Backend Engineer | TypeScript

## Experience

### Acme - Backend Engineer

_Jan 2020 – Present_

"""


class CheckCvFactsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.profile = os.path.join(self.tmp.name, 'profile.md')
        with open(self.profile, 'w', encoding='utf-8') as f:
            f.write(PROFILE)

    def tearDown(self):
        self.tmp.cleanup()

    def run_check(self, body, head=CV_HEAD):
        cv = os.path.join(self.tmp.name, 'cv.md')
        with open(cv, 'w', encoding='utf-8') as f:
            f.write(head + body)
        return subprocess.run([sys.executable, SCRIPT, cv, '--facts', self.profile],
                              capture_output=True, text=True)

    def assertPasses(self, body):
        r = self.run_check(body)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def assertFails(self, body, needle):
        r = self.run_check(body)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(needle, r.stdout)

    def test_title_equal_to_the_ad_title_skips_the_rank_check(self):
        head = CV_HEAD.replace('### Acme - Backend Engineer', '### Acme - Staff Engineer')
        self.assertEqual(self.run_check('', head).returncode, 1)
        with open(os.path.join(self.tmp.name, 'README.md'), 'w', encoding='utf-8') as f:
            f.write('- Ad title: Staff Engineer\n')
        self.assertEqual(self.run_check('', head).returncode, 0)
        near = CV_HEAD.replace('### Acme - Backend Engineer', '### Acme - Staff Backend Engineer')
        self.assertEqual(self.run_check('', near).returncode, 1)

    def write_ad_title(self, title):
        with open(os.path.join(self.tmp.name, 'README.md'), 'w', encoding='utf-8') as f:
            f.write('- Ad title: %s\n' % title)

    def test_headline_equal_to_the_ad_title_skips_the_rank_check(self):
        head = CV_HEAD.replace('Backend Engineer | TypeScript', 'Staff Engineer')
        self.assertEqual(self.run_check('', head).returncode, 1)
        self.write_ad_title('Staff Engineer')
        self.assertEqual(self.run_check('', head).returncode, 0)
        near = CV_HEAD.replace('Backend Engineer | TypeScript', 'Staff Engineer | TypeScript')
        r = self.run_check('', near)
        self.assertEqual(r.returncode, 1)
        self.assertIn('title "staff"', r.stdout)

    def test_ad_title_headline_does_not_cover_a_partly_retitled_entry(self):
        self.write_ad_title('Staff Engineer')
        head = CV_HEAD.replace('Backend Engineer | TypeScript', 'Staff Engineer')
        r = self.run_check('### Globex - Staff Payments Engineer\n\n_Mar 2017 – Dec 2019_\n', head)
        self.assertEqual(r.returncode, 1)
        self.assertIn('title "staff"', r.stdout)

    def test_partly_retitled_entry_with_a_supported_rank_passes(self):
        self.write_ad_title('Staff Engineer')
        head = CV_HEAD.replace('Backend Engineer | TypeScript', 'Staff Engineer')
        r = self.run_check('### Globex - Payments Tech Lead\n\n_Mar 2017 – Dec 2019_\n', head)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_supported_metric_passes_in_another_format(self):
        self.assertPasses('- Cut p95 API latency by 40 percent with a cache layer.\n')

    def test_invented_metric_fails(self):
        self.assertFails('- Cut p95 API latency by 60% with a cache layer.\n', '60%')

    def test_supported_number_in_unrelated_context_fails(self):
        self.assertFails('- Grew signups by 40% through onboarding experiments.\n', '40%')

    def test_number_words_and_approximations_match_digits(self):
        self.assertPasses('- Worked in a team of 5 engineers.\n'
                          '- Wrote about 5.5 years of TypeScript.\n')

    def test_thousands_separator_is_normalized(self):
        self.assertPasses('### Globex - PHP Developer\n\n_Mar 2017 – Dec 2019_\n\n'
                          '- Served 1200 customers.\n')

    def test_invented_team_size_fails(self):
        self.assertFails('- Worked in a team of eight engineers.\n', 'eight')

    def test_fact_ok_escape_skips_the_line(self):
        self.assertPasses('- Cut p95 API latency by 60%. <!-- fact-ok: confirmed by Jane -->\n')

    def test_fact_ok_needs_a_reason(self):
        self.assertFails('- Cut p95 API latency by 60%. <!-- fact-ok: -->\n', '60%')

    def test_date_range_borrowed_from_another_employer_fails(self):
        self.assertFails('### Initech - Backend Engineer\n\n_Mar 2017 – Dec 2019_\n',
                         'Mar 2017 – Dec 2019')

    def test_unknown_employer_fails(self):
        self.assertFails('### Initech - Backend Engineer\n', 'Initech')

    def test_inflated_title_fails(self):
        self.assertFails('### Globex - Staff Engineer\n\n_Mar 2017 – Dec 2019_\n', 'staff')

    def test_duration_must_match_the_range(self):
        self.assertPasses('### Globex - PHP Developer\n\n_Mar 2017 – Dec 2019 (2 y 9 m)_\n')
        self.assertFails('### Globex - PHP Developer\n\n_Mar 2017 – Dec 2019 (3 y 4 m)_\n',
                         '3 y 4 m')

    def test_phone_must_match(self):
        self.assertPasses('Phone: +381 11 222 3333\n')
        self.assertFails('Phone: +381 11 222 4444\n', '+381 11 222 4444')

    def test_unsupported_rank_in_headline_fails(self):
        r = self.run_check('', head=CV_HEAD.replace('Backend Engineer |', 'Senior Engineer |'))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('title "senior"', r.stdout)

    def test_unit_suffixed_numbers_are_claims(self):
        self.assertFails('- Cut p95 API latency from 900ms to 120ms with a cache layer.\n', '900ms')
        self.assertFails('- Indexed 3M candidate profiles.\n', '3M')
        self.assertFails('- Indexed 70GB of documents.\n', '70GB')
        self.assertFails('- Served 10M API requests per day.\n', '10M')
        self.assertFails('- Served 1.5bn API requests.\n', '1.5bn')
        self.assertFails('- Served 500rps of API traffic.\n', '500rps')
        self.assertFails('- Served 500req/s of API traffic.\n', '500req/s')
        self.assertFails('- Made the API 10x faster with a cache layer.\n', '10x')

    def test_unit_suffixed_numbers_match_other_spellings(self):
        self.assertPasses('- Indexed 2M candidate profiles and 50GB of documents at 800ms p95.\n')
        self.assertPasses('- Indexed 2 million candidate profiles.\n')

    def test_multiplier_verbs_are_claims(self):
        self.assertFails('- Doubled signups through onboarding experiments.\n', 'Doubled')
        self.assertFails('- Halved p95 API latency with a cache layer.\n', 'Halved')
        self.assertFails('- Tripled API throughput with connection pooling.\n', 'Tripled')

    def test_multiplier_verb_matches_a_multiplier(self):
        self.assertPasses('- Reached 2x API throughput with connection pooling.\n')

    def test_rank_in_a_bullet_inside_an_employer_entry_fails(self):
        self.assertFails('- Tech Lead for the billing backend.\n', 'title "lead"')
        self.assertFails('- Promoted to Staff Engineer for the billing backend.\n', 'title "staff"')

    def test_supported_rank_in_a_bullet_passes(self):
        self.assertPasses('### Globex - PHP Developer\n\n_Mar 2017 – Dec 2019_\n\n'
                          '- Tech lead for the payments team.\n')

    def test_rank_word_outside_a_title_phrase_is_not_a_claim(self):
        self.assertPasses('- Stored API secrets in Google Secret Manager.\n'
                          '- Mentored senior engineers on the backend team.\n')


if __name__ == '__main__':
    unittest.main()
