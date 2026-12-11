import unittest
from pathlib import Path
import tempfile

from app.db import DB, log_event
from app.notifications import is_actionable, list_notifications, mark_all_read, unread_count


class NotificationTests(unittest.TestCase):
    def test_ancestry_recheck_only_closes_ancestry_protection(self):
        log_event(self.db, 1, 'blocked', 'me/demo 检测到 2 个上游没有的提交，已暂停同步。')
        log_event(self.db, 1, 'blocked', 'me/demo 同步前备份失败')
        log_event(self.db, 1, 'check', 'me/demo 重新检测通过；仍保持暂停，恢复同步需手动操作。')
        active = list_notifications(self.db)
        self.assertEqual(len(active), 1)
        self.assertIn('备份失败', active[0]['message'])
        self.assertEqual(len(list_notifications(self.db, state='resolved')), 1)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = DB(Path(self.tmp.name) / "notifications.db")
        self.addCleanup(self.db.close)

    def test_only_actionable_events_are_unread_and_manual_actions_are_quiet(self):
        log_event(self.db, None, "blocked", "demo 已暂停")
        log_event(self.db, None, "check", "demo 已修改设置")
        log_event(self.db, None, "blocked", "demo 异常删除保护：删除比例超过 50%")
        log_event(self.db, None, "error", "备份失败")
        self.assertEqual(unread_count(self.db), 2)
        self.assertEqual([row["kind"] for row in list_notifications(self.db)], ["error", "blocked"])

    def test_mark_all_read_is_idempotent_and_new_event_is_unread(self):
        log_event(self.db, None, "error", "第一次错误")
        self.assertEqual(mark_all_read(self.db), 1)
        self.assertEqual(unread_count(self.db), 0)
        self.assertEqual(mark_all_read(self.db), 1)
        log_event(self.db, None, "auth", "认证失败")
        self.assertEqual(unread_count(self.db), 1)

    def test_user_action_filter_does_not_hide_engine_failures(self):
        self.assertFalse(is_actionable({"kind": "blocked", "message": "demo 已恢复"}))
        self.assertTrue(is_actionable({"kind": "blocked", "message": "demo 强制同步结果未确认"}))
        self.assertTrue(is_actionable({"kind": "auth", "message": "认证失败"}))

    def test_guard_pauses_stay_visible_while_manual_pauses_are_quiet(self):
        for message in ("me/demo 已暂停", "me/demo 已恢复",
                        "me/demo 同步方式切换为独立维护（禁止同步上游）",
                        "me/demo 已请求回滚到 abc，同步已暂停",
                        "me/demo 批量操作：暂停同步", "me/demo 已移出管理（GitHub 仓库未改动）"):
            log_event(self.db, None, "blocked", message)
        guards = ["me/demo 的上游变为 new/demo，已暂停等待确认",
                  "me/demo 默认分支变更，已暂停等待确认",
                  "me/demo 强制同步结果未确认，已暂停；请核对 GitHub 分支"]
        for message in guards:
            log_event(self.db, None, "blocked", message)
        self.assertEqual(unread_count(self.db), len(guards))
        self.assertEqual([row["message"] for row in list_notifications(self.db)], guards[::-1])


