"""Create a synthetic test persona + fake chat history for trying out `remember` / `search_memory`.

    uv run python -m scripts.seed_test_persona              # into config [database] path (must be empty or test-only)
    uv run python -m scripts.seed_test_persona --db x.db    # into another file
    uv run python -m scripts.seed_test_persona --reset      # wipe a test-only DB and seed again

Everything here is made up. The script refuses to write into a database that contains any
persona other than the test persona, so it can never mix fake data into real conversations.

What gets seeded (persona「小橘（測試）」):
  * 3 users: 測試主人 (the first admin in config), 小明 (1001), 阿華 (1002)
  * 26 old turns in October, already consolidated. The interesting ones fall outside the
    14-turn session window, so the persona must use search_memory to find them:
      - 小明: picked up a heart-shaped stone at 七星潭 in 花蓮
      - 阿華: the corgi is called 豆豆 and just turned three
      - 測試主人: learning guitar, stuck on the F chord
  * a dreamed page for 小明 (exam on 12/2, mango allergy, maybe moving to 台中) and a small shared page
Try (scripts/headless_runner.py, or @mention in Discord as the admin):
  - 「記住喔，我下週六要去看演唱會」      -> remember -> `notes` shows a pending note
  - 「我之前說我在學什麼樂器？」           -> search_memory hits an old transcript
  - 「小明對什麼過敏？」                   -> search_memory hits 小明's page
  - `dream`, then `page`                   -> the note is folded into your page
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from config_loader import cfg
from persona_db.DatabaseModels import SHARED_SUBJECT, ChatInteraction, user_subject
from persona_db.helper_func import TWTZ
from persona_db.PersonaDatabase import DB_DEFAULT_PATH, PersonaDatabase

TEST_PERSONA_NAME = "小橘（測試）"
# No {{time}} / {{user}} / {{descr}}: those go to the depth-0 block so the system prompt stays cacheable.
TEST_PERSONA_PROMPT = "你是{{char}}，一隻在巷口咖啡廳當店長的橘貓，說話活潑、愛撒嬌，會叫客人的名字，句尾偶爾加「喵」。"
MING, HUA = (1001, "xiaoming", "小明"), (1002, "ahua", "阿華")

OLD_TURNS = [  # (date, user, prompt, reply) -- the facts worth finding later
    ("2026-10-01", MING, "我上個月去花蓮玩，在七星潭撿到一顆心形的石頭", "哇～心形石頭！小橘也想看看喵～"),
    ("2026-10-03", HUA, "我家的柯基叫豆豆，今天滿三歲了", "生日快樂豆豆！要不要來店裡吃狗狗蛋糕？"),
    ("2026-10-04", None, "我最近開始學吉他，可是 F 和弦一直按不好", "F 和弦是大魔王喵！多練幾天手指就會長繭了～"),
]
PAGE_MING = """# 小明：12/2 要考微積分期中考、對芒果過敏的常客
## 近況與行程
- 2026-12-02（三）微積分期中考，最近都在準備（2026-11-29，小明親口說，已確認）
- 之後可能要搬家到台中，確切時間不明（舊摘要，未確認）
## 飲食禁忌
- 對芒果過敏，吃了會起疹子；不要推薦芒果冰、芒果冰沙等任何芒果餐點（2026-11-29，小明親口說，已確認）
## 喜好
- 常點美式咖啡（2026-10，對話，已確認）"""
PAGE_SHARED = """# 小橘咖啡廳的日常
- 常客：小明、阿華、測試主人（2026-10，已確認）
- 店裡的招牌是美式咖啡和狗狗蛋糕（2026-10，已確認）"""


PAGE_MING_V2 = PAGE_MING.replace(
    "- 2026-12-02（三）微積分期中考，最近都在準備（2026-11-29，小明親口說，已確認）",
    "- 2026-12-02（三）考完微積分期中考，覺得還不錯（2026-12-02，小明親口說，已確認）",
)
# (user, note, verdict): None = still pending; (integrated?, reason) = what a dream decided
EXTRA_NOTES = [
    (HUA, "阿華下週六要去看演唱會", None),
    (MING, "小明說期中考考完了，覺得還不錯", (True, "對話中有提到，已更新小明的記憶頁")),
    (MING, "小明最喜歡吃芒果冰", (False, "和記憶頁矛盾：小明對芒果過敏")),
]


def add_memory_history(db: PersonaDatabase, pid: int) -> None:
    """For the dashboard's memory page: a second version of 小明's page and one note in each status."""
    verdicts = []
    for (uid, _name, _display), content, verdict in EXTRA_NOTES:
        note_uid = db.create_memory_note(pid, uid, content)
        if verdict is not None:
            verdicts.append((note_uid, *verdict))
    db.commit_dream(pid, [(user_subject(MING[0]), PAGE_MING_V2)], verdicts, [])


def _ns(day: str, minute: int) -> int:
    dt = datetime.fromisoformat(f"{day}T20:00:00").replace(tzinfo=TWTZ)
    return int(dt.timestamp() * 1e9) + minute * 60_000_000_000


def _ensure_safe(path: Path, reset: bool) -> None:
    if not path.exists():
        return
    db = PersonaDatabase(str(path))
    others = db._conn.execute("SELECT COUNT(*) FROM personas WHERE persona_name != ?", (TEST_PERSONA_NAME,)).fetchone()[0]
    has_test = db._conn.execute("SELECT COUNT(*) FROM personas WHERE persona_name = ?", (TEST_PERSONA_NAME,)).fetchone()[0]
    db._conn.close()
    if others:
        sys.exit(f"Refusing: {path} contains {others} non-test persona(s). Use --db with a separate file.")
    if has_test and not reset:
        sys.exit(f"{path} already has the test persona. Use --reset to wipe and reseed it.")
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def seed(path: Path) -> tuple[int, int]:
    db = PersonaDatabase(str(path))
    admin_uid = (cfg("auth", "admin_list", []) or [999])[0]
    users = {admin_uid: ("tester", "測試主人"), MING[0]: MING[1:], HUA[0]: HUA[1:]}
    for uid, (_, display) in users.items():
        db.create_discord_user(uid)
        db.update_discord_user(uid, preferred_name=display)

    pid = db.create_persona(TEST_PERSONA_NAME, TEST_PERSONA_PROMPT, admin_uid, True)
    db.set_selected_persona(pid, admin_uid)

    turns = [(d, u or (admin_uid, "tester", "測試主人"), p, r) for d, u, p, r in OLD_TURNS]
    # filler so the interesting turns fall outside the session window (detail_memory_range = 14)
    regulars = [MING, HUA, (admin_uid, "tester", "測試主人")]
    turns += [(f"2026-10-{6 + i // 3:02d}", regulars[i % 3], f"今天一樣來杯美式（第 {i + 1} 杯）", "好的，馬上來～")
              for i in range(23)]
    for minute, (day, (uid, name, display), prompt, reply) in enumerate(turns):
        db.save_chat_interaction(ChatInteraction(
            msg_uid=_ns(day, minute), user_uid=uid, persona_uid=pid, created_at=f"{day}T20:{minute % 60:02d}:00.000+08:00",
            is_memorized=True, main_content=reply, user_prompt=prompt, user_internal_name=name, user_display_name=display,
        ))
        db.increment_interaction_count(pid, uid)

    db.commit_dream(pid, [(user_subject(MING[0]), PAGE_MING), (SHARED_SUBJECT, PAGE_SHARED)], [], [])
    db._conn.close()
    return pid, admin_uid


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=cfg("database", "path", DB_DEFAULT_PATH))
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args()
    path = Path(args.db)
    _ensure_safe(path, args.reset)
    pid, admin_uid = seed(path)
    print(f"Seeded {path}: persona #{pid} {TEST_PERSONA_NAME}, admin user {admin_uid} (測試主人), users 1001 小明 / 1002 阿華")
    print(f"Run: HEADLESS_DB={path} HEADLESS_PERSONA_ID={pid} uv run python -m scripts.headless_runner")


if __name__ == "__main__":
    main()
