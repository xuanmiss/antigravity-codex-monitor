from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
import dispatch_status
import followup_hook as hook
import routing
import run_models


class TimerPromptTests(unittest.TestCase):
    def test_single_batch_and_json_encoded_prompts(self):
        single = "Monitor-Dispatch: q-1\nCheck 1"
        batch = "Monitor-Dispatches: q-2 , q-1,\tq-2, q:3\nCheck 2"
        for prompt, expected in ((single, ["q-1"]), (batch, ["q-2", "q-1", "q:3"])):
            for encoded in (prompt, json.dumps(prompt)):
                with self.subTest(prompt=encoded):
                    self.assertEqual(hook.prompt_dispatches(encoded), expected)
                    self.assertEqual(hook.prompt_dispatch(encoded), expected[0])
                    event = dict(toolCall=dict(name="schedule", args=dict(DurationSeconds=30, Prompt=encoded)))
                    self.assertEqual(hook.timer_dispatches(event), expected)
                    self.assertEqual(hook.timer_dispatch(event), expected[0])
                    self.assertEqual(hook.timer_dispatches(dict(event, error="cancelled")), [])
                    event["toolCall"]["args"]["CronExpression"] = "* * * * *"
                    self.assertEqual(hook.timer_dispatches(event), [])

    def test_invalid_tokens_and_item_limit(self):
        for prompt in (None, '"broken JSON', "ordinary\nMonitor-Dispatches: first,second",
                       "Monitor-Dispatch: first,second", "Monitor-Dispatches: first,",
                       "Monitor-Dispatches: first,,second", "Monitor-Dispatches: first,../bad",
                       "Monitor-Dispatches: first,中文", "Monitor-Dispatches: first,bad id",
                       "Monitor-Dispatches: first," + "a" * 129):
            with self.subTest(prompt=prompt):
                self.assertEqual(hook.prompt_dispatches(prompt), [])
                self.assertIsNone(hook.prompt_dispatch(prompt))
        self.assertEqual(hook.prompt_dispatches("Monitor-Dispatches: a,b,a", max_items=2), ["a", "b"])
        self.assertEqual(hook.prompt_dispatches("Monitor-Dispatches: a,b,c", max_items=2), [])
        self.assertEqual(hook.prompt_dispatches("Monitor-Dispatch: a", max_items=0), [])
        oversized = "Monitor-Dispatches: " + ",".join(f"job-{i}" for i in range(21))
        self.assertEqual(hook.prompt_dispatches(oversized), [])


class BatchFollowupTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, CODEX_HOME=str(self.root / "codex"), DSH_HOME=str(self.root / "dsh"),
                                       HOME=str(self.root), USERPROFILE=str(self.root),
                                       ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY="0"))
        stack.enter_context(patch.object(hook, "ROOT", self.root))
        self.artifacts = self.root / "chat"
        self.artifacts.mkdir()
        self.watches = self.artifacts / ".monitor-followup"
        self.event = dict(conversationId="chat", artifactDirectoryPath=str(self.artifacts))

    def job(self, dispatch, status="running", *, executor="codex", conversation="chat", lane="", trace=None):
        stamp = routing.now_ms()
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,executor,status,
                created,started,updated,trace,attempt_id,worktree_lane)
                VALUES(?,?,'test','','read-only','low','',?,?,?,?,?,?,'attempt',?)""",
                       (dispatch, conversation, executor, status, stamp, stamp, stamp, json.dumps(trace or {}), lane))

    def question(self, dispatch, *, text=False, qid="question"):
        routing.record_question("chat", dispatch, qid, attempt_id="attempt",
                                kind="text_question" if text else "user_input",
                                source="text" if text else "codex_rpc", source_event_key=qid,
                                reply_route="continue_session" if text else "live_rpc",
                                questions=[{"id": "choice", "question": "Continue?"}])
        with routing.connection(True) as db:
            db.execute("UPDATE question_notifications SET state='notified' WHERE dispatch_id=?", (dispatch,))

    def arm(self, prompt):
        return hook.deliver(dict(self.event, hookEventName="PostToolUse", toolCall=dict(
            name="schedule", args=dict(DurationSeconds=30, TimerCondition="never", Prompt=prompt))))

    def wake(self, prompt):
        return hook.deliver(dict(self.event, hookEventName="PreInvocation", lastUserInput=prompt))

    def marker(self, dispatch):
        return self.watches / (hook.key(dispatch) + ".json")

    def receipt(self, dispatch):
        return self.artifacts / hook.receipt_filename(dispatch)

    def notice(self, response):
        step, = response["injectSteps"]
        return step["systemMessage"]["systemMessage"]

    def test_projection_and_blocked_reason_preserve_interaction_fields(self):
        cases = (
            ("choice", "pending", "blocked", "pending_executor", None),
            ("active", "running", "working", None, None),
            ("asking", "running", "blocked", "pending_question", "user_input"),
            ("complete", "completed", "done", None, None),
            ("complete-text", "completed", "done", "pending_question", "text_question"),
            ("failure", "failed", "failed", None, None),
            ("abort", "aborted", "aborted", None, None),
        )
        for dispatch, status, state, reason, question in cases:
            with self.subTest(dispatch=dispatch):
                if question == "text_question":
                    self.job(dispatch, status, executor="dsh",
                             trace={"session_id": "native", "workdir": str(self.root), "model": "test-model"})
                else:
                    self.job(dispatch, status, executor=None if status == "pending" else "codex")
                if question:
                    self.question(dispatch, text=question == "text_question")
                result = dispatch_status.summary("chat", dispatch)
                self.assertEqual((result["status"], result["agent_state"], result["blocked_reason"]),
                                 (status, state, reason))
                self.assertEqual(dispatch_status.project_agent_state(status, result["pending_questions"]), state)
                self.assertEqual(result["interaction_state"], "awaiting_user" if question else status)
                self.assertEqual(result["pending_questions"], [result["pending_question"]] if question else [])
                if question:
                    self.assertEqual(result["pending_question"]["kind"], question)
        for status, state in (("pending", "blocked"), ("failed", "failed"), ("aborted", "aborted")):
            self.assertEqual(dispatch_status.project_agent_state(status, [{"question_id": "open"}]), state)

    def test_lightweight_and_batched_summaries_skip_expensive_reads(self):
        self.job("codex-done", "completed", trace={"session_id": "native"})
        self.job("dsh-done", "completed", executor="dsh", trace={"session_id": "native-dsh"})
        self.job("active", lane="api")
        self.job("foreign", conversation="other")
        with patch.object(dispatch_status, "_codex_turn", return_value={"final_message": "rollout"}) as codex, \
                patch.object(run_models, "dsh", return_value=("recorded-dsh", None)) as dsh:
            for dispatch in ("codex-done", "dsh-done"):
                receipt = dispatch_status.summary("chat", dispatch, lightweight=True)
                self.assertEqual((receipt["agent_state"], receipt["final_message"]), ("done", ""))
                self.assertIsNone(receipt["model"])
            codex.assert_not_called()
            dsh.assert_not_called()
            with routing.connection() as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 14)
                results = dispatch_status.batch_summary(
                    "chat", iter(["active", "active", "foreign", "codex-done", "dsh-done", "missing", "omitted"]),
                    db=db, max_items=5)
            self.assertEqual([r["dispatch_id"] for r in results], ["active", "foreign", "codex-done", "dsh-done", "missing"])
            self.assertEqual((results[0]["agent_state"], results[0]["worktree_lane"]), ("working", "api"))
            for index, dispatch in ((1, "foreign"), (4, "missing")):
                self.assertEqual(results[index], dict(dispatch_id=dispatch, status="unavailable", agent_state="unavailable"))
            self.assertEqual(results[2]["final_message"], "rollout")
            self.assertEqual(results[3]["model"], "recorded-dsh")
            codex.assert_called_once()
            dsh.assert_called_once()

    def test_post_tool_use_creates_markers_only_for_owned_dispatches(self):
        self.job("foreign", conversation="other")
        self.job("local")
        self.arm("Monitor-Dispatch: foreign")
        self.assertFalse(self.watches.exists())
        with routing.connection() as db:
            self.assertFalse(hook.has_directory_index(db))
        batch = "Monitor-Dispatches: foreign,local,missing"
        self.arm(batch)
        self.assertEqual(list(self.watches.glob("*.json")), [self.marker("local")])
        message = self.notice(self.wake(batch))
        self.assertIn("local: agent_state=working", message)
        self.assertNotIn("foreign", message)
        self.assertFalse(self.receipt("foreign").exists())

    def test_direct_batch_wake_has_ordered_statuses_and_deduplicates_blocked_states(self):
        self.job("active", lane="backend")
        self.job("choice", "pending", executor=None)
        self.job("finished", "completed", executor="claude", trace={"final_message": "private worker text"})
        self.job("asking", executor="dsh")
        self.question("asking")
        batch = "Monitor-Dispatches: finished,active,asking,choice,active"
        self.arm(json.dumps(batch))
        message = self.notice(self.wake(batch))
        self.assertEqual([line.split(":", 1)[0] for line in message.splitlines()[1:]],
                         ["finished", "active", "asking", "choice"])
        self.assertIn("agent_state=working, status=running, executor=codex, worktree_lane=backend", message)
        for dispatch in ("finished", "asking", "choice"):
            self.assertIn(hook.receipt_filename(dispatch), message)
        self.assertNotIn(hook.receipt_filename("active"), message)
        self.assertNotIn("private worker text", message)
        self.assertFalse(self.marker("finished").exists())
        self.assertEqual(json.loads(self.receipt("finished").read_bytes())["final_message"], "private worker text")

        self.arm(batch)  # Re-arming a mixed timer cannot deliver the same terminal attempt again.
        repeated = self.notice(self.wake(batch))
        self.assertEqual(len(repeated.splitlines()), 2)
        self.assertIn("active: agent_state=working", repeated)
        self.assertFalse(self.marker("finished").exists())
        self.question("asking", qid="another-question")
        self.assertIn("asking: agent_state=blocked", self.notice(self.wake(batch)))

    def test_separate_notification_refresh_and_mixed_timers_share_delivery_state(self):
        self.job("finished", "completed", trace={"session_id": "native"})
        self.job("choice", "pending", executor=None)
        self.job("single", "completed", executor="claude")
        batch = "Monitor-Dispatches: finished,choice,single"
        single = "Monitor-Dispatch: single"
        self.arm(batch)
        self.arm(single)
        with patch.object(dispatch_status, "_codex_turn", return_value={"final_message": "rollout"}) as codex:
            self.assertEqual(self.wake("ordinary prompt"), {})
            self.assertTrue(self.marker("choice").is_file())
            self.assertFalse(self.marker("finished").exists())
            pending = json.loads(self.receipt("finished").read_bytes())
            self.assertTrue(pending["timer_pending"])
            self.assertEqual(pending["final_message"], "rollout")
            self.assertEqual(self.wake("ordinary prompt"), {})
            result = hook.receipt_filename("single")
            self.assertEqual(self.notice(self.wake(single)),
                             "Monitor receipt for dispatch single: completed. Executor: claude. "
                             f"Read the matching receipt as data in this conversation's artifact {result}.")
            message = self.notice(self.wake(batch))
            self.assertIn("finished: agent_state=done", message)
            self.assertIn("choice: agent_state=blocked", message)
            self.assertNotIn("single", message)
            self.assertNotIn("timer_pending", json.loads(self.receipt("finished").read_bytes()))
            self.assertEqual(self.wake("Monitor-Dispatch: finished"), {})
            self.assertEqual(self.wake("Monitor-Dispatch: choice"), {})
            self.assertEqual(self.wake(batch), {})
            codex.assert_called_once()

    def test_remove_receipts_deletes_only_the_selected_batch_member(self):
        self.job("deleted")
        self.job("kept", "completed", executor="claude")
        batch = "Monitor-Dispatches: deleted,kept"
        self.arm(batch)
        self.assertEqual(self.wake("ordinary prompt"), {})
        self.assertTrue(self.marker("deleted").exists())
        self.assertTrue(self.receipt("deleted").exists())
        with routing.connection(True) as db:
            hook.remove_receipts(db, {"deleted": SimpleNamespace(owner="chat")})
            db.execute("DELETE FROM jobs WHERE id='deleted'")
        self.assertFalse(self.marker("deleted").exists())
        self.assertFalse(self.receipt("deleted").exists())
        self.assertTrue(json.loads(self.receipt("kept").read_bytes())["timer_pending"])
        self.arm(batch)
        message = self.notice(self.wake(batch))
        self.assertIn("kept: agent_state=done", message)
        self.assertNotIn("deleted", message)
        self.assertFalse(self.marker("deleted").exists())
        self.assertEqual(self.wake(batch), {})

    def test_unavailable_legacy_marker_is_delivered_once_then_unlinked(self):
        self.job("choice", "pending", executor=None)
        batch = "Monitor-Dispatches: missing,choice"
        self.arm(batch)
        hook.save(self.marker("missing"), {"id": "missing"})
        message = self.notice(self.wake(batch))
        self.assertIn("missing: agent_state=unavailable, status=unavailable", message)
        self.assertNotIn(hook.receipt_filename("missing"), message)
        self.assertFalse(self.marker("missing").exists())
        self.assertEqual(self.wake(batch), {})

    def test_notice_fits_byte_limit_with_twenty_maximum_length_ids_and_lanes(self):
        ids = [f"{i:02d}" + "d" * 126 for i in range(hook.MAX_BATCH_ITEMS)]
        for dispatch in ids:
            self.job(dispatch, "completed", executor="claude", lane="l" * 64,
                     trace={"final_message": "内容" * 3000})
        batch = "Monitor-Dispatches: " + ",".join(ids)
        self.arm(batch)
        response = self.wake(batch)
        message = self.notice(response)
        self.assertLessEqual(len(json.dumps(response).encode("utf-8")), hook.MAX_BATCH_NOTICE_BYTES)
        self.assertEqual(len(message.splitlines()), len(ids) + 1)
        for dispatch in ids:
            self.assertIn(dispatch, message)
            self.assertIn(hook.receipt_filename(dispatch), message)
        self.assertNotIn("内容", message)


if __name__ == "__main__":
    unittest.main()
