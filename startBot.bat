@echo off
start "Discord Bot" cmd /k "uv run python setup_bot.py"
start "WebUI" cmd /k "uv run python run_webui.py"