#!/usr/bin/env python3
"""Set up the job-hunt workspace, its agent models, the Gmail password store, Firecrawl and the scan watch.

    python3 scripts/setup.py                      # every step, asking with the current values as defaults
    python3 scripts/setup.py --non-interactive    # every step with the defaults; runs no password prompt
    python3 scripts/setup.py --only firecrawl     # one step: skeleton, agents, mail, firecrawl or watch

Rerunning is safe. Existing files are never overwritten. workspace/config.toml gets only the keys a step
sets, edited in place; other keys, tables and comments stay as they are. setup.py never reads a password or
an API key. The Gmail password goes into the store's own prompt (Keychain, libsecret) or into an environment
variable you set with `read -s`. For Firecrawl, Claude Code stores the key in ~/.claude.json, outside the
repo, and Codex reads it from the FIRECRAWL_API_KEY environment variable.
"""
import argparse
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tomllib

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(SCRIPTS)
sys.path.insert(0, SCRIPTS)
import jobs  # noqa: E402
from mail_confirmations import KEYCHAIN_SERVICE, PASSWORD_ENV  # noqa: E402

STEPS = ('skeleton', 'agents', 'mail', 'firecrawl', 'watch')
HOSTS = ('claude-code', 'codex')
STORES = ('keychain', 'secret-tool', 'env')
WATCH_LABEL = 'local.job-hunt.scan-watch'
FIRECRAWL_URL = 'https://mcp.firecrawl.dev/v2/mcp'
FIRECRAWL_ENV = 'FIRECRAWL_API_KEY'
# Unversioned python3 links that survive a minor upgrade; a launchd agent keeps the path it was given.
STABLE_PYTHONS = ('/opt/homebrew/bin/python3', '/usr/local/bin/python3')

# role -> (what it does, Claude default). Codex has no default: setup never guesses a Codex model ID.
ROLES = {
    'form_filler': ('fills one application form in a browser and stops before Submit',
                    ('claude-sonnet-5-5', 'medium')),
    'cv_reviewer': ('checks each adapted CV; pick a different model from the one that writes CVs',
                    ('claude-sonnet-5-5', 'high')),
    'discovery_workers': ('searches one job source during a discovery round', ('claude-sonnet-5-5', 'medium')),
    'outreach': ('finds and researches hiring managers for outreach emails', ('claude-sonnet-5-5', 'medium')),
}
INTROS = {
    'agents': 'which AI model each helper agent uses. The defaults are fine; press Enter through them.',
    'mail': 'lets mail_confirmations.py read Gmail to spot application confirmations. '
            'Press Enter to skip it if you do not use it.',
    'firecrawl': 'optional, only for hiring-manager outreach. Nothing to type here.',
    'watch': 'how often to scan job boards and notify you of new ads. 1 = every hour, 0 = off.',
}
PROVIDERS = {'claude-code': ('claudeAgent', 'effort'), 'codex': ('codex', 'reasoningEffort')}

TABLE_HEADER = '| Company | Role | Applied | Stage | Next event | Contact | Pay | Risk / outcome |'
SKELETON = {
    'README.md': '# Status\n\nThe candidate\'s status and next steps.\n',
    'profile.md': '# Profile\n\nFacts, achievements, requirements and open questions. Mark each fact '
                  '`Confirmed`, `Inferred` or `Unknown`.\n',
    'strategy.md': '# Strategy\n\nThe funnel (Qualified, Active, Applying, Interviewing, Offer, Closed, Watch), '
                   'the hard gates in fast-screen order, the scorecard, the sources and the contact sequence.\n',
    'positioning.md': '# Positioning\n\nNarrative, evidence backlog, materials and outreach templates.\n',
    'private-terms.txt': '# Terms that must never appear outside workspace/, one per line: name, contact '
                         'details, employers, side projects.\n',
    'log.md': ('# Log\n\n## Applications\n\n' + TABLE_HEADER + '\n|---|---|---|---|---|---|---|---|\n\n'
               '## Contacts\n\n| Person | Org | Type | Why relevant | Last contact | Next action |\n'
               '|---|---|---|---|---|---|\n\n## Activity\n\n| Date | Action / finding | Result → next |\n'
               '|---|---|---|\n'),
    'answers/README.md': '# Answer bank\n\nLookup and choice rules. "Two sets" names the default set.\n',
    'answers/short.md': '# Short answers\n\n| ID | Answer | Status |\n|---|---|---|\n',
    'answers/set-a/README.md': '# Set A\n\nWhat this set contains.\n',
    'answers/set-a/short.md': '# Set A short answers\n\n| ID | Answer | Status |\n|---|---|---|\n',
    'answers/set-a/cv.md': '# Name\n\nHeadline\n\n## Summary\n\n## Experience\n\n## Skills\n\n## Education\n',
    'answers/set-b/README.md': '# Set B\n\nWhat this set contains.\n',
    'answers/set-b/short.md': '# Set B short answers\n\n| ID | Answer | Status |\n|---|---|---|\n',
    'answers/set-b/cv.md': '# Name\n\nHeadline\n\n## Summary\n\n## Experience\n\n## Skills\n\n## Education\n',
    'pipeline/ads/open.csv': ','.join(jobs.AD_COLUMNS) + '\n',
    'pipeline/companies.csv': ','.join(jobs.COMPANY_COLUMNS) + '\n',
    'pipeline/roles.csv': 'lane,company,role,url,location,language,pay,fit,unknowns,verified\n',
    'pipeline/status-log.tsv': '\t'.join(jobs.STATUS_LOG_COLUMNS) + '\n',
    'pipeline/ats-boards.csv': 'company,ats,slug,last_scanned\n',
    'pipeline/not-applicable.md': '# Not applicable\n\nRoles the candidate ruled out.\n\n'
                                  '| Company | Role | URL | Reason | Date |\n|---|---|---|---|---|\n',
}
SKELETON_DIRS = ('answers/long', 'answers/why', 'answers/set-a/long', 'answers/set-b/long', 'pipeline/companies',
                 'pipeline/scans', 'archive')


