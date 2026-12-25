"""scripts/check_config.py: key-tree diff between config.toml and the example, never showing values.

    python -m unittest tests.test_check_config
"""
from __future__ import annotations

import contextlib
import io
import tempfile
import tomllib
import unittest
from pathlib import Path

from scripts import check_config as cc

EXAMPLE = '''
[discord_bot]
token = "EXAMPLE_TOKEN"
preload = ["llm_chat"]

[memory]
page_chars = 1500
shared_events_per_user = 5

[mailbox]
reactive_debounce_seconds = 2
passive_delay_seconds = 180

[rss]
enabled = false
# [[rss.feed]]
# name = "GNN"
# url = "https://example.com/rss.xml"

[prompt_template]
# dream = """..."""

[usage.daily_limits]
# "some-model" = 200

[milestones]
ingest_channel_id = -1
[milestones.webhooks]
# "123456789012345678" = "desktop"

[api_token.deepseek]
model = "m"
url = "https://api.deepseek.com"
keys = ["EXAMPLE"]

[api_token.openrouter]
model = "m"
url = "https://openrouter.ai/api/v1"
keys = ["EXAMPLE"]
parallel_tool_calls = true

[api_token.openrouter.extra_body]
reasoning = { enabled = false }
'''

CONFIG = '''
[discord_bot]
token = "sk-REAL-SECRET-123"
preload = "llm_chat"
directory = "./cog"

[memory]
page_chars = 1500

[rss]
enabled = true

[[rss.feed]]
name = "BBC"
url = "https://feeds.bbci.co.uk/news/rss.xml"

[prompt_template]
dream = """custom"""

[usage.daily_limits]
"gemini-4-hydrogen" = 200

[milestones]
ingest_channel_id = 42
[milestones.webhooks]
"987654321098765432" = "secret-machine"

[api_token.ggchan]
model = "secret-model-name"
url = "https://proxy.example"
keys = ["sk-ANOTHER-SECRET"]
billing = "request"

[api_token.ggchan.extra_body]
provider = { order = ["x"] }
'''


class TestCheckConfig(unittest.TestCase):
    def setUp(self):
        self.report = cc.compare(tomllib.loads(CONFIG), tomllib.loads(EXAMPLE), EXAMPLE)

    def test_missing_keys_and_whole_tables(self):
        self.assertEqual(self.report.missing, [("memory.shared_events_per_user", "number", 0),
                                               ("mailbox", "table", 2)])  # its keys are not listed one by one

    def test_type_difference(self):
        self.assertEqual(self.report.type_diffs, [("discord_bot.preload", "string", "array")])

    def test_extras_split_into_documented_and_stale(self):
        self.assertEqual(self.report.extra, [
            ("discord_bot.directory", "string", False),  # renamed to cog_directory: worth a look
            ("rss.feed", "array of tables", True),  # commented out in the example: fine
            ("prompt_template.dream", "string", True),
            ("api_token.*.billing", "string", False),  # no example provider has it
        ])
        self.assertEqual(self.report.problems(strict=False), 3)
        self.assertEqual(self.report.problems(strict=True), 5)

    def test_providers_by_shape_and_freeform_tables_ignored(self):
        paths = [p for p, *_ in self.report.missing + self.report.extra]
        self.assertNotIn("api_token.*.parallel_tool_calls", paths)  # optional: never "missing"
        self.assertFalse([p for p in paths if "extra_body" in p or "daily_limits" in p or "milestones" in p])

    def test_output_never_contains_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, example = Path(tmp, "config.toml"), Path(tmp, "example.toml")
            config.write_text(CONFIG, encoding="utf-8")
            example.write_text(EXAMPLE, encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cc.main(["--config", str(config), "--example", str(example)])
        text = out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("mailbox  (whole table, 2 keys)", text)
        for secret in ("sk-REAL-SECRET-123", "sk-ANOTHER-SECRET", "secret-model-name", "proxy.example", "custom",
                       "987654321098765432", "secret-machine"):
            self.assertNotIn(secret, text)

    def test_same_tree_passes_and_bad_toml_is_reported_without_values(self):
        same = cc.compare(tomllib.loads(EXAMPLE), tomllib.loads(EXAMPLE), EXAMPLE)
        self.assertEqual(same.problems(strict=True), 0)
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp, "bad.toml")
            bad.write_text('token = "sk-LEAK\n', encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(cc.main(["--config", str(bad), "--example", str(bad)]), 2)
        self.assertNotIn("sk-LEAK", err.getvalue())


if __name__ == "__main__":
    unittest.main()
