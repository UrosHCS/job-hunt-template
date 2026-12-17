import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), 'build_cv_docx.py')
WORKSPACE = os.path.join(HERE, 'fixtures', 'workspace')
ADAPTED = os.path.join(WORKSPACE, 'pipeline', 'ads', 'applied', '2026-12-13-brightdesk-senior-fullstack', 'cv')

CV = """# Jane Doe

{headline}

Email: jane@example.com  
GitHub: [github.com/jane](https://github.com/jane)

---

## Summary

Backend engineer.

## Technical skills

**Core:** TypeScript · Node.js

## Experience

### Acme

_{title} · January 2020 – present (4 y) · [acme.com](https://acme.com)_

- Built the API.

## Education

**University**

- Master's degree, 2011-2013
"""


class BuildCvDocxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, title='Backend Engineer', ad_title='Staff Engineer', headline='Staff Engineer'):
        with open(os.path.join(self.dir, 'cv.md'), 'w', encoding='utf-8') as f:
            f.write(CV.format(title=title, headline=headline))
        with open(os.path.join(self.dir, 'README.md'), 'w', encoding='utf-8') as f:
            f.write('- Ad title: %s\n' % ad_title if ad_title else '# No ad title\n')
        return subprocess.run([sys.executable, SCRIPT, self.dir, '--skip-fact-check'],
                              capture_output=True, text=True)

    def document(self):
        with zipfile.ZipFile(os.path.join(self.dir, 'Jane Doe CV.docx')) as z:
            names = z.namelist()
            return z.read('word/document.xml').decode(), names

    def test_headline_equal_to_the_ad_title_builds_an_arial_docx_with_plain_labels(self):
        r = self.build()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        xml, names = self.document()
        self.assertFalse([n for n in names if n.startswith('word/media')])
        self.assertNotIn('w:drawing', xml)
        self.assertNotIn('w:tbl', xml)
        self.assertNotIn('Times', xml)
        self.assertIn('w:ascii="Arial"', xml)
        for label in ('Staff Engineer', 'Summary', 'Experience', 'Skills', 'Education', 'Backend Engineer',
                      'Acme | Jan 2020 – Present'):
            self.assertIn('>%s<' % label, xml)
        self.assertIn("Master's degree, 2011 – 2013<", xml)
        self.assertNotIn('Technical skills', xml)
        self.assertNotIn('(4 y)', xml)

    def test_headline_that_only_resembles_the_ad_title_is_refused(self):
        for headline in ('Staff Fullstack Engineer', 'staff engineer', 'Staff Engineer | TypeScript'):
            r = self.build(headline=headline)
            self.assertEqual(r.returncode, 1, headline)
            self.assertIn('must equal the ad title', r.stderr)
            self.assertFalse(os.path.exists(os.path.join(self.dir, 'Jane Doe CV.docx')))

    def test_experience_title_equal_to_the_ad_title_does_not_replace_the_headline(self):
        r = self.build(title='Staff Engineer', headline='Backend Engineer | TypeScript')
        self.assertEqual(r.returncode, 1)
        self.assertIn('must equal the ad title', r.stderr)

    def test_bold_headline_is_compared_as_printed(self):
        self.assertEqual(self.build(headline='**Staff Engineer**').returncode, 0)

    def test_cv_without_a_name_heading_is_refused(self):
        with open(os.path.join(self.dir, 'cv.md'), 'w', encoding='utf-8') as f:
            f.write(CV.format(title='Backend Engineer', headline='Staff Engineer').replace('# Jane Doe\n', ''))
        with open(os.path.join(self.dir, 'README.md'), 'w', encoding='utf-8') as f:
            f.write('- Ad title: Staff Engineer\n')
        r = subprocess.run([sys.executable, SCRIPT, self.dir, '--skip-fact-check'], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn('"# Name" heading', r.stderr)
        self.assertFalse([n for n in os.listdir(self.dir) if n.endswith('.docx')])

    def test_missing_ad_title_is_refused(self):
        r = self.build(ad_title=None)
        self.assertEqual(r.returncode, 1)
        self.assertIn('Ad title', r.stderr)


class AdaptedFixtureTest(unittest.TestCase):
    """The fixture's adapted CV, built with the fact check against the fixture workspace."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, 'cv')
        shutil.copytree(ADAPTED, self.dir)

    def tearDown(self):
        self.tmp.cleanup()

    def edit(self, old, new):
        path = os.path.join(self.dir, 'cv.md')
        with open(path, encoding='utf-8') as f:
            text = f.read()
        self.assertIn(old, text)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text.replace(old, new))

    def build(self):
        return subprocess.run([sys.executable, SCRIPT, self.dir, '--root', WORKSPACE, '--out',
                               os.path.join(self.tmp.name, 'out.docx')], capture_output=True, text=True)

    def test_partly_retitled_entry_with_supported_rank_builds(self):
        r = self.build()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('Headline "Senior FullStack Engineer" matches the ad title', r.stdout)

    def test_retitled_entry_with_an_unsupported_rank_is_refused(self):
        self.edit('### Acme - Senior Full-Stack Engineer', '### Acme - Staff Full-Stack Engineer')
        r = self.build()
        self.assertEqual(r.returncode, 1)
        self.assertIn('title "staff"', r.stdout)

    def test_changed_headline_is_refused(self):
        self.edit('\nSenior FullStack Engineer\n', '\nSenior Full-Stack Engineer\n')
        r = self.build()
        self.assertEqual(r.returncode, 1)
        self.assertIn('must equal the ad title', r.stderr)


if __name__ == '__main__':
    unittest.main()
