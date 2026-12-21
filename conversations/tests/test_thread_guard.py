import json
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "conversations"))
import thread_guard  # noqa: E402


def _make_snowflake(epoch_seconds: float, seq: int = 0) -> str:
    ms = int(epoch_seconds * 1000) - thread_guard.DISCORD_EPOCH_MS
    return str((ms << 22) | seq)


class ThreadGuardTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.policy = thread_guard.GuardPolicy(
            owner_user_id="1001",
            bot_user_id="2002",
            lookback_hours=72.0,
            grace_seconds=600,
            max_attempts=2,
            min_gap_seconds=600,
            ignore_broadcast_patterns=thread_guard.compile_patterns(
                [r"^\*\*Daily Digest\*\*", r"^Scheduled health summary:"]
            ),
        )

    def _msg(self, age_sec: float, author_id: str, content: str, *, bot: bool = False, msg_type: int = 0, seq: int = 0):
        return {
            "id": _make_snowflake(self.now - age_sec, seq=seq),
            "type": msg_type,
            "author": {"id": author_id, "bot": bot},
            "content": content,
        }

    def test_scheduled_cron_broadcast_does_not_mask_unanswered_owner_message(self):
        msgs = [
            self._msg(3600, "1001", "Please update the release checklist.", seq=1),
            self._msg(1800, "2002", "**Daily Digest**\nAll checks green.", bot=True, seq=2),
        ]
        unanswered = thread_guard.unanswered_in_window(msgs, self.policy, now=self.now)
        self.assertEqual(len(unanswered), 1)
        self.assertIn("release checklist", unanswered[0]["content"])

    def test_rate_limit_error_stub_does_not_count_as_substantive_reply(self):
        msgs = [
            self._msg(7200, "1001", "First question", seq=1),
            self._msg(7000, "2002", "Rate limit reached; retry later.", bot=True, seq=2),
            self._msg(3600, "1001", "Second follow-up", seq=3),
        ]
        unanswered = thread_guard.unanswered_in_window(msgs, self.policy, now=self.now)
        self.assertEqual(len(unanswered), 2)
        self.assertEqual(unanswered[0]["content"], "First question")
        self.assertEqual(unanswered[1]["content"], "Second follow-up")

    def test_substantive_bot_reply_clears_earlier_owner_messages(self):
        msgs = [
            self._msg(7200, "1001", "Old question", seq=1),
            self._msg(7000, "2002", "Done, updated the tests and verified passing.", bot=True, seq=2),
        ]
        unanswered = thread_guard.unanswered_in_window(msgs, self.policy, now=self.now)
        self.assertEqual(unanswered, [])

    def test_mid_flight_messages_catches_owner_reply_during_worker_run(self):
        m1 = self._msg(120, "1001", "Start the audit", seq=1)
        m2 = self._msg(30, "1001", "Also check the webhook config", seq=2)
        caught = thread_guard.mid_flight_messages(
            [m1, m2], owner_user_id="1001", after_message_id=m1["id"]
        )
        self.assertEqual(len(caught), 1)
        self.assertEqual(caught[0]["id"], m2["id"])

    def test_registered_thread_ids_includes_archived_and_working_threads(self):
        with TemporaryDirectory() as tmp:
            reg = Path(tmp) / "_registry.json"
            reg.write_text(
                json.dumps(
                    {
                        "conversations": [
                            {"id": "a", "status": "active", "discord_thread_id": "111"},
                            {"id": "b", "status": "archived", "discord_thread_id": "222"},
                            {"id": "c", "status": "working", "discord_thread_id": "333"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(thread_guard.registered_thread_ids(reg), ["111", "222", "333"])

    def test_sweep_enforces_grace_window_and_attempt_cap(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "guard.json"
            msgs = [self._msg(1200, "1001", "Unanswered task", seq=1)]
            first = thread_guard.sweep_threads(
                ["900"], lambda _tid: msgs, self.policy, state_path=state, now=self.now
            )
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0]["attempt"], 1)

            # Immediately running again respects min_gap_seconds
            too_soon = thread_guard.sweep_threads(
                ["900"], lambda _tid: msgs, self.policy, state_path=state, now=self.now + 60
            )
            self.assertEqual(too_soon, [])

            # After min_gap_seconds, attempt 2 fires; attempt 3 is capped
            second = thread_guard.sweep_threads(
                ["900"], lambda _tid: msgs, self.policy, state_path=state, now=self.now + 700
            )
            self.assertEqual(len(second), 1)
            self.assertEqual(second[0]["attempt"], 2)
            capped = thread_guard.sweep_threads(
                ["900"], lambda _tid: msgs, self.policy, state_path=state, now=self.now + 2000
            )
            self.assertEqual(capped, [])


if __name__ == "__main__":
    unittest.main()
