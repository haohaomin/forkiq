"""Deadline-driven retries and worker liveness without excess API polling."""
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from app import engine
from app.db import DB, insert_repository
from test_engine import StubGitHub, node


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = DB(Path(self.tmp.name) / 'forkiq.db')
        self.addCleanup(self.db.close)
        self.db.set_setting('auto_discover', '0')
        self.db.set_setting('check_interval', '1800')
        self.repo_id = insert_repository(self.db, owner='me', name='demo', full_name='me/demo',
                                         upstream_full_name='up/demo', node_id='N1')
        self.now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
        self.stamp = self.now.isoformat()
        self.db.run("UPDATE repositories SET status='synced',last_check_at=?", (self.stamp,))
        self.db.run("INSERT INTO repository_backups(repo_id,full_name,fork_sha,status,created_at,updated_at) "
                    "VALUES(?,?,?,'ready',?,?)", (self.repo_id, 'me/demo', 'a' * 40, self.stamp, self.stamp))

    def row(self):
        return self.db.one('SELECT * FROM repositories WHERE id=?', (self.repo_id,))

    def test_error_deadline_is_ten_minutes_with_thirty_minute_normal_interval(self):
        self.assertEqual(engine._next_worker_delay(self.db, self.now), 1800)
        self.db.run("UPDATE repositories SET status='error'")
        schedule = engine.repository_schedule(self.db, self.row(), self.now)
        self.assertEqual(schedule['reason'], 'retry')
        self.assertEqual(schedule['next_check_at'], (self.now + timedelta(minutes=10)).isoformat())
        self.assertEqual(engine._next_worker_delay(self.db, self.now), 600)
        self.assertEqual(engine._next_worker_delay(self.db, self.now + timedelta(minutes=9)), 60)

    def test_retry_is_not_delayed_by_another_repository(self):
        other = insert_repository(self.db, owner='me', name='other', full_name='me/other',
                                  upstream_full_name='up/other', node_id='N2')
        self.db.run("UPDATE repositories SET status='error',last_check_at=? WHERE id=?", (self.stamp, other))
        self.assertEqual(engine._next_worker_delay(self.db, self.now), 600)
        self.db.run('UPDATE repositories SET check_interval=300 WHERE id=?', (self.repo_id,))
        self.assertEqual(engine._next_worker_delay(self.db, self.now), 300)

    def test_due_filter_skips_error_graphql_until_retry_time(self):
        recent = datetime.now(timezone.utc).isoformat()
        self.db.run("UPDATE repositories SET status='error',last_check_at=?", (recent,))
        client = StubGitHub()
        client.nodes['N1'] = node('N1', 'me/demo', 'up/demo', 'a' * 40, 'a' * 40)
        engine.run_cycle(self.db, client)
        self.assertEqual(client.calls, [])
        self.db.run('UPDATE repositories SET sync_requested=1')
        engine.run_cycle(self.db, client)
        self.assertEqual(self.row()['status'], 'synced')
        self.assertTrue(any(call[0] == 'graphql' for call in client.calls))

    def test_paused_with_baseline_has_no_poll_and_no_sync_deadline(self):
        self.db.run("UPDATE repositories SET enabled=0,status='paused'")
        schedule = engine.repository_schedule(self.db, self.row(), self.now)
        self.assertIsNone(schedule['next_check_at'])
        client = StubGitHub()
        engine.run_cycle(self.db, client)
        self.assertEqual(client.calls, [])

    def test_failed_paused_baseline_is_backed_off_without_resuming_sync(self):
        self.db.run("DELETE FROM repository_backups")
        self.db.run("UPDATE repositories SET enabled=0,status='paused',last_check_at=NULL")
        client = StubGitHub()
        client.nodes['N1'] = node('N1', 'me/demo', 'up/demo', 'a' * 40, 'b' * 40)
        with mock.patch.object(engine, 'ensure_backup', return_value={'status': 'error'}) as backup:
            engine.run_cycle(self.db, client)
            before = list(client.calls)
            engine.run_cycle(self.db, client)
        backup.assert_called_once()
        self.assertEqual(client.calls, before)
        self.assertEqual(self.row()['enabled'], 0)
        self.assertEqual(self.row()['status'], 'paused')

    def test_hourly_discovery_wakes_even_with_daily_repository_interval(self):
        self.db.set_setting('check_interval', '86400')
        self.db.set_setting('auto_discover', '1')
        self.db.set_setting('last_discover_at', self.stamp)
        self.assertEqual(engine._next_worker_delay(self.db, self.now), 3600)

    def test_external_failure_retries_independently_and_manual_request_bypasses(self):
        self.db.set_setting('auto_discover', '1')
        worker = engine.Worker(self.tmp.name, '/unused.pem')
        client = mock.Mock()
        client.installation_repos.side_effect = RuntimeError('GitHub 503')
        with mock.patch.object(engine, 'client_from_settings', return_value=client):
            worker._tick(self.db)
            retry = datetime.fromisoformat(self.db.get_setting('system_retry_at'))
            self.assertAlmostEqual((retry - datetime.now(timezone.utc)).total_seconds(), 600, delta=2)
            worker._tick(self.db)
            self.assertEqual(client.installation_repos.call_count, 1)
            worker._tick(self.db, manual=True)
            self.assertEqual(client.installation_repos.call_count, 2)
        self.assertEqual(worker.health()['dependency'], 'unavailable')
        self.db.run('UPDATE repositories SET sync_requested=1')
        schedule = engine.repository_schedule(self.db, self.row())
        self.assertEqual(schedule['reason'], 'service_retry')

    def test_empty_cycle_cannot_clear_fault_but_real_success_emits_recovery_once(self):
        self.db.set_setting('system_failure_active', '1')
        self.db.set_setting('auth_error', 'bad token')
        self.db.run("UPDATE repositories SET enabled=0,status='paused'")
        worker = engine.Worker(self.tmp.name, '/unused.pem')
        client = StubGitHub()
        client.nodes['N1'] = node('N1', 'me/demo', 'up/demo', 'a' * 40, 'a' * 40)
        with mock.patch.object(engine, 'client_from_settings', return_value=client):
            worker._tick(self.db)
            self.assertEqual(self.db.get_setting('auth_error'), 'bad token')
            self.assertEqual(self.db.get_setting('system_failure_active'), '1')
            self.assertEqual(client.calls, [])
            self.db.run("UPDATE repositories SET enabled=1,status='pending',sync_requested=1")
            worker._tick(self.db)
            self.assertEqual(self.db.get_setting('auth_error'), '')
            self.assertEqual(self.db.get_setting('system_failure_active'), '0')
            worker._tick(self.db)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM events WHERE kind='recovered'")['n'], 1)

    def test_legacy_system_fault_recovers_after_real_success_once(self):
        from app.db import log_event
        from app.notifications import list_notifications
        log_event(self.db, None, 'error', '检查失败：GraphQL -> 502')
        self.db.run("UPDATE repositories SET status='pending',sync_requested=1")
        worker = engine.Worker(self.tmp.name, '/unused.pem')
        client = StubGitHub()
        client.nodes['N1'] = node('N1', 'me/demo', 'up/demo', 'a' * 40, 'a' * 40)
        self.assertEqual(len(list_notifications(self.db)), 1)
        with mock.patch.object(engine, 'client_from_settings', return_value=client):
            worker._tick(self.db)
            self.db.run('UPDATE repositories SET sync_requested=1')
            worker._tick(self.db)
        self.assertEqual(list_notifications(self.db), [])
        self.assertEqual(len(list_notifications(self.db, state='resolved')), 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM events WHERE kind='recovered'")['n'], 1)
        with mock.patch.object(self.db, 'all', side_effect=AssertionError('must not rescan')):
            self.assertFalse(engine._system_failure_pending(self.db))

    def test_legacy_recovered_and_unrelated_events_do_not_emit_false_recovery(self):
        from app.db import log_event
        from app.notifications import SYSTEM_RECOVERY
        log_event(self.db, None, 'error', '检查失败：GraphQL -> 502')
        log_event(self.db, None, 'recovered', SYSTEM_RECOVERY)
        log_event(self.db, None, 'auth', 'GitHub App 已安装到 me')
        log_event(self.db, None, 'error', '系统磁盘空间不足')
        self.assertFalse(engine._system_failure_pending(self.db))
        self.assertEqual(self.db.get_setting('system_failure_active'), '0')

    def test_repository_activity_does_not_hide_legacy_system_failure(self):
        from app.db import log_event
        log_event(self.db, None, 'error', '检查失败：GraphQL -> 502')
        conn = self.db.connect()
        conn.executemany('INSERT INTO events(repo_id,at,kind,message) VALUES(?,?,?,?)',
                         [(self.repo_id, self.stamp, 'synced', '正常同步')] * 5001)
        conn.commit()
        self.assertTrue(engine._system_failure_pending(self.db))
        self.assertEqual(self.db.get_setting('system_failure_active'), '1')

    def test_stop_before_cycle_performs_no_github_requests(self):
        self.db.run("UPDATE repositories SET status='pending',sync_requested=1")
        client = StubGitHub()
        engine.run_cycle(self.db, client, stop_requested=lambda: True)
        self.assertEqual(client.calls, [])
        self.assertEqual(self.row()['sync_requested'], 1)

    def test_naive_and_invalid_saved_timestamps_do_not_crash_scheduler(self):
        for timestamp in ('2026-12-11T12:00:00', 'not a timestamp'):
            self.db.run('UPDATE repositories SET last_check_at=?', (timestamp,))
            self.assertIsInstance(engine._next_worker_delay(self.db, self.now), (int, float))


class WorkerHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.worker = engine.Worker(self.tmp.name, '/unused.pem')

    def test_dead_thread_and_lock_conflict_are_unhealthy(self):
        self.assertFalse(self.worker.health()['healthy'])
        self.worker._record_health(status='waiting')
        self.assertEqual(self.worker.health()['status'], 'stopped')
        with mock.patch.object(engine.fcntl, 'flock', side_effect=OSError('locked')):
            self.worker.run()
        self.assertFalse(self.worker.health()['healthy'])
        self.assertEqual(self.worker.health()['status'], 'lock_conflict')

    def test_external_error_is_not_worker_failure_but_missing_progress_is(self):
        with mock.patch.object(self.worker, 'is_alive', return_value=True), \
             mock.patch.object(engine.time, 'monotonic', return_value=100):
            self.worker._record_health(status='waiting', dependency='unavailable')
            self.assertTrue(self.worker.health()['healthy'])
        with mock.patch.object(self.worker, 'is_alive', return_value=True), \
             mock.patch.object(engine.time, 'monotonic', return_value=100 + self.worker.STALE_SECONDS + 1):
            self.assertFalse(self.worker.health()['healthy'])
            self.assertEqual(self.worker.health()['status'], 'stalled')

    def test_stop_wakes_sleeping_thread_promptly(self):
        waiting = threading.Event()
        original_wait = self.worker._wait
        def wait(delay):
            waiting.set()
            return original_wait(delay)
        with mock.patch.object(self.worker, '_tick'), \
             mock.patch.object(engine, '_next_worker_delay', return_value=86400), \
             mock.patch.object(self.worker, '_wait', side_effect=wait):
            self.worker.start()
            try:
                self.assertTrue(waiting.wait(1))
                self.worker.stop()
                self.worker.join(timeout=1)
                self.assertFalse(self.worker.is_alive())
                self.assertFalse(self.worker.health()['healthy'])
            finally:
                self.worker.stop()
                self.worker.join(timeout=1)

    def test_request_during_tick_is_preserved_for_next_iteration(self):
        calls = []
        def tick(db, manual=False):
            calls.append(manual)
            if len(calls) == 1:
                self.worker.request_sync()
            else:
                self.worker.stop()
        with mock.patch.object(self.worker, '_tick', side_effect=tick), \
             mock.patch.object(engine, '_next_worker_delay', return_value=86400):
            self.worker.start()
            try:
                self.worker.join(timeout=1)
                self.assertEqual(calls, [False, True])
            finally:
                self.worker.stop()
                self.worker.join(timeout=1)

    def test_idle_heartbeat_staleness_is_detected_sooner_than_long_git_work(self):
        with mock.patch.object(self.worker, 'is_alive', return_value=True), \
             mock.patch.object(engine.time, 'monotonic', return_value=0):
            self.worker._record_health(status='waiting')
        with mock.patch.object(self.worker, 'is_alive', return_value=True), \
             mock.patch.object(engine.time, 'monotonic', return_value=91):
            self.assertEqual(self.worker.health()['status'], 'stalled')
            self.assertFalse(self.worker.health()['healthy'])

    def test_idle_heartbeats_do_not_run_github_checks(self):
        clock = [0]
        waits = []
        def wait(timeout):
            waits.append(timeout)
            clock[0] += timeout
            return False
        with mock.patch.object(engine.time, 'monotonic', side_effect=lambda: clock[0]), \
             mock.patch.object(self.worker.wake, 'wait', side_effect=wait), \
             mock.patch.object(self.worker, '_tick') as tick:
            self.worker._wait(120)
        self.assertEqual(waits, [30, 30, 30, 30])
        tick.assert_not_called()
        self.assertEqual(self.worker._heartbeat_monotonic, 120)


if __name__ == '__main__':
    unittest.main()
