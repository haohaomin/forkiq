"""Repository presentation and read-only protection reassessment."""
from .db import log_event, utcnow
from .engine import repository_schedule
from .github import GIT_SHA
from .protection import valid_comparison
from .versions import annotate


def present_repositories(db, rows):
    result = annotate(rows)
    for row in result:
        purpose = row.get("purpose") or ("develop" if row["mode"] == "protected" else "follow")
        row["purpose_effective"] = purpose
        row["purpose_label"] = "自己维护" if purpose == "develop" else "跟随上游"
        row.update(repository_schedule(db, row))
    return result


def group_repositories(rows):
    groups = {}
    for row in rows:
        # Unknown parents must not imply that otherwise unrelated repos belong together.
        key = (row["upstream_full_name"] or row["full_name"]).casefold()
        group = groups.setdefault(key, {"upstream_full_name": row["upstream_full_name"], "repos": []})
        group["repos"].append(row)
    return list(groups.values())


def recheck_protection(db, client, row):
    """Only read GitHub. A successful check leaves synchronization disabled."""
    if row["status"] != "guarded" or row["restore_backup_id"] is not None:
        raise ValueError("只有保护暂停的仓库可以重新检测")
    fork = client.get_repo(row["full_name"])
    parent = fork.get("parent") if isinstance(fork, dict) else None
    if (not isinstance(fork, dict) or not isinstance(parent, dict)
            or fork.get("fork") is not True or fork.get("archived")
            or not isinstance(fork.get("full_name"), str)
            or fork["full_name"].casefold() != row["full_name"].casefold()
            or not isinstance(parent.get("full_name"), str)
            or parent["full_name"].casefold() != (row["upstream_full_name"] or "").casefold()
            or fork.get("default_branch") != row["branch"]
            or parent.get("default_branch") != row["branch"]):
        raise ValueError("仓库、上游或默认分支已变化，请先检查；仍保持保护暂停")
    fork_sha = client.get_ref(row["full_name"], row["branch"])
    upstream_sha = client.get_ref(row["upstream_full_name"], row["branch"])
    if not all(isinstance(sha, str) and GIT_SHA.fullmatch(sha)
               for sha in (fork_sha, upstream_sha)):
        raise ValueError("分支提交无效，继续保护暂停")
    if fork_sha == upstream_sha:
        ahead, behind = 0, 0
    else:
        comparison = client.compare(row["full_name"], fork_sha, upstream_sha)
        if comparison is None and row["mode"] == "force":
            # The GitHub client returns None for a confirmed no-common-ancestor
            # result. Force mode permits replacing unrelated history; it must
            # still pass backup and deletion checks on an explicit resume.
            # Do not invent counts for commits that cannot be compared.
            ahead, behind = None, None
        elif not valid_comparison(comparison):
            raise ValueError("仍无法确认提交包含关系，继续保护暂停")
        else:
            ahead, behind = comparison["ahead_by"], comparison["behind_by"]
        if behind and row["mode"] != "force":
            raise ValueError(f"仍有 {behind} 个上游没有的提交，继续保护暂停；未改动任何提交")
    # Bind the result to both observed heads, and to the local controls. Do not
    # clear a newer pause, restore, or mode change while GitHub is being read.
    if (client.get_ref(row["full_name"], row["branch"]) != fork_sha
            or client.get_ref(row["upstream_full_name"], row["branch"]) != upstream_sha):
        raise ValueError("检测期间分支发生变化，请重新检测；仍保持保护暂停")
    now = utcnow()
    changed = db.run(
        "UPDATE repositories SET status='paused',pause_reason='manual',enabled=0,sync_requested=0,"
        "fork_sha=?,upstream_sha=?,fork_ahead=?,upstream_ahead=?,last_error=NULL,"
        "last_check_at=?,updated_at=?,deletion_review=NULL,deletion_approval=NULL "
        "WHERE id=? AND status='guarded' AND restore_backup_id IS NULL AND mode=? "
        "AND full_name=? AND upstream_full_name IS ? AND branch=? AND updated_at=? "
        "AND last_error IS ?",
        (fork_sha, upstream_sha, behind, ahead, now, now, row["id"], row["mode"],
         row["full_name"], row["upstream_full_name"], row["branch"], row["updated_at"], row["last_error"]),
    ).rowcount
    if not changed:
        raise ValueError("仓库状态已变化，请刷新后重新操作")
    log_event(db, row["id"], "check", f"{row['full_name']} 重新检测通过；仍保持暂停，恢复同步需手动操作。")
    return "检测通过；仍保持暂停，可手动恢复同步。强制同步恢复后仍会检查备份和异常删除保护。" if row["mode"] == "force" else "检测通过，未发现独有提交；仍保持暂停，可手动恢复同步。"
