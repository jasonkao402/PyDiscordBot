"""Scenario definition and automatic folder discovery.

Dependency direction is strictly `scenarios/*.py -> core`: core never imports any scenario file by name.
Drop a `.py` file into `scripts/qa/scenarios/` exporting `SCENARIO` (a `Scenario`) or `SCENARIOS` (an iterable of
`Scenario`) and it appears in the console automatically. Broken files or duplicate ids are reported without
affecting other scenarios.
"""
from __future__ import annotations

import importlib.util
import itertools
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from scripts.qa.world import World

SCENARIOS_DIR = Path(__file__).resolve().parent / "scenarios"
_LOAD_SEQ = itertools.count(1)


async def nothing(_world: World) -> None:
    pass


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    steps: tuple[str, ...]
    expect: tuple[str, ...]
    prepare: Callable[[World], Awaitable[None]] = nothing
    start: str = "14:00"  # simulated time of day (Taiwan)
    config: dict[str, dict[str, Any]] = field(default_factory=dict)
    task: str = ""
    order: int = 100

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "steps": self.steps,
            "expect": self.expect,
            "task": self.task,
        }


@dataclass(frozen=True)
class ScenarioLoadError:
    file: str
    error: str

    def to_dict(self) -> dict[str, str]:
        return {"file": self.file, "error": self.error}


@dataclass(frozen=True)
class ScenarioRegistry:
    scenarios: tuple[Scenario, ...]
    errors: tuple[ScenarioLoadError, ...]
    by_id: dict[str, Scenario]


def _extract_scenarios(module: Any, filename: str) -> list[Scenario]:
    raw: list[Any] = []
    if hasattr(module, "SCENARIO"):
        raw.append(module.SCENARIO)
    if hasattr(module, "SCENARIOS"):
        items = module.SCENARIOS
        if isinstance(items, Scenario) or not hasattr(items, "__iter__"):
            msg = f"{filename} 的 SCENARIOS 必須是可迭代的 Scenario 清單"
            raise TypeError(msg)
        raw.extend(items)
    if not raw:
        msg = f"{filename} 沒有定義 SCENARIO 或 SCENARIOS"
        raise ValueError(msg)
    found: list[Scenario] = []
    for item in raw:
        if not isinstance(item, Scenario):
            msg = f"{filename} 匯出了非 Scenario 物件：{type(item).__name__}"
            raise TypeError(msg)
        if not item.id or not item.id.strip():
            msg = f"{filename} 的情境缺少 id"
            raise ValueError(msg)
        found.append(item)
    return found


def _load_file(path: Path, mod_name: str) -> list[Scenario]:
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        msg = f"無法載入檔案 {path.name}"
        raise ImportError(msg)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return _extract_scenarios(module, path.name)


def load_scenarios(folder: Path = SCENARIOS_DIR) -> ScenarioRegistry:
    """Discover all scenario files in `folder`, isolating broken files and duplicate ids."""
    loaded: list[tuple[int, str, Scenario]] = []
    errors: list[ScenarioLoadError] = []
    seen_from: dict[str, str] = {}

    if not folder.is_dir():
        return ScenarioRegistry((), (ScenarioLoadError(str(folder), "找不到情境資料夾"),), {})

    for path in sorted(folder.glob("*.py")):
        if path.name.startswith("_"):
            continue
        mod_name = f"_qa_scenario_{next(_LOAD_SEQ)}_{path.stem}"
        try:
            items = _load_file(path, mod_name)
        except Exception as e:
            errors.append(ScenarioLoadError(path.name, f"{type(e).__name__}: {e}"))
            continue

        for item in items:
            if item.id in seen_from:
                errors.append(ScenarioLoadError(
                    path.name, f"情境代號 {item.id!r} 與 {seen_from[item.id]} 重複",
                ))
                continue
            seen_from[item.id] = path.name
            loaded.append((item.order, path.name, item))

    loaded.sort(key=lambda entry: (entry[0], entry[1], entry[2].id))
    scenarios = tuple(item for _, _, item in loaded)
    return ScenarioRegistry(scenarios, tuple(errors), {s.id: s for s in scenarios})
