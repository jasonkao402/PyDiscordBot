"""Screenshots of every dashboard page at four window widths, plus a check for layout overflow and JavaScript errors.

    .venv/bin/python -m scripts.page_shots                               # starts scripts.webui_dev, stops it afterwards
    .venv/bin/python -m scripts.page_shots --url http://localhost:8071   # a dashboard that is already running
    .venv/bin/python -m scripts.page_shots --out /tmp/shots              # default: a new folder in the temp dir

Exit code: 0 = no problems, 1 = a page is wider than the window or has errors, 2 = the check could not run (no
browser, nothing answers at the URL, webui_dev did not start). Needs the headless browser of the dev container
(.devcontainer/Dockerfile); the playwright package is imported only when a browser is needed.

The started webui_dev plays one synthetic turn and then stays idle, so two runs show the same thing. To check the
Turns page with more turns, or with replies waiting for moderation, start webui_dev yourself and pass --url.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import signal
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Generator

VIEWS = ("turns", "memory", "feeds", "milestones")  # the hash routes in webui/static/js/main.js
WIDTHS = (1280, 768, 420, 320)
HEIGHT = 900
LOAD_TIMEOUT_MS = 30_000
SETTLE_MS = 200  # after a resize
START_TIMEOUT_S = 60
STOP_TIMEOUT_S = 10
DEV_SERVER = "scripts.webui_dev"
REPO_ROOT = Path(__file__).resolve().parent.parent

NO_PACKAGE = "沒有安裝 playwright 套件：請在 VS Code 執行「Rebuild Container」後再試。"
NO_BROWSER = "找不到無頭瀏覽器，或和 playwright 套件的版本不合：請在 VS Code 執行「Rebuild Container」後再試。"
NO_LIBRARIES = "缺少無頭瀏覽器需要的系統函式庫：請在 VS Code 執行「Rebuild Container」後再試。"

# How far the page can be scrolled sideways, and the innermost elements that reach past the window. Text can stick out
# of its element, so text nodes are measured too. An ancestor that clips or scrolls (`overflow-x`) hides the rest.
MEASURE_JS = """() => {
    const width = document.documentElement.clientWidth;
    const over = document.documentElement.scrollWidth - width;
    if (over <= 0) return { over: 0, elements: [] };
    const rightOf = (node) => {
        const range = document.createRange();
        range.selectNodeContents(node);
        return range.getBoundingClientRect().right;
    };
    const found = [];
    for (const el of document.body.querySelectorAll('*')) {
        const box = el.getBoundingClientRect();
        if (!box.width || !box.height || getComputedStyle(el).position === 'fixed') continue;
        const texts = [...el.childNodes].filter((n) => n.nodeType === Node.TEXT_NODE && n.data.trim());
        let right = Math.max(box.right, ...texts.map(rightOf));
        for (let up = el; up !== document.body; up = up.parentElement) {
            if (getComputedStyle(up).overflowX !== 'visible') right = Math.min(right, up.getBoundingClientRect().right);
        }
        right += window.scrollX;
        if (right > width + 0.5) found.push({ el, right });
    }
    const inner = found.filter((a) => !found.some((b) => a !== b && a.el.contains(b.el) && b.right >= a.right - 0.5));
    inner.sort((a, b) => b.right - a.right);
    return { over, elements: inner.slice(0, 3).map(({ el, right }) => ({
        name: el.tagName.toLowerCase() + (el.id ? `#${el.id}` : '') + [...el.classList].map((c) => `.${c}`).join(''),
        text: el.textContent.trim().replace(/\\s+/g, ' ').slice(0, 40),
        over: Math.round(right - width),
    })) };
}"""


class CheckError(Exception):
    """The check could not run at all. The message is for the user, in one line."""


def base_url(value: str) -> str:
    """The dashboard address without a #view or a trailing slash; `localhost:8071` works too."""
    url = value if "://" in value else f"http://{value}"
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        msg = f"不是網址：{value}"
        raise argparse.ArgumentTypeError(msg)
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def first_line(text: object) -> str:
    return next((line.strip() for line in str(text).splitlines() if line.strip()), "（沒有說明）")


def explain_launch_error(message: str) -> str:
    """One line for a browser that doesn't start; Playwright's own message is a page of text about apt and sudo."""
    if "Executable doesn't exist" in message:
        return NO_BROWSER
    if "missing dependencies" in message or "error while loading shared libraries" in message:
        return NO_LIBRARIES
    return f"無頭瀏覽器開不起來：{first_line(message)}"


def console_error(text: str, source: str) -> str:
    """Chrome doesn't say which request failed in the text itself, only in the message's location."""
    return f"{first_line(text)}（{source}）" if text.startswith("Failed to load resource") else first_line(text)


def explain_load_error(message: str) -> str:
    """`Page.goto: net::ERR_CONNECTION_REFUSED at http://…` -> the part between."""
    return first_line(message).removeprefix("Page.goto: ").split(" at http")[0]


