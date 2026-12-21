import importlib.util
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
APPROVAL_DIR = REPO_ROOT / "approval"
if str(APPROVAL_DIR) not in sys.path:
    sys.path.insert(0, str(APPROVAL_DIR))

import create_thread  # noqa: E402
import send_message  # noqa: E402


class DiscordErgonomicsTests(unittest.TestCase):
    def test_add_thread_member_puts_owner_into_thread_members(self):
        calls = []

        def fake_json_request(method, path, token, payload=None, **kwargs):
            calls.append((method, path, payload))
            return {}

        with patch.object(create_thread, "json_request", side_effect=fake_json_request):
            ok = create_thread.add_thread_member(
                "tok", "123456789012345678", "987654321098765432"
            )
        self.assertTrue(ok)
        self.assertEqual(
            calls,
            [("PUT", "/channels/123456789012345678/thread-members/987654321098765432", None)],
        )

    def test_send_message_inlines_lone_text_file_as_body(self):
        with TemporaryDirectory() as tmp:
            txt = Path(tmp) / "summary.txt"
            txt.write_text("First line\nSecond line", encoding="utf-8")
            body, remaining, allow_chunking = send_message.resolve_body_from_args(
                files=[str(txt)]
            )
            self.assertEqual(body, "First line\nSecond line")
            self.assertEqual(remaining, [])
            self.assertTrue(allow_chunking)

    def test_send_message_file_flag_and_literal_newlines(self):
        with TemporaryDirectory() as tmp:
            md = Path(tmp) / "reply.md"
            md.write_text("Long body text", encoding="utf-8")
            body, remaining, allow_chunking = send_message.resolve_body_from_args(
                message_file=str(md)
            )
            self.assertEqual(body, "Long body text")
            self.assertEqual(remaining, [])
            self.assertTrue(allow_chunking)

        self.assertEqual(
            send_message.normalize_literal_newlines("Line A\\nLine B"),
            "Line A\nLine B",
        )
        self.assertEqual(
            send_message.normalize_literal_newlines("Already\nhas\\nliteral"),
            "Already\nhas\\nliteral",
        )

    def test_split_message_chunks_preserves_code_fences(self):
        long_code = "```python\n" + "\n".join(f"x_{i} = {i}" for i in range(400)) + "\n```"
        chunks = send_message.split_message_chunks(long_code, limit=500)
        self.assertGreater(len(chunks), 2)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 520)
            self.assertEqual(chunk.count("```") % 2, 0)


if __name__ == "__main__":
    unittest.main()
