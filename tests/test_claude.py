from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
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

if prompt == "BAD_RESUME":
    sid = "unexpected-session"
if prompt in ("BAD_INIT_CWD", "SUBAGENT"):
    emit({"type": "assistant", "session_id": "subagent-session" if prompt == "SUBAGENT" else sid,
          "parent_tool_use_id": "sub-call" if prompt == "SUBAGENT" else None,
          "message": {"content": [{"type": "text", "text": "Before init"}]}})
    if prompt == "SUBAGENT":
        emit({"type": "system", "subtype": "init", "cwd": str(Path(cwd).parent),
              "session_id": "subagent-session", "parent_tool_use_id": "sub-call"})
emit({"type": "system", "subtype": "init", "cwd": str(Path(cwd).parent) if prompt == "BAD_INIT_CWD" else cwd,
      "session_id": sid, "model": "claude-sonnet-4-6"})

if "SLEEP_FOREVER" in prompt:
    time.sleep(60)
    sys.exit(0)

if prompt in ("EXIT_ERROR", "EXIT_143"):
    print("fake Claude stderr", file=sys.stderr, flush=True)
    sys.exit(2 if prompt == "EXIT_ERROR" else 143)

if prompt == "KEEP_STDOUT":
    import subprocess
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"],
                     stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    emit({"type": "result", "subtype": "success", "result": "Final output before exit"})
    sys.exit(0)

if prompt == "DELAYED_RESULT":
    emit({"type": "result", "subtype": "success", "result": "Delayed final output\nSecond line"})
    sys.exit(0)