def overflow_line(view: str, width: int, measured: dict[str, Any]) -> str:
    where = "、".join(f"{e['name']}「{e['text']}」（{e['over']}px）" for e in measured["elements"])
    return f"#{view} 寬 {width}：超出 {measured['over']}px，{where or '找不到是哪個元素'}"


# ---------------------------------------------------------------- the dev server

def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def stop(process: subprocess.Popen) -> None:
    """SIGTERM first: webui_dev then deletes its temp database."""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def has_finished_turn(url: str) -> bool:
    """True once the synthetic data is in place and the first turn is over: from then on the pages stay the same."""
    try:
        with urllib.request.urlopen(f"{url}/api/traces", timeout=5) as response:  # ruff: ignore[suspicious-url-open-usage]
            return bool(json.load(response)["traces"])
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        return False  # not listening yet, or 503 while it starts


@contextlib.contextmanager
def dev_server() -> Generator[str]:
    """webui_dev on a free port, in its own process. Yields its address."""
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    command = [sys.executable, "-m", DEV_SERVER, "--host", "127.0.0.1", "--port", str(port),
               "--every", "86400", "--window", "0"]  # one turn, not held for moderation
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as log:
        process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true]
            command, cwd=REPO_ROOT, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + START_TIMEOUT_S
            while not has_finished_turn(url):
                if process.poll() is not None or time.monotonic() > deadline:
                    log.seek(0)
                    lines = log.read().strip().splitlines() or ["（沒有輸出）"]
                    msg = f"{DEV_SERVER} 沒有啟動成功：{lines[-1]}"
                    raise CheckError(msg)
                time.sleep(0.2)
            yield url
        finally:
            stop(process)


# ---------------------------------------------------------------- the browser

@contextlib.contextmanager
def headless_browser() -> Generator[Any]:
    try:
        from playwright.sync_api import Error, sync_playwright  # ruff: ignore[import-outside-top-level]
    except ImportError as exc:
        raise CheckError(NO_PACKAGE) from exc
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Error as exc:
            raise CheckError(explain_launch_error(exc.message)) from exc
        try:
            yield browser
        finally:
            browser.close()


def shoot_view(browser: Any, url: str, view: str, out: Path) -> list[str]:
    """Load one view, save a screenshot per width and return the problems found."""
    from playwright.sync_api import Error  # ruff: ignore[import-outside-top-level]

    errors: list[str] = []
    problems: list[str] = []
    address = f"{url}/#{view}"
    page = browser.new_page(viewport={"width": WIDTHS[0], "height": HEIGHT})
    try:
        page.on("pageerror", lambda error: errors.append(first_line(error)))
        page.on("console", lambda message: errors.append(console_error(message.text, message.location["url"]))
                if message.type == "error" else None)
        try:
            response = page.goto(address, wait_until="networkidle", timeout=LOAD_TIMEOUT_MS)
        except Error as exc:
            msg = f"載入不了 {address}：{explain_load_error(exc.message)}"
            raise CheckError(msg) from exc  # every view is the same document, so the others can't load either
        if response is not None and not response.ok:
            msg = f"載入不了 {address}：HTTP {response.status}"
            raise CheckError(msg)
        if not page.locator(f"#{view}").is_visible():
            problems.append(f"#{view}：頁面打開了，但沒有顯示這個分頁")
        for width in WIDTHS:
            page.set_viewport_size({"width": width, "height": HEIGHT})
            page.wait_for_timeout(SETTLE_MS)
            page.screenshot(path=out / f"{view}-{width}.png")
            measured = page.evaluate(MEASURE_JS)
            if measured["over"]:
                problems.append(overflow_line(view, width, measured))
    finally:
        page.close()
    return problems + [f"#{view} JavaScript 錯誤：{error}" for error in dict.fromkeys(errors)]


def run(url: str | None, out: Path | None) -> int:
    with headless_browser() as browser, contextlib.nullcontext(url) if url else dev_server() as address:
        folder = (out or Path(tempfile.mkdtemp(prefix="page_shots_"))).resolve()
        folder.mkdir(parents=True, exist_ok=True)
        print(f"檢查 {address}")
        problems = [problem for view in VIEWS for problem in shoot_view(browser, address, view, folder)]
    print(f"截圖在 {folder}")
    if not problems:
        print("沒有發現問題。")
        return 0
    print(f"發現 {len(problems)} 個問題：")
    for problem in problems:
        print(f"- {problem}")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", type=base_url, help="a running dashboard (default: start scripts.webui_dev)")
    parser.add_argument("--out", type=Path, help="folder for the screenshots (default: a new one in the temp dir)")
    args = parser.parse_args(argv)
    try:
        return run(args.url, args.out)
    except CheckError as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # `kill` / a timeout: still stop the server and the browser
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
