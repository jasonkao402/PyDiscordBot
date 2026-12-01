import argparse
import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys
import time
from typing import Any, Iterable


import tomllib

from openai import (
    APIConnectionError,
    APIStatusError,
    AsyncOpenAI,
    AuthenticationError,
    BadRequestError,
)

TEST_TOOLS: Iterable = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get the current weather for a city.",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "City name"},
                },
                "required": ["city"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_local_time",
            "description": "Get the current local time for a city.",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "City name"},
                },
                "required": ["city"],
            },
        },
    },
]

TEST_MESSAGES: Iterable = [
    {
        "role": "system",
        "content": (
            "You are a tool-calling assistant. Call ALL required tools simultaneously "
            "in a single turn. Do not answer with plain text."
        ),
    },
    {
        "role": "user",
        "content": (
            "Check the weather in Taipei AND check the local time in Tokyo at the same time. "
            "You MUST invoke both get_weather and get_local_time in this single response."
        ),
    },
]


def load_config(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        sys.exit(f"[ERROR] 找不到設定檔：{path}")
    with path.open("rb") as f:
        data = tomllib.load(f)
    providers = data.get("api_token", {})
    if not providers:
        sys.exit("[ERROR] 設定檔中找不到 [api_token.*] 區塊。")
    return providers


def choose_provider(
    providers: dict[str, dict[str, Any]], specified: str | None
) -> tuple[str, dict[str, Any]]:
    if specified:
        if specified not in providers:
            sys.exit(
                f"[ERROR] 找不到 provider '{specified}'。可用項目：{', '.join(providers.keys())}"
            )
        return specified, providers[specified]

    names = list(providers.keys())
    print("\nProviders:"+" ".join(names))
    for idx, name in enumerate(names, 1):
        cfg = providers[name]
        billing = cfg.get("billing", "unknown")
        print(f"  [{idx}] {name:<20} (billing: {billing}, url: {cfg.get('url', '')})")

    while True:
        raw = input("\n請輸入要檢查的 Provider 編號或名稱: ").strip()
        if raw in providers:
            return raw, providers[raw]
        if raw.isdigit() and 1 <= int(raw) <= len(names):
            name = names[int(raw) - 1]
            return name, providers[name]
        print("[WARN] 輸入無效，請重新輸入。")


async def fetch_models(api_key: str, raw_url: str) -> tuple[str, list[Any]]:
    """自動嘗試原始 URL 與補上 /v1 的 URL 來取得模型列表。"""
    base_url = raw_url.rstrip("/")
    candidates = [base_url]
    if not base_url.endswith("/v1"):
        candidates.append(f"{base_url}/v1")

    last_err: Exception | None = None
    for url in candidates:
        client = AsyncOpenAI(api_key=api_key, base_url=url, timeout=20.0, max_retries=0)
        try:
            resp = await client.models.list()
            models = sorted(resp.data, key=lambda m: m.id)
            return url, models
        except AuthenticationError:
            raise
        except Exception as e:
            last_err = e
        finally:
            await client.close()

    raise RuntimeError(f"無法從 {candidates} 取得模型列表：{last_err}")


def parse_selection(expr: str, max_idx: int) -> list[int]:
    """解析 '1,2,3'、'3-17'、'1, 3-5, 10' 或 'all'，回傳 1-based 不重複索引。"""
    expr = expr.strip().lower()
    if expr in {"all", "*"}:
        return list(range(1, max_idx + 1))

    selected: list[int] = []
    seen: set[int] = set()

    for token in expr.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            parts = token.split("-", 1)
            if not (parts[0].strip().isdigit() and parts[1].strip().isdigit()):
                print(f"[WARN] 忽略無效區間：{token}")
                continue
            start, end = sorted((int(parts[0].strip()), int(parts[1].strip())))
            indices = range(start, end + 1)
        elif token.isdigit():
            indices = [int(token)]
        else:
            print(f"[WARN] 忽略無效輸入：{token}")
            continue

        for idx in indices:
            if 1 <= idx <= max_idx and idx not in seen:
                seen.add(idx)
                selected.append(idx)
            elif idx < 1 or idx > max_idx:
                print(f"[WARN] 編號超出範圍（1-{max_idx}）：{idx}")

    return selected


async def test_single_model(
    client: AsyncOpenAI,
    model_id: str,
    semaphore: asyncio.Semaphore,
) -> dict[str, Any]:
    async with semaphore:
        t0 = time.perf_counter()
        try:
            resp = await client.chat.completions.create(
                model=model_id,
                messages=TEST_MESSAGES,
                tools=TEST_TOOLS,
                tool_choice="auto",
                parallel_tool_calls=True,
            )
            elapsed = time.perf_counter() - t0
            choice = resp.choices[0]
            tool_calls = choice.message.tool_calls or []
            called_names = [tc.function.name for tc in tool_calls if tc.type == "function"]
            usage_tokens = getattr(resp.usage, "total_tokens", None)

            if len(called_names) >= 2:
                status = "PASS"
                parallel_supported = True
                detail = f"called {len(called_names)} tools: {', '.join(called_names)}"
            elif len(called_names) == 1:
                status = "SINGLE_ONLY"
                parallel_supported = False
                detail = f"only 1 tool called: {called_names[0]}"
            else:
                text_preview = (choice.message.content or "").replace("\n", " ")[:50]
                status = "NO_TOOL_CALL"
                parallel_supported = False
                detail = f"plain text response: {text_preview}"

            return {
                "model": model_id,
                "status": status,
                "parallel_supported": parallel_supported,
                "tool_calls": len(called_names),
                "called_tools": called_names,
                "tokens": usage_tokens,
                "latency_s": round(elapsed, 2),
                "detail": detail,
            }

        except BadRequestError as e:
            elapsed = time.perf_counter() - t0
            msg = str(e.message) if hasattr(e, "message") else str(e)
            lower = msg.lower()
            if "parallel_tool_calls" in lower:
                status = "REJECT_PARALLEL"
            elif "tool" in lower or "function" in lower:
                status = "NO_TOOLS_SUPPORT"
            else:
                status = "HTTP_400"
            return {
                "model": model_id,
                "status": status,
                "parallel_supported": False,
                "tool_calls": 0,
                "called_tools": [],
                "tokens": None,
                "latency_s": round(elapsed, 2),
                "detail": msg.replace("\n", " ")[:120],
            }

        except (APIStatusError, APIConnectionError, Exception) as e:
            elapsed = time.perf_counter() - t0
            status_code = getattr(e, "status_code", None)
            status = f"HTTP_{status_code}" if status_code else "CONN_ERROR"
            return {
                "model": model_id,
                "status": status,
                "parallel_supported": False,
                "tool_calls": 0,
                "called_tools": [],
                "tokens": None,
                "latency_s": round(elapsed, 2),
                "detail": str(e).replace("\n", " ")[:120],
            }


def toml_value(val: Any) -> str:
    """將基本 Python 型別安全轉成 TOML 值語法（不需額外套件）。"""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, list):
        return "[" + ", ".join(toml_value(item) for item in val) + "]"
    return json.dumps(str(val), ensure_ascii=False)


