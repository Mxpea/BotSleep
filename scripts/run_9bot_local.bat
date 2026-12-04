@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul

REM ============================================================================
REM BotSleep Local 9-Bot Multi-Hour Test Runner (Windows)
REM Usage:
REM   Double-click: runs 9 bots for 4 hours (fresh random world)
REM   CLI: scripts\run_9bot_local.bat [hours=4] [bots=9] [seed=""] [run_id=""]
REM Example:
REM   scripts\run_9bot_local.bat 4 9
REM   scripts\run_9bot_local.bat 8 9 12345
REM   scripts\run_9bot_local.bat 0.5 3
REM ============================================================================

set "HOURS=%~1"
if "%HOURS%"=="" set "HOURS=4"
set "BOTS=%~2"
if "%BOTS%"=="" set "BOTS=9"
set "SEED=%~3"
set "RUN_ID=%~4"

REM Enable Dual-API overflow by default for 9-bot runs (set to false for single-API)
if "%BOTSLEEP_LLM_OVERFLOW_ENABLED%"=="" set "BOTSLEEP_LLM_OVERFLOW_ENABLED=true"

for %%I in ("%~dp0..") do set "BOTSLEEP_DIR=%%~fI"
for %%I in ("%BOTSLEEP_DIR%\..\minecraft-server") do set "SERVER_DIR=%%~fI"
for %%I in ("%BOTSLEEP_DIR%\..\mc-agent-api") do set "API_DIR=%%~fI"

set "PYTHON_EXE=%BOTSLEEP_DIR%\.venv\Scripts\python.exe"
set "CONFIG_YAML=%BOTSLEEP_DIR%\config.yaml"
set "JAVA_EXE=C:\Program Files\Microsoft\jdk-21.0.8.9-hotspot\bin\java.exe"
if not exist "%JAVA_EXE%" set "JAVA_EXE=java"

if "%MC_XMX%"=="" set "MC_XMX=4G"
if "%MC_XMS%"=="" set "MC_XMS=2G"

if not exist "%PYTHON_EXE%" (
    echo [ERROR] Python venv not found: %PYTHON_EXE%
    goto :fail
)
if not exist "%CONFIG_YAML%" (
    echo [ERROR] config.yaml not found: %CONFIG_YAML%
    goto :fail
)
if not exist "%SERVER_DIR%\server.jar" (
    echo [ERROR] Minecraft server.jar not found: %SERVER_DIR%\server.jar
    goto :fail
)
if not exist "%API_DIR%\src\index.js" (
    echo [ERROR] mc-agent-api not found: %API_DIR%\src\index.js
    goto :fail
)

set "CTL_PY=%BOTSLEEP_DIR%\scripts\local_mc_ctl.py"

pushd "%BOTSLEEP_DIR%"
for /f "usebackq delims=" %%S in (`.venv\Scripts\python.exe -B scripts\local_mc_ctl.py calc-seconds "%HOURS%" "%BOTS%"`) do set "DURATION_SEC=%%S"
if "%DURATION_SEC%"=="" (
    popd
    echo [ERROR] Invalid hours/bots arguments: hours=%HOURS% bots=%BOTS%
    goto :fail
)

if "%RUN_ID%"=="" (
    for /f "usebackq delims=" %%T in (`.venv\Scripts\python.exe -B scripts\local_mc_ctl.py timestamp`) do set "TS=%%T"
    set "RUN_ID=local_%BOTS%b_%DURATION_SEC%s_!TS!"
)
popd

set "LOG_DIR=%BOTSLEEP_DIR%\logs\%RUN_ID%"
set "MC_LOG=%LOG_DIR%\mc_server.log"
set "MC_PID_FILE=%LOG_DIR%\mc_server.pid"
set "SRV_EVENTS=%SERVER_DIR%\plugins\BotSleepDebug\runs\%RUN_ID%\server_events.jsonl"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

echo ============================================================================
echo [BotSleep Local Runner]
echo   run_id   : %RUN_ID%
echo   bots     : %BOTS%
echo   duration : %HOURS%h ^(%DURATION_SEC%s^)
echo   seed     : %SEED% ^(empty = random^)
echo   overflow : %BOTSLEEP_LLM_OVERFLOW_ENABLED%
echo   mc_heap  : -Xms%MC_XMS% -Xmx%MC_XMX%
echo ============================================================================

echo [1/6] Validating config.yaml and mcrcon...
"%PYTHON_EXE%" -B "%BOTSLEEP_DIR%\main.py" --config "%CONFIG_YAML%" --check-config
if errorlevel 1 goto :fail
"%PYTHON_EXE%" -c "import mcrcon" 2>nul
if errorlevel 1 (
    echo [ERROR] mcrcon is not installed in .venv. Run: .\.venv\Scripts\pip install -r requirements-dev.txt
    goto :fail
)

