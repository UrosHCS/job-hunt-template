"""Check ad folders against their answer set.

Usage: python3 scripts/check_set.py [--root DIR] [<ad folder> ...]
With no folders, checks every folder in <root>/pipeline/ads/preparing/ whose status is preparing.

Every ad folder must name its set in ad.toml (`set = "A"`). When the workspace's config.toml gives that
set a `banned` list ([sets.A] banned = [...]), the form text must match none of its patterns: the Value
column of form.md's Fields table and every other .md and .txt file in the folder (cover letter, answers,
CV, attachments). Files that never go into a form are skipped: description.md (the ad), notes.md,
progress.md (the timeline) and cv/README.md (the CV's title and review record).
Exit code 1 if anything fails.
"""
import argparse, glob, os, re, sys

import jobs

NOT_FORM_TEXT = ('description.md', 'notes.md', 'progress.md', 'cv/README.md')  # never go into a form
TEXT = ('.md', '.txt')


def banned_by_set(root):
    """Set name -> its banned patterns, from config.toml [sets.<name>] banned."""
    return {name: s['banned'] for name, s in jobs.load_config(root).get('sets', {}).items() if s.get('banned')}


def fields_values(text):
    """The Value column of the Fields table in a form.md."""
    out, section = [], None
    for line in text.split('\n'):
        if line.startswith('## '):
            section = line[3:].strip()
            continue
        if section != 'Fields':
            continue
        cells = [c.strip().replace('\\|', '|') for c in re.split(r'(?<!\\)\|', line.strip().strip('|'))]
        if len(cells) >= 3 and not set(cells[0]) <= set('-'):
            out.append(cells[2])
    return '\n'.join(out)


def form_text(folder):
    """[(relative path, text)] of every file in the folder that goes into a form."""
    out = []
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
        for name in sorted(filenames):
            rel = os.path.relpath(os.path.join(dirpath, name), folder).replace(os.sep, '/')
            if not name.endswith(TEXT) or name.startswith('.') or rel in NOT_FORM_TEXT:
                continue
            with open(os.path.join(dirpath, name), encoding='utf-8', errors='replace') as f:
                text = f.read()
            out.append((rel, fields_values(text) if rel == 'form.md' else text))
    return out


def check(folder, banned):
    """Errors for one ad folder (a file inside it names the folder too)."""
    folder = os.path.dirname(folder) if os.path.isfile(folder) else folder.rstrip('/')
    try:
        cv_set = jobs.read_ad_toml(os.path.join(folder, 'ad.toml')).get('set', '')
    except (OSError, ValueError) as e:
        return [f'{folder}: no readable ad.toml ({e})']
    if not cv_set:
        return [f'{folder}: ad.toml has no set; set it with jobs.py set-field <url> set A|B']
    if cv_set not in jobs.SETS:
        return [f'{folder}: unknown set {cv_set!r}; use one of {", ".join(s for s in jobs.SETS if s)}']
    errs = []
    for rel, body in form_text(folder):
        for pat in banned.get(cv_set, []):
            for hit in re.finditer(pat, body, re.I):
                ctx = body[max(0, hit.start() - 50):hit.end() + 50].replace('\n', ' ')
                errs.append(f'{folder}/{rel}: Set {cv_set} form text contains "{hit.group(0)}": ...{ctx}...')
    return errs


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description='Check ad folders against their answer set.')
    ap.add_argument('--root', default=jobs.ROOT, help='workspace root (default: workspace/ in this repo)')
    ap.add_argument('folders', nargs='*', metavar='ad folder')
    args = ap.parse_args()
    banned = banned_by_set(args.root)
    folders = args.folders or [
        os.path.dirname(p) for p in sorted(glob.glob(os.path.join(args.root, 'pipeline', 'ads', 'preparing', '*', 'ad.toml')))
        if jobs.read_ad_toml(p).get('status') == 'preparing']
    errs = [e for p in folders for e in check(p, banned)]
    print('\n'.join(errs) if errs else f'OK: {len(folders)} ad folder(s)')
    sys.exit(1 if errs else 0)
