import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.db import DB, insert_repository
from app.repository_view import group_repositories, present_repositories, recheck_protection


class RepositoryViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = DB(Path(self.tmp.name) / 'test.db')
        self.addCleanup(self.db.close)
        self.id = insert_repository(self.db, owner='me', name='sync', full_name='me/sync', upstream_full_name='up/project')
        self.db.run("UPDATE repositories SET status='guarded',pause_reason='guard',enabled=0 WHERE id=?", (self.id,))
        self.client = mock.Mock(spec=['get_repo', 'get_ref', 'compare'])
        self.client.get_repo.return_value = {'full_name': 'me/sync', 'fork': True, 'default_branch': 'main',
                                            'parent': {'full_name': 'up/project', 'default_branch': 'main'}}
        self.client.get_ref.side_effect = lambda name, branch: 'a' * 40 if name == 'me/sync' else 'b' * 40
        self.client.compare.return_value = {'ahead_by': 2, 'behind_by': 0, 'merge_base_commit': {'sha': 'a' * 40}}

    def row(self):
        return self.db.one('SELECT * FROM repositories WHERE id=?', (self.id,))

    def test_recheck_passes_without_sync_or_mode_change(self):
        recheck_protection(self.db, self.client, self.row())
        row = self.row()
        self.assertEqual((row['status'], row['mode'], row['enabled'], row['sync_requested']), ('paused', 'safe', 0, 0))
        self.assertEqual((row['upstream_ahead'], row['fork_ahead']), (2, 0))

    def test_unique_commits_unknown_history_or_transport_failure_preserve_guard(self):
        for result in ({'ahead_by': 2, 'behind_by': 1, 'merge_base_commit': {'sha': 'a'*40}}, None, {}):
            with self.subTest(result=result):
                self.client.compare.return_value = result
                with self.assertRaises(ValueError):
                    recheck_protection(self.db, self.client, self.row())
                self.assertEqual(self.row()['status'], 'guarded')
        self.client.compare.side_effect = RuntimeError('502')
        with self.assertRaises(RuntimeError):
            recheck_protection(self.db, self.client, self.row())
        self.assertEqual(self.row()['status'], 'guarded')

    def test_parent_or_branch_change_remains_guarded(self):
        self.client.get_repo.return_value['parent']['full_name'] = 'other/project'
        with self.assertRaises(ValueError):
            recheck_protection(self.db, self.client, self.row())
        self.client.get_ref.assert_not_called()

    def test_force_unrelated_history_recheck_remains_disabled_and_read_only(self):
        self.db.run("UPDATE repositories SET mode='force',fork_ahead=5,upstream_ahead=7 WHERE id=?", (self.id,))
        self.client.compare.return_value = None
        notice = recheck_protection(self.db, self.client, self.row())
        row = self.row()
        self.assertEqual((row['mode'], row['status'], row['enabled'], row['sync_requested']),
                         ('force', 'paused', 0, 0))
        self.assertEqual((row['fork_sha'], row['upstream_sha']), ('a' * 40, 'b' * 40))
        self.assertEqual((row['fork_ahead'], row['upstream_ahead']), (None, None))
        self.assertIn('强制同步恢复后仍会检查备份和异常删除保护', notice)
        self.assertEqual([call[0] for call in self.client.mock_calls],
                         ['get_repo', 'get_ref', 'get_ref', 'compare', 'get_ref', 'get_ref'])

    def test_force_recheck_does_not_accept_malformed_comparison_or_network_error(self):
        self.db.run("UPDATE repositories SET mode='force' WHERE id=?", (self.id,))
        for comparison in ({}, [], {'ahead_by': 1}, {'ahead_by': -1, 'behind_by': 0},
                           {'ahead_by': 1, 'behind_by': True}):
            with self.subTest(comparison=comparison):
                self.client.compare.return_value = comparison
                with self.assertRaises(ValueError):
                    recheck_protection(self.db, self.client, self.row())
                self.assertEqual((self.row()['status'], self.row()['enabled']), ('guarded', 0))
        self.client.compare.side_effect = RuntimeError('HTTP 503')
        with self.assertRaises(RuntimeError):
            recheck_protection(self.db, self.client, self.row())
        self.assertEqual((self.row()['status'], self.row()['enabled']), ('guarded', 0))
        self.assertEqual(self.db.all('SELECT * FROM events'), [])

    def test_recheck_validates_both_sha_values_before_equality_or_comparison(self):
        self.db.run("UPDATE repositories SET mode='force' WHERE id=?", (self.id,))
        for invalid in (None, '', 'main', 'g' * 40, 'a' * 39, ['a' * 40]):
            for pair in ((invalid, 'b' * 40), ('a' * 40, invalid), (invalid, invalid)):
                with self.subTest(pair=pair):
                    self.client.get_ref.side_effect = list(pair)
                    with self.assertRaises(ValueError):
                        recheck_protection(self.db, self.client, self.row())
                    self.assertEqual((self.row()['status'], self.row()['enabled']), ('guarded', 0))
        self.client.compare.assert_not_called()

    def test_force_unrelated_history_recheck_rejects_changed_metadata(self):
        self.db.run("UPDATE repositories SET mode='force' WHERE id=?", (self.id,))
        self.client.compare.return_value = None
        original = self.client.get_repo.return_value
        changes = [None, [], {**original, 'fork': False}, {**original, 'archived': True},
                   {**original, 'full_name': 'me/other'}, {**original, 'default_branch': 'dev'},
                   {**original, 'parent': None}, {**original, 'parent': []},
                   {**original, 'parent': {'full_name': 'up/other', 'default_branch': 'main'}},
                   {**original, 'parent': {'full_name': 'up/project', 'default_branch': 'dev'}}]
        for payload in changes:
            with self.subTest(payload=payload):
                self.client.get_repo.return_value = payload
                with self.assertRaises(ValueError):
                    recheck_protection(self.db, self.client, self.row())
                self.assertEqual((self.row()['status'], self.row()['enabled']), ('guarded', 0))
        self.client.get_ref.assert_not_called()

    def test_force_unrelated_history_recheck_rejects_either_moving_head(self):
        self.db.run("UPDATE repositories SET mode='force' WHERE id=?", (self.id,))
        self.client.compare.return_value = None
        for refs in (['a' * 40, 'b' * 40, 'c' * 40],
                     ['a' * 40, 'b' * 40, 'a' * 40, 'c' * 40]):
            with self.subTest(refs=refs):
                self.client.get_ref.side_effect = refs
                with self.assertRaises(ValueError):
                    recheck_protection(self.db, self.client, self.row())
                self.assertEqual((self.row()['status'], self.row()['enabled']), ('guarded', 0))

    def test_force_unrelated_history_recheck_preserves_concurrent_restore(self):
        self.db.run("UPDATE repositories SET mode='force' WHERE id=?", (self.id,))
        original = self.row()
        def compare(*args):
            self.db.run("UPDATE repositories SET restore_backup_id=123,status='paused' WHERE id=?", (self.id,))
            return None
        self.client.compare.side_effect = compare
        with self.assertRaises(ValueError):
            recheck_protection(self.db, self.client, original)
        self.assertEqual((self.row()['restore_backup_id'], self.row()['status'], self.row()['enabled']),
                         (123, 'paused', 0))
        self.assertEqual(self.db.all('SELECT * FROM events'), [])

    def test_concurrent_mode_change_and_moving_heads_cannot_clear_guard(self):
        original = self.row()
        def compare(*args):
            self.db.run("UPDATE repositories SET mode='protected' WHERE id=?", (self.id,))
            return {'ahead_by': 1, 'behind_by': 0, 'merge_base_commit': {'sha': 'a'*40}}
        self.client.compare.side_effect = compare
        with self.assertRaises(ValueError):
            recheck_protection(self.db, self.client, original)
        self.assertEqual(self.row()['mode'], 'protected')
        self.assertEqual(self.row()['status'], 'guarded')
        self.client.compare.side_effect = None
        self.client.get_ref.side_effect = ['a'*40, 'b'*40, 'c'*40]
        with self.assertRaises(ValueError):
            recheck_protection(self.db, self.client, self.row())
        self.assertEqual(self.row()['status'], 'guarded')

    def test_purpose_is_independent_and_upstream_grouping_keeps_both_forks(self):
        custom = insert_repository(self.db, owner='me', name='custom', full_name='me/custom', upstream_full_name='up/project')
        self.db.run("UPDATE repositories SET purpose='develop' WHERE id=?", (custom,))
        rows = present_repositories(self.db, self.db.all('SELECT * FROM repositories'))
        self.assertEqual([row['purpose_label'] for row in rows], ['跟随上游', '自己维护'])
        self.assertEqual(rows[1]['mode'], 'safe')
        groups = group_repositories(rows)
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0]['repos']), 2)
        self.assertEqual(rows[0]['reason'], 'backup')
        self.assertEqual(rows[0]['enabled'], 0)

    def test_existing_protected_rows_are_not_reenabled_by_migration(self):
        self.db.run("UPDATE repositories SET mode='protected',status='paused',enabled=0 WHERE id=?", (self.id,))
        self.db.init()
        self.assertEqual((self.row()['mode'], self.row()['enabled']), ('protected', 0))