if "%DRY_RUN%"=="1" (
    echo [DRY_RUN] Generating per-bot configs without starting MC or bots...
    pushd "%BOTSLEEP_DIR%"
    "%PYTHON_EXE%" -u scripts\multi_bot_runner.py --config "%CONFIG_YAML%" --count %BOTS% --run-id "%RUN_ID%" --api-url "http://127.0.0.1:18900/api/v1" --max-runtime-seconds %DURATION_SEC% --max-steps 100000 --dry-run
    set "RUNNER_RC=!ERRORLEVEL!"
    popd
    exit /b !RUNNER_RC!
)

echo [2/6] Stopping any existing local test bots / API / Leaves on ports 25565, 25575, 18900...
call :stop_local_stack
if errorlevel 1 (
    echo [ERROR] Existing test processes or ports 25565/25575/18900 could not be cleared.
    goto :fail
)

echo [3/6] Deleting old world saves ^(world, world_nether, world_the_end^)...
for %%W in (world world_nether world_the_end) do (
    if exist "%SERVER_DIR%\%%W" (
        rmdir /s /q "%SERVER_DIR%\%%W"
        if exist "%SERVER_DIR%\%%W" (
            echo [ERROR] Failed to delete %SERVER_DIR%\%%W ^(files may still be locked^)
            goto :fail
        )
    )
)
if exist "%SERVER_DIR%\plugins\BotSleepDebug\runs\%RUN_ID%" rmdir /s /q "%SERVER_DIR%\plugins\BotSleepDebug\runs\%RUN_ID%"

"%PYTHON_EXE%" -B "%CTL_PY%" set-seed "%SERVER_DIR%\server.properties" "%SEED%"
if errorlevel 1 goto :fail

echo [4/6] Starting Leaves 1.21.11 ^(log: %MC_LOG%^)...
"%PYTHON_EXE%" -B "%CTL_PY%" start-server --java "%JAVA_EXE%" --server-dir "%SERVER_DIR%" --log "%MC_LOG%" --err-log "%LOG_DIR%\mc_server_err.log" --pid-file "%MC_PID_FILE%" --xms "%MC_XMS%" --xmx "%MC_XMX%"
if errorlevel 1 goto :fail

echo [5/6] Waiting for Leaves RCON ^(127.0.0.1:25575^) ready...
"%PYTHON_EXE%" -B "%CTL_PY%" wait-rcon "%SERVER_DIR%\server.properties" "%MC_PID_FILE%" --timeout 180
if errorlevel 1 (
    echo [ERROR] Leaves server failed to become ready. Check %MC_LOG%
    call :stop_local_stack
    goto :fail
)

echo [6/6] Launching %BOTS% bots via multi_bot_runner.py ^(duration=%DURATION_SEC%s^)...
pushd "%BOTSLEEP_DIR%"
if "%NO_PAUSE%"=="" (
    "%PYTHON_EXE%" -u scripts\multi_bot_runner.py --config "%CONFIG_YAML%" --count %BOTS% --run-id "%RUN_ID%" --api-url "http://127.0.0.1:18900/api/v1" --start-api --api-dir "%API_DIR%" --spread --min-dist 1500 --max-runtime-seconds %DURATION_SEC% --max-steps 100000 --server-log "%SRV_EVENTS%" --mc-log "%MC_LOG%" --interactive
) else (
    "%PYTHON_EXE%" -u scripts\multi_bot_runner.py --config "%CONFIG_YAML%" --count %BOTS% --run-id "%RUN_ID%" --api-url "http://127.0.0.1:18900/api/v1" --start-api --api-dir "%API_DIR%" --spread --min-dist 1500 --max-runtime-seconds %DURATION_SEC% --max-steps 100000 --server-log "%SRV_EVENTS%" --mc-log "%MC_LOG%" --no-interactive < nul
)
set "RUNNER_RC=%ERRORLEVEL%"
popd

echo [Cleanup] Stopping local bots, mc-agent-api, and Leaves server cleanly...
call :stop_local_stack

echo ============================================================================
echo [DONE] exit_code=%RUNNER_RC%
echo   Report Markdown : %LOG_DIR%\summary.md
echo   Report JSON     : %LOG_DIR%\summary.json
echo   Server Events   : %SRV_EVENTS%
echo   Full Logs Dir   : %LOG_DIR%
echo ============================================================================
if "%NO_PAUSE%"=="" pause
exit /b %RUNNER_RC%

:stop_local_stack
"%PYTHON_EXE%" -B "%CTL_PY%" stop-local --properties "%SERVER_DIR%\server.properties" --botsleep-dir "%BOTSLEEP_DIR%" --server-dir "%SERVER_DIR%" --api-dir "%API_DIR%" --wait-seconds 25
set "STOP_RC=%ERRORLEVEL%"
if exist "%MC_PID_FILE%" del /q "%MC_PID_FILE%" 2>nul
exit /b %STOP_RC%

:fail
if "%NO_PAUSE%"=="" pause
exit /b 1