# ---------------------------------------------------------------- config.toml, edited in place

def toml_value(v):
    """A TOML literal for the value types setup writes: str, bool, int, list of str, flat dict."""
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return '"' + v.replace('\\', '\\\\').replace('"', '\\"') + '"'
    if isinstance(v, list):
        return '[' + ', '.join(toml_value(x) for x in v) + ']'
    if isinstance(v, dict):
        return '{ ' + ', '.join(f'{k} = {toml_value(x)}' for k, x in v.items()) + ' }' if v else '{}'
    raise TypeError(f'cannot write {v!r} to TOML')


HEADER_RE = re.compile(r'^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(?:#.*)?$')


class ConfigError(ValueError):
    """A config.toml that setup can't edit safely; the message names the key to edit by hand."""


def _comment_at(line):
    """Index of the # that starts the line's comment, ignoring # inside strings, or None."""
    quote, i = None, 0
    while i < len(line):
        c = line[i]
        if quote:
            if c == '\\' and quote == '"':
                i += 1
            elif c == quote:
                quote = None
        elif c in '"\'':
            quote = c
        elif c == '#':
            return i
        i += 1
    return None


def set_values(text, table, values):
    """text with `key = value` set for each item of values inside [table]. A key that already holds the
    value stays as written. A key that exists gets the new value on its line, which keeps its trailing
    comment; a missing key goes after the table's last key; a missing table is appended. Everything else
    stays byte for byte. Raises ConfigError when the text does not parse or a key spans more than one line
    (a multi-line array, a sub-table, a dotted key)."""
    try:
        node = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f'it does not parse ({e}); fix it by hand') from None
    for part in table.split('.'):
        node = node.get(part, {}) if isinstance(node, dict) else {}
    values = {k: v for k, v in values.items() if k not in node or node[k] != v}
    if not values:
        return text
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith('\n'):
        lines[-1] += '\n'
    headers = {i: m[1] for i, line in enumerate(lines) if (m := HEADER_RE.match(line))}
    start = next((i for i, name in headers.items() if name == table), None)
    if start is None:
        block = [f'{k} = {toml_value(v)}\n' for k, v in values.items()]
        sep = ['\n'] if lines and lines[-1].strip() else []
        new = ''.join(lines + sep + [f'[{table}]\n'] + block)
    else:
        end = next((i for i in sorted(headers) if i > start), len(lines))
        for key, value in values.items():
            by_hand = ConfigError(f'[{table}] {key} spans more than one line; edit it by hand to {toml_value(value)}')
            if any(name == f'{table}.{key}' or name.startswith(f'{table}.{key}.') for name in headers.values()):
                raise by_hand
            assign = None
            for i in range(start + 1, end):
                if re.match(rf'\s*{re.escape(key)}\s*\.', lines[i]):
                    raise by_hand
                assign = assign or ((i, m) if (m := re.match(rf'\s*{re.escape(key)}\s*=\s*', lines[i])) else None)
            if assign:
                i, m = assign
                try:
                    tomllib.loads(lines[i])
                except tomllib.TOMLDecodeError:
                    raise by_hand from None
                rest = lines[i][m.end():]
                hash_at = _comment_at(rest)
                tail = '' if hash_at is None else rest[len(rest[:hash_at].rstrip()):].rstrip('\n')
                lines[i] = f'{m.group(0)}{toml_value(value)}{tail}\n'
                continue
            last = max((i for i in range(start + 1, end) if re.match(r'\s*[\w"-]+\s*=', lines[i])), default=start)
            lines.insert(last + 1, f'{key} = {toml_value(value)}\n')
            end += 1
        new = ''.join(lines)
    try:
        tomllib.loads(new)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f'setting [{table}] {", ".join(values)} would break it ({e}); edit it by hand') from None
    return new


