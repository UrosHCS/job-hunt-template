#!/usr/bin/env python3
"""Find personal data outside workspace/.

Usage: python3 scripts/check_private.py [--terms FILE]

Everything personal lives in workspace/; everything else (scripts, skills, templates, docs) must work
for any candidate. This lists every line outside workspace/ that contains a term from
workspace/private-terms.txt (one term per line, case-insensitive, '#' starts a comment), and every
file path that contains one. It reads the files git tracks or would track. Exit code 1 on any hit.
"""
import argparse
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_terms(path):
    with open(path, encoding='utf-8') as f:
        terms = [line.split('#', 1)[0].strip() for line in f]
    return [t.casefold() for t in terms if t]


def candidate_files(repo):
    out = subprocess.run(['git', '-C', repo, 'ls-files', '-z', '-co', '--exclude-standard'],
                         capture_output=True, text=True, check=True).stdout
    return sorted(p for p in out.split('\0') if p and not p.startswith('workspace/'))


def hits(repo, terms):
    for rel in candidate_files(repo):
        for term in terms:
            if term in rel.casefold():
                yield f'{rel}: path contains {term!r}'
        path = os.path.join(repo, rel)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            with open(path, encoding='utf-8') as f:
                lines = f.read().split('\n')
        except UnicodeDecodeError:
            yield f'{rel}: binary file outside workspace/, check it by hand'
            continue
        for no, line in enumerate(lines, 1):
            folded = line.casefold()
            for term in terms:
                if term in folded:
                    yield f'{rel}:{no}: {term!r}'


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--terms', default=os.path.join(REPO, 'workspace', 'private-terms.txt'))
    args = ap.parse_args()
    if not os.path.exists(args.terms):
        sys.exit(f'no terms file at {args.terms}: list your name, contacts, handles and employers there')
    found = list(hits(REPO, load_terms(args.terms)))
    print('\n'.join(found) if found else 'OK: no private terms outside workspace/')
    return 1 if found else 0


if __name__ == '__main__':
    sys.exit(main())
