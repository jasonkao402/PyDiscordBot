"""Acceptance results: read the conditions of a task card, store the owner's verdicts, tick what the owner passed.

Ticking is plain text editing: the condition is found by its full text, and only the character between its brackets
changes. Only「使用者驗收」can be ticked. `roundtable handoff` refuses a card with ticks before the first review, so
until then a pass is only stored, and applied later when the owner presses「套用」.

A condition may be followed on the next line by `<!-- qa: scenario-id -->`, which attaches a scenario shortcut
without changing the condition text read by `roundtable`.

Verdicts go to `qa.json` in the task's folder (git-ignored like the rest of it), for the agent to read.
"""
from __future__ import annotations

import json
import os
import re
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from persona_db.helper_func import TWTZ

TASK_ID = re.compile(r"T\d{3,}")
HEADING = re.compile(r"(#{1,6})\s+(.*?)\s*")
CHECKBOX = re.compile(r"\s*[-*+]\s+\[([ xX])\]\s*(.*?)\s*")
QA_TAG = re.compile(r"\s*<!--\s*qa:\s*([^\s>]+?)\s*-->\s*")
USER, AGENT = "user", "agent"
PASS, FAIL = "pass", "fail"
RESULTS = "qa.json"
NOTE_CAP = 5000


class CardError(Exception):
    """Shown to the owner as it is. `conflict`: the card is not what the page showed, so the page should reload it."""

    def __init__(self, message: str, *, conflict: bool = False) -> None:
        super().__init__(message)
        self.conflict = conflict


@dataclass
class Condition:
    kind: str  # USER | AGENT
    text: str
    ticked: bool
    line: int
    column: int  # of the character between the brackets
    scenario: str | None = None


def git(folder: Path, *args: str) -> str:
    """Run git in `folder`; raise CardError on non-zero exit instead of silently returning empty text."""
    try:
        done = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
            ["git", "-C", str(folder), *args],  # ruff: ignore[start-process-with-partial-path]
            capture_output=True, text=True, check=False,
        )
    except OSError as e:
        msg = f"無法執行 git {' '.join(args)}：{e}"
        raise CardError(msg) from e
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()
        msg = f"git {' '.join(args)} 失敗（結束碼 {done.returncode}）：{detail}"
        raise CardError(msg)
    return done.stdout.strip()


def task_home(checkout: Path) -> Path:
    """ai/ of the main checkout, also when the console runs from a worktree."""
    common = git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).parent / "ai"


def parse(lines: list[str]) -> list[Condition]:
    found: list[Condition] = []
    inside, kind, comment = False, AGENT, False
    for number, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        if not comment and found and found[-1].line == number - 1 and (tag := QA_TAG.fullmatch(stripped)):
            found[-1].scenario = tag.group(1)
            continue
        if comment or line.lstrip().startswith("<!--"):
            comment = "-->" not in line
            continue
        if heading := HEADING.fullmatch(stripped):
            level, title = len(heading[1]), heading[2]
            if level <= 2:
                inside, kind = title.startswith("驗收條件"), AGENT
            elif level == 3:
                kind = USER if title.startswith("使用者驗收") else AGENT
            continue
        if inside and (box := CHECKBOX.fullmatch(stripped)) and box[2]:
            found.append(Condition(kind, box[2], box[1] != " ", number, box.start(1)))
    return found


