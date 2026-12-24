"""Check a pull request or branch merged into a base branch, without touching your tree.

Each ref is merged into the base in a temporary git worktree and the project checks
run there: rustfmt, the Rust tests, the US patch-sync check and the validation
tests. GitHub pull requests can be given by number: `4` fetches pull/4/head from
origin for the run. The worktree starts at the base commit, so commit test changes
first to include them.

    python installer/tools/validation/check_merge.py 4 5
    python installer/tools/validation/check_merge.py --build pr-4 origin/some-branch
    python installer/tools/validation/check_merge.py --base main --clang-bin C:/LLVM/bin 4

On Windows the script loads the Visual Studio x64 developer environment when
VsDevCmd.bat is present, so `cl` is found for the native tests. It stops with an
error when `cl`, `clang` or `clang-cl` is missing, because the validation tests
would otherwise skip the native tests. Put `clang` and `clang-cl` on PATH or pass
--clang-bin.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def run(cmd, cwd, env=None, timeout=None):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True,
                          errors='replace', timeout=timeout)


def git(*args, cwd=ROOT, timeout=None):
    return run(['git', *args], cwd, timeout=timeout)


def vsdevcmd():
    if os.name != 'nt':
        return None
    pf = os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')
    vswhere = Path(pf) / 'Microsoft Visual Studio' / 'Installer' / 'vswhere.exe'
    if vswhere.is_file():
        out = run([str(vswhere), '-latest', '-products', '*', '-property', 'installationPath'], ROOT)
        for line in out.stdout.splitlines():
            path = line.strip()
            if path:
                bat = Path(path) / 'Common7' / 'Tools' / 'VsDevCmd.bat'
                if bat.is_file():
                    return bat
    return None


def build_env(clang_bin):
    """The environment the checks run in: current values plus the VS x64 variables."""
    env = os.environ.copy()
    bat = vsdevcmd()
    if bat:
        # cmd /s /c needs the doubled outer quotes when the command is a quoted .bat path.
        out = run(f'cmd /s /c ""{bat}" -arch=x64 -host_arch=x64 && set"', ROOT)
        for line in out.stdout.splitlines():
            key, sep, value = line.partition('=')
            if sep and key and ' ' not in key and not key.startswith('*'):
                env[key.upper()] = value
    if clang_bin:
        env['PATH'] = str(Path(clang_bin).resolve()) + os.pathsep + env.get('PATH', '')
    return env


def missing_tools(env):
    """Tools the native validation tests need; without them those tests skip."""
    return [tool for tool in ('cl', 'clang', 'clang-cl') if not shutil.which(tool, path=env.get('PATH'))]


def checks_for(do_build):
    checks = [
        ('rustfmt', ['cargo', 'fmt', '--check']),
        ('rust tests', ['cargo', 'test', '--locked']),
        ('US patch sync', [sys.executable, 'regions/BCUS98119/tools/check_sync.py', '..']),
        ('validation tests', [sys.executable, '-m', 'unittest', 'discover', '-s', 'tools/validation',
                              '-p', 'test_*.py']),
    ]
    if do_build:
        checks.append(('installer build', ['cargo', 'build', '--release', '--locked']))
    return checks


def fetch_pr_number(number):
    """Fetch pull/<number>/head from origin into a temporary ref; return the ref."""
    ref = f'refs/merge-check/pr-{number}'
    result = git('fetch', 'origin', f'+pull/{number}/head:{ref}')
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f'could not fetch PR {number}')
    return ref


def run_check(name, cmd, cwd, env, timeout):
    """Run one check; return (passed, report line)."""
    try:
        result = run(cmd, cwd=cwd, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f'{name}: timed out after {timeout}s'
    if result.returncode == 0:
        detail = f'{name}: ok'
        if name == 'validation tests':
            skipped = re.search(r'\(skipped=(\d+)\)', result.stderr)
            if skipped:
                detail += f' ({skipped.group(1)} skipped)'
        return True, detail
    tail = '\n'.join((result.stdout + result.stderr).strip().splitlines()[-25:])
    return False, f'{name}: FAILED (exit {result.returncode})\n{tail}'


def check_one(display, target, base, env, cargo_target, timeout, do_build):
    tmp = Path(tempfile.mkdtemp(prefix='merge-check-'))
    tree = tmp / 'tree'
    report = {'ref': display, 'status': 'PASS', 'details': []}
    try:
        added = git('worktree', 'add', '--detach', str(tree), base)
        if added.returncode != 0:
            report['status'] = 'ERROR'
            report['details'].append(added.stderr.strip() or added.stdout.strip())
            return report
        try:
            merged = run(['git', '-c', 'user.name=merge-check', '-c', 'user.email=merge-check@localhost',
                          'merge', '--no-edit', '--no-ff', '-m', f'merge-check {display}', target],
                         cwd=tree, timeout=timeout)
        except subprocess.TimeoutExpired:
            report['status'] = 'ERROR'
            report['details'].append(f'merge timed out after {timeout}s')
            return report
        if merged.returncode != 0:
            conflicts = git('diff', '--name-only', '--diff-filter=U', cwd=tree).stdout.split()
            report['status'] = 'CONFLICT'
            report['details'].append(', '.join(conflicts) if conflicts else merged.stderr.strip())
            return report
        check_env = dict(env, CARGO_TARGET_DIR=str(cargo_target))
        for name, cmd in checks_for(do_build):
            ok, detail = run_check(name, cmd, tree / 'installer', check_env, timeout)
            report['details'].append(detail)
            if not ok:
                report['status'] = 'FAIL'
        return report
    finally:
        git('worktree', 'remove', '--force', str(tree))
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('refs', nargs='+', help='PR numbers or git refs/branches to merge into --base')
    parser.add_argument('--base', default='main', help='base branch (default: main)')
    parser.add_argument('--build', action='store_true', help='also run cargo build --release --locked')
    parser.add_argument('--clang-bin', help='folder with clang.exe and clang-cl.exe for the native validation tests')
    parser.add_argument('--timeout', type=int, default=1800, help='seconds per step (default: 1800)')
    args = parser.parse_args()

    base_check = git('rev-parse', '--verify', '--quiet', f'{args.base}^{{commit}}')
    if base_check.returncode != 0:
        print(f'error: base ref {args.base!r} was not found', file=sys.stderr)
        return 2
    if args.clang_bin:
        clang = Path(args.clang_bin) / ('clang.exe' if os.name == 'nt' else 'clang')
        if not clang.is_file():
            print(f'error: --clang-bin has no {clang.name}: {clang}', file=sys.stderr)
            return 2

    env = build_env(args.clang_bin)
    if os.name == 'nt':
        missing = missing_tools(env)
        if missing:
            print('error: missing tools for the native validation tests: ' + ', '.join(missing), file=sys.stderr)
            print('       run from a VS x64 Developer Command Prompt and put clang and clang-cl'
                  ' on PATH (or pass --clang-bin).', file=sys.stderr)
            return 2

    shared = Path(tempfile.mkdtemp(prefix='merge-check-cargo-'))
    cargo_target = shared / 'target'
    reports = []
    try:
        for ref in args.refs:
            cleanup = None
            display = ref
            try:
                if re.fullmatch(r'#?\d+', ref):
                    number = ref.lstrip('#')
                    display = f'PR #{number}'
                    try:
                        target = fetch_pr_number(number)
                        cleanup = target
                    except RuntimeError as exc:
                        reports.append({'ref': display, 'status': 'ERROR', 'details': [str(exc)]})
                        print(f'{display}: ERROR', flush=True)
                        continue
                else:
                    target = ref
                    if git('rev-parse', '--verify', '--quiet', f'{target}^{{commit}}').returncode != 0:
                        print(f'{display}: not a git ref', file=sys.stderr)
                        reports.append({'ref': display, 'status': 'ERROR', 'details': ['unknown ref']})
                        continue
                print(f'checking {display} merged into {args.base} ...', flush=True)
                report = check_one(display, target, args.base, env, cargo_target, args.timeout, args.build)
            except Exception as exc:
                report = {'ref': display, 'status': 'ERROR', 'details': [str(exc)]}
            finally:
                if cleanup:
                    git('update-ref', '-d', cleanup)
            reports.append(report)
            print(f"  {report['status']}", flush=True)
    finally:
        shutil.rmtree(shared, ignore_errors=True)

    print()
    failed = False
    for report in reports:
        print(f"{report['ref']}: {report['status']}")
        for line in report['details']:
            for row in line.splitlines():
                print(f'    {row}')
        failed = failed or report['status'] != 'PASS'
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
