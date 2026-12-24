"""Confirmed lifecycle closure for Monitor-managed Git worktrees.

The ledger (``antigravity-monitor.sqlite``) is the only place where a merge or
discard is reserved.  A reservation is committed *before* any Git or
``worktrees.sqlite`` work starts, so dispatch preparation can never race a
destructive operation while holding the job ledger lock.  The lock order is
strictly:

    1. short ledger transaction: reserve the worktree
    2. Git / worktrees.sqlite work without the ledger write lock
    3. short ledger transaction: record the disposition and clear the reservation
"""
from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import time

from monitor_language import localize
import dispatch_workspace as workspace
import routing

MERGE = "merge"
DISCARD = "discard"
TOKEN_TTL_MS = 5 * 60 * 1000
_DIGEST_RE = re.compile(r"[0-9a-f]{24}")


class WorktreeOperationError(ValueError):
    """A retryable worktree operation failure with a stable machine code."""

    def __init__(self, message, code="worktree_failed"):
        self.code = code
        super().__init__(message)


def _now_ms():
    return time.time_ns() // 1_000_000


def _table(db, name):
    return bool(db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _resource_key(target):
    return "worktree:" + workspace.canonical_key(target)


def worktree_root(value):
    """Return the Monitor-managed checkout root for *value*, or ``None``.

    v2.6.0+ may nest a parallel-write checkout one digest level below the
    conversation checkout root, so walk up to the nearest real worktree first.
    """
    if not value:
        return None
    try:
        path = workspace.physical_path(value)
    except (OSError, RuntimeError, ValueError):
        return None
    root = workspace.scratch_root() / "worktrees"
    try:
        relative = path.relative_to(root)
    except ValueError:
        return None
    if not relative.parts:
        return None
    candidate = path
    while candidate != root:
        try:
            if (candidate / ".git").exists():
                return candidate
        except OSError:
            pass
        candidate = candidate.parent
    first = root / relative.parts[0]
    # The checkout may already be gone. A second digest component marks the
    # nested parallel-write layout; a normal scope directory never does.
    if len(relative.parts) >= 2 and _DIGEST_RE.fullmatch(relative.parts[1]):
        nested = first / relative.parts[1]
        try:
            if nested.exists() or not first.exists():
                return nested
        except OSError:
            pass
    return first


def _recorded_plan_target(trace):
    plan = trace.get("workspace_plan") if isinstance(trace, dict) else None
    value = plan.get("target") if isinstance(plan, dict) else None
    value = value or (trace.get("workspace_target") if isinstance(trace, dict) else None)
    if not value:
        return None
    try:
        target = workspace.physical_path(value)
    except (OSError, RuntimeError, ValueError):
        return None
    root = workspace.scratch_root() / "worktrees"
    try:
        if target == root or not target.is_relative_to(root):
            return None
    except OSError:
        return None
    return target


def plan_target(plan):
    """The managed worktree a :class:`dispatch_workspace.WorkspacePlan` touches."""
    if plan is None:
        return None
    if getattr(plan, "target", None) is not None:
        return workspace.physical_path(plan.target)
    for value in (getattr(plan, "directory", None), getattr(plan, "resume_source", None),
                  getattr(plan, "repo", None)):
        target = worktree_root(value)
        if target is not None:
            return target
    return None


def ensure_worktree_available(db, job, plan):
    """Reject a dispatch (including resumes) that targets a reserved/discarded worktree.

    Runs inside ``claim_job_resources`` under the ledger's write transaction.
    It only reads this same ledger, never ``worktrees.sqlite``.
    """
    target = plan_target(plan)
    if target is None:
        return
    key = _resource_key(target)
    if _table(db, "worktree_dispositions"):
        row = db.execute("SELECT status FROM worktree_dispositions WHERE resource_key=?", (key,)).fetchone()
        if row and row[0] == "discarded":
            raise ValueError(localize("该 Git 工作副本已被丢弃，不能复用同一工作目录；请新建对话或更换项目目录后重新派单。"))
    if _table(db, "worktree_reservations"):
        row = db.execute("SELECT op FROM worktree_reservations WHERE resource_key=?", (key,)).fetchone()
        if row:
            label = localize("合并") if row[0] == MERGE else localize("清理")
            raise ValueError(localize("该 Git 工作副本正在{0}，请等待操作完成后再派单。", label))


# --------------------------------------------------------------------------- #
# Confirmation tokens
# --------------------------------------------------------------------------- #

def _secret_path():
    return routing.database().parent / "worktree-confirm.secret"


def _secret():
    value = os.environ.get("ANTIGRAVITY_MONITOR_WORKTREE_SECRET")
    if value:
        return value.encode("utf-8")
    path = _secret_path()
    try:
        return path.read_bytes()
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        secret = os.urandom(32)
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(secret)
            return secret
        except FileExistsError:
            return path.read_bytes()


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload):
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    signature = hmac.new(_secret(), raw, hashlib.sha256).digest()
    return _b64(raw) + "." + _b64(signature)