class Cards:
    def __init__(self, home: Path, checkout: Path) -> None:
        self.home, self.checkout = home, checkout

    def folder(self, task: str) -> Path:
        if not TASK_ID.fullmatch(task):
            msg = "任務編號要像 T007。"
            raise CardError(msg)
        found = [p for p in self.home.glob(f"{task}_*") if (p / "task.md").is_file()]
        if len(found) != 1:
            msg = f"找不到任務 {task}。"
            raise CardError(msg)
        return found[0]

    def list(self) -> list[dict]:
        folders = sorted(p for p in self.home.glob("T*_*") if (p / "task.md").is_file())
        return [{"id": p.name.split("_", 1)[0], "name": p.name.split("_", 1)[1]} for p in folders
                if TASK_ID.fullmatch(p.name.split("_", 1)[0])]

    @staticmethod
    def _lines(folder: Path) -> list[str]:
        return (folder / "task.md").read_bytes().decode("utf-8").splitlines(keepends=True)

    @staticmethod
    def _results(folder: Path) -> dict[str, dict]:
        path = folder / RESULTS
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("results"), dict):
                msg = "缺少 results 物件"
                raise TypeError(msg)
            return data["results"]
        except (OSError, ValueError, KeyError, TypeError) as e:
            msg = f"{path} 讀不出來，先不要寫入，以免蓋掉之前的結果：{e}"
            raise CardError(msg) from e

    @staticmethod
    def reviewed(folder: Path) -> bool:
        """A reviewer has handed in a report (roundtable keeps the sealed text in state.json).

        Missing `state.json` means not reviewed yet; a damaged `state.json` raises CardError instead of silently
        returning False.
        """
        path = folder / "state.json"
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            msg = f"{path} 損壞，無法判斷審查狀態：{e}"
            raise CardError(msg) from e
        rounds = data.get("rounds") if isinstance(data, dict) else None
        if not isinstance(rounds, list) or not all(isinstance(r, dict) for r in rounds):
            msg = f"{path} 損壞，無法判斷審查狀態：rounds 格式不正確"
            raise CardError(msg)
        return any(r.get("review") for r in rounds)

    def commit(self) -> dict:
        return {
            "commit": git(self.checkout, "rev-parse", "HEAD"),
            "branch": git(self.checkout, "branch", "--show-current"),
            "uncommitted": bool(git(self.checkout, "status", "--porcelain")),
        }

    def show(self, task: str) -> dict:
        folder = self.folder(task)
        results, head = self._results(folder), self.commit()["commit"]
        is_reviewed = self.reviewed(folder)
        conditions = []
        for c in parse(self._lines(folder)):
            stored = results.get(c.text) if c.kind == USER else None
            conditions.append({
                "kind": c.kind, "text": c.text, "ticked": c.ticked, "scenario": c.scenario,
                "result": stored and {**{k: stored.get(k) for k in ("verdict", "note", "at", "commit")},
                                      "waiting": stored.get("verdict") == PASS and not c.ticked,
                                      "older_code": stored.get("commit") != head},
            })
        return {"id": task, "name": folder.name, "path": str(folder), "reviewed": is_reviewed,
                "conditions": conditions}

    def record(self, task: str, condition: str, verdict: str, note: str, evidence: dict[str, Any]) -> dict:
        if verdict not in {PASS, FAIL}:
            msg = "結果只能是過或不過。"
            raise CardError(msg)
        if len(note) > NOTE_CAP:
            msg = f"備註最多 {NOTE_CAP} 字，現在是 {len(note)} 字。"
            raise CardError(msg)
        folder = self.folder(task)
        self._find(folder, condition)
        results = self._results(folder)
        is_reviewed = self.reviewed(folder)
        results[condition] = {"verdict": verdict, "note": note, "at": datetime.now(TWTZ).isoformat(timespec="seconds"),
                              **self.commit(), **(evidence if verdict == FAIL else {"scenario": evidence.get("scenario")})}
        self._replace(folder / RESULTS, json.dumps({"results": results}, ensure_ascii=False, indent=1) + "\n")
        if verdict == FAIL or is_reviewed:
            self._tick(folder, condition, ticked=verdict == PASS)
        return self.show(task)

    def apply(self, task: str, condition: str) -> dict:
        """The owner's「套用」: tick a pass that was stored before the first review."""
        folder = self.folder(task)
        if not self.reviewed(folder):
            msg = "還沒有審查過，先不能打勾（roundtable handoff 會擋）。"
            raise CardError(msg)
        if self._results(folder).get(condition, {}).get("verdict") != PASS:
            msg = "這一條還沒有按過「過」。"
            raise CardError(msg)
        self._tick(folder, condition, ticked=True)
        return self.show(task)

    def clear(self, task: str, condition: str) -> dict:
        """Back to "not tested": no stored verdict, no tick."""
        folder = self.folder(task)
        self._find(folder, condition)
        results = self._results(folder)
        if results.pop(condition, None) is not None:
            self._replace(folder / RESULTS, json.dumps({"results": results}, ensure_ascii=False, indent=1) + "\n")
            self._tick(folder, condition, ticked=False)
        return self.show(task)

    def _find(self, folder: Path, condition: str) -> tuple[list[str], Condition]:
        lines = self._lines(folder)
        same = [c for c in parse(lines) if c.text == condition]
        if len(same) != 1:
            msg = "任務卡裡找不到這一條，可能剛被改過。" if not same else "任務卡裡有兩條一樣的文字，分不出是哪一條。"
            raise CardError(msg, conflict=True)
        if same[0].kind != USER:
            msg = "代理驗證的條件只能看，不能在這裡打勾。"
            raise CardError(msg)
        return lines, same[0]

    def _tick(self, folder: Path, condition: str, *, ticked: bool) -> None:
        lines, c = self._find(folder, condition)
        if c.ticked == ticked:
            return
        line = lines[c.line]
        lines[c.line] = f"{line[:c.column]}{'x' if ticked else ' '}{line[c.column + 1:]}"
        self._replace(folder / "task.md", "".join(lines))

    @staticmethod
    def _replace(path: Path, text: str) -> None:
        """Written next to the file and moved over it: a crash never leaves half a card."""
        handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(handle, "wb") as f:
                f.write(text.encode("utf-8"))
            Path(temp).chmod(path.stat().st_mode & 0o777 if path.exists() else 0o644)
            Path(temp).replace(path)
        finally:
            Path(temp).unlink(missing_ok=True)
