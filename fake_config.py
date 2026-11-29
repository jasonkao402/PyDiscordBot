"""Offline config for the tests and the dashboard dev server.

The only LLM provider points at http://127.0.0.1:9 (the discard port), so nothing can ever reach a real or paid
API. Call install() BEFORE importing helper_func.llm_agent_API / jev_API: they read the config at import time.
"""
from __future__ import annotations

import copy

import config_loader

FAKE_CONFIG: dict = {
    "llm_model": {
        "provider_llm": "fake", "provider_jev": "nojev", "model_main": "fake-model",
        "detail_memory_range": 14, "summary_memory_range": 3, "retrieval_memory_range": 3,
    },
    "api_token": {"fake": {"url": "http://127.0.0.1:9", "keys": ["sk-test"]}},
    "memory": {"use_jev": False, "max_tool_rounds": 2, "agent_tools": True},
    "auth": {"admin_list": [1]},
}


def install() -> None:
    """Replace the loaded config.toml in place (every module shares that dict) with a fresh copy of FAKE_CONFIG."""
    config_loader.config_toml.clear()
    config_loader.config_toml.update(copy.deepcopy(FAKE_CONFIG))
