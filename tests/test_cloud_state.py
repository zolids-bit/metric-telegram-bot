"""Local-only Git/SQLite persistence tests; all financial rows are synthetic."""

import json
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import cloud_state


class CloudStateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='metric-state-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.remote = self.root / 'origin.git'
        self.repo = self.root / 'source'
        self.repo.mkdir()
        self.run_git(self.root, 'init', '--bare', str(self.remote))
        self.run_git(self.repo, 'init', '--initial-branch=main')
        self.run_git(self.repo, 'remote', 'add', 'origin', str(self.remote))

    def run_git(self, repo, *args):
        result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, check=False)
        if result.returncode:
            self.fail('Local synthetic Git fixture failed')
        return result.stdout

    def make_database(self, repo=None, value='synthetic first daily report'):
        database, _ = cloud_state.paths(repo or self.repo)
        with closing(sqlite3.connect(database)) as connection:
            connection.execute('CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY, body TEXT)')
            connection.execute('INSERT INTO reports(body) VALUES (?)', (value,))
            connection.commit()
        return database

    def fresh_checkout(self, name='next-source'):
        repo = self.root / name
        repo.mkdir()
        self.run_git(repo, 'init', '--initial-branch=main')
        self.run_git(repo, 'remote', 'add', 'origin', str(self.remote))
        return repo

    def test_first_run_save_restore_and_unchanged_round_trip(self):
        self.assertEqual(cloud_state.restore(self.repo), 'first_run')
        database = self.make_database()
        # This file must never enter the isolated state tree.
        (self.repo / '.env').write_text('SYNTHETIC_TEST_SECRET=never-upload', encoding='utf-8')
        self.assertEqual(cloud_state.save(self.repo), 'saved')
        commit = cloud_state.remote_commit(self.repo)
        names = self.run_git(self.repo, 'ls-tree', '--name-only', commit).decode().splitlines()
        self.assertEqual(names, ['metric.sqlite3'])
        self.assertEqual(cloud_state.save(self.repo), 'unchanged')
        other = self.fresh_checkout()
        self.assertEqual(cloud_state.restore(other), 'restored')
        restored, _ = cloud_state.paths(other)
        with closing(sqlite3.connect(restored)) as connection:
            self.assertEqual(connection.execute('SELECT body FROM reports').fetchall(),
                             [('synthetic first daily report',)])
        # SQLite backup preserves content, not the source header's change counter.
        cloud_state.check_database(restored)

    def test_remote_change_is_not_overwritten(self):
        cloud_state.restore(self.repo)
        self.make_database()
        cloud_state.save(self.repo)
        other = self.fresh_checkout()
        cloud_state.restore(other)
        self.make_database(other, 'synthetic concurrently saved report')
        cloud_state.save(other)
        self.make_database(self.repo, 'synthetic stale report')
        with self.assertRaisesRegex(cloud_state.StateError, 'changed after restore'):
            cloud_state.save(self.repo)

    def test_missing_database_after_report_failure_does_not_create_state(self):
        cloud_state.restore(self.repo)
        self.assertEqual(cloud_state.save(self.repo), 'no_database_created')
        self.assertIsNone(cloud_state.remote_commit(self.repo))

    def test_missing_restore_and_existing_local_state_fail_closed(self):
        database = self.make_database()
        with self.assertRaisesRegex(cloud_state.StateError, 'restored successfully'):
            cloud_state.save(self.repo)
        original = database.read_bytes()
        with self.assertRaisesRegex(cloud_state.StateError, 'existing local state was preserved'):
            cloud_state.restore(self.repo)
        self.assertEqual(database.read_bytes(), original)

    def test_invalid_or_empty_database_cannot_be_uploaded(self):
        cloud_state.restore(self.repo)
        database, _ = cloud_state.paths(self.repo)
        for payload in (b'', b'not a SQLite database'):
            with self.subTest(payload=payload):
                database.write_bytes(payload)
                with self.assertRaisesRegex(cloud_state.StateError, 'integrity'):
                    cloud_state.save(self.repo)
        self.assertIsNone(cloud_state.remote_commit(self.repo))

    def test_git_failure_never_exposes_remote_credentials(self):
        failure = Mock(returncode=128, stdout=b'', stderr=b'https://SYNTHETIC_SECRET@example.invalid')
        with patch('cloud_state.subprocess.run', return_value=failure):
            with self.assertRaises(cloud_state.StateError) as error:
                cloud_state.remote_commit(self.repo)
        self.assertNotIn('SYNTHETIC_SECRET', str(error.exception))

    def test_invalid_restore_marker_is_not_treated_as_first_run(self):
        cloud_state.restore(self.repo)
        self.make_database()
        _, marker = cloud_state.paths(self.repo)
        marker.write_text(json.dumps({'branch': cloud_state.BRANCH, 'commit': 'bad'}))
        with self.assertRaisesRegex(cloud_state.StateError, 'marker is invalid'):
            cloud_state.save(self.repo)


if __name__ == '__main__':
    unittest.main()
