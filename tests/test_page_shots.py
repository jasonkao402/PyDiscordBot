"""scripts/page_shots.py without a browser, and the Playwright version shared by the image and uv.lock.

    python -m unittest tests.test_page_shots
"""
from __future__ import annotations

import argparse
import contextlib
import io
import re
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from scripts import page_shots as ps

ROOT = Path(__file__).resolve().parent.parent
MISSING_LIBRARIES = """BrowserType.launch:
╔══════════════════════════════════════════════════════╗
║ Host system is missing dependencies to run browsers. ║
║ Please install them with the following command:      ║
║     sudo playwright install-deps                     ║
╚══════════════════════════════════════════════════════╝"""
MISSING_BROWSER = """BrowserType.launch: Executable doesn't exist at /ms-playwright/chromium_headless_shell-1/chrome-headless-shell
╔════════════════════════════════════════════════════════════╗
║ Looks like Playwright was just installed or updated.       ║
╚════════════════════════════════════════════════════════════╝"""


class TestPlaywrightVersion(unittest.TestCase):
    def test_image_and_lock_file_have_the_same_version(self) -> None:
        dockerfile = (ROOT / ".devcontainer/Dockerfile").read_text(encoding="utf-8")
        image = re.findall(r"^ARG PLAYWRIGHT_VERSION=(\S+)$", dockerfile, re.MULTILINE)
        lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
        locked = [package["version"] for package in lock["package"] if package["name"] == "playwright"]
        self.assertEqual(len(image), 1, "Dockerfile 要剛好有一行 ARG PLAYWRIGHT_VERSION=<版本>")
        self.assertEqual(
            image, locked,
            "Dockerfile 的 PLAYWRIGHT_VERSION 和 uv.lock 的 playwright 版本不同，瀏覽器會開不起來。兩邊要一起改："
            "改 pyproject.toml 的版本並執行 uv lock，Dockerfile 改成同一版，再 Rebuild Container。")


class TestCannotRun(unittest.TestCase):
    def run_main(self, *argv: str) -> tuple[int, str]:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = ps.main(list(argv))
        return code, stderr.getvalue()

    def test_missing_package_is_one_line_and_starts_nothing(self) -> None:
        with (mock.patch.dict(sys.modules, {"playwright": None, "playwright.sync_api": None}),
              mock.patch.object(ps, "dev_server") as dev_server):
            code, stderr = self.run_main()
        self.assertEqual((code, stderr), (2, ps.NO_PACKAGE + "\n"))
        dev_server.return_value.__enter__.assert_not_called()

    def test_launch_errors_become_one_line(self) -> None:
        self.assertEqual(ps.explain_launch_error(MISSING_BROWSER), ps.NO_BROWSER)
        self.assertEqual(ps.explain_launch_error(MISSING_LIBRARIES), ps.NO_LIBRARIES)
        self.assertEqual(
            ps.explain_launch_error("chrome-headless-shell: error while loading shared libraries: libnspr4.so"),
            ps.NO_LIBRARIES)
        self.assertEqual(ps.explain_launch_error("\nout of memory\nstack…"), "無頭瀏覽器開不起來：out of memory")
        for text in (ps.NO_PACKAGE, ps.NO_BROWSER, ps.NO_LIBRARIES):
            self.assertIn("Rebuild Container", text)
            self.assertNotIn("\n", text)

    def test_dev_server_that_fails_says_why(self) -> None:
        with (mock.patch.object(ps, "DEV_SERVER", "scripts.no_such_module"),
              self.assertRaisesRegex(ps.CheckError, "沒有啟動成功：.*No module named"), ps.dev_server()):
            self.fail("must not get here")


class TestHelpers(unittest.TestCase):
    def test_base_url(self) -> None:
        for value in ("http://localhost:8071", "localhost:8071", "http://localhost:8071/", "http://localhost:8071/#feeds"):
            self.assertEqual(ps.base_url(value), "http://localhost:8071")
        self.assertEqual(ps.base_url("https://host/dash/"), "https://host/dash")
        for value in ("file:///etc/hosts", "http://", ""):
            with self.assertRaises(argparse.ArgumentTypeError):
                ps.base_url(value)

    def test_load_error_drops_the_repeated_address(self) -> None:
        message = "Page.goto: net::ERR_CONNECTION_REFUSED at http://127.0.0.1:1/#turns\nCall log:\n  - navigating"
        self.assertEqual(ps.explain_load_error(message), "net::ERR_CONNECTION_REFUSED")

    def test_failed_request_names_its_address(self) -> None:
        text = "Failed to load resource: the server responded with a status of 500"
        self.assertEqual(ps.console_error(text, "http://h/api/x"), f"{text}（http://h/api/x）")
        self.assertEqual(ps.console_error("boom\n  at main.js", "http://h/main.js"), "boom")

    def test_overflow_line_names_page_width_and_element(self) -> None:
        measured = {"over": 9, "elements": [{"name": "span.pill", "text": "fake-jev-model", "over": 9}]}
        self.assertEqual(ps.overflow_line("feeds", 320, measured),
                         "#feeds 寬 320：超出 9px，span.pill「fake-jev-model」（9px）")
        self.assertIn("找不到是哪個元素", ps.overflow_line("feeds", 320, {"over": 9, "elements": []}))

    def test_every_view_is_a_route_of_the_dashboard(self) -> None:
        main_js = (ROOT / "webui/static/js/main.js").read_text(encoding="utf-8")
        routes = re.search(r"const VIEWS = new Set\(\[(.*?)\]\)", main_js)
        self.assertIsNotNone(routes)
        self.assertEqual(re.findall(r"'(\w+)'", routes.group(1)), list(ps.VIEWS))

    def test_stop_ends_the_process(self) -> None:
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        ps.stop(process)
        self.assertIsNotNone(process.poll())
        ps.stop(process)  # already gone: nothing to do


if __name__ == "__main__":
    unittest.main()
