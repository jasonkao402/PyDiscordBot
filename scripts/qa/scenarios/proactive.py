"""Proactive messaging and quiet-hours scenarios."""
from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from persona_db.DatabaseModels import user_subject
from scripts.qa.scenario import Scenario
from scripts.seed_test_persona import MING

if TYPE_CHECKING:
    from scripts.qa.world import World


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
    Scenario(
        "proactive",
        "主動找小明聊天",
        prepare=wants_to_talk,
        config={"proactive": {"enabled": True}},
        steps=("小明剛說完話，明天要考試。", "按「下一件事」，直到角色主動開口。"),
        expect=("第一次是回小明剛才的話。", "再按一次 → 過了約 1 小時（模擬時間），角色主動提到考試。"),
        order=40,
    ),
    Scenario(
        "quiet-hours",
        "半夜不主動找人",
        prepare=wants_to_talk,
        start="23:30",
        config={"proactive": {"enabled": True}},
        steps=("和上一個一樣，但現在是晚上 11 點半。", "按「下一件事」兩次。"),
        expect=("半夜 0 點到早上 9 點都沒有動靜，9 點過後才主動開口。",),
        order=50,
    ),
]
