"""On-demand, versioned full-worktree diffs for a dispatch.

The diff is never part of the polling payload.  It is assembled only when the
panel asks for it, is bounded by ``max_bytes`` and carries a deterministic
``diff_revision`` so inline review drafts can detect that their anchor has
become stale.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from monitor_language import localize
import dispatch_workspace as workspace
import routing

DEFAULT_MAX_BYTES = 256_000
_MIN_MAX_BYTES = 256
_MAX_MAX_BYTES = 4_000_000
# A revision must notice changes even when the visible payload is truncated.
# Read (and hash) at most this much raw diff before declaring the revision
# incomplete; the real output is only kept up to ``max_bytes``.
_HARD_DIFF_BYTES = 32 * 1024 * 1024
_PREFIX = "mcp_antigravity-codex-monitor_monitor_"
TOOL_NAME = "get_worktree_diff"
if len(_PREFIX + TOOL_NAME) > 64:
    raise ValueError("Monitor worktree diff tool exceeds the host name limit")

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_QUOTED_PAIR_RE = re.compile(r'^("(?:[^"\\]|\\.)*") ("(?:[^"\\]|\\.)*")$')


class WorktreeDiffError(ValueError):
    """A readable failure with a stable machine code."""

    def __init__(self, message, code="worktree_diff_failed"):
        self.code = code
        super().__init__(message)


# --------------------------------------------------------------------------- #
# Git plumbing
# --------------------------------------------------------------------------- #

def _git(repo, *args, env=None, check=True):
    result = subprocess.run(
        ["git", "-C", str(repo), *map(str, args)],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if check and result.returncode:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise WorktreeDiffError(message or localize("Git 退出码 {0}", result.returncode))
    return result


def _commit(repo, value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{7,64}", value):
        return False
    return _git(repo, "cat-file", "-e", value + "^{commit}", check=False).returncode == 0


def _head(repo):
    result = _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False)
    return result.stdout.decode("ascii", "replace").strip() if result.returncode == 0 else ""


def _empty_tree(repo):
    result = _git(repo, "hash-object", "-t", "tree", os.devnull, check=False)
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.decode("ascii", "replace").strip()
    return ""


def _managed(repo):
    try:
        return workspace.physical_path(repo).parent == workspace.scratch_root() / "worktrees"
    except (OSError, RuntimeError, ValueError):
        return False


def _base_commit(repo, trace):
    """The commit a worktree was created from, falling back to its current HEAD."""
    for key in ("checkout_base", "base_commit", "workspace_base"):
        candidate = trace.get(key)
        if _commit(repo, candidate):
            return candidate
    if trace.get("workspace_kind") == "worktree" or _managed(repo):
        candidate = workspace.checkout_base(repo)
        if _commit(repo, candidate):
            return candidate
    return _head(repo)


def _status(repo):
    result = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                  "--ignore-submodules=dirty", check=False)
    return result.stdout if result.returncode == 0 else b""


@contextmanager
def _temporary_index(repo, base):
    directory = Path(tempfile.mkdtemp(prefix="monitor-worktree-diff-"))
    env = dict(os.environ, GIT_INDEX_FILE=str(directory / "index"), GIT_PAGER="cat",
               GIT_TERMINAL_PROMPT="0")
    try:
        _git(repo, "read-tree", base, env=env)
        # Stage the complete current tree into a throwaway index: committed,
        # staged, unstaged and untracked text files all become one diff.
        _git(repo, "add", "-A", "--", ".", env=env)
        yield env
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _capture_diff(repo, base, env, hasher, keep, hard):
    """Stream ``git diff`` into *hasher* while retaining at most *keep* bytes."""
    arguments = ["git", "-C", str(repo), "-c", "core.quotePath=false", "diff",
                 "--cached", "-M", "--no-color", "--no-ext-diff", "--no-textconv",
                 "--unified=3", base, "--"]
    process = subprocess.Popen(
        arguments,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    kept = bytearray()
    total = 0
    killed = False
    try:
        while True:
            chunk = process.stdout.read(65536)
            if not chunk:
                break
            allowed = max(0, hard - total)
            if allowed:
                hasher.update(chunk[:allowed])
            total += len(chunk)
            if len(kept) < keep:
                kept.extend(chunk[:keep - len(kept)])
            if total >= hard:
                killed = True
                process.kill()
                break
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            killed = True
            process.kill()
            process.wait(timeout=10)
        stderr = process.stderr.read()
        if not killed and process.returncode:
            message = stderr.decode("utf-8", "replace").strip()
            raise WorktreeDiffError(message or localize("Git diff 退出码 {0}", process.returncode))
        if killed:
            hasher.update(b"\0diff-hard-limit\0")
        return bytes(kept), total
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()


# --------------------------------------------------------------------------- #
# Unified diff parsing
# --------------------------------------------------------------------------- #

def _unquote_git_path(text):
    """Decode Git's C-style path quoting (octal bytes are UTF-8)."""
    text = text.strip()
    if not (len(text) >= 2 and text[0] == '"' and text[-1] == '"'):
        return text
    body = text[1:-1]
    out = bytearray()
    simple = {"n": 10, "t": 9, "r": 13, '"': 34, "\\": 92, "a": 7, "b": 8, "f": 12, "v": 11}
    index = 0
    while index < len(body):
        char = body[index]
        if char == "\\" and index + 1 < len(body):
            following = body[index + 1]
            if following in simple:
                out.append(simple[following])
                index += 2
                continue
            if following in "01234567":
                digits = following
                cursor = index + 2
                while cursor < len(body) and len(digits) < 3 and body[cursor] in "01234567":
                    digits += body[cursor]
                    cursor += 1
                out.append(int(digits, 8) & 0xFF)
                index = cursor
                continue
            out.extend(following.encode("utf-8"))
            index += 2
            continue
        out.extend(char.encode("utf-8"))
        index += 1
    return out.decode("utf-8", "replace")