def serialize_results_to_toml(
    provider: str,
    base_url: str,
    billing: str,
    results: list[dict[str, Any]],
) -> str:
    tested_at = datetime.now().astimezone().isoformat(timespec="seconds")
    supported = [r["model"] for r in results if r["parallel_supported"]]

    lines: list[str] = [
        "[meta]",
        f"provider = {toml_value(provider)}",
        f"base_url = {toml_value(base_url)}",
        f"billing = {toml_value(billing)}",
        f"tested_at = {toml_value(tested_at)}",
        f"total_tested = {len(results)}",
        f"parallel_supported_count = {len(supported)}",
    ]

    if supported:
        lines.append("parallel_supported_models = [")
        for m in supported:
            lines.append(f"  {toml_value(m)},")
        lines.append("]")
    else:
        lines.append("parallel_supported_models = []")

    for r in results:
        model_key = json.dumps(r["model"], ensure_ascii=False)
        lines.append("")
        lines.append(f"[models.{model_key}]")
        lines.append(f"status = {toml_value(r['status'])}")
        lines.append(f"parallel_supported = {toml_value(r['parallel_supported'])}")
        lines.append(f"tool_calls = {r['tool_calls']}")
        lines.append(f"called_tools = {toml_value(r['called_tools'])}")
        lines.append(f"latency_s = {r['latency_s']}")
        if r["tokens"] is not None:
            lines.append(f"tokens = {r['tokens']}")
        lines.append(f"detail = {toml_value(r['detail'])}")

    return "\n".join(lines) + "\n"


