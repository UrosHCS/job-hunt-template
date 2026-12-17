import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import check_set  # noqa: E402
import jobs  # noqa: E402

FORM = """# Acme: Engineer

## Fields

| Field | Type | Value | Source |
|---|---|---|---|
| Name* | text | Alex Doe | `#full-name` |
| Why Acme* | long | see answers/why-acme.md | `why/acme.md` |
| Side note | text | Not a project | `#note` |
"""
BANNED = {'A': [r'side project']}


class Folder(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='check-set-test-')
        self.addCleanup(shutil.rmtree, self.dir)
        self.files = {'ad.toml': jobs.ad_toml_text({'set': 'A', 'status': 'preparing'}), 'form.md': FORM,
                      'answers/why-acme.md': '# Why Acme\n\nI like the product.\n',
                      'description.md': 'Fetched: 2026-12-14 from https://acme.test\n\nTell us about a side project.\n',
                      'progress.md': '- 2026-12-14 · candidate → preparing · side project mentioned\n'}

    def run_check(self, **changes):
        for rel, text in {**self.files, **changes}.items():
            os.makedirs(os.path.dirname(os.path.join(self.dir, rel)), exist_ok=True)
            with open(os.path.join(self.dir, rel), 'w', encoding='utf-8') as f:
                f.write(text)
        return check_set.check(self.dir, BANNED)

    def test_ad_text_progress_and_field_labels_are_not_form_text(self):
        self.assertEqual(self.run_check(), [])
        texts = dict(check_set.form_text(self.dir))
        self.assertEqual(sorted(texts), ['answers/why-acme.md', 'form.md'])
        self.assertIn('Alex Doe', texts['form.md'])
        self.assertNotIn('Side note', texts['form.md'])

    def test_answers_cover_letter_cv_and_attachments_are_form_text(self):
        for rel in ('answers/why-acme.md', 'cover-letter.md', 'cv/cv.md', 'attachments/letter.txt'):
            with self.subTest(rel):
                [err] = self.run_check(**{rel: 'My side project.\n'})
                self.assertIn(f'/{rel}: Set A form text contains "side project"', err)
                os.remove(os.path.join(self.dir, rel))

    def test_notes_and_the_cv_readme_are_not_form_text(self):
        self.assertEqual(self.run_check(**{'notes.md': 'Dropped the side project line.\n',
                                           'cv/README.md': '- Ad title: Engineer\n- side project removed\n'}), [])

    def test_a_form_value_is_form_text(self):
        [err] = self.run_check(**{'form.md': FORM.replace('Alex Doe', 'Alex Doe, side project fan')})
        self.assertIn('form.md', err)

    def test_a_file_in_the_folder_names_the_folder(self):
        self.run_check()
        self.assertEqual(check_set.check(os.path.join(self.dir, 'form.md'), BANNED), [])

    def test_folder_without_a_set_fails(self):
        [err] = self.run_check(**{'ad.toml': jobs.ad_toml_text({'status': 'preparing'})})
        self.assertIn('ad.toml has no set', err)


if __name__ == '__main__':
    unittest.main()
