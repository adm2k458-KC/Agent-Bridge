@echo off
rem Agent Bridge first-run and daily Windows entrypoint (double-click, Explorer, Start menu or cmd.exe).
rem
rem Runs only cmd.exe and this user's Python virtual environment, so it works when the Windows PowerShell
rem execution policy is Restricted. It does not change any execution policy, does not run PowerShell code,
rem does not request elevation, and never downloads or installs anything by itself.
rem
rem It opens the existing Tray Status UI (tray_status_ui.py), exactly like start-tray.ps1:
rem   - pythonw.exe by default (no console window); python.exe for --snapshot-json and --help;
rem   - per-user settings from --user-config, else BRIDGE_USER_CONFIG, else %LOCALAPPDATA%\AgentBridge;
rem   - Python from <settings folder>\.venv, %LOCALAPPDATA%\AgentBridge\.venv, <program folder>\.venv,
rem     or BRIDGE_PYTHON_EXE when set;
rem   - on the first run (no per-user settings yet) it also opens Guided Orca Setup.
rem All arguments are passed unchanged to tray_status_ui.py:
rem   --user-config PATH  --state-dir PATH  --start-minimized  --no-activate  --snapshot-json
rem   --guided-orca-setup  --refresh-ms N  --orca-exe PATH  --help
rem Use the space-separated form (--user-config "E:\My Bridge\user-config.json").
setlocal EnableExtensions DisableDelayedExpansion

set "PYTHONPATH="
set "PYTHONSAFEPATH="
set "PYTHONHOME="
set "PYTHONSTARTUP="
set "ORCA_MCP_BEARER_TOKEN="

set "AB_PROG=%~dp0"
if "%AB_PROG:~-1%"=="\" set "AB_PROG=%AB_PROG:~0,-1%"
set "AB_TRAY=%AB_PROG%\tray_status_ui.py"
set "AB_CFG="
set "AB_STATE=%BRIDGE_STATE_DIR%"
set "AB_CONSOLE="
set "AB_GUIDED="
set "AB_MINNOACT="
set "AB_ARGC=0"

:scan
if "%~1"=="" goto scanned
set /a AB_ARGC+=1
set "AB_ARG=%~1"
if /i "%AB_ARG%"=="--user-config" goto scan_cfg
if /i "%AB_ARG%"=="--state-dir" goto scan_state
if /i "%AB_ARG%"=="--snapshot-json" set "AB_CONSOLE=1"
if /i "%AB_ARG%"=="--help" set "AB_CONSOLE=1"
if /i "%AB_ARG%"=="-h" set "AB_CONSOLE=1"
if /i "%AB_ARG%"=="--guided-orca-setup" set "AB_GUIDED=1"
if /i "%AB_ARG%"=="--start-minimized" set "AB_MINNOACT=1"
if /i "%AB_ARG%"=="--no-activate" set "AB_MINNOACT=1"
shift
goto scan
:scan_cfg
set "AB_CFG=%~2"
shift
shift
goto scan
:scan_state
set "AB_STATE=%~2"
shift
shift
goto scan
:scanned
set "AB_ARG="
if exist "%AB_TRAY%" goto have_program
>&2 echo Agent Bridge program files are incomplete: tray_status_ui.py was not found next to AgentBridge.cmd.
>&2 echo Reinstall or re-copy the whole Agent Bridge program folder, then run AgentBridge.cmd again.
set "AB_RC=2"
goto fail
:have_program

rem --- Per-user settings path (same order as start-tray.ps1 and tray_status_ui.py) ---
if not defined AB_CFG if defined BRIDGE_USER_CONFIG set "AB_CFG=%BRIDGE_USER_CONFIG%"
set "AB_CFG_DEFAULT="
if not defined AB_CFG if defined LOCALAPPDATA set "AB_CFG_DEFAULT=1"
if defined AB_CFG_DEFAULT set "AB_CFG=%LOCALAPPDATA%\AgentBridge\user-config.json"
set "AB_CFGDIR="
if defined AB_CFG for %%I in ("%AB_CFG%") do set "AB_CFGDIR=%%~dpI"
if defined AB_CFGDIR if "%AB_CFGDIR:~-1%"=="\" set "AB_CFGDIR=%AB_CFGDIR:~0,-1%"