class IncidentTests(unittest.TestCase):
    setUp = NotificationTests.setUp
    def repo(self, name="demo"):
        from app.db import insert_repository
        return insert_repository(self.db, owner="me", name=name,
                                 full_name=f"me/{name}", upstream_full_name=f"up/{name}")

    def test_auth_setup_and_recovery_are_not_failures(self):
        for message in ("管理员密码已设置", "管理员密码已修改", "GitHub App 已创建：demo",
                        "GitHub App 已安装到 me", "已断开 GitHub 连接（App 安装本身需在 GitHub 上卸载）",
                        "GitHub 连接已恢复"):
            log_event(self.db, None, "auth", message)
        self.assertEqual(list_notifications(self.db, state="all"), [])
        self.assertEqual(unread_count(self.db), 0)

    def test_repeated_transient_errors_merge_with_latest_raw_details(self):
        log_event(self.db, None, "error", "检查失败：GraphQL -> 502: gateway A")
        log_event(self.db, None, "error", "检查失败：GraphQL -> 503: gateway B")
        rows = list_notifications(self.db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["count"], 2)
        self.assertIn("gateway B", rows[0]["message"])
        self.assertEqual(unread_count(self.db), 1)
        mark_all_read(self.db)
        log_event(self.db, None, "error", "检查失败：GraphQL -> 502: gateway C")
        self.assertEqual(unread_count(self.db), 1)
        self.assertEqual(list_notifications(self.db)[0]["count"], 3)

    def test_success_moves_incident_into_history_and_recurrence_is_separate(self):
        repo_id = self.repo()
        log_event(self.db, repo_id, "error", "me/demo 同步失败：HTTP 503")
        log_event(self.db, repo_id, "error", "me/demo 同步失败：HTTP 503")
        log_event(self.db, repo_id, "synced", "me/demo 已与上游一致")
        self.assertEqual(list_notifications(self.db), [])
        self.assertEqual(unread_count(self.db), 0)
        history = list_notifications(self.db, state="resolved")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["count"], 2)
        self.assertEqual(history[0]["state"], "resolved")
        self.assertIsNotNone(history[0]["resolved_at"])
        log_event(self.db, repo_id, "error", "me/demo 同步失败：HTTP 503")
        self.assertEqual(list_notifications(self.db)[0]["count"], 1)
        self.assertEqual(len(list_notifications(self.db, state="all")), 2)

    def test_resume_and_success_in_another_repo_do_not_fake_recovery(self):
        repo_id, other = self.repo(), self.repo("other")
        log_event(self.db, repo_id, "blocked", "me/demo 异常删除保护")
        log_event(self.db, repo_id, "check", "me/demo 已恢复")
        log_event(self.db, repo_id, "check", "me/demo 同步方式切换为安全同步")
        log_event(self.db, other, "synced", "me/other 已与上游一致")
        self.db.run("UPDATE repositories SET status='pending',last_error=NULL WHERE id=?", (repo_id,))
        self.assertEqual(len(list_notifications(self.db)), 1)

    def test_only_confirmed_system_recovery_closes_dependency_errors(self):
        repo_id = self.repo()
        log_event(self.db, None, "error", "检查失败：GraphQL -> 502: bad gateway")
        log_event(self.db, None, "error", "GitHub 限流：API rate limit exceeded")
        log_event(self.db, None, "auth", "GitHub 认证失败：Bad credentials")
        log_event(self.db, None, "error", "备份目录磁盘空间不足")
        log_event(self.db, repo_id, "error", "me/demo 同步失败：HTTP 503")
        log_event(self.db, None, "check", "空闲等待")
        self.assertEqual(len(list_notifications(self.db)), 5)
        log_event(self.db, None, "recovered", "GitHub 检查已恢复")
        rows = list_notifications(self.db)
        self.assertEqual({row["message"] for row in rows},
                         {"备份目录磁盘空间不足", "me/demo 同步失败：HTTP 503"})
        self.assertEqual(len(list_notifications(self.db, state="resolved")), 3)

    def test_legacy_auth_recovery_does_not_resolve_generic_system_errors(self):
        log_event(self.db, None, "auth", "GitHub 认证失败：Bad credentials")
        log_event(self.db, None, "error", "检查失败：GraphQL -> 503: unavailable")
        log_event(self.db, None, "auth", "GitHub 连接已恢复")
        self.assertEqual([row["kind"] for row in list_notifications(self.db)], ["error"])
        self.assertEqual(len(list_notifications(self.db, state="resolved")), 1)

    def test_successful_restore_resolves_repo_failure_but_request_does_not(self):
        repo_id = self.repo()
        log_event(self.db, repo_id, "error", "备份回滚失败")
        log_event(self.db, repo_id, "check", "me/demo 已请求回滚到 abc，同步已暂停")
        self.assertEqual(unread_count(self.db), 1)
        log_event(self.db, repo_id, "check", "me/demo 已回滚至服务器备份提交 abc；保持暂停同步。")
        self.assertEqual(unread_count(self.db), 0)
        self.assertEqual(len(list_notifications(self.db, state="resolved")), 1)

    def test_frequent_audit_events_do_not_displace_an_unresolved_failure(self):
        log_event(self.db, None, "error", "检查失败：HTTP 503")
        for _ in range(600):
            log_event(self.db, None, "check", "正常操作")
        self.assertEqual(unread_count(self.db), 1)

    def test_many_successful_syncs_cannot_evict_an_old_active_failure(self):
        repo_id, other_id = self.repo(), self.repo("other")
        log_event(self.db, repo_id, "error", "me/demo 同步失败：HTTP 503")
        conn = self.db.connect()
        conn.executemany("INSERT INTO events(repo_id,at,kind,message) VALUES(?,?,'synced',?)",
                         [(other_id, "2026-12-01T00:00:00+00:00", "me/other 已与上游一致")] * 5001)
        conn.commit()
        self.assertEqual(unread_count(self.db), 1)
        self.assertEqual(list_notifications(self.db)[0]["repo_id"], repo_id)
        log_event(self.db, repo_id, "synced", "me/demo 已与上游一致")
        self.assertEqual(unread_count(self.db), 0)
        self.assertEqual(len(list_notifications(self.db, state="resolved")), 1)


if __name__ == "__main__":
    unittest.main()
