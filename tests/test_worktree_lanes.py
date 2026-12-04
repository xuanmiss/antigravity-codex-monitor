from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import hashlib
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
import dispatch_status
import dispatch_worker
import dispatch_workspace as workspace
import model_catalog
import routing


class WorktreeLaneTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        self.root = Path(contexts.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / "project"
        self.scratch = self.root / "scratch"
        contexts.enter_context(patch.dict(os.environ, CODEX_HOME=str(self.root / "home"),
            ANTIGRAVITY_SCRATCH_DIR=str(self.scratch), GIT_CONFIG_COUNT="0"))
        os.environ.pop(routing.POLICY_ENV, None)
        self.available = {"codex", "claude"}
        contexts.enter_context(patch.object(routing, "executable", side_effect=self.available.__contains__))
        contexts.enter_context(patch.object(routing, "discover_executable", return_value="cli"))
        self.spawn = Mock(return_value=SimpleNamespace(pid=os.getpid()))
        popen = subprocess.Popen

        def launch(args, **kwargs):
            if len(args) > 1 and str(args[1]).endswith("dispatch_worker.py"):
                return self.spawn(args, **kwargs)
            return popen(args, **kwargs)

        contexts.enter_context(patch.object(subprocess, "Popen", launch))
        self.project.mkdir()
        workspace.git(self.project, "init", "-q")
        (self.project / "src").mkdir()
        (self.project / "src/base.txt").write_text("base", encoding="utf-8")
        workspace.git(self.project, "add", ".")
        workspace.git(self.project, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                      "commit", "-qm", "base")

    def submit(self, job_id, *, cwd=None, **kwargs):
        return routing.prepare("room", job_id, "task", str(self.project) if cwd is None else str(cwd), **kwargs)

    def job(self, job_id):
        with routing.connection() as db:
            return db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def plan(self, job_id):
        return workspace.WorkspacePlan.from_record(json.loads(self.job(job_id)["trace"])["workspace_plan"])

    def run_worker(self, job_id, session):
        job = self.job(job_id)

        def finish(job, trace, *_):
            self.assertEqual(Path(job["cwd"]), Path(trace["workspace_plan"]["directory"]))
            self.assertEqual(trace["worktree_lane"], job["worktree_lane"])
            dispatch_worker.publish_session(job, trace, session)
            return "completed"

        with patch.object(dispatch_worker, "run_codex", side_effect=finish), \
             patch.object(dispatch_worker.claude_worker, "run_claude", side_effect=finish):
            dispatch_worker.main(job_id, job["attempt_id"])
        self.assertEqual(self.job(job_id)["status"], "completed")
        trace = json.loads(self.job(job_id)["trace"])
        self.assertEqual(trace["worktree_lane"], self.job(job_id)["worktree_lane"])
        return Path(trace["workdir"])

    def test_v11_and_v12_read_projection_then_migration(self):
        for version in (11, 12):
            with self.subTest(version=version), patch.object(routing, "database", return_value=self.root / f"v{version}.sqlite"):
                self.submit("legacy", mode="read-only", executor="codex")
                self.run_worker("legacy", "legacy-session")
                self.submit("pending", mode="read-only")
                with routing.connection(True) as db:
                    if version == 11:
                        db.execute("DROP TRIGGER jobs_claude_model_insert")
                        db.execute("DROP TRIGGER jobs_claude_model_update")
                        db.execute("ALTER TABLE jobs DROP COLUMN requested_claude_model")
                    for field in ("requested_executor", "requested_worktree_lane", "worktree_lane"):
                        db.execute(f"ALTER TABLE jobs DROP COLUMN {field}")
                    db.execute(f"PRAGMA user_version={version}")
                    guards = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
                pending = routing.context_state("room")["pending_choice"]
                self.assertEqual(pending["worktree_lane"], "")
                self.assertIsNone(pending["requested_executor"])
                self.assertIsNone(pending["requested_worktree_lane"])
                self.assertNotIn("worktree_lane", dispatch_status.summary("room", "legacy"))
                self.assertEqual(workspace.existing_speed_directory("room", self.project, pending), self.project)
                probe = dict(id="next", conversation="room", executor="codex", resume="legacy-session")
                self.assertEqual(workspace.previous_directory(probe, self.scratch), self.project)
                with routing.connection() as db:
                    self.assertNotIn("worktree_lane", routing._dispatch_receipt(db, "room", "legacy", replayed=True))
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], version)
                with routing.connection(True) as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 14)
                    self.assertEqual(tuple(db.execute("SELECT requested_executor,requested_worktree_lane,worktree_lane "
                                                      "FROM jobs WHERE id='legacy'").fetchone()), (None, None, ""))
                    current = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
                    self.assertEqual({name: current[name] for name in guards}, guards)
                    with self.assertRaises(sqlite3.IntegrityError):
                        db.execute("UPDATE jobs SET requested_codex_model='gpt-5',executor='claude' WHERE id='legacy'")
                    with self.assertRaises(sqlite3.IntegrityError):
                        db.execute("UPDATE jobs SET requested_claude_model='sonnet' WHERE id='legacy'")

    def test_legacy_digest_and_lane_digest(self):
        key = "room\0" + os.path.normcase(str(self.project))
        for lane, suffix in (("", ""), ("Lane.a-1", "\0Lane.a-1")):
            expected = hashlib.sha256((key + suffix).encode()).hexdigest()[:24]
            self.assertEqual(workspace.checkout_path(self.scratch, "room", self.project, lane),
                             self.scratch / "worktrees" / expected)

    def test_override_bypasses_unhealthy_route_and_preserves_defaults(self):
        self.assertEqual(self.submit("first", mode="read-only", executor="claude")["executor"], "claude")
        with routing.connection() as db:
            self.assertIsNone(db.execute("SELECT executor FROM routes").fetchone())
        self.assertEqual(self.submit("default", mode="read-only", executor="")["status"], "pending")
        routing.choose("room", "claude", "default")
        self.available.remove("claude")
        routing.set_speed("room", "fast")
        with self.assertRaises(routing.ModelPolicyError):
            self.submit("codex", mode="read-only", executor="codex", codex_model="gpt-5")
        routing.set_model_policy("allow_override")
        self.submit("codex", mode="read-only", executor="codex", codex_model="gpt-5")
        job = self.job("codex")
        self.assertEqual((job["requested_executor"], job["codex_speed"], job["launch_codex_model"],
                          job["codex_model_source"]), ("codex", "fast", "gpt-5", "request"))
        with routing.connection() as db:
            self.assertEqual(routing.saved_executor(db, "room"), "claude")
            self.assertIsNone(db.execute("SELECT speed FROM next_codex_speed").fetchone())
        with self.assertRaisesRegex(ValueError, "对话已选 claude"):
            self.submit("unhealthy", mode="read-only")

    def test_override_replay_and_request_conflicts(self):
        self.submit("named", executor="claude", worktree_lane="auto", claude_model="sonnet")
        self.assertEqual(self.job("named")["requested_worktree_lane"], "auto")
        self.available.remove("claude")
        replay = self.submit("named", executor="claude", worktree_lane="auto", claude_model="sonnet")
        self.assertEqual((replay["replayed"], replay["executor"], replay["worktree_lane"]), (True, "claude", "named"))
        for executor, lane in ((None, "auto"), ("claude", "named"), ("claude", "")):
            with self.subTest(executor=executor, lane=lane), self.assertRaisesRegex(ValueError, "派单 ID"):
                self.submit("named", executor=executor, worktree_lane=lane, claude_model="sonnet")
        with self.assertRaisesRegex(ValueError, "未找到 claude"):
            self.submit("new", executor="claude")
        self.assertEqual(self.submit("omitted", mode="read-only")["executor"], "codex")
        with self.assertRaisesRegex(ValueError, "派单 ID"):
            self.submit("omitted", mode="read-only", executor="codex")
        self.assertEqual(self.spawn.call_count, 2)

    def test_incompatible_executor_parameters_are_rejected(self):
        for executor, arguments in (("other", {}), ("claude", {"codex_model": "gpt-5"}),
                                    ("dsh", {"codex_speed": "inherit"}), ("codex", {"claude_model": "sonnet"})):
            with self.subTest(executor=executor, arguments=arguments), self.assertRaises(ValueError):
                self.submit("invalid", executor=executor, **arguments)
        self.spawn.assert_not_called()

    def test_concurrent_codex_and_claude_writes_have_distinct_detached_worktrees(self):
        def submit(executor):
            return self.submit(executor, executor=executor, worktree_lane=executor)

        with ThreadPoolExecutor(2) as pool:
            codex, claude = pool.map(submit, ("codex", "claude"))
        self.assertEqual((codex["status"], claude["status"]), ("running", "running"))
        self.assertEqual((codex["executor"], claude["executor"]), ("codex", "claude"))
        with self.assertRaises(routing.ResourceConflictError) as error:
            self.submit("blocked", executor="claude", worktree_lane="codex", cwd=self.project / "src")
        self.assertEqual(error.exception.conflicts[0]["dispatch_id"], "codex")
        self.assertIsNone(self.job("blocked"))
        refs = workspace.git(self.project, "for-each-ref", "refs/heads").stdout
        ready = Barrier(2, timeout=10)

        def run(job, trace, *_):
            dispatch_worker.publish_session(job, trace, job["executor"] + "-session")
            ready.wait()
            return "completed"

        with patch.object(dispatch_worker, "run_codex", side_effect=run), \
             patch.object(dispatch_worker.claude_worker, "run_claude", side_effect=run), ThreadPoolExecutor(2) as pool:
            attempts = [self.job(executor)["attempt_id"] for executor in ("codex", "claude")]
            list(pool.map(dispatch_worker.main, ("codex", "claude"), attempts))
        jobs = [self.job(executor) for executor in ("codex", "claude")]
        self.assertEqual([job["status"] for job in jobs], ["completed", "completed"])
        paths = [Path(json.loads(job["trace"])["workdir"]) for job in jobs]
        self.assertNotEqual(*paths)
        self.assertEqual(workspace.git(self.project, "for-each-ref", "refs/heads").stdout, refs)
        for path in paths:
            self.assertTrue((path / "src/base.txt").is_file())
            self.assertNotEqual(workspace.git(path, "symbolic-ref", "-q", "HEAD", check=False).returncode, 0)
        (paths[0] / "src/base.txt").write_text("edited", encoding="utf-8")
        self.assertEqual((paths[1] / "src/base.txt").read_text(encoding="utf-8"), "base")
        self.assertEqual(dispatch_status.summary("room", "claude")["worktree_lane"], "claude")

    def test_lane_validation_and_unborn_checkout(self):
        plain = self.root / "plain"
        plain.mkdir()
        self.scratch.mkdir()
        for cwd, mode, lane in ((self.project, "read-only", "lane"), (plain, "write", "lane"),
                                (self.scratch, "write", "auto"), ("", "write", "lane"),
                                (self.project, "write", "../bad"), (self.project, "write", "a" * 65),
                                (self.project, "write", "lane\n")):
            with self.subTest(cwd=cwd, mode=mode, lane=lane), self.assertRaisesRegex(ValueError, "worktree_lane"):
                self.submit("invalid", cwd=cwd, mode=mode, worktree_lane=lane)
        workspace.git(plain, "init", "-q")
        (plain / "seed").write_text("uncommitted", encoding="utf-8")
        self.submit("job:one", cwd=plain, executor="codex", worktree_lane="auto")
        self.assertRegex(self.job("job:one")["worktree_lane"], r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
        checkout = self.run_worker("job:one", "unborn-session")
        self.assertEqual((checkout / "seed").read_text(encoding="utf-8"), "uncommitted")
        self.assertFalse(workspace.git(plain, "for-each-ref", "refs/heads").stdout)
        self.assertNotEqual(workspace.git(checkout, "symbolic-ref", "-q", "HEAD", check=False).returncode, 0)

    def test_resume_inherits_lane_and_directory_with_native_session_exclusivity(self):
        self.submit("seed", executor="claude", worktree_lane="frontend", cwd=self.project / "src")
        checkout = self.run_worker("seed", "native")
        # A worker from before v13 could replace the trace without the lane or launch plan.
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET trace=? WHERE id='seed'", (json.dumps({"workdir": str(checkout)}),))
        with self.assertRaisesRegex(ValueError, "续接原会话需要 claude"):
            self.submit("wrong-executor", executor="codex", cwd="", resume="native")
        with self.assertRaisesRegex(ValueError, "worktree_lane.*frontend"):
            self.submit("wrong-lane", executor="claude", cwd="", resume="native", worktree_lane="other")
        resumed = self.submit("resumed", executor="claude", cwd="", resume="native", mode="read-only")
        self.assertEqual(resumed["worktree_lane"], "frontend")
        self.assertEqual(self.plan("resumed").directory, checkout)
        with self.assertRaises(routing.ResourceConflictError) as error:
            self.submit("parallel-resume", executor="claude", cwd="", resume="native", worktree_lane="frontend")
        self.assertEqual(error.exception.conflicts[0]["kind"], "session")
        self.run_worker("resumed", "native")
        child = routing.continue_dispatch("room", "resumed", "child", "continue")
        self.assertEqual(child["worktree_lane"], "frontend")
        self.assertEqual(self.run_worker("child", "native"), checkout)
        self.submit("resume-original", executor="claude", cwd=self.project / "src", resume="native", worktree_lane="frontend")
        self.assertEqual(self.run_worker("resume-original", "native"), checkout)
        shutil.rmtree(checkout.parent)
        for cwd in ("", checkout):
            with self.assertRaisesRegex(ValueError, "工作目录已不存在"):
                self.submit("missing", executor="claude", cwd=cwd, resume="native")

    def test_previous_directory_and_fast_lookup_follow_the_requested_lane(self):
        self.submit("lane-seed", executor="codex", worktree_lane="backend", cwd=self.project / "src")
        checkout = self.run_worker("lane-seed", "native")
        probe = dict(id="default", conversation="room", executor="codex", resume="", worktree_lane="")
        self.assertIsNone(workspace.previous_directory(probe, self.scratch))
        self.assertEqual(workspace.existing_speed_directory("room", None),
                         self.scratch / "conversations" / ("chat-" + workspace.digest("room")))
        self.assertEqual(workspace.existing_speed_directory("room", self.project / "src"), self.project / "src")
        self.assertEqual(self.submit("pending", cwd=self.project / "src", worktree_lane="backend")["status"], "pending")
        pending = routing.context_state("room")["pending_choice"]
        self.assertEqual(workspace.existing_speed_directory("room", self.project / "src", pending), checkout)
        with patch.object(model_catalog.executables, "executable", return_value=sys.executable):
            self.assertEqual(model_catalog._configuration("room", catalog=False, pending=pending)[2], checkout)
        routing.cancel_pending("room", "pending")
        resume = self.submit("pending-resume", cwd="", resume="native")
        self.assertEqual((resume["status"], resume["worktree_lane"]), ("pending", "backend"))
        routing.choose("room", "codex", "pending-resume")
        self.assertEqual(self.run_worker("pending-resume", "native"), checkout)
        self.submit("from-managed", executor="codex", cwd=checkout, worktree_lane="backend")
        self.assertEqual(self.plan("from-managed").repo, self.project)
        self.assertEqual(self.plan("from-managed").directory, checkout)

    def test_read_only_preparation_claims_exclusive_lease_before_worktree_lock(self):
        self.submit("seed", executor="codex", cwd=self.project / "src")
        checkout = self.run_worker("seed", "native")
        worktree_db = self.scratch / "worktrees/worktrees.sqlite"
        with ThreadPoolExecutor(1) as pool, closing(sqlite3.connect(worktree_db)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            try:
                launch = pool.submit(self.submit, "reader", executor="codex", cwd=checkout, mode="read-only")
                self.assertEqual(launch.result(timeout=5)["status"], "running")
            finally:
                lock.rollback()
        with self.assertRaises(routing.ResourceConflictError):
            self.submit("second-reader", executor="codex", cwd=checkout, mode="read-only")
        prepare = workspace.working_directory

        def check_lease(*args, **kwargs):
            with closing(sqlite3.connect(routing.database(), timeout=0)) as db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(db.execute("SELECT access_mode FROM resource_leases WHERE dispatch_id='reader'").fetchone(),
                                 ("exclusive",))
            return prepare(*args, **kwargs)

        with patch.object(workspace, "working_directory", side_effect=check_lease):
            self.assertEqual(self.run_worker("reader", "reader-native"), checkout)


class WindowsLanePathTests(unittest.TestCase):
    def test_drive_and_unc_aliases_share_keys_but_lanes_remain_distinct(self):
        class WindowsPathWithoutFilesystem(PureWindowsPath):
            def resolve(self):
                return self

        windows = SimpleNamespace(name="nt", fspath=os.fspath, path=ntpath)
        with patch.object(workspace, "os", windows), patch.object(workspace, "Path", WindowsPathWithoutFilesystem):
            root = WindowsPathWithoutFilesystem(r"C:\Scratch")
            for first, alias, different in ((r"C:\Repo\Source", r"\\?\c:\REPO\source", r"D:\Repo\Source"),
                                            (r"\\Server\Share\Repo", r"\\?\UNC\server\SHARE\repo", r"\\Server\Other\Repo")):
                with self.subTest(path=first):
                    self.assertEqual(workspace.canonical_key(first), workspace.canonical_key(alias))
                    self.assertNotEqual(workspace.canonical_key(first), workspace.canonical_key(different))
                    paths = [workspace.physical_path(value) for value in (first, alias, different)]
                    target = workspace.checkout_path(root, "room", paths[0], "lane")
                    self.assertEqual(target, workspace.checkout_path(root, "room", paths[1], "lane"))
                    self.assertNotEqual(target, workspace.checkout_path(root, "room", paths[2], "lane"))
                    self.assertNotEqual(target, workspace.checkout_path(root, "room", paths[0], "Lane"))
                    self.assertNotEqual(target, workspace.checkout_path(root, "room", paths[0]))


if __name__ == "__main__":
    unittest.main()
