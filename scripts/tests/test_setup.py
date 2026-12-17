import contextlib
import io
import os
import plistlib
import shutil
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import jobs  # noqa: E402
import setup  # noqa: E402

WORKSPACE = os.path.join(HERE, 'fixtures', 'workspace')

CONFIG = """# The candidate's preferences.
[scan]
# Title must match one of these.
title_include = [
    '\\b(?:engineer)\\b',
]

[mail]
store = "env"   # set by hand
other = 1

[sets.A]
banned = ['side[- ]project']
"""


def quiet(fn, *args):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args)


class SetValues(unittest.TestCase):
    def test_existing_key_is_replaced_and_other_keys_and_tables_stay(self):
        out = setup.set_values(CONFIG, 'mail', {'store': 'keychain', 'user': 'me@example.com'})
        self.assertEqual(tomllib.loads(out)['mail'], {'store': 'keychain', 'other': 1, 'user': 'me@example.com'})
        before, after = CONFIG.split('[mail]'), out.split('[mail]')
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[1].split('[sets.A]')[1], before[1].split('[sets.A]')[1])

    def test_missing_table_is_appended_and_a_rerun_changes_nothing(self):
        values = {'provider': 'claudeAgent', 'model': 'm', 'options': {'effort': 'high'}}
        out = setup.set_values(CONFIG, 'agents.cv_reviewer', values)
        self.assertTrue(out.startswith(CONFIG))
        self.assertEqual(tomllib.loads(out)['agents']['cv_reviewer'], values)
        self.assertEqual(setup.set_values(out, 'agents.cv_reviewer', values), out)

    def test_values_are_quoted(self):
        out = setup.set_values('', 'mail', {'user': 'a"b\\c', 'hosts': ['x', 'y'], 'options': {}})
        self.assertEqual(tomllib.loads(out)['mail'], {'user': 'a"b\\c', 'hosts': ['x', 'y'], 'options': {}})

    def test_replaced_key_keeps_its_trailing_comment(self):
        out = setup.set_values(CONFIG, 'mail', {'store': 'secret-tool'})
        self.assertIn('store = "secret-tool"   # set by hand\n', out)
        text = '[agents.x]\noptions = { effort = "a#b" }  # mine\n'
        self.assertEqual(setup.set_values(text, 'agents.x', {'options': {'effort': 'c'}}),
                         '[agents.x]\noptions = { effort = "c" }  # mine\n')

    def test_unchanged_values_leave_the_text_as_written(self):
        text = "[mail]\nstore = 'env'\nuser='me@example.com' # mine\n"
        self.assertIs(setup.set_values(text, 'mail', {'store': 'env', 'user': 'me@example.com'}), text)

    def test_keys_that_span_lines_or_a_broken_file_are_left_to_the_candidate(self):
        cases = [
            (CONFIG, 'scan', {'title_include': ['x']}, r'\[scan\] title_include spans more than one line'),
            ('[agents.x]\nmodel = "m"\n\n[agents.x.options]\neffort = "high"\n', 'agents.x',
             {'options': {'effort': 'low'}}, r'\[agents.x\] options spans more than one line'),
            ('[agents.x]\noptions.effort = "high"\n', 'agents.x', {'options': {'effort': 'low'}},
             r'\[agents.x\] options spans'),
            ('[mail\nstore = "env"\n', 'mail', {'store': 'keychain'}, 'does not parse'),
        ]
        for text, table, values, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(setup.ConfigError, message):
                setup.set_values(text, table, values)

    def test_update_config_stops_without_a_traceback_or_a_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.toml')
            with open(path, 'w', encoding='utf-8') as f:
                f.write(CONFIG)
            with self.assertRaises(SystemExit) as stop:
                setup.update_config(path, 'scan', {'title_include': ['x']})
            self.assertIn('edit it by hand', str(stop.exception))
            self.assertIn('Nothing was written', str(stop.exception))
            with open(path, encoding='utf-8') as f:
                self.assertEqual(f.read(), CONFIG)


