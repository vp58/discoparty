import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from codex_discord_bridge import codex_auth, discord_io, main as bridge_main
from codex_discord_bridge.appserver import QuickCodexAppServer
from codex_discord_bridge.codex_policy import (
    MODEL_ID,
    QUICK_REASONING_EFFORT,
    QUICK_SERVICE_TIER,
)
from codex_discord_bridge.config import Config
from codex_discord_bridge.store import JobStore


class QuickChatAndSpeedTests(unittest.TestCase):
    def _cfg(self, tmp: Path) -> Config:
        return Config(
            guild_id="100",
            channel_id="200",
            owner_user_id="300",
            bot_user_id="400",
            application_id="500",
            channel_trust="public",
            working_directory=tmp,
            state_dir=tmp / "state",
            codex_home=tmp / "state/home/.codex",
            quick_channel_id="201",
            max_concurrent_workers=8,
        )

    def test_pins_file_loads_reviewed_0_179_0_contract(self):
        pins_path = Path(codex_auth.__file__).resolve().parent / "codex_pins.json"
        data = json.loads(pins_path.read_text(encoding="utf-8"))
        self.assertEqual(codex_auth.SUPPORTED_CODEX_VERSION, data["version"])
        self.assertEqual(codex_auth.SUPPORTED_CODEX_VERSION, "codex-cli 0.179.0")
        self.assertNotIn("currentTime/read", codex_auth.EXPECTED_SERVER_REQUEST_METHODS)

    def test_config_multi_root_lanes(self):
        with TemporaryDirectory() as tmp:
            cfg = self._cfg(Path(tmp))
            self.assertEqual(cfg.root_channel_ids(), ("200", "201"))
            self.assertEqual(cfg.lane_for_root("200"), "cloud")
            self.assertEqual(cfg.lane_for_root("201"), "quick")
            self.assertIsNone(cfg.lane_for_root("999"))
            self.assertEqual(cfg.root_channel_for_lane("quick"), "201")
            self.assertEqual(cfg.for_root("201").channel_id, "201")

    def test_quick_appserver_inherits_policy_with_priority_tier_and_low_effort(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = QuickCodexAppServer(Path("codex"), root / "work", workspace_dir=root)
            self.assertEqual(server.reasoning_effort, QUICK_REASONING_EFFORT)
            self.assertEqual(server.service_tier, QUICK_SERVICE_TIER)
            turn = server._turn_policy()
            self.assertEqual(turn["model"], MODEL_ID)
            self.assertEqual(turn["effort"], "low")
            self.assertEqual(turn["serviceTier"], "priority")

    def test_store_lane_isolation_and_pre_dispatch_requeue(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir(mode=0o700)
            store = JobStore(state / "jobs.sqlite3", policy_binding="p1")
            store.enqueue(event_id="10", guild_id="100", channel_id="200", author_id="300", content="cloud work")
            store.enqueue(event_id="11", guild_id="100", channel_id="201", author_id="300", content="quick work")
            store.set_lane("11", "quick")

            quick_job = store.claim("w-quick", lane="quick")
            self.assertIsNotNone(quick_job)
            self.assertEqual(quick_job[0], "11")
            # Requeue pre-dispatch returns it to queued cleanly
            self.assertTrue(store.requeue_pre_dispatch("11", "w-quick", quick_job[2]))
            status = store.job_status("11")
            self.assertEqual(status[0], "queued")

            cloud_job = store.claim("w-cloud", lane="cloud")
            self.assertIsNotNone(cloud_job)
            self.assertEqual(cloud_job[0], "10")

    def test_handle_quickchat_root_wakes_workers_and_sets_quick_lane(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._cfg(root)
            cfg.state_dir.mkdir(mode=0o700, parents=True)
            store = JobStore(cfg.state_dir / "jobs.sqlite3", policy_binding="p1")
            wake = asyncio.Event()

            async def fake_ack(token, config, event_id):
                return None

            async def fake_thread(token, config, event_id, content):
                return event_id

            data = {
                "id": "555",
                "guild_id": "100",
                "channel_id": "201",
                "author": {"id": "300", "bot": False},
                "content": "Quick status check",
                "type": 0,
            }

            async def run():
                with (
                    patch.object(discord_io, "acknowledge", side_effect=fake_ack),
                    patch.object(discord_io, "ensure_response_thread", side_effect=fake_thread),
                ):
                    return await discord_io.handle_message_data(
                        "tok", cfg, store, data, "400", "500", wake_event=wake
                    )

            inserted = asyncio.run(run())
            self.assertTrue(inserted)
            self.assertTrue(wake.is_set())
            self.assertEqual(store.lane_for("555"), "quick")
            self.assertEqual(store.lane_for("555"), store.lane_for(store.discord_thread_for("555")))

    def test_history_without_guild_id_verifies_channel_before_accepting(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._cfg(root)
            cfg.state_dir.mkdir(mode=0o700, parents=True)
            store = JobStore(cfg.state_dir / "jobs.sqlite3", policy_binding="p1")

            data = {
                "id": "777",
                "channel_id": "200",
                "author": {"id": "300", "bot": False},
                "content": "Recovered after reconnect",
                "type": 0,
            }

            async def run():
                with (
                    patch.object(discord_io, "acknowledge", return_value=None),
                    patch.object(discord_io, "ensure_response_thread", return_value="777"),
                ):
                    # Without verified_history_guild_id, guild-less event is rejected
                    rejected = await discord_io.handle_message_data(
                        "tok", cfg, store, data, "400", "500"
                    )
                    accepted = await discord_io.handle_message_data(
                        "tok", cfg, store, data, "400", "500", verified_history_guild_id="100"
                    )
                    return rejected, accepted

            rejected, accepted = asyncio.run(run())
            self.assertFalse(rejected)
            self.assertTrue(accepted)

    def test_send_result_converts_markdown_tables_for_mobile(self):
        with TemporaryDirectory() as tmp:
            cfg = self._cfg(Path(tmp))
            sent_bodies = []

            async def fake_request(token, method, path, body=None, max_attempts=4):
                sent_bodies.append(body["content"])
                return {"id": "9001"}

            raw = "| Item | State |\n| --- | --- |\n| Build | Green |"

            async def run():
                with patch.object(discord_io, "discord_request", side_effect=fake_request):
                    return await discord_io.send_result("tok", cfg, "ev1", raw, "200")

            msg_id = asyncio.run(run())
            self.assertEqual(msg_id, "9001")
            self.assertEqual(len(sent_bodies), 1)
            self.assertIn("- **Build**: Green", sent_bodies[0])
            self.assertNotIn("| ---", sent_bodies[0])


if __name__ == "__main__":
    unittest.main()