def _issue_token(op, conversation, target, source_branch, source_head, worktree_head, **extra):
    expires = _now_ms() + TOKEN_TTL_MS
    payload = {
        "op": op,
        "conversation": conversation,
        "worktree_path": str(target),
        "source_branch": source_branch or "",
        "source_head": source_head or "",
        "worktree_head": worktree_head or "",
        "expires_ms": expires,
    }
    payload.update(extra)
    return _sign(payload), expires


def _decode_token(token, op, conversation, target):
    """Validate signature, operation and identity.  Expiry is checked by callers."""
    if not isinstance(token, str) or token.count(".") != 1:
        raise WorktreeOperationError(localize("确认凭据无效，请重新预览后重试。"), "invalid_token")
    raw, signature = token.split(".", 1)
    try:
        payload = json.loads(_unb64(raw))
        provided = _unb64(signature)
    except (ValueError, TypeError, json.JSONDecodeError):
        raise WorktreeOperationError(localize("确认凭据无效，请重新预览后重试。"), "invalid_token") from None
    expected = hmac.new(_secret(), json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                              ensure_ascii=False).encode("utf-8"), hashlib.sha256).digest()
    if not hmac.compare_digest(provided, expected):
        raise WorktreeOperationError(localize("确认凭据校验失败，请重新预览后重试。"), "invalid_token")
    if (payload.get("op") != op or payload.get("conversation") != conversation
            or payload.get("worktree_path") != str(target)):
        raise WorktreeOperationError(localize("确认凭据与当前工作副本不匹配，请重新预览。"), "invalid_token")
    if int(payload.get("expires_ms") or 0) < _now_ms():
        raise WorktreeOperationError(localize("确认凭据已过期，请重新预览。"), "token_expired")
    return payload


# --------------------------------------------------------------------------- #
# Git probes
# --------------------------------------------------------------------------- #

def _git(repo, *args):
    return workspace.git(repo, *args, check=False)


def _revision(repo):
    result = _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    return result.stdout.decode("ascii", "replace").strip() if result.returncode == 0 else ""


