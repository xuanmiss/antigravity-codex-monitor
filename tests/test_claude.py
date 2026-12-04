import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
sys.path.insert(0, str(PLUGIN))

import claude_worker
import codex_paths
import conversation_delete
import dashboard_server
import dispatch_status
import dispatch_worker
import executables
import routing
import run_models


FAKE_CLAUDE_BODY = r'''#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.335 (Claude Code)")
    sys.exit(0)

prompt = sys.stdin.read()
cwd = os.getcwd()
resume = ""
if "--resume" in args:
    resume = args[args.index("--resume") + 1]
sid = resume or os.environ.get("FAKE_CLAUDE_SID", "claude-sess-001")

log_file = os.environ.get("FAKE_CLAUDE_ARGS_LOG")
if log_file:
    Path(log_file).write_text(json.dumps({
        "args": args,
        "cwd": cwd,
        "prompt": prompt,
        "claudecode_present": "CLAUDECODE" in os.environ,
    }), encoding="utf-8")

def emit(obj):
    print(json.dumps(obj), flush=True)

emit({"type": "system", "subtype": "init", "cwd": cwd, "session_id": sid, "model": "claude-sonnet-4-6"})

if "SLEEP_FOREVER" in prompt:
    time.sleep(60)
    sys.exit(0)

if "ASK_QUESTION" in prompt:
    emit({
        "type": "assistant",
        "session_id": sid,
        "parent_tool_use_id": None,
        "message": {
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "content": [{"type": "text", "text": "请选择哪种方案？\n1. A\n2. B"}],
        },
    })
    emit({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "session_id": sid,
        "result": "请选择哪种方案？\n1. A\n2. B",
        "usage": {"input_tokens": 100, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 5, "output_tokens": 15},
    })
    sys.exit(0)

target = Path(cwd) / "hello.txt"
emit({
    "type": "assistant",
    "session_id": sid,
    "parent_tool_use_id": None,
    "message": {
        "role": "assistant",
        "model": "claude-sonnet-4-6",
        "content": [
            {"type": "tool_use", "id": "call-w1", "name": "Write", "input": {"file_path": str(target), "content": "hello\n"}},
        ],
    },
})
target.write_text("hello\n", encoding="utf-8")
emit({
    "type": "user",
    "session_id": sid,
    "parent_tool_use_id": None,
    "message": {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "call-w1", "content": "File created", "is_error": False}],
    },
})
emit({
    "type": "assistant",
    "session_id": sid,
    "parent_tool_use_id": None,
    "message": {
        "role": "assistant",
        "model": "claude-sonnet-4-6",
        "content": [{"type": "text", "text": "DONE_CLAUDE"}],
    },
})
emit({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": sid,
    "result": "DONE_CLAUDE",
    "usage": {"input_tokens": 120, "cache_read_input_tokens": 40, "cache_creation_input_tokens": 10, "output_tokens": 30},
})
'''


class ClaudeUnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.codex_dir = self.root / "codex_home"
        self.claude_dir = self.root / "claude_home"
        self.workdir = self.root / "work"
        self.workdir.mkdir()
        self.fake_claude = self.root / ("claude.py" if os.name == "nt" else "claude")
        self.fake_claude.write_text(FAKE_CLAUDE_BODY.replace("/usr/bin/env python3", sys.executable), encoding="utf-8")
        self.fake_claude.chmod(0o755)
        env = patch.dict(
            os.environ,
            {
                "CODEX_HOME": str(self.codex_dir),
                "CLAUDE_CONFIG_DIR": str(self.claude_dir),
                "ANTIGRAVITY_MONITOR_CLAUDE_PATH": str(self.fake_claude),
                "ANTIGRAVITY_MONITOR_PYTHON": sys.executable,
                "ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY": "0",
                "CLAUDECODE": "1",
                "CLAUDE_CODE_ENTRYPOINT": "claude-vscode",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        executables.refresh()
        self.addCleanup(executables.refresh)

    def _wait_job(self, job_id, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with routing.connection() as db:
                if db is not None:
                    row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                    if row and row["status"] != "running":
                        return dict(row)
            time.sleep(0.1)
        self.fail(f"Timed out waiting for job {job_id}")

    def test_executables_discovers_claude_and_strips_claudecode_in_env(self):
        with patch.dict(os.environ, {"PATH": ""}, clear=False):
            env = codex_paths.codex_environment()
            self.assertNotIn("CLAUDECODE", env)
            self.assertNotIn("CLAUDE_CODE_ENTRYPOINT", env)
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(self.claude_dir))
            info = executables.probe("claude")
            self.assertTrue(info["available"], info)
            self.assertIn("2.1.335", info["version"])

        # Also test nvm + macOS Claude-3p discovery without override
        with patch.dict(os.environ, {"PATH": ""}, clear=True), \
                patch.object(Path, "home", return_value=self.root):
            executables.refresh()
            nvm_bin = self.root / ".nvm/versions/node/v24.14.0/bin"
            nvm_bin.mkdir(parents=True)
            nvm_claude = nvm_bin / "claude"
            nvm_claude.write_text("#!/bin/sh\necho '2.1.335'\n", encoding="utf-8")
            nvm_claude.chmod(0o755)
            self.assertEqual(executables.executable("claude"), str(nvm_claude))
            nvm_claude.unlink()

            with patch.object(sys, "platform", "darwin"):
                executables.registered_dirs.cache_clear()
                app_bin = self.root / "Library/Application Support/Claude-3p/claude-code/2.1.335/abc/claude.app/Contents/MacOS"
                app_bin.mkdir(parents=True)
                app_claude = app_bin / "claude"
                app_claude.write_text("#!/bin/sh\necho '2.1.335'\n", encoding="utf-8")
                app_claude.chmod(0o755)
                self.assertEqual(executables.executable("claude"), str(app_claude))

    def test_project_claude_event_lifecycle_diffs_subagents_and_tokens(self):
        target = self.workdir / "note.txt"
        target.write_text("old line\n", encoding="utf-8")
        trace = {"events": [], "workdir": str(self.workdir)}

        self.assertTrue(claude_worker.project_claude_event(
            trace,
            {"type": "system", "subtype": "init", "session_id": "s-1", "model": "claude-sonnet-4-6"},
            1000,
        ))
        self.assertEqual(trace["session_id"], "s-1")
        self.assertEqual(trace["model"], "claude-sonnet-4-6")

        # Subagent message must not clobber _last_assistant_text
        claude_worker.project_claude_event(
            trace,
            {
                "type": "assistant",
                "parent_tool_use_id": "sub-1",
                "message": {"model": "claude-haiku", "content": [{"type": "text", "text": "subagent noise"}]},
            },
            1050,
        )
        self.assertNotIn("_last_assistant_text", trace)
        self.assertEqual(trace["model"], "claude-sonnet-4-6")

        # Write + Edit tool_use
        claude_worker.project_claude_event(
            trace,
            {
                "type": "assistant",
                "parent_tool_use_id": None,
                "message": {
                    "model": "claude-sonnet-4-6",
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}},
                        {"type": "tool_use", "id": "t2", "name": "Edit", "input": {"file_path": str(target), "old_string": "old line\n", "new_string": "new line\n"}},
                        {"type": "tool_use", "id": "t3", "name": "Write", "input": {"file_path": str(self.workdir / "fresh.txt"), "content": "fresh\n"}},
                    ],
                },
            },
            1100,
        )
        self.assertEqual(len(trace["events"]), 4)  # 1 subagent commentary + 3 commands
        self.assertTrue(trace["events"][1]["is_shell"])
        self.assertEqual(trace["events"][1]["cmd"], "pytest -q")

        claude_worker.project_claude_event(
            trace,
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "2 passed"}], "is_error": False},
                        {"type": "tool_result", "tool_use_id": "t2", "content": "edited", "is_error": False},
                        {"type": "tool_result", "tool_use_id": "t3", "content": "written", "is_error": False},
                    ]
                },
            },
            1600,
        )
        self.assertEqual(trace["events"][1]["phase"], "returned")
        self.assertEqual(trace["events"][1]["output"], "2 passed")
        self.assertEqual(trace["events"][2]["phase"], "returned")
        file_events = [e for e in trace["events"] if e["kind"] == "file_change"]
        self.assertEqual(len(file_events), 2)
        self.assertEqual(file_events[0]["changes"][0]["kind"], "update")
        self.assertIn("-old line", file_events[0]["changes"][0]["diff"])
        self.assertIn("+new line", file_events[0]["changes"][0]["diff"])
        self.assertEqual(file_events[1]["changes"][0]["kind"], "add")
        self.assertIn("+fresh", file_events[1]["changes"][0]["diff"])

        claude_worker.project_claude_event(
            trace,
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "All done",
                "usage": {"input_tokens": 50, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 10, "output_tokens": 20},
            },
            2000,
        )
        self.assertEqual(trace["final_message"], "All done")
        self.assertEqual(trace["tokens"], {"scope": "turn", "input": 90, "cached": 30, "output": 20, "total": 110})

    def test_routing_db_trigger_rejects_codex_model_on_claude(self):
        with routing.connection(True) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(
                    """INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,executor,status,
                       created,updated,requested_codex_model) VALUES('j1','c1','hi','','write','low','','claude','running',1,1,'gpt-5')"""
                )

    def test_end_to_end_dispatch_resume_question_cancel_and_delete(self):
        args_log = self.root / "args.json"
        with patch.dict(os.environ, {"FAKE_CLAUDE_ARGS_LOG": str(args_log), "FAKE_CLAUDE_SID": "claude-sess-e2e"}):
            with patch.object(routing, "executable", side_effect=lambda k: str(self.fake_claude) if k == "claude" else None):
                receipt = routing.prepare("conv-1", "disp-1", "Write hello.txt", str(self.workdir), "write", "high")
                self.assertEqual(receipt["executor"], "claude")
                self.assertEqual(receipt["status"], "running")

            row = self._wait_job("disp-1")
            self.assertEqual(row["status"], "completed")
            logged = json.loads(args_log.read_text(encoding="utf-8"))
            self.assertFalse(logged["claudecode_present"])
            self.assertIn("--effort", logged["args"])
            self.assertIn("high", logged["args"])
            self.assertIn("bypassPermissions", logged["args"])
            self.assertTrue((self.workdir / "hello.txt").is_file())

            status = dispatch_status.summary("conv-1", "disp-1")
            self.assertEqual(status["executor"], "claude")
            self.assertEqual(status["native_session_id"], "claude-sess-e2e")
            self.assertEqual(status["model"], "claude-sonnet-4-6")
            self.assertEqual(status["final_message"], "DONE_CLAUDE")

            # Continue dispatch (--resume) with text question
            with patch.object(routing, "executable", side_effect=lambda k: str(self.fake_claude) if k == "claude" else None):
                cont = routing.continue_dispatch("conv-1", "disp-1", "disp-2", "ASK_QUESTION", effort="low")
                self.assertEqual(cont["executor"], "claude")
            row2 = self._wait_job("disp-2")
            self.assertEqual(row2["status"], "completed")
            logged2 = json.loads(args_log.read_text(encoding="utf-8"))
            self.assertIn("--resume", logged2["args"])
            self.assertIn("claude-sess-e2e", logged2["args"])

            # Verify dashboard state + model/effort labels
            state = dashboard_server.build_state(limit=10, conversation="conv-1")
            self.assertEqual(len(state["sessions"]), 2)
            by_id = {s["session_id"]: s for s in state["sessions"]}
            self.assertEqual(set(by_id), {"disp-1", "disp-2"})
            s1, s2 = by_id["disp-1"], by_id["disp-2"]
            self.assertEqual(s1["executor"], "claude")
            self.assertEqual(s1["direction"], "ag_to_claude")
            self.assertEqual(s1["turns"][0]["effort"], "high")
            self.assertEqual(s1["turns"][0]["tokens"]["total"], 200)
            self.assertEqual(s2["turns"][0]["effort"], "low")
            self.assertTrue(s2["turns"][0]["pending_questions"])

            # Verify Claude handoff preserves prior prompt/reply and sets handoff_from
            with routing.connection() as db:
                row2_db = db.execute("SELECT * FROM jobs WHERE id='disp-2'").fetchone()
            handoff_trace = {"events": []}
            handed = dispatch_worker.dsh_handoff(dict(row2_db, resume="claude-sess-e2e"), handoff_trace)
            self.assertEqual(handoff_trace["handoff_from"], "claude-sess-e2e")
            self.assertEqual(handed["resume"], "")
            self.assertIn("DONE_CLAUDE", handed["prompt"])

            # Create fake native Claude transcript and verify deletion removes both dispatches & transcript
            proj_dir = self.claude_dir / "projects/-tmp-work"
            proj_dir.mkdir(parents=True)
            transcript = proj_dir / "claude-sess-e2e.jsonl"
            transcript.write_text("{}\n", encoding="utf-8")
            sess_sub = proj_dir / "claude-sess-e2e"
            sess_sub.mkdir()
            (sess_sub / "meta.json").write_text("{}", encoding="utf-8")

            plan = conversation_delete.result(dispatch_id="disp-2", session_id="claude-sess-e2e", conversation_id="conv-1")
            self.assertIn("confirmation", plan)
            self.assertEqual(plan["count"], 2)
            deleted = conversation_delete.result(
                dispatch_id="disp-2", session_id="claude-sess-e2e", conversation_id="conv-1", confirmation=plan["confirmation"]
            )
            self.assertTrue(deleted.get("deleted"), deleted)
            self.assertEqual(set(deleted["dispatch_ids"]), {"disp-1", "disp-2"})
            self.assertFalse(transcript.exists())
            self.assertFalse(sess_sub.exists())

    def test_cancel_running_claude_dispatch(self):
        with patch.object(routing, "executable", side_effect=lambda k: str(self.fake_claude) if k == "claude" else None):
            receipt = routing.prepare("conv-cancel", "disp-cancel", "SLEEP_FOREVER", str(self.workdir), "read-only", "low")
            self.assertEqual(receipt["status"], "running")

        deadline = time.monotonic() + 10
        token = ""
        while time.monotonic() < deadline:
            st = dispatch_status.summary("conv-cancel", "disp-cancel")
            if st.get("native_session_id"):
                token = st["attempt_id"]
                break
            time.sleep(0.1)
        self.assertTrue(token)
        res = dashboard_server.stop_dispatch("disp-cancel", token, "conv-cancel")
        self.assertTrue(res["requested"])
        row = self._wait_job("disp-cancel")
        self.assertEqual(row["status"], "aborted")

    def test_built_ui_contains_claude_controls(self):
        html = (PLUGIN / "ui/app.html").read_text(encoding="utf-8")
        self.assertIn('data-route-pick="claude"', html)
        self.assertIn('data-pick="claude"', html)
        self.assertIn('id="claude-official"', html)


if __name__ == "__main__":
    unittest.main()
