#!/usr/bin/env python3
"""Portable entry points for the independent PPT/trace content review package."""
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent
SCRIPTS = ROOT / 'tools' / 'content-review'
COMMANDS = {
    'review': 'review_lite.py',
    'trace': 'trace_input.py',
    'severity': 'review_severity.py',
    'archive': 'run_archive_qc.py',
    'export': 'export_archive_qc.py',
}


def main():
    args = sys.argv[1:]
    if not args or args[0] in ('-h', '--help'):
        print('usage: python hallucination_qc.py {review,trace,severity,archive,export,test} [arguments]')
        print('Run a command with --help for its native options. See README.md for complete workflows.')
        return 0
    command = args.pop(0)
    if command == 'test':
        return subprocess.call([sys.executable, '-m', 'unittest', 'discover', '-s',
                                str(SCRIPTS / 'tests'), '-p', 'test_*.py', *args], cwd=ROOT)
    if command not in COMMANDS:
        print('unknown command: ' + command, file=sys.stderr)
        return 2
    # Preserve caller cwd so user-supplied relative input/output paths keep their meaning.
    return subprocess.call([sys.executable, str(SCRIPTS / COMMANDS[command]), *args])


if __name__ == '__main__':
    sys.exit(main())
