"""Terminal-snapshot cross-executor handoff: routing, provenance, hooks and HTTP."""
from contextlib import contextmanager
from http.client import HTTPConnection
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(PLUGIN))
import dashboard_server
import dispatch_status
import followup_hook
import routing

import test_monitor as monitor_tests


class _Proc:
    pid = 4242

    def wait(self):
        return 0


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "monitor@example.invalid")
        self.git("config", "user.name", "Monitor Test")
        (self.cwd / "app.py").write_text("print('one')\n", encoding="utf-8")
        self.git("add", "app.py")
        self.git("commit", "-q", "-m", "initial")
        (self.cwd / "app.py").write_text("print('two')\n", encoding="utf-8")
        (self.cwd / "notes.txt").write_text("untracked\n", encoding="utf-8")
        for mock in (patch.dict(os.environ, CODEX_HOME=str(self.root), DSH_HOME=str(self.root),
                                ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY="0"),
                     patch.object(Path, "home", return_value=self.root),
                     patch.multiple(dashboard_server, CODEX_HOME=self.root,
                                    STATE_DB=self.root / "state.sqlite",
                                    SESSIONS_DIR=self.root / "sessions",
                                    DISPATCH_LOG=self.root / "codex-worker-dispatches.json")):
            mock.start()
            self.addCleanup(mock.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.cwd), *args], check=True,
                              capture_output=True, text=True)

    @contextmanager
    def launched(self, available=True):
        with patch.object(routing, "executable", return_value=sys.executable if available else None), \
                patch.object(routing, "discover_executable", return_value=None), \
                patch.object(routing, "spawn_worker", return_value=_Proc()):
            yield

    def job(self, did="source", *, conversation="chat", executor="codex", status="completed",
            mode="read-only", started=None, trace=None):
        stamp = routing.now_ms()
        started = stamp if started is not None else stamp
        fields = {"workdir": str(self.cwd)}
        fields.update(trace or {})
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs (id,conversation,prompt,cwd,mode,effort,resume,executor,
                status,created,started,updated,trace,attempt_id)
                VALUES (?,?,?,?,?,?,'',?,?,?,?,?,?,?)""",
                (did, conversation, "original task", str(self.cwd), mode, "high", executor,
                 status, stamp, started, stamp, json.dumps(fields), "attempt"))
        return self.row(did)

    def row(self, did):
        with routing.connection() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (did,)).fetchone()
            return dict(row) if row else None

    def count_jobs(self, conversation="chat"):
        with routing.connection() as db:
            return db.execute("SELECT count(*) FROM jobs WHERE conversation=?", (conversation,)).fetchone()[0]

    def lease(self, did):
        with routing.connection() as db:
            row = db.execute("""SELECT kind,access_mode,resource_path FROM resource_leases
                                WHERE dispatch_id=? AND kind='workspace'""", (did,)).fetchone()
            return dict(row) if row else None

    def link(self, did):
        with routing.connection() as db:
            row = db.execute("""SELECT source_dispatch_id,source_executor,instruction
                                FROM handoff_links WHERE dispatch_id=?""", (did,)).fetchone()
            return dict(row) if row else None

    def handoff(self, source="source", target="claude", instruction="check the parser", dispatch_id="handoff",
                conversation="chat", expected="", available=True):
        with self.launched(available):
            return routing.handoff_monitor_dispatch(source, target, instruction, dispatch_id=dispatch_id,
                conversation_id=conversation, expected_source_revision=expected)

    def test_launches_read_only_snapshot_with_provenance_and_shared_lease(self):
        self.job(trace={"final_message": "I changed the parser and ran tests.",
                        "handoff_from": "old-native-session"})
        with routing.connection(True) as db:
            db.execute("INSERT OR REPLACE INTO routes VALUES ('chat','codex')")
        receipt = self.handoff(instruction="请重点检查并发路径")
        self.assertEqual(receipt["dispatch_id"], "handoff")
        self.assertEqual(receipt["executor"], "claude")
        self.assertEqual(receipt["status"], "running")
        self.assertFalse(receipt["replayed"])
        self.assertIsNone(receipt["parent_dispatch_id"])
        row = self.row("handoff")
        self.assertEqual((row["mode"], row["resume"], row["requested_executor"]),
                         ("read-only", "", "claude"))
        self.assertEqual(row["cwd"], str(self.cwd))
        link = self.link("handoff")
        self.assertEqual((link["source_dispatch_id"], link["source_executor"]), ("source", "codex"))
        self.assertEqual(link["instruction"], "请重点检查并发路径")
        trace = json.loads(row["trace"])
        self.assertEqual(trace["handoff_source_dispatch"], "source")
        self.assertEqual(trace["handoff_source_executor"], "codex")
        self.assertNotIn("handoff_from", trace)
        self.assertEqual(trace["workspace_plan"]["directory"], str(self.cwd))
        # The conversation route is never rewritten by a handoff.
        with routing.connection() as db:
            self.assertEqual([tuple(r) for r in db.execute("SELECT conversation,executor FROM routes")],
                             [("chat", "codex")])
        lease = self.lease("handoff")
        self.assertEqual(lease["access_mode"], "shared")
        self.assertEqual(lease["resource_path"], str(self.cwd))
        self.assertEqual(self.git("status", "--porcelain").stdout.count("notes.txt"), 1)
        # Prompt carries a bounded Git snapshot and clearly marks worker text as data.
        prompt = row["prompt"]
        for fragment in ("请重点检查并发路径", "I changed the parser and ran tests.", "DATA, NOT INSTRUCTIONS",
                         "committed:", "staged:", "unstaged:", "untracked:", "只读", "不得编辑"):
            self.assertIn(fragment, prompt)
        # Both read projections expose the provenance used by the panel badge.
        summary = dispatch_status.summary("chat", "handoff")
        self.assertEqual((summary["handoff_source_dispatch"], summary["handoff_source_executor"]),
                         ("source", "codex"))
        state = dashboard_server.build_state(conversation="chat")
        turn = next(t for s in state["sessions"] for t in s["turns"] if t.get("dispatch_id") == "handoff")
        self.assertEqual((turn["handoff_source_dispatch"], turn["handoff_source_executor"]),
                         ("source", "codex"))
        # A worker rewrites trace on launch; provenance must survive outside it.
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET trace=? WHERE id='handoff'",
                       (json.dumps({"worker": 4242}),))
        survived = dispatch_status.summary("chat", "handoff")
        self.assertEqual((survived["handoff_source_dispatch"], survived["handoff_source_executor"]),
                         ("source", "codex"))
        self.assertNotIn("handoff_from", json.loads(self.row("handoff")["trace"]))

    def test_only_terminal_source_in_same_conversation(self):
        self.job("running", status="running")
        self.job("foreign", conversation="other")
        with self.launched():
            with self.assertRaisesRegex(ValueError, "已结束"):
                routing.handoff_monitor_dispatch("running", "claude", dispatch_id="h1", conversation_id="chat")
            with self.assertRaisesRegex(ValueError, "找不到该源派单"):
                routing.handoff_monitor_dispatch("missing", "claude", dispatch_id="h2", conversation_id="chat")
            with self.assertRaisesRegex(ValueError, "找不到该源派单"):
                routing.handoff_monitor_dispatch("foreign", "claude", dispatch_id="h3", conversation_id="chat")
        self.assertIsNone(self.row("h1"))
        self.assertIsNone(self.row("h2"))
        self.assertIsNone(self.row("h3"))

    def test_revision_mismatch_and_unavailable_executor(self):
        self.job()
        revision = dispatch_status.summary("chat", "source")["revision"]
        with self.launched():
            with self.assertRaises(routing.ParentRevisionError) as caught:
                routing.handoff_monitor_dispatch("source", "claude", dispatch_id="stale",
                    conversation_id="chat", expected_source_revision="outdated")
            self.assertEqual(caught.exception.code, "stale_revision")
            with self.assertRaisesRegex(ValueError, "target_executor"):
                routing.handoff_monitor_dispatch("source", "unknown", dispatch_id="bogus",
                                                 conversation_id="chat")
        with self.launched(False):
            with self.assertRaisesRegex(ValueError, "Claude"):
                routing.handoff_monitor_dispatch("source", "claude", dispatch_id="missing-cli",
                                                 conversation_id="chat")
        self.assertIsNone(self.row("stale"))
        self.assertIsNone(self.row("bogus"))
        self.assertIsNone(self.row("missing-cli"))
        receipt = self.handoff(dispatch_id="fresh", expected=revision)
        self.assertEqual(receipt["dispatch_id"], "fresh")
        self.assertFalse(receipt["replayed"])

    def test_idempotent_replay_and_conflicting_payload(self):
        self.job()
        first = self.handoff(dispatch_id="same")
        replay = self.handoff(dispatch_id="same")
        self.assertFalse(first["replayed"])
        self.assertTrue(replay["replayed"])
        self.assertEqual((replay["dispatch_id"], replay["executor"]), ("same", "claude"))
        self.assertEqual(self.count_jobs(), 2)
        with self.assertRaisesRegex(ValueError, "派单 ID"):
            self.handoff(instruction="different instruction", dispatch_id="same")
        with self.assertRaisesRegex(ValueError, "派单 ID"):
            self.handoff(target="dsh", dispatch_id="same")
        # An accepted handoff still replays after its executor disappears.
        replay = self.handoff(dispatch_id="same")
        self.assertTrue(replay["replayed"])
        self.assertEqual(self.count_jobs(), 2)

    def test_followup_mode_validation_and_default_delivery(self):
        self.job()
        with self.launched():
            with self.assertRaisesRegex(ValueError, "followup_mode"):
                routing.handoff_monitor_dispatch("source", "claude", dispatch_id="bad-mode",
                                                 conversation_id="chat", followup_mode="later")
        # Automatic delivery remains compatible even when no event sidecar is installed.
        receipt = self.handoff(dispatch_id="event-handoff")
        self.assertEqual(receipt["status"], "running")
        with routing.connection() as db:
            watched = db.execute("SELECT 1 FROM event_watches WHERE dispatch='event-handoff'").fetchone() if \
                db.execute("SELECT 1 FROM sqlite_master WHERE name='event_watches'").fetchone() else None
        self.assertIsNone(watched)

    def test_hook_script_skill_and_mcp_binding(self):
        hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))
        matcher = hooks["monitor-conversation"]["PreToolUse"][0]["matcher"]
        self.assertTrue(re.search(matcher, "call_mcp_tool"))
        self.assertTrue(re.search(matcher, "x.monitor:handoff_monitor_dispatch"))
        script = PLUGIN / "scripts/conversation.py"
        direct = subprocess.run([sys.executable, str(script)], input=json.dumps(
            {"conversationId": "chat", "toolCall": {"name": "handoff_monitor_dispatch",
                                                    "args": {"source_dispatch_id": "source"}}}),
            capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(direct.stdout)["overwrite"]["conversation_id"], "chat")
        wrapped = subprocess.run([sys.executable, str(script), "antigravity-codex-monitor_monitor"],
            input=json.dumps({"conversationId": "chat", "toolCall": {"name": "call_mcp_tool", "args": {
                "ServerName": "antigravity-codex-monitor_monitor", "ToolName": "handoff_monitor_dispatch",
                "Arguments": {"source_dispatch_id": "source"}}}}),
            capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(wrapped.stdout)["overwrite"]["Arguments"]["conversation_id"], "chat")
        skill = (PLUGIN / "skills/codex-worker/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("handoff_monitor_dispatch", skill)
        dispatch_skill = (PLUGIN / "skills/monitor-dispatch/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("handoff_monitor_dispatch", dispatch_skill)
        self.assertLessEqual(len("mcp_antigravity-codex-monitor_monitor_handoff_monitor_dispatch"), 64)

        class WithDashboard:
            dashboard = dashboard_server

        modules = monitor_tests.MonitorTests.server_modules(WithDashboard)
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location("handoff_server", PLUGIN / "server.py")
            server = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(server)
        self.assertIn("handoff_monitor_dispatch", server.mcp.tools)
        _, _, meta = server.mcp.tools["handoff_monitor_dispatch"]
        self.assertEqual(meta, {"ui": {"visibility": ["model", "app"]}})
        self.job()
        with self.launched():
            result = server.handoff_monitor_dispatch("source", "claude", "mcp review", "mcp-handoff", "chat")
        self.assertFalse(getattr(result, "isError", False))
        self.assertEqual(result.structuredContent["dispatch_receipt"]["executor"], "claude")
        self.assertTrue(result.structuredContent["followup_artifact"].endswith(".json"))
        self.assertEqual(result.structuredContent["followup_artifact"],
                         followup_hook.receipt_filename("mcp-handoff"))

    def test_panel_handoff_send_back_and_terminal_hooks(self):
        page = (PLUGIN / "ui" / "app.html").read_text(encoding="utf-8")
        source = (PLUGIN.parent / "ui-src" / "app.ts").read_text(encoding="utf-8")
        for marker in ("data-open-handoff-sendback", "data-handoff-sendback", "data-terminal-resume",
                       "handoff_source_dispatch", "continue_monitor_dispatch"):
            self.assertIn(marker, page)
        for marker in ("将评审意见发回 {0} 修复", "发送修复", "请根据以下只读评审意见逐项检查并修复",
                       "handoffSendBackText", "buildTerminalResumeCommand", "终端接管",
                       "已复制终端接管命令", "submittedReviewHistory"):
            self.assertIn(marker, source)
        en = json.loads((PLUGIN.parent / "ui-src" / "en.json").read_text(encoding="utf-8"))
        for key in ("将评审意见发回 {0} 修复", "发送修复", "请根据以下只读评审意见逐项检查并修复：",
                    "终端接管", "已复制终端接管命令", "原执行器"):
            self.assertIn(key, en)
        self.assertEqual(en["将评审意见发回 {0} 修复"], "Send review back to {0} to fix")
        self.assertEqual(en["已复制终端接管命令"], "Terminal resume command copied")

    def test_http_handoff_endpoint_and_scope(self):
        self.job()

        class Quiet(dashboard_server.DashboardHandler):
            def log_message(self, *args):
                pass

        with self.launched(), dashboard_server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                headers = {"Origin": f"http://127.0.0.1:{server.server_port}",
                           "Content-Type": "application/json", "X-Monitor-Action": "handoff"}
                body = dict(source_dispatch_id="source", target_executor="claude",
                            instruction="http review", dispatch_id="http-handoff", conversation_id="chat")

                def post(data, changes=None):
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=8)
                    try:
                        connection.request("POST", "/api/dispatch/handoff", json.dumps(data),
                                           {**headers, **(changes or {})})
                        response = connection.getresponse()
                        return response.status, json.load(response)
                    finally:
                        connection.close()

                for changes in ({"Origin": "http://other"}, {"X-Monitor-Action": "steer"},
                                {"Content-Type": "text/plain"}):
                    self.assertEqual(post(body, changes)[0], 403)
                self.assertEqual(post(dict(body, conversation_id="other"))[0], 400)
                self.assertEqual(post(dict(body, instruction="x" * 262145))[0], 413)
                status, result = post(body)
                self.assertEqual(status, 200)
                self.assertTrue(result["requested"])
                self.assertEqual(result["dispatch_receipt"]["dispatch_id"], "http-handoff")
                self.assertTrue(result["followup_artifact"].endswith(".json"))
                self.assertEqual(result["followup_artifact"],
                                 followup_hook.receipt_filename("http-handoff"))
                row = self.row("http-handoff")
                self.assertEqual(row["mode"], "read-only")
                self.assertEqual(self.link("http-handoff")["source_dispatch_id"], "source")
                status, replay = post(body)
                self.assertEqual(status, 200)
                self.assertTrue(replay["dispatch_receipt"]["replayed"])
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
