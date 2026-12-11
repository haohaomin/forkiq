"""Current incidents and resolved history derived from the immutable event log."""
import re

from .errors import error_guidance

ACTIONABLE_KINDS = frozenset(("blocked", "error", "auth"))
USER_ACTION_PREFIXES = ("已请求回滚", "同步方式切换为", "批量操作：", "已移出管理")
AUTH_AUDIT_PREFIXES = ("管理员密码已", "GitHub App 已创建", "GitHub App 已安装", "已断开 GitHub 连接")
AUTH_RECOVERY = "GitHub 连接已恢复"
SYSTEM_RECOVERY = "GitHub 检查已恢复"


def is_actionable(event):
    """Only failures need attention; auth setup and recovery are audit events."""
    kind, message = event["kind"], event["message"] or ""
    if kind == "auth":
        return message != AUTH_RECOVERY and not message.startswith(AUTH_AUDIT_PREFIXES)
    if kind == "error":
        return True
    if kind != "blocked":
        return False
    _, separator, action = message.partition(" ")
    return not (separator and (action in ("已暂停", "已恢复")
                               or action.startswith(USER_ACTION_PREFIXES)))


def _system_dependency(event):
    return event["repo_id"] is None and (
        event["kind"] == "auth" or
        (event["message"] or "").startswith(("检查失败：", "GitHub 限流：")))


def _fingerprint(event):
    """Merge the same cause while retaining the latest unmodified evidence."""
    message = event["message"] or ""
    guidance = error_guidance(message)
    # Known transient responses differ in request IDs and gateway bodies.
    # Unknown failures use exact messages so unrelated causes stay distinct.
    cause = guidance["summary"] if guidance else message
    if not guidance:
        cause = re.sub(r"\s+", " ", cause).strip()
    return (event["repo_id"], event["kind"], cause)


def _incidents(db):
    # Bound failure history, not successful activity: thousands of normal syncs
    # must not evict an older unresolved fault. Fetch only the first matching
    # recovery after each candidate, preserving episode ordering and timestamps.
    rows = db.all(
        "WITH faults AS (SELECT * FROM events WHERE kind IN ('blocked','error','auth') "
        "ORDER BY id DESC LIMIT 5000), recoveries AS ("
        "SELECT (SELECT MIN(e.id) FROM events e WHERE e.id>f.id AND e.repo_id IS f.repo_id AND ("
        "(f.repo_id IS NOT NULL AND (e.kind='synced' OR "
        "(e.kind='check' AND instr(e.message, ' 已回滚至服务器备份提交 ')>0))) OR "
        "(f.repo_id IS NOT NULL AND f.kind='blocked' AND e.kind='check' "
        "AND instr(e.message, ' 重新检测通过；')>0 AND ("
        "instr(f.message, '个上游没有的提交')>0 OR instr(f.message, '无法确认提交包含关系')>0 "
        "OR instr(f.message, '远端拒绝非快进更新')>0)) OR "
        "(f.repo_id IS NULL AND e.kind='recovered' AND e.message=? AND (f.kind='auth' "
        "OR f.message LIKE '检查失败：%' OR f.message LIKE 'GitHub 限流：%')) OR "
        "(f.repo_id IS NULL AND f.kind='auth' AND e.kind='auth' AND e.message=?)"
        ")) AS id FROM faults f) "
        "SELECT e.*, r.full_name FROM events e LEFT JOIN repositories r ON r.id=e.repo_id "
        "WHERE e.id IN (SELECT id FROM faults UNION SELECT id FROM recoveries) ORDER BY e.id DESC",
        (SYSTEM_RECOVERY, AUTH_RECOVERY))
    active, resolved = {}, []

    def close(predicate, event):
        for key, incident in list(active.items()):
            if predicate(incident):
                incident.update(state="resolved", resolved_at=event["at"],
                                resolved_event_id=event["id"])
                resolved.append(incident)
                del active[key]

    for raw in reversed(rows):
        event = dict(raw)
        message = event["message"] or ""
        if event["repo_id"] is None:
            if event["kind"] == "recovered" and message == SYSTEM_RECOVERY:
                close(_system_dependency, event)
            elif event["kind"] == "auth" and message == AUTH_RECOVERY:
                close(lambda item: item["repo_id"] is None and item["kind"] == "auth", event)
        elif (event["kind"] == "synced" or
              (event["kind"] == "check" and " 已回滚至服务器备份提交 " in message)):
            close(lambda item: item["repo_id"] == event["repo_id"], event)
        elif event["kind"] == "check" and " 重新检测通过；" in message:
            # Rechecking proves ancestry only; backup/push failures still need
            # their own successful operation before they can be called fixed.
            close(lambda item: item["repo_id"] == event["repo_id"] and item["kind"] == "blocked"
                  and any(text in item["message"] for text in (
                      "个上游没有的提交", "无法确认提交包含关系", "远端拒绝非快进更新")), event)
        if not is_actionable(event):
            continue
        key = _fingerprint(event)
        if key in active:
            incident = active[key]
            incident.update(event)
            incident.update(count=incident["count"] + 1, last_at=event["at"])
        else:
            active[key] = dict(event, count=1, first_at=event["at"], last_at=event["at"],
                               state="active", resolved_at=None, resolved_event_id=None)
    return sorted([*active.values(), *resolved], key=lambda row: row["id"], reverse=True)


def seen_id(db):
    try:
        return max(0, int(db.get_setting("notifications_seen_event", "0")))
    except (TypeError, ValueError):
        return 0


def list_notifications(db, limit=100, state="active"):
    """Return grouped active incidents, resolved history, or both (`all`).

    A manual resume only queues work and cannot prove a fault was fixed.
    Recovery therefore requires a later successful sync/restore, or an explicit
    system recovery event emitted after a real successful GitHub request.
    """
    if state not in ("active", "resolved", "all"):
        raise ValueError("Unknown notification state")
    limit = max(1, min(int(limit), 500))
    return [item for item in _incidents(db)
            if state == "all" or item["state"] == state][:limit]


def unread_notifications(db, limit=100):
    seen = seen_id(db)
    return [row for row in list_notifications(db, limit) if row["id"] > seen]


def unread_count(db):
    return len(unread_notifications(db, 500))


def mark_all_read(db):
    rows = list_notifications(db, 500)
    if rows:
        db.set_setting("notifications_seen_event", rows[0]["id"])
    return len(rows)