if prompt in ("ASK_QUESTION", "ASK_STRUCTURED"):
    if prompt == "ASK_STRUCTURED":
        emit({"type": "assistant", "session_id": sid, "message": {"content": [
            {"type": "tool_use", "id": "ask-1", "name": "AskUserQuestion", "input": {
                "questions": [{"header": "方案", "question": "请选择哪种方案？", "multiSelect": True,
                               "options": [{"label": "A", "description": "第一种"}, {"label": "B"}]}]}},
        ]}})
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
        if os.name == "nt":
            (self.root / "fake_claude.py").write_text(FAKE_CLAUDE_BODY, encoding="utf-8")
            self.fake_claude = self.root / "claude.cmd"
            self.fake_claude.write_text('@"%TEST_PYTHON%" "%~dp0fake_claude.py" %*\n', encoding="ascii")
        else:
            self.fake_claude = self.root / "claude"
            self.fake_claude.write_text(FAKE_CLAUDE_BODY.replace("/usr/bin/env python3", sys.executable), encoding="utf-8")
            self.fake_claude.chmod(0o755)
        env = patch.dict(
            os.environ,
            {
                "CODEX_HOME": str(self.codex_dir),
                "CLAUDE_CONFIG_DIR": str(self.claude_dir),
                "ANTIGRAVITY_MONITOR_CLAUDE_PATH": str(self.fake_claude),
                "ANTIGRAVITY_MONITOR_CLAUDE_MODEL": "",
                "ANTIGRAVITY_MONITOR_CLAUDE_TIMEOUT_S": "",
                "ANTIGRAVITY_MONITOR_PYTHON": sys.executable,
                "ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY": "0",
                "ANTIGRAVITY_MONITOR_WRITE_SANDBOX": "full-access",
                "CLAUDECODE": "1",
                "CLAUDE_CODE_ENTRYPOINT": "claude-vscode",
                "TEST_PYTHON": sys.executable,
            },
        )
        env.start()
        self.addCleanup(env.stop)
        dashboard = patch.multiple(
            dashboard_server, CODEX_HOME=self.codex_dir, STATE_DB=self.codex_dir / "state_missing.sqlite",
            SESSIONS_DIR=self.codex_dir / "sessions", DISPATCH_LOG=self.codex_dir / "codex-worker-dispatches.json",
        )
        dashboard.start()
        self.addCleanup(dashboard.stop)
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

    def _dispatch(self, prompt, job_id="job", **kwargs):
        with patch.object(routing, "executable", side_effect=lambda k: str(self.fake_claude) if k == "claude" else None):
            routing.prepare("chat", job_id, prompt, str(self.workdir), **kwargs)
        return self._wait_job(job_id)

    def test_executables_discovers_claude_and_strips_claudecode_in_env(self):
        with patch.dict(os.environ, {"PATH": "", "ANTIGRAVITY_MONITOR_CLAUDE_TIMEOUT_S": "30"}):
            env = codex_paths.codex_environment()
            self.assertNotIn("CLAUDECODE", env)
            self.assertNotIn("CLAUDE_CODE_ENTRYPOINT", env)
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(self.claude_dir))
            self.assertEqual(env["ANTIGRAVITY_MONITOR_CLAUDE_TIMEOUT_S"], "30")
            info = executables.probe("claude")
            self.assertTrue(info["available"], info)
            self.assertIn("2.1.335", info["version"])

    @unittest.skipIf(os.name == "nt", "POSIX nvm and macOS application paths")
    def test_discovers_nvm_and_macos_claude(self):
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

    def test_claude_command_permission_modes_model_and_effort(self):
        common = [str(self.fake_claude), "-p", "--output-format", "stream-json", "--verbose", "--effort", "max"]
        job = dict(effort="max", requested_claude_model="request-model", resume="session-1")
        prefix = [*common, "--model", "request-model", "--resume", "session-1"]
        cases = (
            ("read-only", "read-only", ["--permission-mode", "plan", "--disallowedTools",
                                        "Edit,MultiEdit,Write,NotebookEdit", "--permission-prompts", "none"]),
            ("write", "full-access", ["--permission-mode", "bypassPermissions", "--allow-dangerously-skip-permissions"]),
            ("write", "workspace-write", ["--permission-mode", "acceptEdits", "--allowedTools",
                "Read,Edit,Write,MultiEdit,NotebookEdit,Glob,Grep,Bash,WebFetch,WebSearch", "--permission-prompts", "none"]),
        )
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_CLAUDE_MODEL="env-model"):
            for mode, sandbox, flags in cases:
                with self.subTest(sandbox=sandbox):
                    self.assertEqual(claude_worker.claude_command(self.fake_claude, dict(job, mode=mode), sandbox),
                                     prefix + flags)
            self.assertEqual(claude_worker.claude_command(self.fake_claude, {"effort": "max"}, "full-access"),
                             [*common, "--model", "env-model", *cases[1][2]])
        self.assertEqual(claude_worker.claude_command(self.fake_claude, {"effort": "max"}, "full-access"),
                         common + cases[1][2])

    def test_windows_claude_shims_bypass_batch_and_resolve_absolute_node(self):
        shim = self.root / "npm prefix" / "claude.cmd"
        package = shim.parent / "node_modules/@anthropic-ai/claude-code"
        (package / "bin").mkdir(parents=True)
        entry = package / "cli.js"
        entry.touch()
        native = package / "bin/claude.exe"
        node = shim.parent / "node.exe"
        (self.workdir / "node.exe").touch()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.workdir)
        with patch.object(sys, "platform", "win32"), patch.dict(os.environ, {"PATH": "."}, clear=True), \
                patch.object(executables.platform, "machine", return_value="AMD64"):
            shim.write_text(r'@node "%dp0%\node_modules\@anthropic-ai\claude-code\cli.js" %*', encoding="ascii")
            with self.assertRaisesRegex(ValueError, "安全启动"):
                executables.claude_command(shim)
            with patch.dict(os.environ, ANTIGRAVITY_MONITOR_CLAUDE_PATH=str(shim)):
                self.assertEqual(executables.claude_command(shim), [str(shim)])
            node.touch()
            self.assertEqual(executables.claude_command(shim), [str(node), str(entry)])
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"2.1.335", b"")) as run:
                self.assertTrue(executables._probe("claude", str(shim))["available"])
            self.assertEqual(run.call_args.args[0], [str(node), str(entry), "--version"])
            self.assertEqual(run.call_args.kwargs["cwd"], str(PLUGIN))

            batch = shim.with_suffix(".bat")
            batch.write_text(r'@"%~dp0node_modules\@anthropic-ai\claude-code\bin\claude.exe" %*', encoding="ascii")
            native.touch()
            self.assertEqual(executables.claude_command(batch), [str(native)])
            native.unlink()
            optional = package.parent / "claude-code-win32-x64" / "claude.exe"
            optional.parent.mkdir()
            optional.touch()
            self.assertEqual(executables.claude_command(batch), [str(optional)])
            local = shim.parent / "node_modules/.bin/claude.cmd"
            local.parent.mkdir()
            local.write_text(r'@"%dp0%\..\@anthropic-ai\claude-code\bin\claude.exe" %*', encoding="ascii")
            self.assertTrue(Path(executables.claude_command(local)[0]).samefile(optional))

            shim.write_text("@echo custom", encoding="ascii")
            with self.assertRaisesRegex(ValueError, "ANTIGRAVITY_MONITOR_CLAUDE_PATH"):
                executables.claude_command(shim)
            self.assertEqual(executables.claude_command(shim, allow_custom=True), [str(shim)])
            with patch.dict(os.environ, ANTIGRAVITY_MONITOR_CLAUDE_PATH=str(shim)):
                self.assertEqual(executables.claude_command(shim), [str(shim)])

    def test_windows_claude_explicit_shim_with_missing_package(self):
        shim = self.root / "custom-claude.cmd"
        shim.write_text(r'@node "%dp0%\node_modules\@anthropic-ai\claude-code\cli.js" %*', encoding="ascii")
        with patch.object(sys, "platform", "win32"), patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "安全启动"):
                executables.claude_command(shim)
            self.assertEqual(executables.claude_command(shim, allow_custom=True), [str(shim)])
            with patch.dict(os.environ, ANTIGRAVITY_MONITOR_CLAUDE_PATH=str(shim)):
                self.assertEqual(executables.claude_command(shim), [str(shim)])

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

    def test_failed_result_errors_are_kept_with_assistant_text(self):
        for payload, expected in (({"errors": ["first", "second"]}, "first\nsecond"),
                                  ({"error": "error detail"}, "error detail")):
            with self.subTest(payload=payload):
                trace = {"events": [], "_last_assistant_text": "Partial answer"}
                claude_worker.project_claude_event(trace, {"type": "result", "is_error": True, **payload}, 100)
                self.assertEqual(trace["final_message"], "Partial answer")
                self.assertEqual(trace["reason"], "error")
                self.assertEqual(trace["events"], [{"kind": "commentary", "ts": "", "text": expected}])

    def test_empty_write_and_notebook_edit_diffs(self):
        (self.workdir / "empty.txt").touch()
        trace = {"events": [], "workdir": str(self.workdir)}
        blocks = [
            dict(type="tool_use", id="write", name="Write", input={"file_path": "empty.txt", "content": "new\n"}),
            dict(type="tool_use", id="notebook", name="NotebookEdit",
                 input={"notebook_path": "sheet.ipynb", "old_source": "before\n", "new_source": "after\n"}),
            dict(type="tool_use", id="new-cell", name="NotebookEdit",
                 input={"notebook_path": "sheet.ipynb", "new_source": "new cell\n"}),
        ]
        claude_worker.project_claude_event(trace, {"type": "assistant", "message": {"content": blocks}}, 100)
        results = [dict(type="tool_result", tool_use_id=block["id"]) for block in blocks]
        claude_worker.project_claude_event(trace, {"type": "user", "message": {"content": results}}, 200)
        changes = [event["changes"][0] for event in trace["events"] if event["kind"] == "file_change"]
        self.assertEqual([(change["path"], change["kind"]) for change in changes],
                         [("empty.txt", "update"), ("sheet.ipynb", "update"), ("sheet.ipynb", "update")])
        self.assertIn("+new", changes[0]["diff"])
        self.assertIn("-before\n+after", changes[1]["diff"])
        self.assertIn("+new cell", changes[2]["diff"])

    def test_notebook_edit_diffs_snapshot_cell_source(self):
        path = self.workdir / "real.ipynb"
        trace = {"events": [], "workdir": str(self.workdir)}
        notebook = {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
            {"id": "first", "cell_type": "markdown", "metadata": {}, "source": ["old heading\n", "old details\n"]},
            {"id": "second", "cell_type": "markdown", "metadata": {}, "source": "remove me\n"},
        ]}
        path.write_text(json.dumps(notebook), encoding="utf-8")
        edits = [
            ("replace", "first", {"new_source": "new heading\n"}),
            ("insert", "first", {"new_source": "inserted cell\n"}),
            ("delete", "second", {}),
        ]
        blocks = [dict(type="tool_use", id=mode, name="NotebookEdit",
                       input=dict(notebook_path=path.name, cell_id=cell_id, edit_mode=mode, **args))
                  for mode, cell_id, args in edits]
        claude_worker.project_claude_event(trace, {"type": "assistant", "message": {"content": blocks}}, 100)
        notebook["cells"] = [
            dict(notebook["cells"][0], source="new heading\n"),
            {"id": "inserted", "cell_type": "markdown", "metadata": {}, "source": "inserted cell\n"},
        ]
        path.write_text(json.dumps(notebook), encoding="utf-8")
        results = [dict(type="tool_result", tool_use_id=mode, is_error=False) for mode, _, _ in edits]
        claude_worker.project_claude_event(trace, {"type": "user", "message": {"content": results}}, 200)
        changes = [event["changes"][0] for event in trace["events"] if event["kind"] == "file_change"]
        self.assertEqual([(change["path"], change["kind"]) for change in changes], [(path.name, "update")] * 3)
        self.assertIn("-old heading\n-old details\n+new heading", changes[0]["diff"])
        self.assertEqual(changes[1]["diff"], "@@ -0,0 +1 @@\n+inserted cell")
        self.assertEqual(changes[2]["diff"], "@@ -1 +0,0 @@\n-remove me")

    def test_normalize_claude_model(self):
        for model in ("claude-opus-4-6[1m]", "claude-sonnet-4-5@20250929",
                      "us.anthropic.claude-sonnet-4-5-20250929-v1:0"):
            with self.subTest(model=model):
                self.assertEqual(routing.normalize_claude_model(model), model)
        for model in ("--bad", "foo;bar", "foo bar", "foo\tbar"):
            with self.subTest(model=model), self.assertRaises(ValueError):
                routing.normalize_claude_model(model)

    def test_migrate_v21_to_v22_and_guard_executor_models(self):
        insert = """INSERT INTO jobs (id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,updated,
                    {column}) VALUES (?, 'chat', 'hi', '', 'write', 'low', '', ?, 'completed', 1, 1, ?)"""
        with routing.connection(True) as db:
            for operation in ("insert", "update"):
                db.execute(f"DROP TRIGGER jobs_claude_model_{operation}")
                db.execute(f"DROP TRIGGER jobs_model_{operation}")
            db.execute("ALTER TABLE jobs DROP COLUMN requested_claude_model")
            db.execute("PRAGMA user_version=21")
            db.execute(insert.format(column="requested_codex_model"), ("legacy", "codex", "gpt-5"))
        with routing.connection(True) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], routing.SCHEMA_VERSION)
            self.assertEqual(tuple(db.execute(
                "SELECT requested_codex_model,requested_claude_model FROM jobs WHERE id='legacy'").fetchone()),
                ("gpt-5", None))
            for model, executor in (("codex", "claude"), ("claude", "codex"), ("claude", "dsh")):
                with self.subTest(model=model, executor=executor), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(insert.format(column=f"requested_{model}_model"), ("invalid", executor, "custom-model"))
            db.execute(insert.format(column="requested_claude_model"), ("claude", "claude", "custom-model"))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE jobs SET executor='codex' WHERE id='claude'")

    def _fork_schema(self, user_version):
        """Build the v2.5 (user_version=14) or v2.6 (user_version=17) fork schema."""
        db_path = routing.database()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as db:
            db.execute("CREATE TABLE routes (conversation TEXT PRIMARY KEY, executor TEXT NOT NULL)")
            db.execute("""CREATE TABLE jobs (
                id TEXT PRIMARY KEY, conversation TEXT NOT NULL, prompt TEXT NOT NULL, cwd TEXT NOT NULL,
                mode TEXT NOT NULL, effort TEXT NOT NULL, resume TEXT NOT NULL, executor TEXT, status TEXT NOT NULL,
                created INTEGER NOT NULL, started INTEGER, updated INTEGER NOT NULL, trace TEXT NOT NULL DEFAULT '{}',
                codex_speed TEXT NOT NULL DEFAULT 'inherit', requested_speed TEXT,
                requested_codex_model TEXT, launch_codex_model TEXT, codex_model_source TEXT,
                attempt_id TEXT, ended_ms INTEGER, cancel_requested INTEGER NOT NULL DEFAULT 0,
                parent_dispatch_id TEXT, origin TEXT NOT NULL DEFAULT 'agent', panel_notified INTEGER NOT NULL DEFAULT 1,
                native_session_id TEXT, native_turn_id TEXT, native_rollout_path TEXT, transport_kind TEXT,
                interaction_revision INTEGER NOT NULL DEFAULT 0, requested_claude_model TEXT,
                requested_executor TEXT NOT NULL DEFAULT '')""")
            db.execute("CREATE TABLE job_events (job_id TEXT NOT NULL, seq INTEGER NOT NULL, event TEXT NOT NULL, PRIMARY KEY(job_id,seq))")
            db.execute("CREATE TABLE model_policy (id INTEGER PRIMARY KEY CHECK(id=1), policy TEXT NOT NULL, model TEXT)")
            db.execute("CREATE TABLE next_codex_speed (conversation TEXT PRIMARY KEY, speed TEXT NOT NULL)")
            db.execute("""CREATE TABLE resource_leases (
                resource_key TEXT NOT NULL, dispatch_id TEXT NOT NULL, attempt_id TEXT,
                conversation TEXT NOT NULL, kind TEXT NOT NULL, access_mode TEXT NOT NULL,
                resource_path TEXT NOT NULL, acquired INTEGER NOT NULL, PRIMARY KEY(resource_key,dispatch_id))""")
            db.execute("CREATE TABLE dispatch_inputs (id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE, speed TEXT, effort TEXT)")
            db.execute("""CREATE TABLE questions (
                question_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, dispatch_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL, source_tool TEXT NOT NULL, header TEXT, prompt TEXT NOT NULL,
                options TEXT NOT NULL DEFAULT '[]', multi_select INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE question_replies (
                reply_id TEXT PRIMARY KEY, question_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
                dispatch_id TEXT NOT NULL, answers TEXT NOT NULL, state TEXT NOT NULL,
                child_dispatch_id TEXT, error_message TEXT, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE question_notifications (
                question_id TEXT NOT NULL, channel TEXT NOT NULL, attempt_id TEXT NOT NULL, state TEXT NOT NULL,
                updated_ms INTEGER NOT NULL, PRIMARY KEY(question_id,channel,attempt_id))""")
            db.execute("CREATE TABLE queued_answers (reply_id TEXT PRIMARY KEY, wait_for TEXT NOT NULL)")
            db.execute("CREATE TABLE deleting_sessions (executor TEXT, native TEXT, revision TEXT NOT NULL, PRIMARY KEY(executor,native))")
            db.execute("INSERT INTO routes VALUES ('fork-chat', 'claude')")
            db.execute("INSERT INTO model_policy VALUES (1, 'allow_override', 'gpt-5.4')")
            db.execute("""INSERT INTO jobs (id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,trace)
                VALUES ('fork-job-1','fork-chat','hi','','write','medium','','claude','completed',1,1,2,'{}')""")
            if user_version >= 17:
                db.execute("""CREATE TABLE conversation_settings (conversation TEXT PRIMARY KEY,
                    policy TEXT NOT NULL DEFAULT 'inherit_only', model TEXT, effort TEXT,
                    speed TEXT NOT NULL DEFAULT 'inherit')""")
                db.execute("""CREATE TABLE dsh_settings (conversation TEXT PRIMARY KEY,
                    policy TEXT NOT NULL DEFAULT 'inherit_only', model TEXT, effort TEXT,
                    allow_subagents INTEGER NOT NULL DEFAULT 1)""")
                db.execute("""CREATE TABLE dsh_launch_settings (id TEXT PRIMARY KEY, model TEXT, effort TEXT,
                    allow_subagents INTEGER NOT NULL DEFAULT 1)""")
                db.execute("""CREATE TABLE new_chat_model_settings (executor TEXT PRIMARY KEY,
                    policy TEXT NOT NULL DEFAULT 'inherit_only', model TEXT, effort TEXT,
                    allow_subagents INTEGER NOT NULL DEFAULT 1)""")
                db.execute("""CREATE TABLE dispatch_steers (steer_id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL, dispatch_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
                    message TEXT NOT NULL, delivery_mode TEXT NOT NULL DEFAULT 'steer',
                    fallback TEXT NOT NULL DEFAULT 'continue', origin TEXT NOT NULL DEFAULT 'agent',
                    state TEXT NOT NULL, child_dispatch_id TEXT, error_message TEXT,
                    created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL, delivered_ms INTEGER)""")
                for name, kind in (("requested_dsh_model", "TEXT"), ("requested_dsh_allow_subagents", "INTEGER"),
                                   ("cancel_reason", "TEXT"), ("context_action", "TEXT")):
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")
            db.execute(f"PRAGMA user_version={user_version}")

    def _assert_fork_database_upgrades(self, user_version):
        self._fork_schema(user_version)
        db_path = routing.database()
        with patch.dict(os.environ, {"ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY": "1"}):
            ctx = routing.context_state("fork-chat")
            self.assertEqual(ctx["route_executor"], "claude")
            if user_version < 17:
                # The v2.5 fork predates conversation_settings, so the legacy
                # one-shot policy still previews.
                self.assertEqual(ctx["codex_model_policy"], "allow_override")
                self.assertEqual(ctx["default_codex_model"], "gpt-5.4")
            else:
                # From v12 on, an empty conversation_settings row supersedes the
                # retired shared model_policy instead of resurrecting it.
                self.assertEqual(ctx["codex_model_policy"], "inherit_only")
            with sqlite3.connect(db_path) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], user_version)
        with routing.connection(True) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], routing.SCHEMA_VERSION)
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for expected in ("next_codex_effort", "conversation_settings", "dsh_settings",
                             "dsh_launch_settings", "new_chat_model_settings", "dispatch_steers",
                             "global_defaults"):
                self.assertIn(expected, tables)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            self.assertTrue({"requested_workspace_mode", "requested_claude_model"} <= columns)
            settings = {row["name"] for row in db.execute("PRAGMA table_info(conversation_settings)")}
            self.assertTrue({"workspace_mode", "default_executor"} <= settings)
            presets = {row["name"] for row in db.execute("PRAGMA table_info(new_chat_model_settings)")}
            self.assertIn("speed", presets)
            triggers = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
            self.assertTrue({"jobs_model_insert", "jobs_model_update",
                             "jobs_claude_model_insert", "jobs_claude_model_update"} <= triggers)
            self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE id='fork-job-1'").fetchone()[0], 1)

    def test_v250_fork_v14_database_readonly_verify_and_migration(self):
        self._assert_fork_database_upgrades(14)

    def test_v260_fork_v17_database_readonly_verify_and_migration(self):
        self._assert_fork_database_upgrades(17)

    def test_init_cwd_is_validated_after_session_publication(self):
        row = self._dispatch("BAD_INIT_CWD")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["native_session_id"], "claude-sess-001")
        self.assertIn("启动目录与派单不符", json.dumps(self._events("job"), ensure_ascii=False))

    def _events(self, job_id):
        with routing.connection() as db:
            rows = db.execute("SELECT event FROM job_events WHERE job_id=? ORDER BY seq", (job_id,))
            return [json.loads(row[0]) for row in rows]

    def test_resume_rejects_mismatch_and_accepts_subagent_before_init(self):
        self.assertEqual(self._dispatch("first")["status"], "completed")
        with patch.object(routing, "executable", return_value=str(self.fake_claude)):
            routing.continue_dispatch("chat", "job", "mismatch", "BAD_RESUME")
            mismatch = self._wait_job("mismatch")
            self.assertEqual(mismatch["status"], "failed")
            self.assertIsNone(mismatch["native_session_id"])
            self.assertIn("原生会话与派单不符", json.dumps(self._events("mismatch"), ensure_ascii=False))
            routing.continue_dispatch("chat", "job", "good", "SUBAGENT", claude_model="child-model")
            self.assertTrue(routing.continue_dispatch("chat", "job", "good", "SUBAGENT",
                                                      claude_model="child-model")["replayed"])
            with self.assertRaisesRegex(ValueError, "已用于其他请求"):
                routing.continue_dispatch("chat", "job", "good", "SUBAGENT", claude_model="other-model")
        good = self._wait_job("good")
        self.assertEqual(good["status"], "completed")
        self.assertEqual(good["requested_claude_model"], "child-model")
        self.assertEqual(good["native_session_id"], "claude-sess-001")
        self.assertEqual(json.loads(good["trace"])["session_id"], "claude-sess-001")

    def test_nonzero_exit_stderr_and_abort_code(self):
        self.assertEqual(self._dispatch("EXIT_ERROR")["status"], "failed")
        self.assertIn("fake Claude stderr", [event.get("text") for event in self._events("job")])
        self.assertEqual(self._dispatch("EXIT_143", "interrupted")["status"], "aborted")

    def test_configured_watchdog_stops_claude(self):
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_CLAUDE_TIMEOUT_S="0.5"):
            self.assertEqual(self._dispatch("SLEEP_FOREVER")["status"], "failed")
        self.assertIn("超过 0.5 秒", json.dumps(self._events("job"), ensure_ascii=False))

    def test_exited_child_drains_result_while_grandchild_keeps_stdout_open(self):
        job = dict(effort="low", mode="write", cwd=str(self.workdir), prompt="KEEP_STDOUT")
        trace = {"events": []}
        # Bypass the supervisor so the grandchild can keep the pipe open after the CLI exits.
        with patch.object(routing, "executable", return_value=str(self.fake_claude)), \
                patch.object(claude_worker.dsh_control, "command", side_effect=lambda args, flag: args), \
                patch.object(dispatch_worker, "save"), patch.object(dispatch_worker, "publish_session"), \
                tempfile.TemporaryFile() as diagnostics:
            start = time.monotonic()
            self.assertEqual(claude_worker.run_claude(job, trace, diagnostics, None, dispatch_worker), "completed")
            self.assertLess(time.monotonic() - start, 4)
        self.assertEqual(trace["final_message"], "Final output before exit")

    def test_exited_child_drains_delayed_result(self):
        job = dict(effort="low", mode="write", cwd=str(self.workdir), prompt="DELAYED_RESULT")
        trace = {"events": []}
        observed_exit = threading.Event()
        poll = subprocess.Popen.poll
        read_stdout = claude_worker._read_stdout

        def observe_poll(child):
            code = poll(child)
            if code == 0:
                observed_exit.set()
            return code

        def delayed_reader(stream):
            for line in read_stdout(stream):
                if json.loads(line).get("type") == "result":
                    if not observed_exit.wait(timeout=4):
                        return
                    time.sleep(0.2)
                yield line

        with patch.object(routing, "executable", return_value=str(self.fake_claude)), \
                patch.object(claude_worker.dsh_control, "command", side_effect=lambda args, flag: args), \
                patch.object(subprocess.Popen, "poll", observe_poll), \
                patch.object(claude_worker, "_read_stdout", delayed_reader), \
                patch.object(dispatch_worker, "save"), patch.object(dispatch_worker, "publish_session"), \
                tempfile.TemporaryFile() as diagnostics:
            self.assertEqual(claude_worker.run_claude(job, trace, diagnostics, None, dispatch_worker), "completed")
        self.assertTrue(observed_exit.is_set())
        self.assertEqual(trace["final_message"], "Delayed final output\nSecond line")

    def test_ask_user_question_clears_only_after_successful_tool_result(self):
        ask = {"type": "tool_use", "id": "ask-1", "name": "AskUserQuestion",
               "input": {"questions": [{"question": "请选择方案？"}]}}
        final = {"type": "result", "subtype": "success", "result": "请选择哪种方案？\n1. A\n2. B"}
        for failed in (False, True):
            with self.subTest(failed=failed):
                trace = {"events": []}
                claude_worker.project_claude_event(trace, {"type": "assistant", "message": {"content": [ask]}}, 100)
                self.assertEqual(trace["_claude_question_call_id"], "ask-1")
                self.assertEqual(trace["_claude_questions"][0]["question"], "请选择方案？")
                result = {"type": "tool_result", "tool_use_id": "ask-1", "is_error": failed}
                claude_worker.project_claude_event(trace, {"type": "user", "message": {"content": [result]}}, 200)
                claude_worker.project_claude_event(trace, final, 300,
                                                   capture_final=dispatch_worker.capture_final_question)
                if failed:
                    self.assertEqual(trace["_claude_question_call_id"], "ask-1")
                    self.assertEqual(trace["_claude_questions"][0]["question"], "请选择方案？")
                    self.assertNotIn("_text_question", trace)
                else:
                    self.assertNotIn("_claude_question_call_id", trace)
                    self.assertNotIn("_claude_questions", trace)
                    self.assertEqual(trace["_text_question"]["question"], "请选择哪种方案？")

    def test_ask_user_question_records_one_form_for_continuation(self):
        row = self._dispatch("ASK_STRUCTURED")
        self.assertEqual(row["status"], "completed")
        trace = json.loads(row["trace"])
        self.assertNotIn("_claude_questions", trace)
        self.assertNotIn("_claude_question_call_id", trace)
        with routing.connection() as db:
            question, = db.execute("SELECT * FROM questions WHERE dispatch_id='job'").fetchall()
            self.assertEqual((question["kind"], question["source"], question["source_event_key"],
                              question["reply_route"], question["state"]),
                             ("user_input", "text", "ask-user-question", "continue_session", "open"))
            item, = json.loads(question["payload_json"])
            self.assertEqual((item["question"], item["header"], item["multiSelect"]), ("请选择哪种方案？", "方案", True))
            self.assertEqual(item["options"], [{"label": "A", "description": "第一种"}, {"label": "B", "description": ""}])

    def test_panel_http_continue_forwards_claude_model(self):
        self.assertEqual(self._dispatch("Write hello.txt")["status"], "completed")
        model = "claude-sonnet-4-5@20250929"

        class Quiet(dashboard_server.DashboardHandler):
            def log_message(self, *args):
                pass

        with dashboard_server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=8)
            try:
                headers = {"Origin": f"http://127.0.0.1:{server.server_port}",
                           "Content-Type": "application/json", "X-Monitor-Action": "continue"}
                body = dict(parent_dispatch_id="job", dispatch_id="continued", reply="Continue", claude_model=model)
                conn.request("POST", "/api/dispatch/continue", json.dumps(body), headers)
                response = conn.getresponse()
                result = json.load(response)
                self.assertEqual(response.status, 200, result)
                self.assertEqual(result["dispatch_receipt"]["origin"], "panel")
                row = self._wait_job("continued")
                self.assertEqual(row["status"], "completed")
                self.assertEqual(row["requested_claude_model"], model)
            finally:
                conn.close()
                server.shutdown()
                thread.join()

    def test_merge_sessions_groups_claude_continuations_without_dsh_logic(self):
        import dsh_context
        cwd = str(self.workdir)
        with routing.connection(True) as db:
            for did, parent, started, updated, status, model, total, effort, prompt in (
                ("claude-t1", None, 1000, 2000, "completed", "claude-sonnet-4-6", 15, "high", "first"),
                ("claude-t2", "claude-t1", 3000, 4000, "failed", "claude-opus-4-6", 25, "low", "second"),
            ):
                trace = {
                    "session_id": "claude-grouped", "workdir": cwd, "model": model,
                    "effort": effort, "final_message": prompt + " answer",
                    "tokens": {"scope": "turn", "input": total - 5, "output": 5, "total": total},
                    "events": [{"kind": "commentary", "ts": "", "started_ms": started, "text": prompt}],
                }
                db.execute("""INSERT INTO jobs(id,conversation,executor,parent_dispatch_id,prompt,cwd,mode,effort,
                    resume,status,created,started,updated,ended_ms,native_session_id,trace,attempt_id)
                    VALUES (?,'chat-group','claude',?,?,?,'read-only',?,'claude-grouped', ?, ?,?,?,?,?,?,?)""",
                    (did, parent, prompt, cwd, effort, status, started - 10, started, updated,
                     updated, "claude-grouped", json.dumps(trace), "attempt"))
        with patch.object(dsh_context, "merge", side_effect=AssertionError("DSH merge used for Claude")), \
                patch.object(dsh_context, "fields", side_effect=AssertionError("DSH fields used for Claude")):
            sessions = []
            routing.merge_sessions(sessions, 10, (), lambda value: ("project", value, "project", False),
                                   lambda value: f"t:{value}", "chat-group")
        self.assertEqual(len(sessions), 1)
        merged = sessions[0]
        self.assertEqual(merged["session_id"], "claude-grouped")
        self.assertEqual(merged["executor"], "claude")
        self.assertEqual(merged["direction"], "ag_to_claude")
        self.assertEqual(merged["dispatch_ids"], ["claude-t1", "claude-t2"])
        self.assertEqual([turn["dispatch_id"] for turn in merged["turns"]], ["claude-t1", "claude-t2"])
        self.assertEqual(merged["status"], "failed")
        self.assertEqual(merged["model"], "claude-opus-4-6")
        self.assertEqual(merged["effort"], "low")
        self.assertEqual(merged["turns"][0]["tokens"]["total"], 15)
        self.assertEqual(merged["turns"][1]["tokens"]["total"], 25)
        self.assertEqual(merged["turns"][1]["status"], "failed")
        self.assertEqual(merged["updated_ms"], 4000)

    def test_end_to_end_dispatch_resume_question_cancel_and_delete(self):
        args_log = self.root / "args.json"
        with patch.dict(os.environ, {"FAKE_CLAUDE_ARGS_LOG": str(args_log), "FAKE_CLAUDE_SID": "claude-sess-e2e"}):
            with patch.object(routing, "executable", side_effect=lambda k: str(self.fake_claude) if k == "claude" else None):
                receipt = routing.prepare("conv-1", "disp-1", "Write hello.txt", str(self.workdir), "write", "max",
                                          claude_model=" claude-opus-4-6[1m] ")
                self.assertEqual(receipt["executor"], "claude")
                self.assertEqual(receipt["status"], "running")

            row = self._wait_job("disp-1")
            self.assertEqual(row["status"], "completed")
            self.assertEqual(row["requested_claude_model"], "claude-opus-4-6[1m]")
            logged = json.loads(args_log.read_text(encoding="utf-8"))
            self.assertFalse(logged["claudecode_present"])
            self.assertIn("--effort", logged["args"])
            self.assertIn("max", logged["args"])
            self.assertEqual(logged["args"][logged["args"].index("--model") + 1], "claude-opus-4-6[1m]")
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
            self.assertIsNone(row2["requested_claude_model"])
            logged2 = json.loads(args_log.read_text(encoding="utf-8"))
            self.assertIn("--resume", logged2["args"])
            self.assertIn("claude-sess-e2e", logged2["args"])
            self.assertNotIn("--model", logged2["args"])

            # Verify dashboard state + model/effort labels
            state = dashboard_server.build_state(limit=10, conversation="conv-1")
            self.assertEqual(len(state["sessions"]), 1)
            session = state["sessions"][0]
            self.assertEqual(session["session_id"], "claude-sess-e2e")
            self.assertEqual(session["dispatch_ids"], ["disp-1", "disp-2"])
            self.assertEqual(session["executor"], "claude")
            self.assertEqual(session["direction"], "ag_to_claude")
            self.assertEqual([turn["dispatch_id"] for turn in session["turns"]], ["disp-1", "disp-2"])
            s1, s2 = session["turns"]
            self.assertEqual(s1["effort"], "max")
            self.assertEqual(s1["tokens"]["total"], 200)
            self.assertEqual(s2["effort"], "low")
            self.assertTrue(s2["pending_questions"])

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
        self.assertIn('<title>Antigravity Monitor</title>', html)
        self.assertIn('class="brand-emblem"', html)
        self.assertNotIn('id="brand-medal"', html)
        self.assertIn('id="brand-executor" hidden', html)
        self.assertIn('id="cli-context"', html)
        self.assertIn('id="defaults-claude-status"', html)
        self.assertIn('class="defaults-groups"', html)
        self.assertIn('data-home-route=', html)
        self.assertIn('data-home-model=', html)

    @unittest.skipUnless(shutil.which("node") and (ROOT / "ui-src/node_modules/esbuild").exists(), "Node.js + esbuild required")
    def test_ui_three_executor_validation_and_rendering(self):
        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { transformSync, buildSync } = require('esbuild');