def _source_repo(target):
    result = _git(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
    value = result.stdout.decode("utf-8", "replace").strip() if result.returncode == 0 else ""
    if not value:
        return None
    common = workspace.physical_path(value)
    if common.name == ".git":
        source = common.parent
    elif (common / "HEAD").is_file() and (common / "objects").is_dir():
        source = common
    else:
        return None
    try:
        if not source.is_dir() or source == target or source.is_relative_to(target):
            return None
    except OSError:
        return None
    return source


def _source_branch(source):
    result = _git(source, "symbolic-ref", "--short", "-q", "HEAD")
    value = result.stdout.decode("utf-8", "replace").strip() if result.returncode == 0 else ""
    return value


def _dirty(repo, *, untracked=True):
    args = ["status", "--porcelain"]
    if not untracked:
        args.append("--untracked-files=no")
    result = _git(repo, *args)
    if result.returncode != 0:
        return None
    paths = []
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        value = line[3:] if len(line) > 3 else line.strip()
        if " -> " in value:
            value = value.split(" -> ", 1)[1]
        paths.append(value.strip())
    return paths


def _status_records(repo):
    """Parse ``git status --porcelain=v1 -z`` including rename/copy sources."""
    result = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if result.returncode != 0:
        return None
    fields = result.stdout.split(b"\0")
    records = []
    index = 0
    while index < len(fields):
        item = fields[index]
        index += 1
        if not item:
            continue
        code = item[:2]
        path = item[3:] if len(item) > 3 else b""
        original = b""
        if b"R" in code or b"C" in code:
            if index < len(fields) and fields[index]:
                original = fields[index]
                index += 1
        records.append((code, path, original))
    return records


def _uncommitted_files(target):
    records = _status_records(target)
    if records is None:
        return []
    return [os.fsdecode(path) for _, path, _ in records if path]


def _dirty_signature(target):
    """Deterministic digest of dirty paths, contents metadata and statuses."""
    records = _status_records(target)
    if not records:
        return ""
    entries = []
    for code, path, original in records:
        parts = [code]
        for value in (path, original):
            if not value:
                continue
            parts.append(value)
            full = target / os.fsdecode(value)
            try:
                info = full.lstat()
            except OSError:
                parts.append(b"missing")
                continue
            if stat.S_ISLNK(info.st_mode):
                parts.append(b"symlink:%d:%d" % (info.st_size, info.st_mtime_ns))
            elif stat.S_ISREG(info.st_mode):
                parts.append(b"file:%d:%d" % (info.st_size, info.st_mtime_ns))
            else:
                parts.append(b"other:%d:%d" % (info.st_size, info.st_mtime_ns))
        entries.append(b"\0".join(parts))
    if not entries:
        return ""
    digest = hashlib.sha256()
    for entry in sorted(entries):
        digest.update(entry)
        digest.update(b"\0")
    return digest.hexdigest()


def _git_identity_args(repo):
    args = []
    for key, fallback in (("user.name", "Monitor"), ("user.email", "monitor@local.invalid")):
        result = _git(repo, "config", "--get", key)
        if result.returncode != 0 or not result.stdout.strip():
            args.extend(["-c", f"{key}={fallback}"])
    return args


def _commit_worktree_changes(target, message):
    added = _git(target, "add", "-A")
    if added.returncode != 0:
        detail = added.stderr.decode("utf-8", "replace").strip()
        raise WorktreeOperationError(
            (detail + localize("；") if detail else "")
            + localize("提交工作副本改动失败，工作副本已保留，请处理后重试。"),
            "commit_failed")
    committed = _git(target, *_git_identity_args(target), "commit", "-m", message)
    if committed.returncode != 0:
        detail = (committed.stderr.decode("utf-8", "replace").strip()
                  or committed.stdout.decode("utf-8", "replace").strip())
        raise WorktreeOperationError(
            (detail + localize("；") if detail else "")
            + localize("提交工作副本改动失败，工作副本已保留，请处理后重试。"),
            "commit_failed")


def _merge_in_progress(repo):
    return bool(_git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0)


def _ahead(source, source_head, worktree_head):
    if not source_head or not worktree_head:
        return 0
    result = _git(source, "rev-list", "--count", f"{source_head}..{worktree_head}")
    try:
        return int(result.stdout.decode("ascii", "replace").strip() or 0) if result.returncode == 0 else 0
    except ValueError:
        return 0


def _unmerged_commits(source, source_head, worktree_head):
    if not source_head or not worktree_head:
        return []
    result = _git(source, "log", "--format=%h %s", "-n", "20", f"{source_head}..{worktree_head}")
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.decode("utf-8", "replace").splitlines() if line.strip()]


