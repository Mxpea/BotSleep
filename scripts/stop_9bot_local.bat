@echo off
setlocal EnableExtensions
chcp 65001 >nul

REM ============================================================================
REM BotSleep Local Test Manual Stopper (Windows)
REM Safely stops local multi_bot_runner, SleepBot main.py instances,
REM mc-agent-api (+ worker.js children), and Leaves test server without
REM touching unrelated Java/Node/Python processes.
REM ============================================================================

for %%I in ("%~dp0..") do set "BOTSLEEP_DIR=%%~fI"
for %%I in ("%BOTSLEEP_DIR%\..\minecraft-server") do set "SERVER_DIR=%%~fI"
for %%I in ("%BOTSLEEP_DIR%\..\mc-agent-api") do set "API_DIR=%%~fI"

set "PYTHON_EXE=%BOTSLEEP_DIR%\.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"
set "CTL_PY=%BOTSLEEP_DIR%\scripts\local_mc_ctl.py"

echo ============================================================================
echo [BotSleep Local Stopper]
echo   Stopping local bots, mc-agent-api, and Leaves test server...
echo ============================================================================

"%PYTHON_EXE%" -B "%CTL_PY%" stop-local --properties "%SERVER_DIR%\server.properties" --botsleep-dir "%BOTSLEEP_DIR%" --server-dir "%SERVER_DIR%" --api-dir "%API_DIR%" --wait-seconds 25
set "STOP_RC=%ERRORLEVEL%"

echo ============================================================================
if "%STOP_RC%"=="0" (
    echo [DONE] All local test processes and ports ^(25565, 25575, 18900^) stopped cleanly.
) else (
    echo [WARN] Some processes or ports may still be busy ^(exit_code=%STOP_RC%^).
)
echo ============================================================================
if "%NO_PAUSE%"=="" pause
exit /b %STOP_RC%
