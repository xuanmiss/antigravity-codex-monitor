"""Steer delivery commentary keeps a sortable timestamp on codex_app_server events."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(PLUGIN))
import codex_app_server
import routing


class SteerTimestampTests(unittest.TestCase):
    def test_delivered_steer_commentary_records_and_updates_timestamp(self):
        turn = codex_app_server.Turn.__new__(codex_app_server.Turn)
        turn.live_steers = {7: {"steer_id": "steer-1", "message": "focus\nhere", "fallback": "continue"}}
        turn.turn = "turn-1"
        turn.trace = {"events": []}
        turn.dirty = False
        flushed = []
        turn.flush = lambda force=False: flushed.append(force)
        with patch.object(routing, "mark_steer_delivered") as delivered, \
                patch.object(routing, "now_ms", return_value=123456789):
            turn.handle({"id": 7, "result": {"turnId": "turn-1"}})
        delivered.assert_called_once_with("steer-1")
        event, = turn.trace["events"]
        self.assertEqual(event["kind"], "commentary")
        self.assertGreater(event["started_ms"], 0)
        self.assertEqual(event["started_ms"], 123456789)
        self.assertIn("插队指令已送达：focus here", event["text"])
        self.assertEqual(turn.trace["last_event_ms"], event["started_ms"])
        self.assertEqual(flushed, [True])


if __name__ == "__main__":
    unittest.main()