def _is_ancestor(source, ancestor, descendant):
    return _git(source, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def _merge_base(source, first, second):
    result = _git(source, "merge-base", first, second)
    return result.stdout.decode("ascii", "replace").strip() if result.returncode == 0 else ""


def _conflicts(source, source_head, worktree_head):
    if not source_head or not worktree_head:
        return []
    result = _git(source, "merge-tree", "--write-tree", "--no-messages", source_head, worktree_head)
    if result.returncode == 0:
        return []
    if result.returncode == 1:
        lines = [line.strip() for line in result.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
        return lines[:20] or [localize("合并预览检测到冲突")]
    # Older Git lacks --write-tree; fall back to the legacy three-argument form.
    base = _merge_base(source, source_head, worktree_head)
    if base:
        legacy = _git(source, "merge-tree", base, source_head, worktree_head)
        text = legacy.stdout.decode("utf-8", "replace")
        if "CONFLICT" in text or "changed in both" in text:
            return [localize("合并预览检测到冲突")]
    return []


def _diffstat(source, source_head, worktree_head):
    if not source_head or not worktree_head:
        return ""
    result = _git(source, "diff", "--stat=100", f"{source_head}..{worktree_head}")
    return result.stdout.decode("utf-8", "replace").strip()[:4000]


def _under(target, value):
    if not value:
        return False
    try:
        path = workspace.physical_path(value)
        return path == target or path.is_relative_to(target)
    except (OSError, RuntimeError, ValueError):
        return False


# --------------------------------------------------------------------------- #
# Ledger helpers
# --------------------------------------------------------------------------- #

def _reservation(db, key):
    if not _table(db, "worktree_reservations"):
        return None
    return db.execute("SELECT resource_key,op,conversation,token,created_ms FROM worktree_reservations "
                      "WHERE resource_key=?", (key,)).fetchone()


def _disposition(db, key):
    if not _table(db, "worktree_dispositions"):
        return None
    return db.execute("SELECT status,conversation,updated_ms,detail FROM worktree_dispositions "
                      "WHERE resource_key=?", (key,)).fetchone()


def _active_leases(db, target):
    if not _table(db, "resource_leases"):
        return []
    rows = db.execute("""SELECT l.resource_key,l.dispatch_id,l.conversation AS conversation_id,
        j.executor,l.access_mode,l.resource_path AS path FROM resource_leases l
        JOIN jobs j ON j.id=l.dispatch_id
        WHERE l.kind='workspace' AND j.status='running'""").fetchall()
    return [dict(row) for row in rows if _under(target, row["path"])]


def _running_references(db, target):
    rows = db.execute("""SELECT id,conversation,executor,status,cwd,trace FROM jobs
                         WHERE status='running'""").fetchall()
    out = []
    for row in rows:
        try:
            trace = json.loads(row["trace"])
        except (TypeError, ValueError):
            trace = {}
        values = [trace.get("workdir"), row["cwd"], trace.get("source_workdir")]
        if any(_under(target, value) for value in values):
            out.append(dict(dispatch_id=row["id"], conversation_id=row["conversation"],
                            executor=row["executor"], status=row["status"]))
    return out


def _references(db, target, current_dispatch):
    """All jobs whose recorded workspace points into *target*."""
    rows = db.execute("SELECT id,conversation,executor,status,cwd,trace FROM jobs").fetchall()
    out = []
    for row in rows:
        if row["id"] == current_dispatch:
            continue
        try:
            trace = json.loads(row["trace"])
        except (TypeError, ValueError):
            trace = {}
        values = [trace.get("workdir"), row["cwd"], trace.get("source_workdir")]
        if any(_under(target, value) for value in values):
            out.append(dict(dispatch_id=row["id"], conversation_id=row["conversation"],
                            executor=row["executor"], status=row["status"]))
    return out


def _pending_jobs(db, conversation, target, source):
    """Pending dispatches that could still enter *target*.

    v2.6.0+ has no lane column: a fresh dispatch targets the conversation
    checkout unless a parallel-write copy is created. Compare recorded cwd,
    lineage, stored plans and the computed plan for the current busy set.
    """
    rows = db.execute("""SELECT id,conversation,cwd,resume,executor,parent_dispatch_id,mode,trace
                         FROM jobs WHERE status='pending'""").fetchall()
    busy = []
    if _table(db, "resource_leases"):
        busy = [row["path"] for row in db.execute(
            """SELECT l.resource_path AS path FROM resource_leases l JOIN jobs j ON j.id=l.dispatch_id
               WHERE l.kind='workspace' AND j.status='running'""").fetchall()]
    out = []

    def related(did, resume, parent):
        # A pending continuation inherits its parent's or session's physical worktree.
        if not parent and not resume:
            return False
        clauses = ["id=?"]
        params = [parent or ""]
        if resume:
            clauses.extend(["resume=?", "json_extract(trace,'$.session_id')=?"])
            params.extend([resume, resume])
            clauses.append("native_session_id=?")
            params.append(resume)
        related_rows = db.execute(
            f"SELECT cwd,trace FROM jobs WHERE conversation=? AND id!=? AND ({' OR '.join(clauses)})",
            (conversation, did, *params)).fetchall()
        for related_job in related_rows:
            try:
                trace = json.loads(related_job["trace"])
            except (TypeError, ValueError):
                trace = {}
            values = [trace.get("workdir"), related_job["cwd"], trace.get("source_workdir")]
            if any(_under(target, value) for value in values):
                return True
        return False

    for row in rows:
        if row["conversation"] != conversation:
            continue
        if _under(target, row["cwd"]) or related(row["id"], row["resume"], row["parent_dispatch_id"]):
            out.append(dict(dispatch_id=row["id"], conversation_id=row["conversation"],
                            executor=row["executor"], status="pending"))
            continue
        try:
            trace = json.loads(row["trace"])
        except (TypeError, ValueError):
            trace = {}
        if _recorded_plan_target(trace) == target:
            out.append(dict(dispatch_id=row["id"], conversation_id=row["conversation"],
                            executor=row["executor"], status="pending"))
            continue
        # Compute the plan this fresh pending dispatch would use, including the
        # nested parallel-write checkpoint when the conversation checkout is busy.
        try:
            plan = workspace.plan_working_directory(dict(row), busy_worktrees=busy, parallel_write=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if plan.target is not None:
            try:
                if workspace.physical_path(plan.target) == target:
                    out.append(dict(dispatch_id=row["id"], conversation_id=row["conversation"],
                                    executor=row["executor"], status="pending"))
            except (OSError, RuntimeError, ValueError):
                pass
    return out


def _reserve(op, conversation, key, token):
    """Commit a short ledger reservation before touching Git or worktrees.sqlite."""
    with routing.connection(write=True) as db:
        existing = _reservation(db, key)
        if existing:
            label = localize("合并") if existing["op"] == MERGE else localize("清理")
            raise WorktreeOperationError(localize("该 Git 工作副本正在{0}，请等待完成后重试。", label), "worktree_busy")
        db.execute("""INSERT INTO worktree_reservations (resource_key,op,conversation,token,created_ms)
                      VALUES (?,?,?,?,?)""", (key, op, conversation, token, _now_ms()))


def _clear_reservation(key, *, status=None, conversation=None, detail=None):
    with routing.connection(write=True) as db:
        if status is not None:
            db.execute("""INSERT OR REPLACE INTO worktree_dispositions
                          (resource_key,status,conversation,updated_ms,detail) VALUES (?,?,?,?,?)""",
                       (key, status, conversation, _now_ms(),
                        json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)))
        db.execute("DELETE FROM worktree_reservations WHERE resource_key=?", (key,))


def _cleanup_worktree_ledger(target):
    path = workspace.scratch_root() / "worktrees" / "worktrees.sqlite"
    if not path.is_file():
        return
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.execute("BEGIN IMMEDIATE")
        for table in ("coverage", "submodule_scopes", "submodule_layouts"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                db.execute(f"DELETE FROM {table} WHERE target=?", (str(target),))
        db.commit()


def _remove_worktree(source, target):
    """Retryable Git unregister + fallback cleanup when the directory is already gone."""
    if source is not None:
        result = _git(source, "worktree", "remove", "--force", str(target))
        if result.returncode == 0:
            return
        if not target.exists():
            _git(source, "worktree", "prune")
            return
        message = result.stderr.decode("utf-8", "replace").strip() or localize("Git 无法移除工作副本")
        raise WorktreeOperationError(localize("{0}；工作副本已保留，请稍后重试。", message), "worktree_remove_failed")
    if target.exists():
        try:
            shutil.rmtree(target)
        except OSError as exc:
            raise WorktreeOperationError(
                localize("无法删除工作副本 {0}：{1}；请稍后重试。", target, exc),
                "worktree_remove_failed") from exc
    return


# --------------------------------------------------------------------------- #
# Context resolution
# --------------------------------------------------------------------------- #

def _job_worktree(dispatch_id, conversation_id, db):
    dispatch = routing.identity(dispatch_id)
    row = db.execute("SELECT * FROM jobs WHERE id=?", (dispatch,)).fetchone()
    if not row:
        raise ValueError(localize("找不到该派单"))
    conversation = row["conversation"]
    if conversation_id and routing.identity(conversation_id) != conversation:
        raise ValueError(localize("当前对话找不到该派单"))
    try:
        trace = json.loads(row["trace"])
    except (TypeError, ValueError):
        trace = {}
    workdir = trace.get("workdir") or row["cwd"]
    target = _recorded_plan_target(trace) or worktree_root(workdir)
    if target is None:
        raise ValueError(localize("该派单没有 Monitor 管理的 Git 工作副本"))
    return row, conversation, target, trace


def _source_from_trace(trace, target):
    """Recover the source repository after a partial cleanup removed the checkout."""
    plan = trace.get("workspace_plan") or {}
    for value in (plan.get("repo"), trace.get("source_workdir")):
        if not value:
            continue
        try:
            repo = workspace.physical_path(value)
        except (OSError, RuntimeError, ValueError):
            continue
        try:
            if (repo.is_dir() and (repo / ".git").exists() and repo != target
                    and not repo.is_relative_to(target)):
                return repo
        except OSError:
            continue
    return None


def _worktree_source(target, trace):
    if target.exists():
        source = _source_repo(target)
        if source is not None:
            return source
    return _source_from_trace(trace, target)


def _merge_state(target, trace=None):
    source = _worktree_source(target, trace or {})
    if source is None:
        return {"source": None, "source_branch": "", "source_head": "", "worktree_head": _revision(target)}
    return {
        "source": source,
        "source_branch": _source_branch(source),
        "source_head": _revision(source),
        "worktree_head": _revision(target),
    }


# --------------------------------------------------------------------------- #
# Merge
# --------------------------------------------------------------------------- #

def merge_monitor_worktree(dispatch_id, conversation_id="", dry_run=True, confirm_token="",
                           commit_uncommitted=False, commit_message=""):
    """Preview or confirm a fast-forward/three-way merge of a managed worktree."""
    with routing.connection() as db:
        row, conversation, target, trace = _job_worktree(dispatch_id, conversation_id, db)
        key = _resource_key(target)
        reservation = _reservation(db, key)
        disposition = _disposition(db, key)
        leases = _active_leases(db, target)
        running = _running_references(db, target)

    state = _merge_state(target, trace)
    source = state["source"]
    branch = state["source_branch"]
    source_head = state["source_head"]
    worktree_head = state["worktree_head"]
    ahead = _ahead(source, source_head, worktree_head) if source else 0
    dirty_source = _dirty(source) if source else None
    dirty_worktree = _dirty(target)
    uncommitted_files = _uncommitted_files(target) if dirty_worktree else []
    has_uncommitted = bool(uncommitted_files)
    dirty_sig = _dirty_signature(target) if target.exists() else ""
    normalized_message = (commit_message or "").strip()
    requested_commit = bool(commit_uncommitted)
    conflicts = _conflicts(source, source_head, worktree_head) if source and worktree_head else []

    worktree_dirty_reason = ""
    ahead_reason = localize("工作副本没有待合入的提交")
    reasons = []
    if source is None:
        reasons.append(localize("找不到工作副本的源 Git 项目"))
    elif not branch:
        reasons.append(localize("源仓库不在具名分支上，无法安全合并"))
    if not worktree_head:
        reasons.append(localize("工作副本 HEAD 无法解析"))
    if source is not None and dirty_source is None:
        reasons.append(localize("无法读取源工作区状态"))
    elif dirty_source:
        reasons.append(localize("源工作区有未提交改动（{0} 个文件）", len(dirty_source)))
    if source and _merge_in_progress(source):
        reasons.append(localize("源仓库有未完成的合并，请先处理"))
    if dirty_worktree is None:
        reasons.append(localize("无法读取工作副本状态"))
    elif dirty_worktree:
        worktree_dirty_reason = localize("工作副本有未提交改动（{0} 个文件）", len(dirty_worktree))
        if not requested_commit:
            reasons.append(worktree_dirty_reason)
    if ahead <= 0 and not (requested_commit and has_uncommitted):
        reasons.append(ahead_reason)
    if conflicts:
        reasons.append(localize("合并预览检测到冲突：{0}", localize("、").join(conflicts[:5])))
    if reservation:
        reasons.append(localize("该工作副本正在合并或清理"))
    if leases or running:
        actors = [item.get("dispatch_id") for item in leases] + [item.get("dispatch_id") for item in running]
        reasons.append(localize("仍有活跃任务占用该工作副本：{0}",
                                localize("、").join(sorted(set(filter(None, actors)))[:5])))
    if disposition and disposition["status"] == "discarded":
        reasons.append(localize("该工作副本已被丢弃"))

    can_commit_and_merge = bool(has_uncommitted and not any(
        reason not in (worktree_dirty_reason, ahead_reason) for reason in reasons))
    ready = not reasons
    token, expires = (_issue_token(MERGE, conversation, target, branch, source_head, worktree_head,
                                   commit_uncommitted=requested_commit, dirty_sig=dirty_sig,
                                   commit_message=normalized_message)
                      if ready else ("", 0))
    preview = {
        "ready": ready,
        "reason": "" if ready else localize("；").join(reasons),
        "worktree_path": str(target),
        "source_repo": str(source) if source else "",
        "source_branch": branch,
        "source_head": source_head,
        "worktree_head": worktree_head,
        "ahead_commits": ahead,
        "diffstat": _diffstat(source, source_head, worktree_head) if source else "",
        "uncommitted_files": uncommitted_files,
        "has_uncommitted": has_uncommitted,
        "can_commit_and_merge": can_commit_and_merge,
        "confirm_token": token,
        "expires_at_ms": expires,
    }
    if dry_run:
        return preview

    payload = _decode_token(confirm_token, MERGE, conversation, target)
    if not ready:
        raise WorktreeOperationError(preview["reason"] or localize("当前状态不可合并"), "not_ready")
    current_dirty_sig = _dirty_signature(target) if target.exists() else ""
    if (payload.get("source_head") != source_head or payload.get("worktree_head") != worktree_head
            or payload.get("source_branch") != branch
            or bool(payload.get("commit_uncommitted", False)) != requested_commit
            or payload.get("commit_message", "") != normalized_message
            or payload.get("dirty_sig", "") != current_dirty_sig):
        raise WorktreeOperationError(localize("工作副本或源分支已变化，请重新预览后再确认。"), "stale_worktree")

    _reserve(MERGE, conversation, key, confirm_token)
    try:
        # Re-verify after the reservation is committed; another dispatch can no
        # longer enter this worktree, but Git state may still have changed.
        current = _merge_state(target, trace)
        current_dirty_sig = _dirty_signature(target) if target.exists() else ""
        if (current["source"] != source or current["source_branch"] != branch
                or current["source_head"] != source_head or current["worktree_head"] != worktree_head
                or _dirty(source) or current_dirty_sig != payload.get("dirty_sig", "")):
            raise WorktreeOperationError(localize("工作副本或源分支已变化，请重新预览后再确认。"), "stale_worktree")
        with routing.connection() as db:
            leases = _active_leases(db, target)
            running = _running_references(db, target)
        if leases or running:
            raise WorktreeOperationError(
                localize("仍有活跃任务占用该工作副本，请等待任务结束后重试。"), "worktree_busy")

        committed_uncommitted = False
        if requested_commit and _uncommitted_files(target):
            message = normalized_message or f"chore: commit worktree changes ({row['id']})"
            _commit_worktree_changes(target, message)
            committed_uncommitted = True
            worktree_head = _revision(target)
            ahead = _ahead(source, source_head, worktree_head) if source else 0
            if not worktree_head or ahead <= 0:
                raise WorktreeOperationError(localize("工作副本没有待合入的提交"), "commit_failed")

        fast_forward = _is_ancestor(source, source_head, worktree_head)
        args = ["merge", "--ff-only", worktree_head] if fast_forward else ["merge", "--no-ff", "--no-edit", worktree_head]
        result = _git(source, *args)
        if result.returncode != 0:
            _git(source, "merge", "--abort")
            message = result.stderr.decode("utf-8", "replace").strip()
            raise WorktreeOperationError(
                (message + localize("；") if message else "")
                + localize("合并失败，工作副本与提交已保留，请处理后重试。"),
                "merge_failed")
        new_head = _revision(source)
    except Exception:
        _clear_reservation(key)
        raise
    detail = {"source_repo": str(source), "source_branch": branch,
              "source_head": new_head, "worktree_head": worktree_head,
              "fast_forward": fast_forward, "committed_uncommitted": committed_uncommitted}
    if committed_uncommitted:
        detail["commit_head"] = worktree_head
    _clear_reservation(key, status="merged", conversation=conversation, detail=detail)
    receipt = {
        "merged": True,
        "worktree_path": str(target),
        "source_repo": str(source),
        "source_branch": branch,
        "source_head": new_head,
        "worktree_head": worktree_head,
        "fast_forward": fast_forward,
        "committed_uncommitted": committed_uncommitted,
    }
    if committed_uncommitted:
        receipt["commit_head"] = worktree_head
    return receipt


# --------------------------------------------------------------------------- #
# Discard
# --------------------------------------------------------------------------- #

def discard_monitor_worktree(dispatch_id, conversation_id="", dry_run=True, confirm_token=""):
    """Preview or confirm removal of a managed worktree and its worktree ledger rows."""
    with routing.connection() as db:
        row, conversation, target, trace = _job_worktree(dispatch_id, conversation_id, db)
        key = _resource_key(target)
        reservation = _reservation(db, key)
        disposition = _disposition(db, key)
        leases = _active_leases(db, target)
        running = _running_references(db, target)
        source = _worktree_source(target, trace)
        pending = _pending_jobs(db, conversation, target, source)
        references = _references(db, target, row["id"])

    branch = _source_branch(source) if source else ""
    source_head = _revision(source) if source else ""
    worktree_head = _revision(target) if target.exists() else ""
    uncommitted = _dirty(target) if target.exists() else []
    unmerged = _unmerged_commits(source, source_head, worktree_head) if source else []

    referenced_by = [localize("{0}（{1}，{2}，{3}）", ref['dispatch_id'], ref['conversation_id'],
                              ref['executor'] or localize('未启动'), ref['status'])
                     for ref in references]
    warnings = []
    blockers = []
    if reservation:
        label = localize("合并") if reservation["op"] == MERGE else localize("清理")
        blockers.append(localize("该工作副本正在{0}", label))
    if leases:
        blockers.append(localize("仍有活跃任务租用该工作副本：{0}",
                                 localize("、").join(sorted({item["dispatch_id"] for item in leases}))))
    if running:
        blockers.append(localize("仍有运行中的任务引用该工作副本：{0}",
                                 localize("、").join(sorted({item["dispatch_id"] for item in running}))))
    if pending:
        blockers.append(localize("仍有待启动任务指向该工作副本：{0}",
                                 localize("、").join(sorted({item["dispatch_id"] for item in pending}))))
    if uncommitted:
        warnings.append(localize("工作副本有 {0} 个未提交文件，丢弃后无法恢复", len(uncommitted)))
    if unmerged:
        warnings.append(localize("工作副本有 {0} 个未合入提交，丢弃后无法恢复", len(unmerged)))
    if not target.exists():
        warnings.append(localize("工作副本目录已不存在，将清理残留登记"))
    if source is None and target.exists():
        warnings.append(localize("找不到源 Git 项目，将直接删除工作副本目录"))
    if disposition and disposition["status"] == "discarded":
        blockers.append(localize("该工作副本已在账本中标记为已丢弃"))
    for ref in references:
        if ref["conversation_id"] != conversation:
            warnings.append(localize("其他对话 {0} 的派单 {1} 引用了该工作副本",
                                     ref["conversation_id"], ref["dispatch_id"]))
        elif ref["executor"] and ref["executor"] != (row["executor"] or ""):
            warnings.append(localize("同一对话的 {0} 派单 {1} 引用了该工作副本",
                                     ref["executor"], ref["dispatch_id"]))
    can_discard = not blockers
    dirty_sig = _dirty_signature(target) if target.exists() else ""
    token, expires = (_issue_token(DISCARD, conversation, target, branch, source_head, worktree_head,
                                   dirty_sig=dirty_sig)
                      if can_discard else ("", 0))
    preview = {
        "can_discard": can_discard,
        "warnings": warnings if can_discard else blockers + warnings,
        "uncommitted_files": uncommitted or [],
        "unmerged_commits": unmerged or [],
        "referenced_by": referenced_by,
        "confirm_token": token,
        "expires_at_ms": expires,
    }
    if dry_run:
        return preview

    payload = _decode_token(confirm_token, DISCARD, conversation, target)
    if not can_discard:
        raise WorktreeOperationError(localize("；").join(blockers) or localize("当前状态不可丢弃"), "not_ready")
    if (payload.get("source_head") != source_head or payload.get("source_branch") != branch
            or (target.exists() and payload.get("worktree_head") != worktree_head)):
        raise WorktreeOperationError(localize("源分支或工作副本已变化，请重新预览后再确认。"), "stale_worktree")

    _reserve(DISCARD, conversation, key, confirm_token)
    try:
        # Re-verify the version-bound identity now that no new dispatch can enter.
        current_source = _worktree_source(target, trace)
        current_branch = _source_branch(current_source) if current_source else ""
        current_source_head = _revision(current_source) if current_source else ""
        current_worktree_head = _revision(target) if target.exists() else ""
        if (current_source != source or current_branch != branch
                or current_source_head != source_head
                or (target.exists() and current_worktree_head != worktree_head)):
            raise WorktreeOperationError(localize("源分支或工作副本已变化，请重新预览后再确认。"), "stale_worktree")
        # Re-check under the reservation. Only this ledger is read here.
        with routing.connection() as db:
            leases = _active_leases(db, target)
            running = _running_references(db, target)
            pending = _pending_jobs(db, conversation, target, source)
        if leases or running or pending:
            raise WorktreeOperationError(
                localize("仍有活跃或待启动任务占用该工作副本，请稍后重试。"), "worktree_busy")
        if target.exists() and _dirty_signature(target) != payload.get("dirty_sig", ""):
            raise WorktreeOperationError(
                localize("工作副本出现了新的未提交改动，请重新预览后再确认。"), "stale_worktree")
        _remove_worktree(source, target)
        _cleanup_worktree_ledger(target)
    except Exception:
        _clear_reservation(key)
        raise
    _clear_reservation(key, status="discarded", conversation=conversation,
                       detail={"source_repo": str(source) if source else "",
                               "source_branch": branch, "source_head": source_head,
                               "worktree_head": worktree_head})
    return {
        "discarded": True,
        "worktree_path": str(target),
        "source_repo": str(source) if source else "",
        "source_branch": branch,
        "source_head": source_head,
        "worktree_head": worktree_head,
    }