def _clean_path(raw, prefix):
    value = _unquote_git_path(raw).strip()
    if value == "/dev/null":
        return ""
    if value.startswith(prefix):
        return value[len(prefix):]
    return value


def _diff_git_paths(rest):
    match = _QUOTED_PAIR_RE.match(rest)
    if match:
        return (_clean_path(match.group(1), "a/"), _clean_path(match.group(2), "b/"))
    if rest.startswith("a/"):
        split = rest.find(" b/")
        if split > 0:
            return rest[2:split], rest[split + 3:]
    left, _, right = rest.partition(" ")
    return _clean_path(left, "a/"), _clean_path(right, "b/")


def _new_file():
    return {"path": "", "old_path": "", "status": "", "binary": False,
            "truncated": False, "hunks": []}


def _finalize(files):
    for entry in files:
        path, old = entry.get("path", ""), entry.get("old_path", "")
        status = entry.get("status", "")
        if not status:
            if path and not old:
                status = "added"
            elif old and not path:
                status = "deleted"
            elif old and path and old != path:
                status = "renamed"
            else:
                status = "modified"
        if status == "added":
            old = ""
        elif status == "deleted":
            path = path or old
        elif status in ("renamed", "copied"):
            path = path or old
        else:
            old = old or path
        entry["path"], entry["old_path"], entry["status"] = path, old, status
    return files


def parse_unified_diff(payload, *, truncated=False):
    """Parse a Git unified diff into files, hunks and explicit line numbers.

    Handles omitted hunk counts (``@@ -1 +1 @@``), zero-line ranges
    (``@@ -0,0 +1,3 @@``), multiple files, adds/deletes/renames, CRLF and a
    payload cut at a line boundary.
    """
    files = []
    current = None
    hunk = None
    old_remaining = new_remaining = 0
    old_line = new_line = 0
    lines = payload.split("\n")
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.endswith("\r"):
            line = line[:-1]

        if hunk is not None and (old_remaining > 0 or new_remaining > 0 or line.startswith("\\")):
            if line.startswith("\\"):
                index += 1
                continue
            # Git prefixes even empty context lines with a space. A bare empty
            # segment is either the trailing newline split or a malformed cut.
            prefix = line[0] if line else ""
            if prefix in (" ", "+", "-") and (old_remaining > 0 or new_remaining > 0):
                text = line[1:]
                if prefix == "+" and new_remaining > 0:
                    hunk["lines"].append({"type": "add", "old_line": None,
                                          "new_line": new_line, "text": text})
                    new_line += 1
                    new_remaining -= 1
                    index += 1
                    continue
                if prefix == "-" and old_remaining > 0:
                    hunk["lines"].append({"type": "del", "old_line": old_line,
                                          "new_line": None, "text": text})
                    old_line += 1
                    old_remaining -= 1
                    index += 1
                    continue
                if prefix == " " and old_remaining > 0 and new_remaining > 0:
                    hunk["lines"].append({"type": "context", "old_line": old_line,
                                          "new_line": new_line, "text": text})
                    old_line += 1
                    new_line += 1
                    old_remaining -= 1
                    new_remaining -= 1
                    index += 1
                    continue
            # A malformed or interleaved line: stop consuming the hunk and
            # let the normal header parser see this line.
            hunk = None

        if line.startswith("diff --git "):
            current = _new_file()
            files.append(current)
            current["old_path"], current["path"] = _diff_git_paths(line[len("diff --git "):])
            hunk = None
        elif current is None:
            pass
        elif line.startswith("@@"):
            match = _HUNK_RE.match(line)
            if match:
                old_start = int(match.group(1))
                old_count = int(match.group(2)) if match.group(2) is not None else 1
                new_start = int(match.group(3))
                new_count = int(match.group(4)) if match.group(4) is not None else 1
                hunk = {"header": line, "old_start": old_start, "old_count": old_count,
                        "new_start": new_start, "new_count": new_count, "lines": []}
                current["hunks"].append(hunk)
                old_remaining, new_remaining = old_count, new_count
                old_line = old_start if old_count else 0
                new_line = new_start if new_count else 0
        elif line.startswith("new file mode"):
            current["status"] = "added"
            current["old_path"] = ""
        elif line.startswith("deleted file mode"):
            current["status"] = "deleted"
        elif line.startswith("rename from "):
            current["status"] = "renamed"
            current["old_path"] = _unquote_git_path(line[len("rename from "):])
        elif line.startswith("rename to "):
            current["status"] = "renamed"
            current["path"] = _unquote_git_path(line[len("rename to "):])
        elif line.startswith("copy from "):
            current["status"] = "copied"
            current["old_path"] = _unquote_git_path(line[len("copy from "):])
        elif line.startswith("copy to "):
            current["status"] = "copied"
            current["path"] = _unquote_git_path(line[len("copy to "):])
        elif line.startswith("--- "):
            path = _clean_path(line[4:].split("\t", 1)[0], "a/")
            if path:
                current["old_path"] = path
            elif line[4:].strip() == "/dev/null":
                current["old_path"] = ""
        elif line.startswith("+++ "):
            path = _clean_path(line[4:].split("\t", 1)[0], "b/")
            if path:
                current["path"] = path
            elif line[4:].strip() == "/dev/null":
                current["path"] = ""
        elif line.startswith("Binary files ") and line.endswith(" differ"):
            current["binary"] = True
            match = re.match(r"^Binary files (.*) and (.*) differ$", line)
            if match and not current["path"]:
                current["old_path"] = _clean_path(match.group(1), "a/")
                current["path"] = _clean_path(match.group(2), "b/")
        elif line.startswith("GIT binary patch"):
            current["binary"] = True
        index += 1

    _finalize(files)
    if truncated and files:
        files[-1]["truncated"] = True
    return files


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #

def _job(dispatch_id, conversation_id):
    dispatch = routing.identity(dispatch_id)
    requested = routing.identity(conversation_id) if conversation_id else ""
    with routing.connection() as db:
        row = db.execute("SELECT conversation,cwd,trace FROM jobs WHERE id=?", (dispatch,)).fetchone()
    if row is None:
        raise WorktreeDiffError(localize("当前对话找不到这笔派单，请核对派单编号。"))
    if requested and row["conversation"] != requested:
        raise WorktreeDiffError(localize("当前对话找不到这笔派单，请核对派单编号。"), "forbidden")
    try:
        trace = json.loads(row["trace"] or "{}")
    except (TypeError, ValueError):
        trace = {}
    if not isinstance(trace, dict):
        trace = {}
    workdir = trace.get("workdir") or row["cwd"]
    if not workdir:
        raise WorktreeDiffError(localize("这笔派单没有可审阅的工作目录。"))
    try:
        directory = workspace.physical_path(workdir)
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorktreeDiffError(localize("找不到这笔派单的工作目录：{0}", exc)) from exc
    if not directory.is_dir():
        raise WorktreeDiffError(localize("这笔派单的工作目录已不存在。"))
    repo = workspace.git_root(directory)
    if repo is None:
        raise WorktreeDiffError(localize("这笔派单的工作目录不是可读取的 Git 仓库。"))
    return row["conversation"], directory, repo, trace


def worktree_diff(dispatch_id, conversation_id="", max_bytes=DEFAULT_MAX_BYTES):
    """Return a structured, bounded diff of the dispatch's whole Git worktree."""
    try:
        requested = int(max_bytes)
    except (TypeError, ValueError):
        raise WorktreeDiffError(localize("max_bytes 必须是整数")) from None
    limit = max(_MIN_MAX_BYTES, min(requested, _MAX_MAX_BYTES))
    conversation, directory, repo, trace = _job(dispatch_id, conversation_id)

    base = _base_commit(repo, trace)
    if not base:
        base = _empty_tree(repo)
    if not base:
        raise WorktreeDiffError(localize("无法解析工作树的基线提交。"))
    head = _head(repo)
    status = _status(repo)

    hasher = hashlib.sha256()
    hasher.update(b"head\0")
    hasher.update(head.encode("utf-8", "replace"))
    hasher.update(b"\0status\0")
    hasher.update(status)
    hasher.update(b"\0diff\0")

    with _temporary_index(repo, base) as env:
        raw, total = _capture_diff(repo, base, env, hasher, limit, _HARD_DIFF_BYTES)

    truncated = total > limit
    parse_bytes = raw
    if truncated:
        cut = raw.rfind(b"\n") + 1
        if cut != len(raw):
            parse_bytes = raw[:cut]
    text = parse_bytes.decode("utf-8", "replace")
    files = parse_unified_diff(text, truncated=truncated)
    return {
        "dispatch_id": routing.identity(dispatch_id),
        "conversation_id": conversation,
        "workdir": str(directory),
        "repo": str(repo),
        "base": base,
        "head": head,
        "diff_revision": hasher.hexdigest(),
        "truncated": truncated,
        "bytes": len(raw),
        "total_bytes": total,
        "max_bytes": limit,
        "has_changes": bool(files),
        "files": files,
    }