class Ask(unittest.TestCase):
    def ask(self, typed, *args):
        prompts = []

        def answer(prompt):
            prompts.append(prompt)
            return typed
        with mock.patch('builtins.input', answer):
            return setup.Asker(True).ask(*args), prompts

    def test_dash_clears_a_free_text_answer(self):
        self.assertEqual(self.ask('-', 'Gmail address', 'me@example.com'),
                         ('', ['Gmail address [me@example.com]: ']))
        self.assertEqual(self.ask('', 'Gmail address', 'me@example.com')[0], 'me@example.com')
        self.assertEqual(self.ask('', 'Gmail address', '')[1], ['Gmail address []: '])


class Steps(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def config_path(self):
        return os.path.join(self.root, 'config.toml')

    def read(self, rel):
        with open(os.path.join(self.root, rel), encoding='utf-8') as f:
            return f.read()

    def test_skeleton_gives_a_workspace_that_passes_check_and_keeps_existing_files(self):
        with open(self.config_path(), 'w', encoding='utf-8') as f:
            f.write(CONFIG)
        made = setup.skeleton(self.root)
        self.assertIn('pipeline/ads/open.csv', made)
        self.assertNotIn('config.toml', made)
        self.assertEqual(self.read('config.toml'), CONFIG)
        errors, _, _ = jobs.check(self.root)
        self.assertEqual(errors, [])
        jobs.regenerate(self.root)
        self.assertEqual(setup.skeleton(self.root), [])

    def test_skeleton_copies_the_config_template(self):
        setup.skeleton(self.root)
        with open(os.path.join(setup.REPO, 'templates', 'config.toml'), encoding='utf-8') as f:
            self.assertEqual(self.read('config.toml'), f.read())

    def test_non_interactive_agents_keep_other_config_and_converge(self):
        shutil.copy(os.path.join(WORKSPACE, 'config.toml'), self.root)
        before = self.read('config.toml')
        quiet(setup.agents, self.root, setup.Asker(False))
        after = self.read('config.toml')
        self.assertTrue(after.startswith(before))
        agents = tomllib.loads(after)['agents']
        self.assertEqual(agents['hosts'], ['claude-code'])
        self.assertEqual(agents['cv_reviewer'],
                         {'provider': 'claudeAgent', 'model': 'claude-sonnet-5-5', 'options': {'effort': 'high'}})
        self.assertEqual(set(agents), {'hosts', *setup.ROLES})
        quiet(setup.agents, self.root, setup.Asker(False))
        self.assertEqual(self.read('config.toml'), after)

    def test_codex_roles_take_the_typed_model_and_have_no_default(self):
        shutil.copy(os.path.join(WORKSPACE, 'config.toml'), self.root)
        answers = iter(['codex'] + ['', ''] * 3 + ['my-codex-model', 'high'])
        with mock.patch('builtins.input', lambda prompt: next(answers)):
            quiet(setup.agents, self.root, setup.Asker(True))
        agents = tomllib.loads(self.read('config.toml'))['agents']
        self.assertEqual(agents['form_filler'], {'provider': 'codex', 'model': '', 'options': {}})
        self.assertEqual(agents['outreach'],
                         {'provider': 'codex', 'model': 'my-codex-model', 'options': {'reasoningEffort': 'high'}})

    def test_agents_keep_option_keys_the_candidate_added(self):
        shutil.copy(os.path.join(WORKSPACE, 'config.toml'), self.root)
        quiet(setup.agents, self.root, setup.Asker(False))
        setup.update_config(self.config_path(), 'agents.outreach',
                            {'options': {'effort': 'medium', 'thinking': 'on'}})
        answers = iter(['', '', 'high', '', '', '', '', '', ''])
        with mock.patch('builtins.input', lambda prompt: next(answers)):
            quiet(setup.agents, self.root, setup.Asker(True))
        agents = tomllib.loads(self.read('config.toml'))['agents']
        self.assertEqual(agents['outreach']['options'], {'effort': 'medium', 'thinking': 'on'})
        self.assertEqual(agents['form_filler']['options'], {'effort': 'high'})

    def test_non_interactive_mail_writes_the_store_and_runs_no_prompt(self):
        shutil.copy(os.path.join(WORKSPACE, 'config.toml'), self.root)
        with mock.patch.object(setup.subprocess, 'run') as run:
            quiet(setup.mail, self.root, setup.Asker(False))
        run.assert_not_called()
        mail = tomllib.loads(self.read('config.toml'))['mail']
        self.assertIn(mail['store'], setup.STORES)

    def test_env_store_tells_the_candidate_to_read_the_password_without_echo(self):
        shutil.copy(os.path.join(WORKSPACE, 'config.toml'), self.root)
        setup.update_config(self.config_path(), 'mail', {'store': 'env'})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            setup.mail(self.root, setup.Asker(False))
        self.assertIn('read -s JOB_HUNT_GMAIL_PASSWORD && export JOB_HUNT_GMAIL_PASSWORD', out.getvalue())
        self.assertNotIn('JOB_HUNT_GMAIL_PASSWORD=', out.getvalue())

    def test_no_secret_reaches_a_file(self):
        secrets = {'JOB_HUNT_GMAIL_PASSWORD': 'gmail-secret-4711', 'FIRECRAWL_API_KEY': 'fc-secret-4711'}
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, dict(secrets, HOME=home)), \
                mock.patch.object(setup.subprocess, 'run') as run:
            quiet(setup.main, ['--root', self.root, '--non-interactive'])
            answers = iter(['keychain', 'me@example.com', 'y'])
            with mock.patch('builtins.input', lambda prompt: next(answers)), \
                    mock.patch.object(setup.shutil, 'which', return_value='/usr/bin/security'):
                quiet(setup.mail, self.root, setup.Asker(True))
            run.assert_called_once_with(['security', 'add-generic-password', '-U', '-s', 'job-hunt-gmail', '-a',
                                         'me@example.com', '-w'], check=False)
            for top in (self.root, home):
                for folder, _, names in os.walk(top):
                    for name in names:
                        with open(os.path.join(folder, name), 'rb') as f:
                            data = f.read()
                        for secret in secrets.values():
                            self.assertNotIn(secret.encode(), data, os.path.join(folder, name))

    def firecrawl_output(self, hosts):
        shutil.copy(os.path.join(WORKSPACE, 'config.toml'), self.root)
        setup.update_config(self.config_path(), 'agents', {'hosts': hosts})
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(setup.shutil, 'which', return_value=None):
            setup.firecrawl(self.root, setup.Asker(False))
        return out.getvalue()

    def test_firecrawl_for_claude_code_reads_the_key_without_echo(self):
        out = self.firecrawl_output(['claude-code'])
        self.assertIn('read -s FC_KEY && claude mcp add --scope local --transport http firecrawl', out)
        self.assertIn('~/.claude.json', out)
        self.assertNotIn('Codex', out)

    def test_firecrawl_for_codex_exports_the_key_from_a_silent_read(self):
        out = self.firecrawl_output(['codex'])
        self.assertIn('bearer_token_env_var = "FIRECRAWL_API_KEY"', out)
        self.assertIn('read -s FIRECRAWL_API_KEY && export FIRECRAWL_API_KEY', out)
        self.assertNotIn('firecrawl-api', out)
        self.assertNotIn('claude mcp add', out)


