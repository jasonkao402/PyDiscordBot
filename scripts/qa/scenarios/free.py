"""Free chat scenario."""
from __future__ import annotations

from scripts.qa.scenario import Scenario

SCENARIO = Scenario(
    "free",
    "自由聊天",
    steps=("選身分和地點，直接說話。角色 2 秒內沒有新訊息就會回。",),
    expect=("問「小明對什麼過敏？」→ 右邊看得到它搜了什麼、找到什麼。",),
    order=10,
)
