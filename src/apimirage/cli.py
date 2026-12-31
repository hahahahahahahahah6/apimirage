"""Command-line interface for apimirage."""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__
from .checker import check_file, check_source, decode_source

FORMATS = ('text', 'json')


def build_parser():
    p = argparse.ArgumentParser(prog='apimirage', description='Scan Python files for hallucinated or deprecated API usage.')
    p.add_argument('files', nargs='*', help='Python files or directories to scan, or - for stdin')
    p.add_argument('-f', '--format', choices=FORMATS, default='text')
    p.add_argument('-q', '--quiet', action='store_true', help='suppress summary')
    p.add_argument('--version', action='version', version=f'apimirage {__version__}')
    return p


def _main(argv=None):
    args = build_parser().parse_args(argv)
    if not args.files:
        print('apimirage: no input files', file=sys.stderr)
        return 2
    paths, seen = [], set()
    errors = False
    def add(path):
        key = path if path == '-' else os.path.realpath(path)
        if key not in seen:
            seen.add(key)
            paths.append(path)
    for path in args.files:
        if os.path.isdir(path):
            found = []
            for root, dirs, files in os.walk(path, followlinks=False):
                dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d not in ('__pycache__', 'venv', 'node_modules') and not os.path.islink(os.path.join(root, d)))
                found.extend(os.path.join(root, f) for f in sorted(files) if f.endswith('.py'))
            if not found:
                print(f'apimirage: no Python files in directory: {path}', file=sys.stderr)
                errors = True
            for item in sorted(found): add(item)
        else: add(path)
    findings = []
    for path in paths:
        try:
            if path == '-':
                data = sys.stdin.buffer.read() if hasattr(sys.stdin, 'buffer') else sys.stdin.read().encode('utf-8')
                result = check_source(decode_source(data), '<stdin>')
            else: result = check_file(path)
            findings.extend(result.findings)
        except (OSError, SyntaxError, UnicodeError, ValueError) as exc:
            print(f'apimirage: cannot scan {"<stdin>" if path == "-" else path}: {exc}', file=sys.stderr)
            errors = True
    if args.format == 'json':
        print(json.dumps([f.as_dict() for f in findings], indent=2))
    else:
        for finding in findings: print(finding.one_line())
    if not args.quiet:
        n = len(findings)
        summary = (f'apimirage: {n} finding{"s" if n != 1 else ""} in {len(paths)} file{"s" if len(paths) != 1 else ""}' if n else f'apimirage: clean -- no hallucinated or deprecated API usage found in {len(paths)} file{"s" if len(paths) != 1 else ""}')
        print(summary, file=sys.stderr if args.format == 'json' else sys.stdout)
    return 2 if errors else 1 if findings else 0


def main(argv=None):
    try:
        return _main(argv)
    except BrokenPipeError:
        # Prevent an additional error while Python flushes stdout at shutdown.
        try:
            sys.stdout = open(os.devnull, 'w')
        except OSError:
            pass
        return 1


if __name__ == '__main__':
    sys.exit(main())