def update_config(path, table, values):
    """Set values in [table] of the config file. Returns True if it changed. Stops with a message and
    writes nothing when the file can't be edited safely."""
    with open(path, encoding='utf-8') as f:
        text = f.read()
    try:
        new = set_values(text, table, values)
    except ConfigError as e:
        raise SystemExit(f'{path}: {e}. Nothing was written; rerun setup afterwards.') from None
    if new == text:
        return False
    jobs._atomic_write(path, new)
    return True


def read_config(root):
    try:
        return jobs.load_config(root)
    except FileNotFoundError:
        return {}


# ---------------------------------------------------------------- prompts

class Asker:
    def __init__(self, interactive):
        self.interactive = interactive

    def ask(self, question, default='', choices=None):
        """The typed answer, the default on Enter, or '' on `-` for a free-text question with a default."""
        if not self.interactive:
            return default
        hint = f" ({'/'.join(choices)})" if choices else ''
        clears = not choices and default
        while True:
            answer = input(f"{question}{hint} [{default}]: ").strip() or default
            if clears and answer == '-':
                return ''
            if not choices or answer in choices:
                return answer
            print(f'  one of: {", ".join(choices)}')

    def confirm(self, question):
        return self.interactive and input(f'{question} [y/N]: ').strip().lower() in ('y', 'yes')


# ---------------------------------------------------------------- steps

def skeleton(root):
    """Create the workspace files and folders that are missing. Returns the paths created."""
    made = []
    for d in SKELETON_DIRS:
        path = os.path.join(root, d)
        if not os.path.isdir(path):
            os.makedirs(path)
            made.append(d + '/')
    files = dict(SKELETON)
    with open(os.path.join(REPO, 'templates', 'config.toml'), encoding='utf-8') as f:
        files['config.toml'] = f.read()
    for rel, content in files.items():
        path = os.path.join(root, rel)
        if os.path.exists(path):
            continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'x', encoding='utf-8') as f:
            f.write(content)
        made.append(rel)
    return made


def agents(root, asker):
    config_path = os.path.join(root, 'config.toml')
    current = read_config(root).get('agents', {})
    default_hosts = ','.join(current.get('hosts', ['claude-code']))
    while True:
        hosts = [h.strip() for h in asker.ask('Which app runs your agents? claude-code, codex, '
                                              'or both as claude-code,codex', default_hosts).split(',')
                 if h.strip()]
        if hosts and all(h in HOSTS for h in hosts):
            break
        print('  name claude-code, codex, or both')
        if not asker.interactive:
            raise SystemExit(f'bad [agents] hosts in {config_path}: {default_hosts}')
    update_config(config_path, 'agents', {'hosts': hosts})
    for role, (what, (claude_model, claude_effort)) in ROLES.items():
        have = current.get(role, {})
        default_host = next((h for h, (p, _) in PROVIDERS.items() if p == have.get('provider')), hosts[0])
        print(f'\n  {role}: {what}.')
        host = asker.ask('  Which app runs it?', default_host if default_host in hosts else hosts[0],
                         hosts) if len(hosts) > 1 else hosts[0]
        provider, option = PROVIDERS[host]
        same = have.get('provider') == provider
        if host == 'claude-code':
            model_default = have.get('model', claude_model) if same else claude_model
            effort_default = (have.get('options') or {}).get(option, claude_effort) if same else claude_effort
        else:  # no default Codex model: the candidate types the ID their Codex offers
            model_default = have.get('model', '') if same else ''
            effort_default = (have.get('options') or {}).get(option, '') if same else ''
        model = asker.ask('  Model ID' + (' (as Codex lists it, e.g. in /model)' if host == 'codex' else ''),
                          model_default)
        effort = asker.ask('  Reasoning effort: low, medium, high or xhigh', effort_default)
        options = dict(have.get('options') or {}) if same else {}  # keys the candidate added stay
        if effort:
            options[option] = effort
        else:
            options.pop(option, None)
        update_config(config_path, f'agents.{role}', {'provider': provider, 'model': model, 'options': options})
        print(f'  [agents.{role}] {provider} {model or "(no model yet)"} {effort}'.rstrip())


