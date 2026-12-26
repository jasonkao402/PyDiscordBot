"""QA console: play different people talking to a persona, skip waiting times, and record acceptance results.

    .venv/bin/python -m scripts.qa          # http://localhost:8090

Everything is synthetic: a temp DB, stand-in Discord objects around the real LLMChatCog, and a fake model (or, after a
confirmation, Claude Haiku through the `claude` CLI). See __main__.py for the options and world.py for how it works.
"""
