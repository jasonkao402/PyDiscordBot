@echo off
start "Discord Bot" cmd /c "uv run python setup_bot.py || (echo. & echo [Discord Bot exited with code %errorlevel%] & pause)"
start "WebUI" cmd /c "uv run python run_webui.py || (echo. & echo [WebUI exited with code %errorlevel%] & pause)"