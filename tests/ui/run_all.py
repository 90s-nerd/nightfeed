"""Run every browser check, a few at a time, and show output only for failures."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic
import argparse
import os
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
PREVIEW = ROOT / '.test-preview'
TIMEOUT = 300


def run(script):
    started = monotonic()
    log = PREVIEW / 'logs' / f'{script.stem}.log'
    with log.open('w', encoding='utf-8') as output:
        try:
            code = subprocess.run([sys.executable, str(script)], cwd=ROOT, stdout=output, stderr=subprocess.STDOUT,
                                  env=os.environ | {'PYTHONIOENCODING': 'utf-8'}, timeout=TIMEOUT).returncode
        except subprocess.TimeoutExpired:
            output.write(f'\nTimed out after {TIMEOUT} seconds.\n')
            code = 1
    print(f"{'PASS' if code == 0 else 'FAIL'} {script.stem} ({monotonic() - started:.0f}s)", flush=True)
    return script.stem, code, log


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checks', nargs='*', help='check names such as check_auth; default: all')
    parser.add_argument('--jobs', type=int, default=2, help='checks to run at once (default: 2)')
    args = parser.parse_args()
    scripts = sorted((ROOT / 'tests/ui').glob('check_*.py'))
    unknown = set(args.checks) - {script.stem for script in scripts}
    if unknown:
        parser.error(f"unknown checks: {', '.join(sorted(unknown))}")
    if args.checks:
        scripts = [script for script in scripts if script.stem in args.checks]
    for folder in ('logs', 'refreshed-ui', 'mobile-push'):
        (PREVIEW / folder).mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max(1, args.jobs)) as pool:
        failures = [(name, log) for name, code, log in pool.map(run, scripts) if code]
    for name, log in failures:
        # Request logs are JSON or access lines; the traceback is what explains a failure.
        lines = [line for line in log.read_text(encoding='utf-8', errors='replace').splitlines()
                 if not line.startswith(('{"', '127.0.0.1 - -'))]
        print(f'\n===== {name} =====\n' + '\n'.join(lines[-60:]))
    print(f'\n{len(scripts) - len(failures)} of {len(scripts)} browser checks passed.')
    return bool(failures)


if __name__ == '__main__':
    sys.exit(main())
