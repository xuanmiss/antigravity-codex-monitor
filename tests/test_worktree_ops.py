"""Confirmed managed-worktree merge/discard: Git safety, ledger ordering and HTTP."""
from contextlib import ExitStack, contextmanager
from http.client import HTTPConnection
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(PLUGIN))
import dashboard_server
import dispatch_status
import dispatch_workspace as workspace
import routing
import worktree_ops

import test_monitor as monitor_tests


class _Proc:
    pid = 4242


class WorktreeOpsTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        self.root = Path(contexts.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / "project"
        self.scratch = self.root / "scratch"
        contexts.enter_context(patch.dict(os.environ, CODEX_HOME=str(self.root / "home"),
            ANTIGRAVITY_SCRATCH_DIR=str(self.scratch), GIT_CONFIG_COUNT="0",
            ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY="0"))
        os.environ.pop(routing.POLICY_ENV, None)
        self.available = {"codex", "claude"}
        contexts.enter_context(patch.object(routing, "executable", side_effect=self.available.__contains__))
        contexts.enter_context(patch.object(routing, "discover_executable", return_value="cli"))
        self.project.mkdir()
        workspace.git(self.project, "init", "-q")
        workspace.git(self.project, "config", "user.email", "test@example.invalid")
        workspace.git(self.project, "config", "user.name", "Worktree Test")
        (self.project / "src").mkdir()
        (self.project / "src/base.txt").write_text("base", encoding="utf-8")
        workspace.git(self.project, "add", ".")
        workspace.git(self.project, "commit", "-qm", "base")
        # Create the additive side tables (and prove the schema version stays current).
        with routing.connection(True) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], routing.SCHEMA_VERSION)
            for table in ("worktree_reservations", "worktree_dispositions"):
                self.assertIsNotNone(db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())

    # -- helpers ---------------------------------------------------------- #
    def git(self, repo, *args):
        return workspace.git(repo, *args)

    def write(self, repo, relative, text):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, repo, message):
        workspace.git(repo, "add", "-A")
        workspace.git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                      "commit", "-qm", message)

    def make_worktree(self):
        job = dict(id="source", conversation="room", executor="codex", cwd=str(self.project),
                   mode="write", resume="")
        plan = workspace.plan_working_directory(job)
        self.assertIsNotNone(plan.target)
        checkout = workspace.working_directory(job, plan=plan)
        self.insert_job("source", conversation="room", executor="codex", status="completed",
                        trace={"workdir": str(checkout), "workspace_kind": "worktree",
                               "workspace_plan": plan.record(),
                               "source_workdir": str(self.project)})
        return checkout

    def insert_job(self, did, *, conversation="room", executor="codex", status="completed", trace=None,
                   cwd=None):
        stamp = routing.now_ms()
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs (id,conversation,prompt,cwd,mode,effort,resume,executor,
                status,created,started,updated,trace,attempt_id)
                VALUES (?,?,?,?,?,?,'',?,?,?,?,?,?,?)""",
                (did, conversation, "task", str(cwd or self.project), "write", "medium", executor,
                 status, stamp, stamp, stamp, json.dumps(trace or {}), "attempt"))

    def row(self, did):
        with routing.connection() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (did,)).fetchone()
            return dict(row) if row else None

    def disposition(self, target):
        with routing.connection() as db:
            row = db.execute("SELECT status,detail FROM worktree_dispositions WHERE resource_key=?",
                             (worktree_ops._resource_key(target),)).fetchone()
            return dict(row) if row else None

    def reservations(self, target):
        with routing.connection() as db:
            return db.execute("SELECT op FROM worktree_reservations WHERE resource_key=?",
                              (worktree_ops._resource_key(target),)).fetchall()

    def prepare(self, did, **kwargs):
        with patch.object(routing, "spawn_worker", return_value=_Proc()):
            return routing.prepare("room", did, "task", str(self.project), executor="codex", **kwargs)

    def submit_pending(self, did):
        routing.save_global_defaults(default_executor="ask")
        with patch.object(routing, "spawn_worker", return_value=_Proc()):
            return routing.prepare("room", did, "task", str(self.project))

    # -- merge ------------------------------------------------------------ #
    def test_clean_fast_forward_merge_marks_disposition(self):
        checkout = self.make_worktree()
        self.write(checkout, "src/base.txt", "worktree")
        self.commit(checkout, "edit in worktree")
        preview = worktree_ops.merge_monitor_worktree("source", "room")
        self.assertTrue(preview["ready"], preview)
        self.assertEqual(preview["ahead_commits"], 1)
        self.assertEqual(preview["source_repo"], str(self.project))
        self.assertTrue(preview["source_branch"])
        self.assertTrue(preview["diffstat"])
        self.assertTrue(preview["confirm_token"])

        receipt = worktree_ops.merge_monitor_worktree("source", "room", dry_run=False,
                                                      confirm_token=preview["confirm_token"])
        self.assertTrue(receipt["merged"])
        self.assertTrue(receipt["fast_forward"])
        self.assertEqual((self.project / "src/base.txt").read_text(encoding="utf-8"), "worktree")
        self.assertEqual(workspace.git(self.project, "rev-parse", "HEAD").stdout.strip(),
                         workspace.git(checkout, "rev-parse", "HEAD").stdout.strip())
        stored = self.disposition(checkout)
        self.assertEqual(stored["status"], "merged")
        self.assertEqual(json.loads(stored["detail"])["worktree_head"], preview["worktree_head"])
        self.assertEqual(self.reservations(checkout), [])

    def test_three_way_merge_creates_merge_commit(self):
        checkout = self.make_worktree()
        self.write(checkout, "src/worktree.txt", "from worktree")
        self.commit(checkout, "worktree side")
        self.write(self.project, "src/source.txt", "from source")
        self.commit(self.project, "source side")
        preview = worktree_ops.merge_monitor_worktree("source", "room")
        self.assertTrue(preview["ready"], preview)
        receipt = worktree_ops.merge_monitor_worktree("source", "room", dry_run=False,
                                                      confirm_token=preview["confirm_token"])
        self.assertFalse(receipt["fast_forward"])
        self.assertEqual((self.project / "src/worktree.txt").read_text(encoding="utf-8"), "from worktree")
        self.assertEqual((self.project / "src/source.txt").read_text(encoding="utf-8"), "from source")
        parents = workspace.git(self.project, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()
        self.assertEqual(len(parents), 3)  # merge commit: HEAD + two parents

    def test_dirty_source_or_worktree_is_rejected(self):
        checkout = self.make_worktree()
        self.write(checkout, "src/base.txt", "worktree")
        self.commit(checkout, "edit")
        self.write(self.project, "src/base.txt", "dirty source")
        preview = worktree_ops.merge_monitor_worktree("source", "room")
        self.assertFalse(preview["ready"])
        self.assertIn("源工作区", preview["reason"])
        self.assertEqual(preview["confirm_token"], "")
        self.write(self.project, "src/base.txt", "base")
        with self.assertRaises(ValueError):
            worktree_ops.merge_monitor_worktree("source", "room", dry_run=False, confirm_token="")

        self.write(checkout, "src/base.txt", "dirty worktree")
        preview = worktree_ops.merge_monitor_worktree("source", "room")
        self.assertFalse(preview["ready"])
        self.assertIn("工作副本", preview["reason"])

    def test_preview_token_is_invalidated_by_state_change(self):
        checkout = self.make_worktree()
        self.write(checkout, "src/base.txt", "first")
        self.commit(checkout, "first")
        preview = worktree_ops.merge_monitor_worktree("source", "room")
        self.assertTrue(preview["ready"])
        self.write(checkout, "src/base.txt", "second")
        self.commit(checkout, "second")
        with self.assertRaises(worktree_ops.WorktreeOperationError) as caught:
            worktree_ops.merge_monitor_worktree("source", "room", dry_run=False,
                                                confirm_token=preview["confirm_token"])
        self.assertEqual(caught.exception.code, "stale_worktree")
        self.assertEqual((self.project / "src/base.txt").read_text(encoding="utf-8"), "base")
        self.assertEqual(self.reservations(checkout), [])

    def test_merge_conflict_aborts_and_preserves_worktree(self):
        checkout = self.make_worktree()
        self.write(checkout, "src/base.txt", "worktree")
        self.commit(checkout, "worktree edit")
        self.write(self.project, "src/base.txt", "source")
        self.commit(self.project, "source edit")
        before = workspace.git(self.project, "rev-parse", "HEAD").stdout.strip()
        # Preview normally reports the conflict; bypass that check to exercise the
        # merge-time abort path against unchanged, version-bound state.
        with patch.object(worktree_ops, "_conflicts", return_value=[]):
            preview = worktree_ops.merge_monitor_worktree("source", "room")
            self.assertTrue(preview["ready"], preview)
            with self.assertRaises(worktree_ops.WorktreeOperationError) as caught:
                worktree_ops.merge_monitor_worktree("source", "room", dry_run=False,
                                                    confirm_token=preview["confirm_token"])
        self.assertEqual(caught.exception.code, "merge_failed")
        self.assertEqual(workspace.git(self.project, "rev-parse", "HEAD").stdout.strip(), before)
        self.assertEqual((self.project / "src/base.txt").read_text(encoding="utf-8"), "source")
        self.assertEqual(workspace.git(self.project, "status", "--porcelain").stdout.strip(), b"")
        self.assertTrue(checkout.is_dir())
        self.assertEqual((checkout / "src/base.txt").read_text(encoding="utf-8"), "worktree")
        self.assertEqual(self.reservations(checkout), [])

    def test_merge_commit_uncommitted_commits_and_merges_dirty_worktree(self):
        checkout = self.make_worktree()
        self.write(checkout, "src/base.txt", "uncommitted")
        self.write(checkout, "src/new.txt", "new file")
        preview = worktree_ops.merge_monitor_worktree("source", "room")
        self.assertFalse(preview["ready"])
        self.assertEqual(sorted(preview["uncommitted_files"]), ["src/base.txt", "src/new.txt"])
        self.assertTrue(preview["has_uncommitted"])
        self.assertTrue(preview["can_commit_and_merge"])
        self.assertIn("工作副本", preview["reason"])
        self.assertEqual(preview["confirm_token"], "")
        with self.assertRaises(worktree_ops.WorktreeOperationError) as caught:
            worktree_ops.merge_monitor_worktree("source", "room", dry_run=False, confirm_token="")
        self.assertEqual(caught.exception.code, "invalid_token")

        preview = worktree_ops.merge_monitor_worktree("source", "room", commit_uncommitted=True,
                                                      commit_message="  feat: saved work  ")
        self.assertTrue(preview["ready"], preview)
        self.assertTrue(preview["has_uncommitted"])
        self.assertTrue(preview["can_commit_and_merge"])
        receipt = worktree_ops.merge_monitor_worktree(
            "source", "room", dry_run=False, confirm_token=preview["confirm_token"],
            commit_uncommitted=True, commit_message="feat: saved work")
        self.assertTrue(receipt["merged"])
        self.assertTrue(receipt["committed_uncommitted"])
        self.assertTrue(receipt["commit_head"])
        self.assertEqual(receipt["worktree_head"], receipt["commit_head"])
        self.assertEqual((self.project / "src/base.txt").read_text(encoding="utf-8"), "uncommitted")
        self.assertEqual((self.project / "src/new.txt").read_text(encoding="utf-8"), "new file")
        subject = workspace.git(self.project, "log", "-1", "--format=%s").stdout.decode().strip()
        self.assertEqual(subject, "feat: saved work")

    def test_merge_commit_uncommitted_defaults_identity_and_message(self):
        checkout = self.make_worktree()
        workspace.git(self.project, "config", "--unset", "user.name")
        workspace.git(self.project, "config", "--unset", "user.email")
        self.write(checkout, "src/base.txt", "dirty")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with patch.dict(os.environ, env, clear=True):
            preview = worktree_ops.merge_monitor_worktree("source", "room", commit_uncommitted=True)
            self.assertTrue(preview["ready"], preview)
            receipt = worktree_ops.merge_monitor_worktree(
                "source", "room", dry_run=False, confirm_token=preview["confirm_token"],
                commit_uncommitted=True)
        self.assertTrue(receipt["merged"])
        self.assertTrue(receipt["committed_uncommitted"])
        subject = workspace.git(self.project, "log", "-1", "--format=%s").stdout.decode().strip()
        self.assertEqual(subject, "chore: commit worktree changes (source)")
        author = workspace.git(self.project, "log", "-1", "--format=%an <%ae>").stdout.decode().strip()
        self.assertEqual(author, "Monitor <monitor@local.invalid>")

    def test_merge_commit_uncommitted_rejects_stale_and_tampered_preview(self):
        checkout = self.make_worktree()
        self.write(checkout, "src/base.txt", "one")
        preview = worktree_ops.merge_monitor_worktree("source", "room", commit_uncommitted=True)
        self.assertTrue(preview["ready"], preview)
        self.write(checkout, "src/base.txt", "two changed")
        with self.assertRaises(worktree_ops.WorktreeOperationError) as caught:
            worktree_ops.merge_monitor_worktree("source", "room", dry_run=False,
                                                confirm_token=preview["confirm_token"],
                                                commit_uncommitted=True)
        self.assertEqual(caught.exception.code, "stale_worktree")
        self.assertEqual((self.project / "src/base.txt").read_text(encoding="utf-8"), "base")
        self.assertTrue(checkout.exists())
        self.assertEqual(self.reservations(checkout), [])

        self.commit(checkout, "committed")
        clean = worktree_ops.merge_monitor_worktree("source", "room", commit_uncommitted=True)
        self.assertTrue(clean["ready"], clean)
        with self.assertRaises(worktree_ops.WorktreeOperationError) as caught:
            worktree_ops.merge_monitor_worktree("source", "room", dry_run=False,
                                                confirm_token=clean["confirm_token"],
                                                commit_uncommitted=False)
        self.assertEqual(caught.exception.code, "stale_worktree")
        self.assertEqual((self.project / "src/base.txt").read_text(encoding="utf-8"), "base")

    def test_merge_commit_failure_preserves_source_repository(self):
        checkout = self.make_worktree()
        hook = self.project / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        self.write(checkout, "src/base.txt", "dirty")
        before = workspace.git(self.project, "rev-parse", "HEAD").stdout.strip()
        preview = worktree_ops.merge_monitor_worktree("source", "room", commit_uncommitted=True)
        self.assertTrue(preview["ready"], preview)
        with self.assertRaises(worktree_ops.WorktreeOperationError) as caught:
            worktree_ops.merge_monitor_worktree("source", "room", dry_run=False,
                                                confirm_token=preview["confirm_token"],
                                                commit_uncommitted=True)
        self.assertEqual(caught.exception.code, "commit_failed")
        self.assertEqual(workspace.git(self.project, "rev-parse", "HEAD").stdout.strip(), before)
        self.assertEqual((self.project / "src/base.txt").read_text(encoding="utf-8"), "base")
        self.assertTrue(checkout.exists())
        self.assertEqual(self.reservations(checkout), [])

    # -- discard ---------------------------------------------------------- #
    def test_reservation_blocks_dispatch_and_pending_jobs_block_discard(self):
        checkout = self.make_worktree()
        with routing.connection(True) as db:
            db.execute("""INSERT INTO worktree_reservations (resource_key,op,conversation,token,created_ms)
                          VALUES (?,?,?,?,?)""",
                       (worktree_ops._resource_key(checkout), "merge", "room", "token", routing.now_ms()))
        with self.assertRaisesRegex(ValueError, "正在合并"):
            self.prepare("blocked")
        self.assertIsNone(self.row("blocked"))
        with routing.connection(True) as db:
            db.execute("DELETE FROM worktree_reservations")
        preview = worktree_ops.discard_monitor_worktree("source", "room")
        self.assertTrue(preview["can_discard"], preview)
        self.submit_pending("pending")
        blocked = worktree_ops.discard_monitor_worktree("source", "room")
        self.assertFalse(blocked["can_discard"])
        self.assertTrue(any("pending" in text for text in blocked["warnings"]))
        routing.cancel_pending("room", "pending")

    def test_multi_session_and_executor_references_warn_but_allow(self):
        checkout = self.make_worktree()
        self.insert_job("foreign", conversation="other", executor="claude", status="completed",
                        trace={"workdir": str(checkout / "src")})
        preview = worktree_ops.discard_monitor_worktree("source", "room")
        self.assertTrue(preview["can_discard"], preview)
        self.assertTrue(any("other" in line for line in preview["referenced_by"]))
        self.assertTrue(any("其他对话" in warning for warning in preview["warnings"]))
        self.assertTrue(preview["confirm_token"])

        # A running reference is a hard blocker.
        self.insert_job("working", conversation="other", executor="claude", status="running",
                        trace={"workdir": str(checkout)})
        blocked = worktree_ops.discard_monitor_worktree("source", "room")
        self.assertFalse(blocked["can_discard"])
        self.assertTrue(any("正在运行" in warning or "运行中" in warning for warning in blocked["warnings"]))

    def test_discard_allows_unchanged_dirty_worktree_and_rejects_dirty_changes(self):
        checkout = self.make_worktree()
        dirty = checkout / "src/base.txt"
        dirty.write_text("dirty", encoding="utf-8")
        preview = worktree_ops.discard_monitor_worktree("source", "room")
        self.assertTrue(preview["can_discard"], preview)
        self.assertTrue(any("未提交" in line for line in preview["warnings"]))
        self.assertTrue(preview["confirm_token"])

        dirty.write_text("dirty changed", encoding="utf-8")
        with self.assertRaises(worktree_ops.WorktreeOperationError) as caught:
            worktree_ops.discard_monitor_worktree("source", "room", dry_run=False,
                                                  confirm_token=preview["confirm_token"])
        self.assertEqual(caught.exception.code, "stale_worktree")
        self.assertTrue(checkout.exists())
        self.assertEqual(self.reservations(checkout), [])

        preview = worktree_ops.discard_monitor_worktree("source", "room")
        self.assertTrue(preview["can_discard"], preview)
        info = dirty.stat()
        os.utime(dirty, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        with self.assertRaises(worktree_ops.WorktreeOperationError) as caught:
            worktree_ops.discard_monitor_worktree("source", "room", dry_run=False,
                                                  confirm_token=preview["confirm_token"])
        self.assertEqual(caught.exception.code, "stale_worktree")
        self.assertTrue(checkout.exists())
        self.assertEqual(self.reservations(checkout), [])

        preview = worktree_ops.discard_monitor_worktree("source", "room")
        self.assertTrue(preview["can_discard"], preview)
        receipt = worktree_ops.discard_monitor_worktree("source", "room", dry_run=False,
                                                        confirm_token=preview["confirm_token"])
        self.assertTrue(receipt["discarded"])
        self.assertFalse(checkout.exists())
        self.assertEqual(self.reservations(checkout), [])

    def test_discard_cleans_git_and_worktree_ledger_then_blocks_recreation(self):
        checkout = self.make_worktree()
        ledger = self.scratch / "worktrees/worktrees.sqlite"
        with __import__("sqlite3").connect(ledger) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM coverage WHERE target=?", (str(checkout),)).fetchone()[0], 1)
        preview = worktree_ops.discard_monitor_worktree("source", "room")
        self.assertTrue(preview["can_discard"], preview)
        receipt = worktree_ops.discard_monitor_worktree("source", "room", dry_run=False,
                                                        confirm_token=preview["confirm_token"])
        self.assertTrue(receipt["discarded"])
        self.assertFalse(checkout.exists())
        with __import__("sqlite3").connect(ledger) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM coverage WHERE target=?", (str(checkout),)).fetchone()[0], 0)
        self.assertEqual(self.disposition(checkout)["status"], "discarded")
        self.assertEqual(self.reservations(checkout), [])
        # An old dispatch must not silently recreate the empty checkout on the same hash.
        with self.assertRaisesRegex(ValueError, "丢弃"):
            self.prepare("recreate")
        self.assertIsNone(self.row("recreate"))

    def test_retryable_cleanup_when_directory_already_gone(self):
        checkout = self.make_worktree()
        shutil.rmtree(checkout)
        preview = worktree_ops.discard_monitor_worktree("source", "room")
        self.assertTrue(preview["can_discard"], preview)
        self.assertTrue(any("已不存在" in warning for warning in preview["warnings"]))
        with patch.object(worktree_ops, "_cleanup_worktree_ledger", side_effect=OSError("busy")):
            with self.assertRaises(OSError):
                worktree_ops.discard_monitor_worktree("source", "room", dry_run=False,
                                                      confirm_token=preview["confirm_token"])
        self.assertEqual(self.reservations(checkout), [])
        # The same still-valid token retries the unfinished cleanup.
        receipt = worktree_ops.discard_monitor_worktree("source", "room", dry_run=False,
                                                        confirm_token=preview["confirm_token"])
        self.assertTrue(receipt["discarded"])
        self.assertEqual(self.disposition(checkout)["status"], "discarded")

    def test_expired_and_tampered_tokens_are_rejected(self):
        checkout = self.make_worktree()
        preview = worktree_ops.discard_monitor_worktree("source", "room")
        with self.assertRaises(worktree_ops.WorktreeOperationError) as caught:
            worktree_ops.discard_monitor_worktree("source", "room", dry_run=False,
                                                  confirm_token=preview["confirm_token"] + "x")
        self.assertEqual(caught.exception.code, "invalid_token")
        with patch.object(worktree_ops, "_now_ms", return_value=preview["expires_at_ms"] + 1):
            with self.assertRaises(worktree_ops.WorktreeOperationError) as expired:
                worktree_ops.discard_monitor_worktree("source", "room", dry_run=False,
                                                      confirm_token=preview["confirm_token"])
        self.assertEqual(expired.exception.code, "token_expired")

    # -- MCP / HTTP ------------------------------------------------------- #
    def test_mcp_tools_are_app_only(self):
        self.assertLessEqual(len("mcp_antigravity-codex-monitor_monitor_merge_monitor_worktree"), 64)
        self.assertLessEqual(len("mcp_antigravity-codex-monitor_monitor_discard_monitor_worktree"), 64)

        class WithDashboard:
            dashboard = dashboard_server

        modules = monitor_tests.MonitorTests.server_modules(WithDashboard)
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location("worktree_server", PLUGIN / "server.py")
            server = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(server)
        for name in ("merge_monitor_worktree", "discard_monitor_worktree"):
            self.assertIn(name, server.mcp.tools)
            _, _, meta = server.mcp.tools[name]
            self.assertEqual(meta, {"ui": {"visibility": ["app"]}})
        checkout = self.make_worktree()
        self.write(checkout, "src/base.txt", "mcp")
        self.commit(checkout, "mcp edit")
        preview = server.merge_monitor_worktree("source", "room", True)
        self.assertFalse(getattr(preview, "isError", False))
        self.assertTrue(preview.structuredContent["worktree_receipt"]["ready"])
        confirmed = server.merge_monitor_worktree(
            "source", "room", False, preview.structuredContent["worktree_receipt"]["confirm_token"])
        self.assertTrue(confirmed.structuredContent["worktree_receipt"]["merged"])

    def test_panel_commit_and_merge_ui_hooks(self):
        page = (PLUGIN / "ui" / "app.html").read_text(encoding="utf-8")
        source = (PLUGIN.parent / "ui-src" / "app.ts").read_text(encoding="utf-8")
        for marker in ("data-worktree-commit-merge", "data-worktree-message", "data-worktree-confirm",
                       "commit_uncommitted", "commit_message", "commit_head"):
            self.assertIn(marker, source)
        for marker in ("data-worktree-commit-merge", "commit_uncommitted", "commit_message", "data-worktree-message"):
            self.assertIn(marker, page)
        for marker in ("提交并合并", "确认提交并合并", "提交说明（留空自动生成）",
                       "已提交并合并到源分支", "uncommitted_files", "can_commit_and_merge"):
            self.assertIn(marker, source)
        for key in ("提交并合并", "确认提交并合并", "提交说明（留空自动生成）",
                    "工作副本有 {0} 个未提交文件：", "已提交并合并到源分支（提交 {0}）。"):
            self.assertIn(key, json.loads((PLUGIN.parent / "ui-src" / "en.json").read_text(encoding="utf-8")))

    def test_http_merge_and_discard_endpoints_and_scope(self):
        merge_checkout = self.make_worktree()
        self.write(merge_checkout, "src/base.txt", "http")
        self.commit(merge_checkout, "http edit")

        class Quiet(dashboard_server.DashboardHandler):
            def log_message(self, *args):
                pass

        with dashboard_server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def post(path, action, data, changes=None):
                    headers = {"Origin": f"http://127.0.0.1:{server.server_port}",
                               "Content-Type": "application/json", "X-Monitor-Action": action}
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=8)
                    try:
                        connection.request("POST", path, json.dumps(data), {**headers, **(changes or {})})
                        response = connection.getresponse()
                        return response.status, json.load(response)
                    finally:
                        connection.close()

                body = dict(dispatch_id="source", conversation_id="room", dry_run=True)
                for changes in ({"Origin": "http://other"}, {"X-Monitor-Action": "steer"},
                                {"Content-Type": "text/plain"}):
                    self.assertEqual(post("/api/worktree/merge", "worktree_merge", body, changes)[0], 403)
                self.assertEqual(post("/api/worktree/merge", "worktree_merge",
                                      dict(body, conversation_id="other"))[0], 400)
                status, preview = post("/api/worktree/merge", "worktree_merge", body)
                self.assertEqual(status, 200)
                receipt = preview["worktree_receipt"]
                self.assertTrue(receipt["ready"])
                status, confirmed = post("/api/worktree/merge", "worktree_merge",
                                         dict(body, dry_run=False, confirm_token=receipt["confirm_token"]))
                self.assertEqual(status, 200)
                self.assertTrue(confirmed["worktree_receipt"]["merged"])

                status, discard = post("/api/worktree/discard", "worktree_discard",
                                       dict(body, dispatch_id="source", conversation_id="room", dry_run=True))
                self.assertEqual(status, 200)
                self.assertTrue(discard["worktree_receipt"]["can_discard"])
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
