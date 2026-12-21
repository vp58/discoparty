import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "conversations"))
import dispatch_headless  # noqa: E402


class DispatchHeadlessTests(unittest.TestCase):
    def test_build_failover_wrapper_strips_api_keys_and_walks_profiles(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrapper = dispatch_headless.build_failover_wrapper(
                profiles=["/tmp/p1", "default"],
                prompt_file=root / "prompt.txt",
                model="opus",
                router_script=root / "router.py",
                job_name="thread-123",
                log_file=root / "run.log",
            )
            self.assertIn("unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN OPENAI_API_KEY", wrapper)
            self.assertIn("claude -p - --model \"$MODEL\" < \"$PROMPT_FILE\"", wrapper)
            self.assertIn("umask 077", wrapper)
            self.assertIn("/tmp/p1", wrapper)
            self.assertIn("default", wrapper)
            self.assertIn("exit 75", wrapper)

    def test_launch_worker_rejects_path_traversal_thread_id(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                dispatch_headless.launch_worker(
                    thread_id="../escape",
                    prompt_text="test",
                    workers_dir=root / "workers",
                    log_dir=root / "logs",
                    dry_run=True,
                )

    def test_replace_protection_preserves_older_worker_unless_forced(self):
        with TemporaryDirectory() as tmp:
            workers_dir = Path(tmp) / "workers"
            workers_dir.mkdir()
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
            )
            try:
                rec_path = workers_dir / f"{proc.pid}.json"
                rec_path.write_text(
                    json.dumps(
                        {
                            "pid": proc.pid,
                            "pgid": proc.pid,
                            "thread_id": "555",
                            "started_at": time.time() - 600,  # 10 min old (> 5 min protect)
                            "prompt_marker": "",
                        }
                    ),
                    encoding="utf-8",
                )
                res = dispatch_headless.stop_thread_workers(
                    "555", workers_dir=workers_dir, force=False, protect_minutes=5.0
                )
                self.assertEqual(res["protected"], [proc.pid])
                self.assertEqual(res["stopped"], [])

                forced = dispatch_headless.stop_thread_workers(
                    "555", workers_dir=workers_dir, force=True, protect_minutes=5.0
                )
                self.assertEqual(forced["stopped"], [proc.pid])
                self.assertFalse(rec_path.exists())
            finally:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass

    def test_launch_worker_dry_run_produces_executable_wrapper(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = dispatch_headless.launch_worker(
                thread_id="123456789012345678",
                prompt_text="Investigate failing test",
                workers_dir=root / "workers",
                log_dir=root / "logs",
                router_script=root / "missing-router.py",
                dry_run=True,
            )
            self.assertTrue(result["dry_run"])
            self.assertEqual(result["profiles"], ["default"])
            wrapper = Path(result["wrapper"])
            self.assertTrue(wrapper.is_file())
            self.assertEqual(wrapper.stat().st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()
