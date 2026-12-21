import unittest

from codex_discord_bridge.mobile import STYLE, mobile_lists


class MobileFormatterTests(unittest.TestCase):
    def test_two_column_markdown_table_converts_to_bullet_list(self):
        raw = (
            "Summary:\n"
            "| Field | Value |\n"
            "| --- | --- |\n"
            "| Status | Ready |\n"
            "| Owner | |\n"
        )
        formatted = mobile_lists(raw)
        self.assertIn("**Field / Value**", formatted)
        self.assertIn("- **Status**: Ready", formatted)
        self.assertIn("- **Owner**: -", formatted)
        self.assertNotIn("\u2014", formatted)

    def test_multi_column_table_converts_to_grouped_cards(self):
        raw = (
            "| Service | Lane | Status |\n"
            "| :--- | :---: | ---: |\n"
            "| Codex | cloud | ok |\n"
            "| Codex | quick | ok |\n"
        )
        formatted = mobile_lists(raw)
        self.assertIn("**Service: Codex**", formatted)
        self.assertIn("- Lane: cloud", formatted)
        self.assertIn("- Lane: quick", formatted)
        self.assertNotIn("| ---", formatted)

    def test_fenced_code_block_table_is_preserved_verbatim(self):
        raw = "```md\n| A | B |\n| --- | --- |\n| 1 | 2 |\n```"
        self.assertEqual(mobile_lists(raw), raw)

    def test_inline_code_pipes_are_not_split(self):
        raw = "| Command | Output |\n| --- | --- |\n| `a | b` | ok |"
        formatted = mobile_lists(raw)
        self.assertIn("- **`a | b`**: ok", formatted)

    def test_style_prompt_has_no_em_dash(self):
        self.assertNotIn("\u2014", STYLE)
        self.assertIn("No Markdown tables", STYLE)


if __name__ == "__main__":
    unittest.main()