def print_results(results: list[dict[str, Any]]) -> None:
    print("\n" + "=" * 118)
    print(f"{'MODEL ID':<38} | {'STATUS':<16} | {'TIME':>6} | {'TOKENS':>6} | DETAIL")
    print("-" * 118)
    for r in results:
        tok = str(r["tokens"]) if r["tokens"] is not None else "-"
        detail_short = r["detail"][:40]
        print(
            f"{r['model']:<38} | {r['status']:<16} | {r['latency_s']:>5.2f}s | {tok:>6} | {detail_short}"
        )
    print("=" * 118)


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="批次測試 OpenAI 相容供應商模型的 parallel_tool_calls 支援度"
    )
    parser.add_argument("provider", nargs="?", help="config.toml 中的 provider 名稱（省略則互動選取）")
    parser.add_argument("-c", "--config", default="config/config.toml", help="設定檔路徑（預設 config/config.toml）")
    parser.add_argument("-f", "--filter", default="", help="依關鍵字過濾顯示的模型（不分大小寫）")
    parser.add_argument("-j", "--concurrency", type=int, default=2, help="最大並發請求數（預設 2）")
    parser.add_argument(
        "-o",
        "--output",
        help="輸出 TOML 路徑（預設為 parallel_test_<provider>.toml）",
    )
    parser.add_argument("--no-save", action="store_true", help="僅在終端機顯示，不輸出檔案")
    args = parser.parse_args()

    providers = load_config(Path(args.config))
    provider_name, cfg = choose_provider(providers, args.provider)

    keys = cfg.get("keys", [])
    if not keys or not keys[0]:
        sys.exit(f"[ERROR] Provider '{provider_name}' 未設定有效的 keys。")
    api_key = keys[0]
    raw_url = cfg.get("url", "")
    billing = cfg.get("billing", "unknown")

    print(f"\n[INFO] 正在連線至 [{provider_name}] ({raw_url}) 取得模型列表...")
    resolved_url, models = await fetch_models(api_key, raw_url)

    if args.filter:
        kw = args.filter.lower()
        models = [m for m in models if kw in m.id.lower()]

    if not models:
        sys.exit("[INFO] 查無符合條件的模型。")

    print(f"[INFO] 成功連線（Base URL: {resolved_url}），共 {len(models)} 個模型：\n")
    for idx, m in enumerate(models, 1):
        owner = getattr(m, "owned_by", "-")
        extra = m.model_dump(exclude={"id", "object", "created", "owned_by"})
        extra_hint = f"  extra={list(extra.keys())}" if extra else ""
        print(f"  [{idx:>3}] {m.id:<45} (owned_by: {owner}){extra_hint}")

    raw_sel = input("\n請輸入要測試的模型編號（支援 1,2,3 或 3-17 或 all）: ")
    indices = parse_selection(raw_sel, len(models))
    if not indices:
        sys.exit("[INFO] 未選取任何有效模型，已結束。")

    target_models = [models[i - 1].id for i in indices]

    print(f"\n[INFO] 準備測試 {len(target_models)} 個模型（billing={billing}, concurrency={args.concurrency}）")
    if billing == "per_request":
        print(f"[WARN] 此供應商為依次計費，本次測試預計消耗 {len(target_models)} 次請求額度。")
    else:
        print("[INFO] 此供應商為依量計費，每個模型約消耗 150-300 tokens。")

    confirm = input("確認開始發送測試請求？[y/N]: ").strip().lower()
    if confirm != "y":
        sys.exit("[INFO] 已取消測試。")

    client = AsyncOpenAI(api_key=api_key, base_url=resolved_url, timeout=30.0, max_retries=0)
    semaphore = asyncio.Semaphore(args.concurrency)
    try:
        tasks = [test_single_model(client, mid, semaphore) for mid in target_models]
        results = await asyncio.gather(*tasks)
    finally:
        await client.close()

    print_results(results)

    if not args.no_save:
        out_path = Path(args.output) if args.output else Path(f"parallel_test_{provider_name}.toml")
        toml_text = serialize_results_to_toml(provider_name, resolved_url, billing, results)
        out_path.write_text(toml_text, encoding="utf-8")
        print(f"\n[INFO] 測試結果已存檔至：{out_path}")


if __name__ == "__main__":
    asyncio.run(main())