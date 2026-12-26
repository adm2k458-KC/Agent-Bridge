@echo off
rem Agent Bridge per-user MCP production server launcher (cmd.exe, Explorer, Scheduled Task or PowerShell).
rem
rem Runs only cmd.exe and this user's Python virtual environment, so it works when the Windows PowerShell
rem execution policy is Restricted. It does not change any execution policy, does not run PowerShell code,
rem does not request elevation, and never downloads or installs anything by itself.
rem
rem Launches server.py --production --user-config <path>, matching start-user.ps1:
rem   - clears PYTHONPATH, PYTHONSAFEPATH, PYTHONHOME, PYTHONSTARTUP and ORCA_MCP_BEARER_TOKEN;
rem   - decrypts per-user CurrentUser DPAPI credentials in-process (never in argv, env or output);
rem   - per-user settings from --user-config / -UserConfig, else BRIDGE_USER_CONFIG,
rem     else %LOCALAPPDATA%\AgentBridge\user-config.json;
rem   - Python from --python-exe / -PythonExe, BRIDGE_PYTHON_EXE, <settings folder>\.venv,
rem     %LOCALAPPDATA%\AgentBridge\.venv, or <program folder>\.venv;
rem   - optional --guided / -Guided (with optional --console / -Console) initializes missing per-user
rem     settings and runs guided Orca setup before starting the server;
rem   - forwards all server.py arguments unchanged (--port, --state-dir, --bearer-dpapi,
rem     --allow-no-workspace, --db, --delay-seconds, --quota-status, --help, etc.).
setlocal EnableExtensions DisableDelayedExpansion

set "PYTHONPATH="
set "PYTHONSAFEPATH="
set "PYTHONHOME="
set "PYTHONSTARTUP="
set "ORCA_MCP_BEARER_TOKEN="

set "AB_PROG=%~dp0"
if "%AB_PROG:~-1%"=="\" set "AB_PROG=%AB_PROG:~0,-1%"
set "AB_CFG="
set "AB_HAS_CFG_FLAG="
set "AB_PY_ARG="
set "AB_HAS_PY_FLAG="
set "AB_HELP="
set "AB_MISSING_VAL="

:scan
if "%~1"=="" goto scanned
set "AB_ARG=%~1"
if /i "%AB_ARG%"=="--user-config" goto scan_cfg
if /i "%AB_ARG%"=="-UserConfig" goto scan_cfg
if /i "%AB_ARG%"=="--program-root" goto scan_prog
if /i "%AB_ARG%"=="-ProgramRoot" goto scan_prog
if /i "%AB_ARG%"=="--python-exe" goto scan_py
if /i "%AB_ARG%"=="-PythonExe" goto scan_py
if /i "%AB_ARG%"=="--help" set "AB_HELP=1"
if /i "%AB_ARG%"=="-h" set "AB_HELP=1"
shift
goto scan
:scan_cfg
set "AB_HAS_CFG_FLAG=1"
if "%~2"=="" set "AB_MISSING_VAL=1"
set "AB_CFG=%~2"
shift
shift
goto scan
:scan_prog
if "%~2"=="" set "AB_MISSING_VAL=1"
set "AB_PROG=%~2"
if defined AB_PROG if "%AB_PROG:~-1%"=="\" set "AB_PROG=%AB_PROG:~0,-1%"
shift
shift
goto scan
:scan_py
set "AB_HAS_PY_FLAG=1"
if "%~2"=="" set "AB_MISSING_VAL=1"
set "AB_PY_ARG=%~2"
shift
shift
goto scan
:scanned
set "AB_ARG="

if not defined AB_MISSING_VAL goto args_ok
>&2 echo Invalid argument: --user-config, --program-root, and --python-exe require a non-empty path.
set "AB_RC=2"
goto fail_exit
:args_ok

set "AB_SERVER="
set "AB_UC="
if not defined AB_PROG goto bad_program
set "AB_SERVER=%AB_PROG%\server.py"
set "AB_UC=%AB_PROG%\user_config.py"
if not exist "%AB_SERVER%" goto bad_program
if not exist "%AB_UC%" goto bad_program
goto have_program
:bad_program
>&2 echo Agent Bridge program files are incomplete: server.py or user_config.py was not found next to start-user.cmd.
>&2 echo Reinstall or re-copy the whole Agent Bridge program folder, then run start-user.cmd again.
set "AB_RC=2"
goto fail_exit
:have_program