const source = fs.readFileSync('app.ts', 'utf8');
const start = source.indexOf('function esc(');
const end = source.indexOf('function applyIncoming(');
const { code } = transformSync(source.slice(start, end), { loader: 'ts' });
const syntax = buildSync({entryPoints:['highlighting.ts'], bundle:true, format:'iife', globalName:'syntax', write:false}).outputFiles[0].text;
const context = {
  window: {matchMedia: () => ({matches:true})},
  document: { getElementById: () => null, querySelectorAll: () => [] },
  app: null, refreshConversationMenu: undefined, stopFeedback: new Map(), expandedKeys: new Set(), userToggledTraces: new Map(), earlierEvents: new Map(),
  tr: (source, ...values) => values.length ? source.replace(/\{(\d+)\}/g, (_, i) => String(values[Number(i)])) : source,
  GEMINI_SVG: '', OPENAI_SVG: '<svg>codex</svg>', DSH_SVG: '<svg>dsh</svg>', CLAUDE_SVG: '<svg>claude</svg>',
  MINI_GEMINI_SVG: '', MINI_OPENAI_SVG: '', MINI_DSH_SVG: '', MINI_CLAUDE_SVG: '', MINI_ARROW_SVG: '',
  autoFollow: false, searchQuery: '', selectedSid: null, pinnedTarget: null, runningAtPinRelease: null,
};
vm.runInNewContext(syntax + '\nObject.assign(this, syntax);\n' + code, context);
assert.equal(context.executorLabel('codex'), 'Codex');
assert.equal(context.executorLabel('dsh'), 'DSH');
assert.equal(context.executorLabel('claude'), 'Claude');
assert.equal(context.executorIcon('claude'), '<svg>claude</svg>');
const validState = {
  conversation_id: 'chat-1',
  route_executor: 'claude',
  executors: { codex: {available: true}, dsh: {available: false, reason: 'missing'}, claude: {available: true} },
  sessions: [{
    session_id: 's-claude',
    executor: 'claude',
    status: 'running',
    turns: [{ turn_id: 't1', executor: 'claude', status: 'running', prompt: 'hi', final_message: '', files: [], events: [] }],
  }],
};
assert.equal(context.isDashboardState(validState), true);
assert.equal(context.isDashboardState({...validState, route_executor: 'unknown'}), false);
assert.equal(context.latestTaskActivity(validState.sessions[0]).text, '等待 Claude 返回首条活动…');
'''
        subprocess.run([shutil.which("node"), "-e", script], cwd=ROOT / "ui-src", check=True, timeout=15)


if __name__ == "__main__":
    unittest.main()