def store_command(store, user):
    """The command that asks for the Gmail app password in the store's own prompt, or None for env."""
    if store == 'keychain':
        return ['security', 'add-generic-password', '-U', '-s', KEYCHAIN_SERVICE, '-a', user, '-w']
    if store == 'secret-tool':
        return ['secret-tool', 'store', '--label=job-hunt Gmail app password', 'service', KEYCHAIN_SERVICE,
                'account', user]
    return None


def mail(root, asker):
    config_path = os.path.join(root, 'config.toml')
    current = read_config(root).get('mail', {})
    default_store = current.get('store') or ('keychain' if sys.platform == 'darwin' else 'secret-tool')
    store = asker.ask('Where to keep the Gmail app password', default_store, STORES)
    user = asker.ask('Gmail address', current.get('user', ''))
    update_config(config_path, 'mail', {'store': store, 'user': user})
    print('  A Google app password needs 2-Step Verification on the account: '
          'https://myaccount.google.com/apppasswords')
    cmd = store_command(store, user or '<gmail address>')
    if cmd is None:
        print('  In the shell that runs mail_confirmations.py, set the password without echoing it or saving it '
              f'to shell history:\n    read -s {PASSWORD_ENV} && export {PASSWORD_ENV}')
        return
    printable = ' '.join(f"'{c}'" if ' ' in c else c for c in cmd)
    if not shutil.which(cmd[0]):
        print(f'  {cmd[0]} is not installed here. On a machine that has it, run:\n    {printable}')
    elif user and asker.confirm(f'  Store the password now? It runs: {printable}'):
        subprocess.run(cmd, check=False)  # the tool prompts for the password itself
    else:
        print(f'  To store the password, run:\n    {printable}')


def firecrawl(root, asker):
    hosts = read_config(root).get('agents', {}).get('hosts', ['claude-code'])
    print('Firecrawl MCP for hiring-manager outreach. Get the API key at firecrawl.dev, Dashboard, API Keys.')
    if 'claude-code' in hosts:
        print('  Claude Code: run this from the repo root in your own terminal. It asks for the key without '
              'echoing it and registers the server for this project only:\n'
              f'    cd {REPO}\n'
              '    read -s FC_KEY && claude mcp add --scope local --transport http firecrawl '
              f'{FIRECRAWL_URL} --header "Authorization: Bearer $FC_KEY"; unset FC_KEY\n'
              '  Claude Code stores the key in ~/.claude.json, outside the repo.')
    if 'codex' in hosts:
        if shutil.which('codex'):
            print('  Codex: register the server once (it goes into ~/.codex/config.toml for every project):\n'
                  f'    codex mcp add firecrawl --url {FIRECRAWL_URL} --bearer-token-env-var {FIRECRAWL_ENV}')
        else:
            print('  Codex: add this to ~/.codex/config.toml:\n'
                  f'    [mcp_servers.firecrawl]\n    url = "{FIRECRAWL_URL}"\n'
                  f'    bearer_token_env_var = "{FIRECRAWL_ENV}"')
        print(f'  Codex reads the key from {FIRECRAWL_ENV}. In the shell that starts Codex, set it without echoing '
              f'it or saving it to shell history:\n    read -s {FIRECRAWL_ENV} && export {FIRECRAWL_ENV}')
    print('  Start a new agent session afterwards so it loads the server.')


def stable_python():
    """A python3 with tomllib whose path survives minor upgrades: an unversioned Homebrew link, then the
    python3 on PATH as found (not resolved through its symlinks), then this interpreter."""
    for path in (*STABLE_PYTHONS, shutil.which('python3')):
        if path and os.access(path, os.X_OK) and subprocess.run(
                [path, '-c', 'import tomllib'], capture_output=True, check=False).returncode == 0:
            return path
    return sys.executable


def watch_command(python, repo, root):
    """`scan_ats.py watch`, with --root when the workspace is not the repo's own."""
    root = os.path.abspath(root)
    extra = [] if root == os.path.join(repo, 'workspace') else ['--root', root]
    return [python, os.path.join(repo, 'scripts', 'scan_ats.py'), 'watch', *extra]


