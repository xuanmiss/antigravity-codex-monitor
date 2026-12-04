"""Live Codex app-server steering: v14 ledger, scheduler, panel and bindings."""
from contextlib import closing
import importlib.util
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(PLUGIN))
import codex_app_server
import dashboard_server
import dispatch_status
import routing

import test_monitor as monitor_tests


class _Cancel:
    def exists(self):
        return False


class _Worker:
    def save(self, *args, **kwargs):
        pass


class _Peer:
    """A line-oriented stand-in for the Codex app-server stdio peer."""

    def __init__(self, respond):
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        self.child = SimpleNamespace(stdin=os.fdopen(in_w, "w", encoding="utf-8"),
                                     stdout=os.fdopen(out_r, "r", encoding="utf-8"))
        self.requests = queue.Queue()
        self.reader = os.fdopen(in_r, "r", encoding="utf-8")
        self.writer = os.fdopen(out_w, "w", encoding="utf-8")
        self.respond = respond
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        for line in self.reader:
            try:
                request = json.loads(line)
            except ValueError:
                continue
            self.requests.put(request)
            try:
                self.respond(request, self.writer)
                self.writer.flush()
            except (BrokenPipeError, ValueError):
                return

    def close(self):
        # Close only the write ends. The reader thread is a daemon blocked on its
        # own read end; closing that stream from this thread can deadlock.
        for stream in (self.child.stdin, self.writer):
            try:
                stream.close()
            except (OSError, ValueError):
                pass


class SteerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        for mock in (patch.dict(os.environ, CODEX_HOME=str(self.root), DSH_HOME=str(self.root)),
                     patch.object(Path, "home", return_value=self.root),
                     patch.multiple(dashboard_server, CODEX_HOME=self.root,
                                    STATE_DB=self.root / "state.sqlite",
                                    SESSIONS_DIR=self.root / "sessions",
                                    DISPATCH_LOG=self.root / "codex-worker-dispatches.json")):
            mock.start()
            self.addCleanup(mock.stop)

    def job(self, did="job", *, conversation="chat", executor="codex", status="running",
            transport="codex_app_server", attempt="attempt", trace=None, started=None):
        stamp = routing.now_ms()
        started = stamp if status == "running" or started is None else started
        fields = {"workdir": str(self.cwd)}
        if transport:
            fields["transport_kind"] = transport
        fields.update(trace or {})
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs (id,conversation,prompt,cwd,mode,effort,resume,executor,
                status,created,started,updated,trace,attempt_id,transport_kind)
                VALUES (?,?,?,?,'read-only','high','',?,?,?,?,?,?,?,?)""",
                (did, conversation, "original", str(self.cwd), executor, status, stamp, started,
                 stamp, json.dumps(fields), attempt, transport))
        return self.job_row(did)

    def job_row(self, did="job"):
        with routing.connection() as db:
            return dict(db.execute("SELECT * FROM jobs WHERE id=?", (did,)).fetchone())

    def steer(self, did="job", message="focus tests", **kwargs):
        kwargs.setdefault("conversation_id", "chat")
        return routing.submit_steer(kwargs.pop("conversation_id"), did, message, **kwargs)

    def steer_row(self, steer_id):
        with routing.connection() as db:
            row = db.execute("SELECT * FROM queued_steers WHERE steer_id=?", (steer_id,)).fetchone()
            return dict(row) if row else None

    def count_steers(self):
        with routing.connection() as db:
            return db.execute("SELECT count(*) FROM queued_steers").fetchone()[0]

    def turn(self, peer, trace):
        turn = codex_app_server.Turn(peer.child, self.job_row(), trace, {}, None, _Cancel(), _Worker())
        turn.thread, turn.turn = "native", "turn-1"
        return turn

    def wait_message(self, turn, timeout=2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = turn.read()
            if message:
                return message
            time.sleep(.01)
        self.fail("Codex peer response timed out")

    def test_v13_read_projection_then_v14_migration(self):
        self.job()
        with closing(sqlite3.connect(routing.database())) as raw, raw:
            raw.execute("DROP INDEX open_steers")
            raw.execute("DROP TABLE queued_steers")
            raw.execute("PRAGMA user_version=13")
        # Read paths must project defaults and leave a v13 ledger untouched.
        self.assertTrue(dispatch_status.summary("chat", "job")["can_steer"])
        state = dashboard_server.build_state(conversation="chat")
        turn = next(t for s in state["sessions"] for t in s["turns"] if t.get("dispatch_id") == "job")
        self.assertTrue(turn["can_steer"])
        self.assertTrue(state["sessions"][0]["can_steer"])
        with routing.connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 13)
            self.assertFalse(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='queued_steers'").fetchone())
        receipt = self.steer(steer_id="migrated")
        self.assertEqual((receipt["state"], receipt["origin"]), ("queued", "agent"))
        with routing.connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 14)
            self.assertTrue(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='open_steers'").fetchone())
            self.assertEqual(db.execute(
                "SELECT count(*) FROM queued_steers").fetchone()[0], 1)

    def test_idempotency_conflict_and_input_validation(self):
        self.job()
        first = self.steer(steer_id="same", message="use sqlite")
        replay = self.steer(steer_id="same", message="use sqlite")
        self.assertEqual(first, replay)
        self.assertEqual(self.count_steers(), 1)
        with self.assertRaisesRegex(ValueError, "steer_id"):
            self.steer(steer_id="same", message="different")
        with self.assertRaisesRegex(ValueError, "steer_id"):
            self.steer(steer_id="same", message="use sqlite", conversation_id="other")
        generated = self.steer(message="fresh id")
        self.assertTrue(generated["steer_id"])
        with self.assertRaisesRegex(ValueError, "纠偏内容"):
            self.steer(message="   ")
        with self.assertRaisesRegex(ValueError, "纠偏内容"):
            self.steer(message="x" * 1_000_001)
        with self.assertRaisesRegex(ValueError, "来源"):
            self.steer(origin="unknown")
        with self.assertRaisesRegex(ValueError, "执行轮次"):
            self.steer(attempt_id="other-attempt")
        with self.assertRaises(ValueError):
            self.steer(steer_id="bad id")

    def test_rejects_non_live_targets(self):
        self.job("claude", executor="claude", transport=None)
        self.job("dsh", executor="dsh", transport=None)
        self.job("done", status="completed")
        self.job("exec", transport="codex_exec")
        self.job("plain", transport=None)
        self.job("foreign", conversation="other")
        cases = (("claude", "Claude"), ("dsh", "DSH"), ("done", "completed"),
                 ("exec", "Codex exec"), ("plain", "app-server"),
                 ("missing", "找不到"), ("foreign", "找不到"))
        for did, message in cases:
            with self.subTest(dispatch=did), self.assertRaisesRegex(ValueError, message):
                self.steer(did)
        self.assertEqual(self.count_steers(), 0)

    def test_claim_ack_fail_unknown_and_expiry(self):
        self.job()
        self.steer(steer_id="first", message="one")
        self.steer(steer_id="second", message="two")
        claimed = routing.claim_pending_steer("job", "attempt")
        self.assertEqual((claimed["steer_id"], claimed["message"]), ("first", "one"))
        self.assertEqual(claimed["delivery_state"], "accepted")
        self.assertEqual(routing.claim_pending_steer("job", "attempt")["steer_id"], "second")
        self.assertIsNone(routing.claim_pending_steer("job", "attempt"))
        acked = routing.mark_steer_acked("first")
        self.assertEqual((acked["state"], acked["delivery_state"]), ("acked", "delivered"))
        self.assertEqual(routing.mark_steer_acked("first"), acked)
        failed = routing.mark_steer_failed("second", "no active turn")
        self.assertEqual((failed["state"], failed["delivery_note"]), ("failed", "no active turn"))
        self.steer(steer_id="inflight", message="three")
        self.steer(steer_id="pending", message="four")
        routing.claim_pending_steer("job", "attempt")
        routing.finish_steer_attempt("job", "attempt")
        self.assertEqual(self.steer_row("inflight")["state"], "unknown")
        self.assertEqual(self.steer_row("inflight")["delivery_note"], "连接已关闭，送达情况未知")
        self.assertEqual(self.steer_row("pending")["state"], "expired")
        self.assertIsNone(routing.claim_pending_steer("job", "attempt"))
        # An unknown steered turn is never replayed; the same id returns its receipt.
        self.assertEqual(self.steer(steer_id="inflight", message="three")["state"], "unknown")
        self.assertEqual(self.count_steers(), 4)

    def test_live_turn_steer_ack_and_timeline_event(self):
        self.job()
        peer = _Peer(lambda request, writer: writer.write(
            json.dumps({"id": request["id"], "result": {"turnId": "turn-1"}}) + "\n"))
        self.addCleanup(peer.close)
        trace = {"events": [], "dispatcher_model": "recorded", "dispatcher_effort": "high"}
        turn = self.turn(peer, trace)
        self.steer(steer_id="live", message="prefer sqlite")
        turn.poll_steer()
        request = peer.requests.get(timeout=2)
        self.assertEqual(request["method"], "turn/steer")
        self.assertEqual(request["params"]["threadId"], "native")
        self.assertEqual(request["params"]["expectedTurnId"], "turn-1")
        self.assertEqual(request["params"]["input"], [{"type": "text", "text": "prefer sqlite",
                                                       "text_elements": []}])
        turn.handle(self.wait_message(turn))
        self.assertEqual(self.steer_row("live")["state"], "acked")
        event = trace["events"][-1]
        self.assertEqual((event["kind"], event["text"], event["steer_id"], event["origin"]),
                         ("steer", "prefer sqlite", "live", "agent"))
        # The native app-server turn merges the steer step into its timeline.
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET trace=? WHERE id='job'", (json.dumps(trace),))
        sessions = [{"session_id": "job", "dispatch_ids": ["job"], "turns": [{
            "turn_id": "job", "dispatch_id": "job", "status": "running",
            "started_ms": self.job_row()["started"], "events": [], "prompt": "original",
            "final_message": "", "conversation_id": "chat", "executor": "codex"}]}]
        routing.merge_sessions(sessions, 10, ["job"], lambda cwd: ("key", cwd, "project", None),
                               lambda ms: "", "chat")
        merged = sessions[0]["turns"][0]
        self.assertTrue(any(e["kind"] == "steer" and e["steer_id"] == "live" for e in merged["events"]))
        self.assertTrue(merged["can_steer"])

    def test_steer_waits_for_questions_and_yields_to_cancel(self):
        self.job()
        peer = _Peer(lambda request, writer: writer.write(
            json.dumps({"id": request["id"], "result": {"turnId": "turn-1"}}) + "\n"))
        self.addCleanup(peer.close)
        trace = {"events": []}
        turn = self.turn(peer, trace)
        self.steer(steer_id="paused", message="keep going")
        turn.active_questions.add("question")
        turn.poll_steer()
        time.sleep(.1)
        self.assertTrue(peer.requests.empty())
        self.assertEqual(self.steer_row("paused")["state"], "queued")
        turn.active_questions.clear()
        turn.stop_deadline = time.monotonic() + 5
        turn.poll_steer()
        time.sleep(.1)
        self.assertTrue(peer.requests.empty())
        turn.stop_deadline = None
        turn.end = "aborted"
        turn.poll_steer()
        time.sleep(.1)
        self.assertTrue(peer.requests.empty())
        turn.end = None
        turn.poll_steer()
        peer.requests.get(timeout=2)
        self.assertEqual(self.steer_row("paused")["state"], "claimed")

    def test_rpc_error_fails_and_disconnect_is_unknown_without_replay(self):
        self.job()

        def respond(request, writer):
            if request["params"]["input"][0]["text"] == "rejected":
                writer.write(json.dumps({"id": request["id"],
                                         "error": {"code": -32600, "message": "no active turn"}}) + "\n")
        peer = _Peer(respond)
        self.addCleanup(peer.close)
        trace = {"events": []}
        turn = self.turn(peer, trace)
        self.steer(steer_id="rejected", message="rejected")
        turn.poll_steer()
        peer.requests.get(timeout=2)
        turn.handle(self.wait_message(turn))
        self.assertEqual(self.steer_row("rejected")["state"], "failed")
        self.assertIn("no active turn", self.steer_row("rejected")["delivery_note"])
        self.assertFalse(trace["events"])
        # A sent steer with no response becomes unknown on disconnect and is not replayed.
        self.steer(steer_id="silent", message="silent")
        turn.poll_steer()
        peer.requests.get(timeout=2)
        self.assertEqual(self.steer_row("silent")["state"], "claimed")
        routing.finish_steer_attempt("job", "attempt")
        self.assertEqual(self.steer_row("silent")["state"], "unknown")
        self.assertIsNone(routing.claim_pending_steer("job", "attempt"))
        self.assertEqual(self.steer(steer_id="silent", message="silent")["state"], "unknown")
        self.assertEqual(self.count_steers(), 2)

    def test_can_steer_projection(self):
        self.job("live")
        self.job("compact", transport="app_server")
        self.job("exec", transport="codex_exec")
        self.job("done", status="completed")
        self.job("claude", executor="claude", transport=None)
        self.assertTrue(dispatch_status.summary("chat", "live")["can_steer"])
        self.assertTrue(dispatch_status.summary("chat", "compact")["can_steer"])
        for did in ("exec", "done", "claude"):
            self.assertFalse(dispatch_status.summary("chat", did)["can_steer"])
        state = dashboard_server.build_state(conversation="chat")
        turns = {t.get("dispatch_id"): t for s in state["sessions"] for t in s["turns"]}
        self.assertTrue(turns["live"]["can_steer"])
        self.assertFalse(turns["exec"]["can_steer"])

    def test_http_steer_endpoint_and_scope(self):
        self.job()

        class Quiet(dashboard_server.DashboardHandler):
            def log_message(self, *args):
                pass

        with dashboard_server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                headers = {"Origin": f"http://127.0.0.1:{server.server_port}",
                           "Content-Type": "application/json", "X-Monitor-Action": "steer"}
                body = dict(dispatch_id="job", conversation_id="chat", message="fix the query",
                            steer_id="http-steer")

                def post(data, changes=None):
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=8)
                    try:
                        connection.request("POST", "/api/dispatch/steer", json.dumps(data),
                                           {**headers, **(changes or {})})
                        response = connection.getresponse()
                        return response.status, json.load(response)
                    finally:
                        connection.close()

                for changes in ({"Origin": "http://other"}, {"X-Monitor-Action": "stop"},
                                {"Content-Type": "text/plain"}):
                    self.assertEqual(post(body, changes)[0], 403)
                self.assertEqual(post(dict(body, conversation_id="other"))[0], 400)
                self.assertEqual(post(dict(body, message="x" * 262145))[0], 413)
                status, result = post(body)
                self.assertEqual(status, 200)
                self.assertTrue(result["requested"])
                self.assertEqual((result["steer_receipt"]["origin"], result["steer_receipt"]["state"]),
                                 ("panel", "queued"))
                self.assertEqual(self.steer_row("http-steer")["origin"], "panel")
                self.assertTrue(post(dict(dispatch_id="job", message="owner scope",
                                          steer_id="http-owner"))[1]["requested"])
                self.assertEqual(self.steer_row("http-owner")["origin"], "panel")
            finally:
                server.shutdown()
                thread.join()

    def test_hook_script_skill_and_mcp_binding(self):
        hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))
        matcher = hooks["monitor-conversation"]["PreToolUse"][0]["matcher"]
        import re
        self.assertTrue(re.search(matcher, "call_mcp_tool"))
        self.assertTrue(re.search(matcher, "x.monitor:steer_monitor_dispatch"))
        script = PLUGIN / "scripts/conversation.py"
        direct = subprocess.run([sys.executable, str(script)], input=json.dumps(
            {"conversationId": "chat", "toolCall": {"name": "steer_monitor_dispatch",
                                                    "args": {"dispatch_id": "job", "message": "m"}}}),
            capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(direct.stdout)["overwrite"]["conversation_id"], "chat")
        wrapped = subprocess.run([sys.executable, str(script)], input=json.dumps(
            {"conversationId": "chat", "toolCall": {"name": "call_mcp_tool", "args": {
                "ServerName": "antigravity-codex-monitor_monitor", "ToolName": "steer_monitor_dispatch",
                "Arguments": {"dispatch_id": "job", "message": "m"}}}}),
            capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(wrapped.stdout)["overwrite"]["Arguments"]["conversation_id"], "chat")
        ignored = subprocess.run([sys.executable, str(script)], input=json.dumps(
            {"conversationId": "chat", "toolCall": {"name": "call_mcp_tool", "args": {
                "ServerName": "antigravity-codex-monitor_monitor", "ToolName": "get_codex_state",
                "Arguments": {}}}}),
            capture_output=True, text=True, check=True)
        self.assertNotIn("overwrite", json.loads(ignored.stdout))
        skill = (PLUGIN / "skills/codex-worker/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("steer_monitor_dispatch", skill)
        self.assertLessEqual(len("mcp_antigravity-codex-monitor_monitor_steer_monitor_dispatch"), 64)

        class WithDashboard:
            dashboard = dashboard_server

        modules = monitor_tests.MonitorTests.server_modules(WithDashboard)
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location("steer_server", PLUGIN / "server.py")
            server = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(server)
        self.assertIn("steer_monitor_dispatch", server.mcp.tools)
        _, _, meta = server.mcp.tools["steer_monitor_dispatch"]
        self.assertEqual(meta, {"ui": {"visibility": ["model", "app"]}})
        self.job()
        reply = server.steer_monitor_dispatch("job", "agent steer", "chat", steer_id="mcp-steer")
        self.assertFalse(getattr(reply, "isError", False))
        self.assertEqual(reply.structuredContent["steer_receipt"]["origin"], "agent")
        self.assertEqual(self.steer_row("mcp-steer")["state"], "queued")


if __name__ == "__main__":
    unittest.main()