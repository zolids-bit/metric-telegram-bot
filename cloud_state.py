"""Persist only the report SQLite database on a private GitHub state branch.

GitHub Actions supplies Git credentials through checkout. No credentials are
accepted, logged, copied into the state branch, or passed on command lines here.
"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile


BRANCH = 'refs/heads/metric-state'
DATABASE_NAME = 'metric.sqlite3'
MAX_DATABASE_BYTES = 100 * 1024 * 1024


class StateError(RuntimeError):
    """A controlled error which contains no Git/provider exception payloads."""


def git(repo, *args, data=None, allow_missing=False, env=None):
    try:
        result = subprocess.run(
            ['git', '-C', str(repo), *args], input=data, capture_output=True,
            timeout=120, check=False, env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise StateError('Git state operation could not complete') from None
    if result.returncode == 2 and allow_missing:
        return None
    if result.returncode:
        # Git can echo credential-bearing remote URLs; never include its output.
        raise StateError('Git state operation failed; previous cloud state was not replaced')
    return result.stdout


def remote_commit(repo):
    output = git(repo, 'ls-remote', '--exit-code', '--heads', 'origin', BRANCH,
                 allow_missing=True)
    if output is None:
        return None
    try:
        rows = output.decode('ascii').strip().splitlines()
        commit, ref = rows[0].split()
    except (UnicodeError, IndexError, ValueError):
        raise StateError('Cloud state branch response was malformed') from None
    if len(rows) != 1 or ref != BRANCH or not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise StateError('Cloud state branch response was malformed')
    return commit


def paths(repo):
    repo = Path(repo).resolve()
    directory = (repo / 'data').resolve()
    if not directory.is_relative_to(repo):
        raise StateError('State directory must stay inside the repository')
    directory.mkdir(parents=True, exist_ok=True)
    database, marker = directory / DATABASE_NAME, directory / '.cloud-state.json'
    if database.is_symlink() or marker.is_symlink():
        raise StateError('Cloud state files cannot be symbolic links')
    return database, marker


def check_database(path):
    if not path.is_file() or path.stat().st_size > MAX_DATABASE_BYTES:
        raise StateError('Cloud database is missing or exceeds the size limit')
    with path.open('rb') as source:
        if source.read(16) != b'SQLite format 3\x00':
            raise StateError('Cloud database integrity check failed')
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
            if connection.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise StateError('Cloud database integrity check failed')
    except sqlite3.Error:
        raise StateError('Cloud database integrity check failed') from None


def restore(repo):
    database, marker = paths(repo)
    if database.exists() or marker.exists():
        raise StateError('Restore requires a clean data directory; existing local state was preserved')
    commit = remote_commit(repo)
    if commit is not None:
        git(repo, 'fetch', '--no-tags', '--depth=1', 'origin', BRANCH)
        fetched = git(repo, 'rev-parse', 'FETCH_HEAD').decode('ascii').strip()
        if fetched != commit:
            raise StateError('Cloud state changed while restoring; retry from a clean checkout')
        # Only the named database is ever restored, rather than an arbitrary tree.
        blob = git(repo, 'show', f'{commit}:{DATABASE_NAME}')
        if len(blob) > MAX_DATABASE_BYTES:
            raise StateError('Cloud database exceeds the size limit')
        with tempfile.TemporaryDirectory(prefix='metric-restore-', dir=database.parent) as temporary:
            candidate = Path(temporary) / DATABASE_NAME
            candidate.write_bytes(blob)
            check_database(candidate)
            candidate.replace(database)
    marker.write_text(json.dumps({'branch': BRANCH, 'commit': commit}), encoding='utf-8')
    return 'restored' if commit is not None else 'first_run'


def save(repo):
    database, marker = paths(repo)
    if not marker.is_file():
        raise StateError('Cloud state must be restored successfully before it can be saved')
    try:
        state = json.loads(marker.read_text(encoding='utf-8'))
        expected = state['commit']
    except (OSError, ValueError, KeyError, TypeError):
        raise StateError('Cloud state restore marker is invalid') from None
    if state.get('branch') != BRANCH or (expected is not None and
            (not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{40}', expected))):
        raise StateError('Cloud state restore marker is invalid')
    if not database.exists():
        return 'no_database_created'
    check_database(database)
    if remote_commit(repo) != expected:
        raise StateError('Cloud state changed after restore; refusing to overwrite it')
    # SQLite's backup API captures a consistent database even when WAL is enabled.
    with tempfile.TemporaryDirectory(prefix='metric-save-', dir=database.parent) as temporary:
        candidate = Path(temporary) / DATABASE_NAME
        try:
            with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as source:
                with closing(sqlite3.connect(candidate)) as destination:
                    source.backup(destination)
        except sqlite3.Error:
            raise StateError('Could not create a consistent cloud database backup') from None
        check_database(candidate)
        blob = git(repo, 'hash-object', '-w', '--stdin', data=candidate.read_bytes()).decode('ascii').strip()
    tree = git(repo, 'mktree', data=f'100644 blob {blob}\t{DATABASE_NAME}\n'.encode('ascii')).decode('ascii').strip()
    if expected is not None:
        previous_tree = git(repo, 'rev-parse', f'{expected}^{{tree}}').decode('ascii').strip()
        if previous_tree == tree:
            return 'unchanged'
    environment = os.environ.copy()
    environment.update({
        'GIT_AUTHOR_NAME': 'Metric report state',
        'GIT_AUTHOR_EMAIL': 'metric-state@users.noreply.github.com',
        'GIT_COMMITTER_NAME': 'Metric report state',
        'GIT_COMMITTER_EMAIL': 'metric-state@users.noreply.github.com',
    })
    parent = ['-p', expected] if expected is not None else []
    commit = git(repo, 'commit-tree', tree, *parent,
                 data=b'Persist Metric daily report state\n', env=environment).decode('ascii').strip()
    # A normal push rejects races; no force push is permitted.
    git(repo, 'push', '--porcelain', 'origin', f'{commit}:{BRANCH}')
    marker.write_text(json.dumps({'branch': BRANCH, 'commit': commit}), encoding='utf-8')
    return 'saved'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('restore', 'save'))
    args = parser.parse_args()
    try:
        outcome = globals()[args.operation](Path(__file__).parent)
        print(f'Cloud state: {outcome}')
    except StateError as error:
        print(f'Cloud state failed: {error}')
        raise SystemExit(1) from None
    except Exception as error:
        print(f'Cloud state failed ({type(error).__name__}); no success reported')
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