def watch_log(root):
    return os.path.join(os.path.abspath(root), 'pipeline', 'scans', 'watch.log')


def launchd_plist(python, repo, root, hours, label=WATCH_LABEL):
    """The launchd agent that runs `scan_ats.py watch` every `hours` from the repo root."""
    return plistlib.dumps({
        'Label': label,
        'ProgramArguments': watch_command(python, repo, root),
        'WorkingDirectory': repo,
        'StartInterval': int(hours * 3600),
        'StandardOutPath': watch_log(root),
        'StandardErrorPath': watch_log(root),
    }).decode('utf-8')


def crontab_line(python, repo, root, hours, uid):
    """A crontab line for the watch. Cron jobs run outside the desktop session, so the line names the
    session bus notify-send needs."""
    when = '0 * * * *' if hours == 1 else f'0 */{hours} * * *'
    command = ' '.join(shlex.quote(a) for a in watch_command(python, repo, root))
    return (f'{when} cd {shlex.quote(repo)} && DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus '
            f'{command} >> {shlex.quote(watch_log(root))} 2>&1')


def uneven_hours_warning(hours):
    """A warning when `0 */hours` leaves a short gap at midnight, else ''."""
    if not hours or 24 % hours == 0:
        return ''
    near = min((d for d in (1, 2, 3, 4, 6, 8, 12, 24)), key=lambda d: (abs(d - hours), d))
    return (f'  Warning: cron runs `0 */{hours}` at hours divisible by {hours}, so the gap before midnight is '
            f'{24 % hours} hours, not {hours}. A divisor of 24 keeps the gaps even, for example {near}.')


def watch(root, asker):
    config_path = os.path.join(root, 'config.toml')
    current = jobs.setting(root, 'watch', 'hours', 0)
    while True:
        answer = asker.ask('Hours between scans (0 = off)', str(current))
        if answer.isdigit() and int(answer) <= 24:
            hours = int(answer)
            break
        print('  a whole number from 0 to 24')
        if not asker.interactive:
            raise SystemExit(f'bad [watch] hours in {config_path}: {current}')
    update_config(config_path, 'watch', {'hours': hours})
    if sys.platform != 'darwin':
        if hours:
            line = crontab_line(stable_python(), REPO, root, hours, os.getuid())
            print(f'  Add this line with `crontab -e`:\n    {line}')
            if warning := uneven_hours_warning(hours):
                print(warning)
        else:
            print('  Remove the scan_ats.py watch line with `crontab -e` if you added one.')
        return
    plist = os.path.expanduser(f'~/Library/LaunchAgents/{WATCH_LABEL}.plist')
    domain = f'gui/{os.getuid()}'
    stop = ['launchctl', 'bootout', f'{domain}/{WATCH_LABEL}']
    if not hours:
        if os.path.exists(plist):
            print(f'  To stop the watch, run:\n    {" ".join(stop)}\n    rm {plist}')
        return
    os.makedirs(os.path.dirname(plist), exist_ok=True)
    with open(plist, 'w', encoding='utf-8') as f:
        f.write(launchd_plist(stable_python(), REPO, root, hours))
    start = ['launchctl', 'bootstrap', domain, plist]
    print(f'  Wrote {plist}')
    if asker.confirm(f'  Load it now? It runs: {" ".join(stop)}; {" ".join(start)}'):
        subprocess.run(stop, check=False, capture_output=True)  # not loaded yet is fine
        subprocess.run(start, check=False)
    else:
        print(f'  To load it, run:\n    {" ".join(stop)} 2>/dev/null; {" ".join(start)}')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--root', default=jobs.ROOT, help='workspace root (default: workspace/ in this repo)')
    ap.add_argument('--non-interactive', action='store_true', help='take every default, run no password prompt')
    ap.add_argument('--only', action='append', choices=STEPS, help='run only this step (repeatable)')
    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)
    asker = Asker(not a.non_interactive)
    if asker.interactive:
        print('Press Enter to keep the value in [brackets]. Type - to clear it.')
    steps = a.only or list(STEPS)
    if 'skeleton' in steps or not os.path.exists(os.path.join(root, 'config.toml')):
        made = skeleton(root)
        print(f'Workspace {root}: ' + (f'created {", ".join(made)}' if made else 'nothing missing'))
    for name, step in (('agents', agents), ('mail', mail), ('firecrawl', firecrawl), ('watch', watch)):
        if name in steps:
            print(f'\n== {name}: {INTROS[name]}')
            step(root, asker)
    return 0


if __name__ == '__main__':
    sys.exit(main())