class Schedule(unittest.TestCase):
    def test_launchd_plist_runs_the_watch_every_n_hours_from_the_repo(self):
        plist = plistlib.loads(setup.launchd_plist('/usr/bin/python3', '/repo', '/repo/workspace', 2).encode())
        self.assertEqual(plist['ProgramArguments'], ['/usr/bin/python3', '/repo/scripts/scan_ats.py', 'watch'])
        self.assertEqual(plist['StartInterval'], 7200)
        self.assertEqual(plist['WorkingDirectory'], '/repo')
        self.assertEqual(plist['StandardOutPath'], '/repo/workspace/pipeline/scans/watch.log')
        self.assertEqual(plist['Label'], setup.WATCH_LABEL)

    def test_launchd_plist_honors_another_root(self):
        plist = plistlib.loads(setup.launchd_plist('/py', '/repo', '/elsewhere/ws', 1).encode())
        self.assertEqual(plist['ProgramArguments'],
                         ['/py', '/repo/scripts/scan_ats.py', 'watch', '--root', '/elsewhere/ws'])
        self.assertEqual(plist['StandardErrorPath'], '/elsewhere/ws/pipeline/scans/watch.log')

    def test_crontab_line(self):
        line = setup.crontab_line('python3', '/repo', '/repo/workspace', 1, 1000)
        self.assertEqual(line, '0 * * * * cd /repo && DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus python3 '
                               '/repo/scripts/scan_ats.py watch >> /repo/workspace/pipeline/scans/watch.log 2>&1')
        self.assertTrue(setup.crontab_line('python3', '/repo', '/my ws', 3, 1000).startswith('0 */3 * * * '))
        self.assertIn("watch --root '/my ws' >> '/my ws/pipeline/scans/watch.log'",
                      setup.crontab_line('python3', '/repo', '/my ws', 3, 1000))

    def test_uneven_hours_warn_and_suggest_a_divisor_of_24(self):
        self.assertEqual(setup.uneven_hours_warning(6), '')
        self.assertIn('the gap before midnight is 4 hours, not 5', setup.uneven_hours_warning(5))
        self.assertIn('for example 4.', setup.uneven_hours_warning(5))
        self.assertIn('for example 8.', setup.uneven_hours_warning(10))

    def test_stable_python_prefers_an_unversioned_link_that_has_tomllib(self):
        ok = setup.subprocess.CompletedProcess([], 0)
        with mock.patch.object(setup.os, 'access', lambda path, mode: path == '/usr/local/bin/python3'), \
                mock.patch.object(setup.subprocess, 'run', return_value=ok):
            self.assertEqual(setup.stable_python(), '/usr/local/bin/python3')
        with mock.patch.object(setup.os, 'access', return_value=True), \
                mock.patch.object(setup.subprocess, 'run', return_value=setup.subprocess.CompletedProcess([], 1)):
            self.assertEqual(setup.stable_python(), sys.executable)


