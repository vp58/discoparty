import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from codex_discord_bridge import cloud_speed, quick_lookup


class QuickLookupAndCloudSpeedTests(unittest.TestCase):
    def test_candidates_and_grounded_span_validation(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            notes = workspace / "docs"
            notes.mkdir()
            note = notes / "release-guide.md"
            note.write_text(
                "---\ntitle: Release Guide\n---\n\n"
                "The production deployment window opens every Tuesday morning at nine.\n"
                "Never leak api_key=secretvalue12345678901234567890.\n",
                encoding="utf-8",
            )
            groups = [[{"file": "qmd://docs/release-guide.md", "score": 0.9}]]
            words = set(quick_lookup.terms("When does the production deployment window open?"))
            rows = quick_lookup.candidates(workspace, words, ("docs",), groups)
            self.assertEqual(len(rows), 1)
            self.assertIn("Tuesday morning", rows[0][1])

            ans = quick_lookup.grounded(
                rows, {"source": 0, "answer": "every Tuesday morning at nine"}
            )
            self.assertEqual(ans, "every Tuesday morning at nine.")

            # Ungrounded hallucination must be rejected.
            self.assertIsNone(
                quick_lookup.grounded(rows, {"source": 0, "answer": "every Friday evening"})
            )
            # Path traversal and absolute collections must be rejected.
            self.assertEqual(
                quick_lookup.candidates(workspace, words, ("/etc", "../outside", ".hidden"), groups * 3),
                [],
            )

    def test_select_answer_memoizes_offsets_only_on_exact_match(self):
        quick_lookup._selections.clear()
        calls = 0

        async def fake_reader(codex_bin, question, rows):
            nonlocal calls
            calls += 1
            return {"source": 0, "answer": "every Tuesday morning"}

        async def run():
            rows = [("docs/release.md:5", "Deployment opens every Tuesday morning.")]
            first = await quick_lookup.select_answer(
                Path("/tmp/ws"),
                "When does deployment open?",
                Path("codex"),
                rows,
                reader_fn=fake_reader,
            )
            second = await quick_lookup.select_answer(
                Path("/tmp/ws"),
                "When does deployment open?",
                Path("codex"),
                rows,
                reader_fn=fake_reader,
            )
            return first, second

        first, second = asyncio.run(run())
        self.assertEqual(first, "every Tuesday morning.")
        self.assertEqual(second, "every Tuesday morning.")
        self.assertEqual(calls, 1)

    def test_cloud_speed_hits_caches_paths_by_index_generation(self):
        cloud_speed._cache.clear()
        calls = 0

        async def fake_search(collection, query):
            nonlocal calls
            calls += 1
            return [{"file": f"qmd://{collection}/guide.md", "score": 1.0}]

        with TemporaryDirectory() as tmp:
            idx = Path(tmp) / "index.sqlite"
            idx.write_bytes(b"v1")

            async def run():
                a = await cloud_speed.hits(
                    Path(tmp),
                    "deployment guide",
                    collections=("docs",),
                    search_fn=fake_search,
                    index_path=idx,
                )
                b = await cloud_speed.hits(
                    Path(tmp),
                    "deployment guide",
                    collections=("docs",),
                    search_fn=fake_search,
                    index_path=idx,
                )
                return a, b

            a, b = asyncio.run(run())
            self.assertEqual(a, b)
            self.assertEqual(calls, 1)


if __name__ == "__main__":
    unittest.main()
