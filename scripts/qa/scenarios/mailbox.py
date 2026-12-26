"""Mailbox batching and passive reply scenarios."""
from __future__ import annotations

from typing import TYPE_CHECKING

from persona_db.ChatFlowRepository import REPLY_PASSIVE
from scripts.qa.scenario import Scenario

if TYPE_CHECKING:
    from scripts.qa.world import World


async def two_people(world: World) -> None:
    await world.say("ming", "lounge", "我對什麼過敏？")
    await world.say("owner", "lounge", "我也想知道")


async def four_waiting(world: World) -> None:
    world.db.set_persona_flow(world.persona_uid, reply_mode=REPLY_PASSIVE)
    for user, text in (("ming", "在忙嗎"), ("hua", "豆豆今天很乖"), ("ming", "晚點聊"), ("owner", "大家早")):
        await world.say(user, "lounge", text)


SCENARIOS = [
    Scenario(
        "two-people",
        "兩人的訊息合成同一輪",
        prepare=two_people,
        steps=("小明和主人剛剛先後說了話，等約 2 秒。",),
        expect=("角色只回一則，開頭提到兩個人。", "右邊這一輪的說話者有小明和測試主人。"),
        order=20,
    ),
    Scenario(
        "four-waiting",
        "已累積 4 則待收信",
        prepare=four_waiting,
        steps=("角色是被動模式，已經有 4 則在等。", "再說一句話，或按「下一件事」。"),
        expect=("再說一句 → 滿 5 則，馬上一起回。", "按「下一件事」→ 3 到 4 分鐘後（模擬時間）一起回。"),
        order=30,
    ),
]
