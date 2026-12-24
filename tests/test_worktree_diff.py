"""On-demand versioned worktree diffs: parsing, revisioning, MCP and HTTP."""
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
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(PLUGIN))
import dashboard_server
import routing
import worktree_diff

import test_monitor as monitor_tests


class WorktreeDiffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.scratch = self.root / "scratch"
        self.repo = self.root / "repo"
        for path in (self.home, self.scratch, self.repo):
            path.mkdir(parents=True)
        self.env = patch.dict(os.environ, CODEX_HOME=str(self.home),
                              ANTIGRAVITY_SCRATCH_DIR=str(self.scratch),
                              GIT_CONFIG_COUNT="0", ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY="0")
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop(routing.POLICY_ENV, None)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Diff Test")
        (self.repo / "mod.txt").write_text("base\n", encoding="utf-8")
        (self.repo / "del.txt").write_text("gone\n", encoding="utf-8")
        (self.repo / "old.txt").write_text("rename\n", encoding="utf-8")
        (self.repo / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
        (self.repo / "bin.dat").write_bytes(b"\x00\x01base")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.rev("HEAD")

    # -- helpers ---------------------------------------------------------- #
    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True)

    def rev(self, value):
        return self.git("rev-parse", value).stdout.strip()

    def insert_job(self, did="job", *, conversation="room", cwd=None, trace=None, status="completed"):
        stamp = routing.now_ms()
        fields = {"workdir": str(cwd or self.repo)}
        fields.update(trace or {})
        with routing.connection(True) as db:
            db.execute("""INSERT OR REPLACE INTO jobs
                (id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,trace)
                VALUES (?,?,?,'write','medium','','codex',?,?,?,?,?,?)""",
                (did, conversation, "task", str(cwd or self.repo), status, stamp, stamp, stamp,
                 json.dumps(fields)))

    def mutate(self):
        (self.repo / "mod.txt").write_text("base\nadded\n", encoding="utf-8")
        (self.repo / "del.txt").unlink()
        self.git("mv", "old.txt", "new.txt")
        (self.repo / "crlf.txt").write_bytes(b"one\r\ntwo changed\r\n")
        (self.repo / "bin.dat").write_bytes(b"\x00\x02changed")
        (self.repo / "added.txt").write_text("new\n", encoding="utf-8")
        (self.repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")

    def diff(self, *args, **kwargs):
        return worktree_diff.worktree_diff(*args, **kwargs)

    def by_status(self, result):
        return {file["path"]: file for file in result["files"]}

    # -- parsing ---------------------------------------------------------- #
    def test_parses_omitted_counts_zero_ranges_and_multiple_files(self):
        payload = """diff --git a/one.txt b/one.txt
index 1111111..2222222 100644
--- a/one.txt
+++ b/one.txt
@@ -1 +1 @@
-old
+new
diff --git a/zero.txt b/zero.txt
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/zero.txt
@@ -0,0 +1,3 @@
+a
+b
+c
diff --git a/del.txt b/del.txt
deleted file mode 100644
index 4444444..0000000
--- a/del.txt
+++ /dev/null
@@ -1,2 +0,0 @@
-x
-y
"""
        files = worktree_diff.parse_unified_diff(payload)
        self.assertEqual([file["path"] for file in files], ["one.txt", "zero.txt", "del.txt"])
        first = files[0]["hunks"][0]
        self.assertEqual((first["old_count"], first["new_count"]), (1, 1))
        self.assertEqual(first["lines"], [
            {"type": "del", "old_line": 1, "new_line": None, "text": "old"},
            {"type": "add", "old_line": None, "new_line": 1, "text": "new"},
        ])
        zero = files[1]
        self.assertEqual(zero["status"], "added")
        self.assertEqual(zero["old_path"], "")
        self.assertEqual(zero["hunks"][0]["header"], "@@ -0,0 +1,3 @@")
        self.assertEqual([line["new_line"] for line in zero["hunks"][0]["lines"]], [1, 2, 3])
        self.assertEqual(files[2]["status"], "deleted")
        self.assertEqual([line["old_line"] for line in files[2]["hunks"][0]["lines"]], [1, 2])

    def test_parses_rename_binary_and_crlf(self):
        payload = ("diff --git a/old.txt b/new.txt\r\n"
                   "similarity index 100%\r\nrename from old.txt\r\nrename to new.txt\r\n"
                   "diff --git a/img.png b/img.png\r\n"
                   "index 1111111..2222222 100644\r\n"
                   "Binary files a/img.png and b/img.png differ\r\n"
                   "diff --git a/crlf.txt b/crlf.txt\r\n"
                   "--- a/crlf.txt\r\n+++ b/crlf.txt\r\n@@ -1,2 +1,2 @@\r\n"
                   " one\r\n-two\r\n+two changed\r\n")
        files = worktree_diff.parse_unified_diff(payload)
        rename, binary, crlf = files
        self.assertEqual((rename["status"], rename["old_path"], rename["path"]), ("renamed", "old.txt", "new.txt"))
        self.assertTrue(binary["binary"])
        self.assertEqual(binary["path"], "img.png")
        self.assertEqual([line["text"] for line in crlf["hunks"][0]["lines"]], ["one", "two", "two changed"])
        self.assertFalse(any("\r" in line["text"] for line in crlf["hunks"][0]["lines"]))

    def test_parses_renamed_file_with_hunks(self):
        payload = """diff --git a/src/a.py b/src/b.py
similarity index 80%
rename from src/a.py
rename to src/b.py
--- a/src/a.py
+++ b/src/b.py
@@ -1,2 +1,2 @@
 keep
-old
+new
"""
        files = worktree_diff.parse_unified_diff(payload)
        self.assertEqual(files[0]["status"], "renamed")
        self.assertEqual((files[0]["old_path"], files[0]["path"]), ("src/a.py", "src/b.py"))
        self.assertEqual(files[0]["hunks"][0]["lines"][1]["old_line"], 2)
        self.assertEqual(files[0]["hunks"][0]["lines"][2]["new_line"], 2)

    def test_truncated_parser_marks_last_file(self):
        payload = """diff --git a/a.txt b/a.txt
--- a/a.txt
+++ b/a.txt
@@ -1,10 +1,10 @@
 one
+two
"""
        files = worktree_diff.parse_unified_diff(payload, truncated=True)
        self.assertTrue(files[-1]["truncated"])
        self.assertEqual([line["type"] for line in files[0]["hunks"][0]["lines"]], ["context", "add"])

    # -- real repository -------------------------------------------------- #
    def test_full_worktree_diff_covers_committed_and_untracked(self):
        # Commit a change after the recorded checkout base: it must still appear.
        (self.repo / "committed.txt").write_text("committed\n", encoding="utf-8")
        self.git("add", "committed.txt")
        self.git("commit", "-qm", "worker commit")
        self.mutate()
        self.insert_job(trace={"checkout_base": self.base})
        result = self.diff("job", "room")
        files = self.by_status(result)
        self.assertEqual(result["conversation_id"], "room")
        self.assertEqual(result["base"], self.base)
        self.assertTrue(result["has_changes"])
        self.assertEqual(len(result["diff_revision"]), 64)
        self.assertEqual(files["committed.txt"]["status"], "added")
        self.assertEqual(files["mod.txt"]["status"], "modified")
        self.assertEqual(files["del.txt"]["status"], "deleted")
        self.assertEqual((files["new.txt"]["status"], files["new.txt"]["old_path"]), ("renamed", "old.txt"))
        self.assertEqual(files["added.txt"]["status"], "added")
        self.assertEqual(files["untracked.txt"]["status"], "added")
        self.assertTrue(files["bin.dat"]["binary"])
        crlf = files["crlf.txt"]["hunks"][0]["lines"]
        self.assertEqual([line["text"] for line in crlf], ["one", "two", "two changed"])
        self.assertFalse(any("\r" in line["text"] for line in crlf))

    def test_revision_is_deterministic_and_changes_on_edit(self):
        self.insert_job()
        first = self.diff("job", "room")
        second = self.diff("job", "room")
        self.assertEqual(first["diff_revision"], second["diff_revision"])
        (self.repo / "mod.txt").write_text("base\nchanged\n", encoding="utf-8")
        third = self.diff("job", "room")
        self.assertNotEqual(first["diff_revision"], third["diff_revision"])

    def test_truncation_is_bounded_and_explicit(self):
        lines = "".join(f"line-{index:05d}\n" for index in range(3000))
        (self.repo / "big.txt").write_text(lines, encoding="utf-8")
        self.insert_job()
        result = self.diff("job", "room", max_bytes=1200)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(result["bytes"], 1200)
        self.assertGreater(result["total_bytes"], result["bytes"])
        self.assertTrue(result["files"][-1]["truncated"])
        parsed = [line for file in result["files"] for hunk in file["hunks"] for line in hunk["lines"]]
        self.assertTrue(parsed)
        self.assertTrue(all(isinstance(line["text"], str) for line in parsed))

    def test_same_conversation_ownership_and_missing_repo(self):
        self.insert_job()
        with self.assertRaises(ValueError) as caught:
            self.diff("job", "other")
        self.assertEqual(getattr(caught.exception, "code", ""), "forbidden")
        with self.assertRaisesRegex(ValueError, "找不到"):
            self.diff("missing", "room")
        plain = self.root / "plain"
        plain.mkdir()
        self.insert_job("plain", cwd=plain, trace={"workdir": str(plain)})
        with self.assertRaisesRegex(ValueError, "Git"):
            self.diff("plain", "room")

    # -- MCP / HTTP ------------------------------------------------------- #
    def test_mcp_tool_is_app_only_and_returns_structured_diff(self):
        self.mutate()
        self.insert_job()
        self.assertLessEqual(len("mcp_antigravity-codex-monitor_monitor_get_worktree_diff"), 64)

        class WithDashboard:
            dashboard = dashboard_server

        modules = monitor_tests.MonitorTests.server_modules(WithDashboard)
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location("worktree_diff_server", PLUGIN / "server.py")
            server = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(server)
        self.assertIn("get_worktree_diff", server.mcp.tools)
        _, _, meta = server.mcp.tools["get_worktree_diff"]
        self.assertEqual(meta, {"ui": {"visibility": ["app"]}})
        response = server.get_worktree_diff("job", "room")
        self.assertFalse(getattr(response, "isError", False))
        data = response.structuredContent["worktree_diff"]
        self.assertEqual(data["dispatch_id"], "job")
        self.assertIn("mod.txt", self.by_status(data))
        error = server.get_worktree_diff("job", "other")
        self.assertTrue(error.isError)
        self.assertEqual(error.structuredContent["code"], "forbidden")

    def test_http_diff_endpoint_and_scope(self):
        self.mutate()
        self.insert_job()

        class Quiet(dashboard_server.DashboardHandler):
            def log_message(self, *args):
                pass

        with dashboard_server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_port

                def get(path, headers=None):
                    connection = HTTPConnection("127.0.0.1", port, timeout=8)
                    try:
                        connection.request("GET", path, headers=headers or {})
                        response = connection.getresponse()
                        return response.status, json.load(response)
                    finally:
                        connection.close()

                status, payload = get("/api/worktree/diff?dispatch_id=job&conversation_id=room")
                self.assertEqual(status, 200)
                data = payload["worktree_diff"]
                self.assertEqual(data["conversation_id"], "room")
                self.assertTrue(data["diff_revision"])
                self.assertIn("mod.txt", self.by_status(data))

                status, payload = get("/api/worktree/diff?dispatch_id=job&conversation_id=other")
                self.assertEqual(status, 400)
                self.assertEqual(payload["code"], "forbidden")
                self.assertEqual(get("/api/worktree/diff?dispatch_id=job",
                                     {"Origin": "http://other"})[0], 403)
                self.assertEqual(get("/api/worktree/diff")[0], 400)
            finally:
                server.shutdown()
                thread.join()

    # -- panel ------------------------------------------------------------ #
    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable")
    def test_panel_review_formatting_and_stale_revision(self):
        page = (PLUGIN / "ui" / "app.html").read_text(encoding="utf-8")
        # esbuild escapes non-ASCII strings in the bundle; assert its ASCII hooks.
        for marker in ("data-diff-load", "data-diff-jump", "data-review-fix", "data-review-clear",
                       "data-review-remove", "data-close-diff", "data-open-diff-dispatch",
                       "get_worktree_diff", "review-bar", "diff-review-button", "diff-file-tabs",
                       'id="diff-drawer"', 'id="diff-resizer"', "submitted-review-history"):
            self.assertIn(marker, page)
        source = (PLUGIN.parent / "ui-src" / "app.ts").read_text(encoding="utf-8")
        for marker in ("审阅 Diff", "待提交批注", "已过期", "发回当前执行器修复", "清空草稿",
                       "转交评审", "已提交批注", "已基于新版本更新", "submittedReviewHistory",
                       "diff-drawer-foot", "diff-file-tabs", "全部 ({0})", "刷新 Diff", "跳转到文件"):
            self.assertIn(marker, source)
        self.assertNotIn('<select class="diff-jump"', source)
        self.assertNotIn("<div class=\"worktree-diff-review\">", source)

        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const esbuild = require('esbuild');
const vm = require('node:vm');
const source = fs.readFileSync('app.ts', 'utf8');
const contents = source.replace(/^import \{[\s\S]*?\} from '[^']+';/, '').replace('void boot();', '');
const js = esbuild.buildSync({stdin:{contents, loader:'ts', resolveDir:process.cwd()},
  bundle:true, format:'esm', treeShaking:false, write:false}).outputFiles[0].text;
const window = {}; window.parent = window;
const api = vm.runInNewContext(js + '\n;({formatReviewComments, reviewCommentStale, buildTerminalResumeCommand, handoffSendBackText, diffFileDisplayNames, diffFileLineCounts, diffFileHtml})', {window});
const diffFileA = {path:'src/util.py', old_path:'src/util.py', status:'modified', binary:false, truncated:false,
  hunks:[{header:'@@ -1,2 +1,2 @@', old_start:1, old_count:2, new_start:1, new_count:2,
    lines:[{type:'add', old_line:null, new_line:1, text:'new'}, {type:'del', old_line:1, new_line:null, text:'old'},
      {type:'del', old_line:2, new_line:null, text:'old2'}, {type:'context', old_line:3, new_line:2, text:'same'}]}]};
const diffFileB = {path:'tests/util.py', old_path:'tests/util.py', status:'added', binary:false, truncated:false, hunks:[]};
const diffNames = api.diffFileDisplayNames([diffFileA, diffFileB]);
assert.equal(diffNames.get('src/util.py'), 'src/util.py');
assert.equal(diffNames.get('tests/util.py'), 'tests/util.py');
assert.equal(api.diffFileDisplayNames([diffFileA]).get('src/util.py'), 'util.py');
const diffCounts = api.diffFileLineCounts(diffFileA);
assert.equal(diffCounts.added, 1);
assert.equal(diffCounts.deleted, 2);
const diffCard = api.diffFileHtml('job', diffFileA, 'rev-1');
assert.match(diffCard, /class="diff-file-stats"/);
assert.match(diffCard, /\+1/);
assert.match(diffCard, /-2/);
assert.match(diffCard, /<details class="diff-file"[^>]* open>/);
const comment = {id:'c1', dispatch_id:'job', diff_revision:'rev-1', path:'src/app.ts', side:'new',
  line:12, snippet:'const value = 1', text:'请提取常量'};
const markdown = api.formatReviewComments([comment], 'fix');
assert.match(markdown, /src\/app\.ts:12/);
assert.match(markdown, /const value = 1/);
assert.match(markdown, /请提取常量/);
assert.match(api.formatReviewComments([comment], 'handoff'), /只读/);
assert.equal(api.reviewCommentStale(comment, 'rev-1'), false);
assert.equal(api.reviewCommentStale(comment, 'rev-2'), true);
assert.equal(api.reviewCommentStale(comment, ''), false);
const sess = {cwd: "/tmp/other"};
assert.equal(api.buildTerminalResumeCommand({executor:'codex', cwd:"/tmp/it's work"}, sess),
  "cd '/tmp/it'\\''s work'");
assert.equal(api.buildTerminalResumeCommand({executor:'codex', cwd:'/repo', native_session_id:"s'1"}, sess),
  "cd '/repo' && codex resume 's'\\''1'");
assert.equal(api.buildTerminalResumeCommand({executor:'claude', cwd:'/repo', native_session_id:'abc'}, sess),
  "cd '/repo' && claude --resume 'abc'");
assert.equal(api.buildTerminalResumeCommand({executor:'dsh', cwd:'/repo', native_session_id:'abc'}, sess),
  "cd '/repo'");
assert.equal(api.buildTerminalResumeCommand({executor:'codex', cwd:'/repo'}, {cwd:'/fallback'}),
  "cd '/repo'");
const longReview = {final_message: 'x'.repeat(5000)};
const sentBack = api.handoffSendBackText(longReview);
assert.ok(sentBack.length <= 4000);
assert.match(sentBack, /只读评审意见/);
assert.equal(api.handoffSendBackText({final_message: '  修复并发问题  '}), '请根据以下只读评审意见逐项检查并修复：\n\n修复并发问题');
'''
        subprocess.run([shutil.which("node"), "-e", script], cwd=PLUGIN.parent / "ui-src",
                       check=True, timeout=30)


if __name__ == "__main__":
    unittest.main()