rem --- Per-user settings path (same order as start-user.ps1) ---
if not defined AB_HAS_CFG_FLAG if defined BRIDGE_USER_CONFIG set "AB_CFG=%BRIDGE_USER_CONFIG%"
set "AB_CFG_DEFAULT="
if not defined AB_HAS_CFG_FLAG if not defined AB_CFG if defined LOCALAPPDATA set "AB_CFG_DEFAULT=1"
if defined AB_CFG_DEFAULT set "AB_CFG=%LOCALAPPDATA%\AgentBridge\user-config.json"
if defined AB_CFG goto have_cfg_path
if defined AB_HELP goto skip_cfg_dir
>&2 echo Per-user configuration path could not be determined: pass --user-config PATH or set BRIDGE_USER_CONFIG ^(LOCALAPPDATA is unset^).
set "AB_RC=2"
goto fail_exit
:have_cfg_path
set "AB_CFGDIR="
for %%I in ("%AB_CFG%") do set "AB_CFGDIR=%%~dpI"
if defined AB_CFGDIR if "%AB_CFGDIR:~-1%"=="\" set "AB_CFGDIR=%AB_CFGDIR:~0,-1%"
:skip_cfg_dir

rem --- Python runtime (per-user venv; nothing is downloaded or installed here) ---
set "AB_PY="
if defined AB_HAS_PY_FLAG set "AB_PY=%AB_PY_ARG%"
if defined AB_HAS_PY_FLAG goto have_py
if defined BRIDGE_PYTHON_EXE set "AB_PY=%BRIDGE_PYTHON_EXE%"
if defined AB_PY goto have_py
if defined AB_CFGDIR if exist "%AB_CFGDIR%\.venv\Scripts\python.exe" set "AB_PY=%AB_CFGDIR%\.venv\Scripts\python.exe"
if not defined AB_PY if defined LOCALAPPDATA if exist "%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe" set "AB_PY=%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe"
if not defined AB_PY if exist "%AB_PROG%\.venv\Scripts\python.exe" set "AB_PY=%AB_PROG%\.venv\Scripts\python.exe"
if not defined AB_PY goto no_python
:have_py
if not exist "%AB_PY%" goto no_python

set "AB_PYCON=%AB_PY%"
for %%I in ("%AB_PY%") do if /i "%%~nxI"=="pythonw.exe" set "AB_PYCON=%%~dpIpython.exe"
if not exist "%AB_PYCON%" goto no_python

rem --- Single-process preflight and production server launch ---
"%AB_PYCON%" -B -P "%AB_UC%" launch-server --program-root "%AB_PROG%" -- %*
set "AB_RC=%ERRORLEVEL%"
if "%AB_RC%"=="23" goto pre_old
if "%AB_RC%"=="24" goto pre_modules
if "%AB_RC%"=="9009" goto pre_broken
if "%AB_RC%"=="103" goto pre_broken
if "%AB_RC%"=="-1073741515" goto pre_broken
goto fail_exit

:pre_broken
>&2 echo The Python runtime used by Agent Bridge could not start ^(exit code %AB_RC%^): "%AB_PYCON%"
>&2 echo Its base Python installation may have been removed or moved.
goto prereq_steps
:pre_old
>&2 echo The Python runtime used by Agent Bridge is older than 3.12: "%AB_PYCON%"
goto prereq_steps
:pre_modules
>&2 echo The Python runtime used by Agent Bridge is missing the modules listed above: "%AB_PYCON%"
goto prereq_steps

:no_python
>&2 echo Agent Bridge could not find its Python runtime for this Windows user.
if defined AB_HAS_PY_FLAG >&2 echo --python-exe points to a missing file: "%AB_PY_ARG%"
if not defined AB_HAS_PY_FLAG if defined BRIDGE_PYTHON_EXE >&2 echo BRIDGE_PYTHON_EXE points to a missing file: "%BRIDGE_PYTHON_EXE%"
>&2 echo Looked for .venv\Scripts\python.exe in:
if defined AB_CFGDIR >&2 echo   "%AB_CFGDIR%"
if defined LOCALAPPDATA if not defined AB_CFG_DEFAULT >&2 echo   "%LOCALAPPDATA%\AgentBridge"
>&2 echo   "%AB_PROG%"

:prereq_steps
>&2 echo.
>&2 echo To fix this as the current user ^(no administrator rights needed^):
>&2 echo   1. Install Python 3.12 or later for this user from https://www.python.org/downloads/windows/
>&2 echo      ^(include "tcl/tk"; the Microsoft Store "python" alias is not enough^).
>&2 echo   2. In a Command Prompt, create the per-user environment:
>&2 echo        py -3 -m venv "%%LOCALAPPDATA%%\AgentBridge\.venv"
>&2 echo        "%%LOCALAPPDATA%%\AgentBridge\.venv\Scripts\python.exe" -m pip install -r "%AB_PROG%\requirements.txt"
>&2 echo   3. Run AgentBridge.cmd for first-time setup, then run start-user.cmd again.
>&2 echo See the README section "First run on Windows" for details.
set "AB_RC=2"

:fail_exit
endlocal & exit /b %AB_RC%
