"""Situations a tester can start with one click.

A task that needs its own situation adds a Scenario here with its `task` number. `config` changes single keys of the
synthetic config.toml, `prepare` runs once the persona is ready and may talk, write to the DB or change settings
through the World. `steps` and `expect` are shown to the tester, so write what to press and what to see.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from persona_db.ChatFlowRepository import REPLY_PASSIVE
from persona_db.DatabaseModels import user_subject
from scripts.seed_test_persona import MING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from scripts.qa.world import World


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

    def to_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "steps": self.steps, "expect": self.expect, "task": self.task}


async def two_people(world: World) -> None:
    await world.say("ming", "lounge", "我對什麼過敏？")
    await world.say("owner", "lounge", "我也想知道")


async def four_waiting(world: World) -> None:
    world.db.set_persona_flow(world.persona_uid, reply_mode=REPLY_PASSIVE)
    for user, text in (("ming", "在忙嗎"), ("hua", "豆豆今天很乖"), ("ming", "晚點聊"), ("owner", "大家早")):
        await world.say(user, "lounge", text)


async def wants_to_talk(world: World) -> None:
    """小明 agreed to be contacted, chatted just now, and has something to do tomorrow."""
    world.db.set_persona_flow(world.persona_uid, proactive=True)
    world.db.set_proactive_opt_in(MING[0], opt_in=True)
    today = world.clock.now().date()
    tomorrow = today + timedelta(days=1)
    world.db.commit_dream(world.persona_uid, [(user_subject(MING[0]), (
        f"# 小明：常客\n## 基本與近況\n- {tomorrow.month}/{tomorrow.day} 要考期末考（{today.isoformat()}，對話，已確認）"))], [], [])
    await world.say("ming", "lounge", "我先去忙了")


SCENARIOS = [
    Scenario("free", "自由聊天",
             steps=("選身分和地點，直接說話。角色 2 秒內沒有新訊息就會回。",),
             expect=("問「小明對什麼過敏？」→ 右邊看得到它搜了什麼、找到什麼。",)),
    Scenario("two-people", "兩人的訊息合成同一輪", prepare=two_people,
             steps=("小明和主人剛剛先後說了話，等約 2 秒。",),
             expect=("角色只回一則，開頭提到兩個人。", "右邊這一輪的說話者有小明和測試主人。")),
    Scenario("four-waiting", "已累積 4 則待收信", prepare=four_waiting,
             steps=("角色是被動模式，已經有 4 則在等。", "再說一句話，或按「下一件事」。"),
             expect=("再說一句 → 滿 5 則，馬上一起回。", "按「下一件事」→ 3 到 4 分鐘後（模擬時間）一起回。")),
    Scenario("proactive", "主動找小明聊天", prepare=wants_to_talk,
             steps=("小明剛說完話，明天要考試。", "按「下一件事」，直到角色主動開口。"),
             expect=("第一次是回小明剛才的話。", "再按一次 → 過了約 1 小時（模擬時間），角色主動提到考試。")),
    Scenario("quiet-hours", "半夜不主動找人", prepare=wants_to_talk, start="23:30",
             steps=("和上一個一樣，但現在是晚上 11 點半。", "按「下一件事」兩次。"),
             expect=("半夜 0 點到早上 9 點都沒有動靜，9 點過後才主動開口。",)),
]