rem --- Python runtime (per-user venv; nothing is downloaded or installed here) ---
set "AB_PY="
if defined BRIDGE_PYTHON_EXE set "AB_PY=%BRIDGE_PYTHON_EXE%"
if defined AB_PY goto have_py
if defined AB_CFGDIR if exist "%AB_CFGDIR%\.venv\Scripts\python.exe" set "AB_PY=%AB_CFGDIR%\.venv\Scripts\python.exe"
if not defined AB_PY if defined LOCALAPPDATA if exist "%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe" set "AB_PY=%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe"
if not defined AB_PY if exist "%AB_PROG%\.venv\Scripts\python.exe" set "AB_PY=%AB_PROG%\.venv\Scripts\python.exe"
if not defined AB_PY goto no_python
:have_py
if not exist "%AB_PY%" goto no_python

rem Console python.exe for checks and one-shot commands; pythonw.exe (no console) for the window.
set "AB_PYCON=%AB_PY%"
for %%I in ("%AB_PY%") do if /i "%%~nxI"=="pythonw.exe" set "AB_PYCON=%%~dpIpython.exe"
set "AB_PYGUI=%AB_PY%"
for %%I in ("%AB_PY%") do if /i "%%~nxI"=="python.exe" if exist "%%~dpIpythonw.exe" set "AB_PYGUI=%%~dpIpythonw.exe"

rem --- Preflight: Python version and required modules (actionable message instead of a silent exit) ---
if not exist "%AB_PYCON%" goto preflight_done
set "AB_NEED=mcp pydantic"
if not defined AB_CONSOLE set "AB_NEED=mcp pydantic tkinter"
"%AB_PYCON%" -B -P -c "import sys,importlib.util as u;sys.exit(3) if sys.version_info<(3,12) else None;m=[n for n in sys.argv[1:] if u.find_spec(n) is None];print(' '.join(m),file=sys.stderr) if m else None;sys.exit(4 if m else 0)" %AB_NEED%
set "AB_PRE=%ERRORLEVEL%"
if "%AB_PRE%"=="0" goto preflight_done
if "%AB_PRE%"=="3" goto pre_old
if "%AB_PRE%"=="4" goto pre_modules
>&2 echo The Python runtime used by Agent Bridge could not start ^(exit code %AB_PRE%^): "%AB_PYCON%"
>&2 echo Its base Python installation may have been removed or moved.
goto prereq_steps
:pre_old
>&2 echo The Python runtime used by Agent Bridge is older than 3.12: "%AB_PYCON%"
goto prereq_steps
:pre_modules
>&2 echo The Python runtime used by Agent Bridge is missing the modules listed above: "%AB_PYCON%"
goto prereq_steps
:preflight_done

rem --- First run: no per-user settings yet -> also open Guided Orca Setup (only for the visible window) ---
set "AB_FIRST="
if defined AB_CONSOLE goto launch
if defined AB_GUIDED goto launch
if defined AB_STATE goto launch
if defined AB_MINNOACT goto launch
if not defined AB_CFG goto launch
if exist "%AB_CFG%" goto launch
if defined AB_CFG_DEFAULT if exist "%AB_PROG%\.state\fixed-text\orders.sqlite3" goto launch
set "AB_FIRST=--guided-orca-setup"

:launch
if defined AB_CONSOLE goto launch_console
rem The window process gets NUL standard handles, so it never writes into the caller's console or output file.
start "Agent Bridge" "%AB_PYGUI%" -B -P "%AB_TRAY%" %AB_FIRST% %* <nul >nul 2>nul
goto done
:launch_console
"%AB_PYCON%" -B -P "%AB_TRAY%" %*
goto done

:no_python
>&2 echo Agent Bridge could not find its Python runtime for this Windows user.
if defined BRIDGE_PYTHON_EXE >&2 echo BRIDGE_PYTHON_EXE points to a missing file: "%BRIDGE_PYTHON_EXE%"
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
>&2 echo   3. Run AgentBridge.cmd again.
>&2 echo See the README section "First run on Windows" for details.
set "AB_RC=2"
goto fail

:fail
rem Keep the window open when started by double-click (no arguments), so the message can be read.
if not "%AB_ARGC%"=="0" goto fail_exit
setlocal EnableDelayedExpansion
set "AB_CCL=!CMDCMDLINE!"
if /i not "!AB_CCL:/c =!"=="!AB_CCL!" pause
endlocal
:fail_exit
endlocal & exit /b %AB_RC%

:done
endlocal & exit /b %ERRORLEVEL%