class WatchStep(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, 'ws')
        self.home = os.path.join(tmp.name, 'home')
        os.makedirs(self.root)
        os.makedirs(self.home)
        shutil.copy(os.path.join(WORKSPACE, 'config.toml'), self.root)
        self.plist = os.path.join(self.home, 'Library', 'LaunchAgents', setup.WATCH_LABEL + '.plist')

    def run_step(self, platform='darwin'):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {'HOME': self.home}), mock.patch.object(setup.sys, 'platform', platform), \
                mock.patch.object(setup, 'stable_python', return_value='/py'), \
                mock.patch.object(setup.subprocess, 'run', side_effect=AssertionError('ran a command')), \
                contextlib.redirect_stdout(out):
            setup.watch(self.root, setup.Asker(False))
        return out.getvalue()

    def test_non_interactive_installs_nothing_without_watch_hours_in_the_config(self):
        self.run_step()
        self.assertFalse(os.path.exists(self.plist))
        with open(os.path.join(self.root, 'config.toml'), 'rb') as f:
            self.assertEqual(tomllib.load(f)['watch'], {'hours': 0})

    def test_template_leaves_the_watch_off(self):
        setup.skeleton(self.root)
        os.remove(os.path.join(self.root, 'config.toml'))
        setup.skeleton(self.root)
        self.run_step()
        self.assertFalse(os.path.exists(self.plist))

    def test_configured_hours_write_a_plist_for_this_root_and_load_nothing(self):
        setup.update_config(os.path.join(self.root, 'config.toml'), 'watch', {'hours': 2})
        out = self.run_step()
        with open(self.plist, 'rb') as f:
            plist = plistlib.load(f)
        self.assertEqual(plist['ProgramArguments'], ['/py', os.path.join(setup.REPO, 'scripts', 'scan_ats.py'),
                                                     'watch', '--root', self.root])
        self.assertEqual(plist['StartInterval'], 7200)
        self.assertIn('To load it, run:', out)

    def test_linux_prints_the_crontab_line_and_warns_about_uneven_hours(self):
        setup.update_config(os.path.join(self.root, 'config.toml'), 'watch', {'hours': 5})
        out = self.run_step('linux')
        self.assertIn('0 */5 * * * cd ', out)
        self.assertIn('A divisor of 24 keeps the gaps even', out)
        self.assertFalse(os.path.exists(self.plist))


if __name__ == '__main__':
    unittest.main()
