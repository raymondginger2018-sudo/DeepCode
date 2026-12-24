@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
rem ASCII-only on purpose: cmd.exe batch parsing of UTF-8 (chcp 65001) files
rem with multibyte chars desyncs the line reader and executes garbage commands.
rem Keep this file pure ASCII; the Python child prints Chinese fine under
rem chcp 65001 + PYTHONIOENCODING=utf-8.
rem Repo root = parent of this script's directory; never hardcode an absolute path
rem (repo moves would silently run the task against a stale directory).
cd /d "%~dp0.."
if errorlevel 1 (
    echo [X] cd to repo root failed: %~dp0..
    exit /b 2
)
rem Interpreter: py -3 first (PATH python may be the Windows Store stub),
rem then python3, then python.
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python3 >nul 2>nul && set "PY=python3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
    echo [X] no python interpreter found: py / python3 / python not on PATH
    exit /b 2
)
set "CLI=.deepcode\skills\deepcode-cerebellum\cerebellum_cli.py"
echo [*] cerebellum DREAMING: full sleep cycle (replay -^> consolidate -^> REM -^> reflect -^> journal)
rem The full-cycle subcommand needs the copy that has cerebellum_dreaming.py.
rem If this copy predates it, fall back to the three layered consolidation calls.
%PY% %CLI% dream --help >nul 2>nul
if errorlevel 1 goto layered
%PY% %CLI% dream
set "RC=%errorlevel%"
if not "%RC%"=="0" (
    echo [X] dream failed rc=%RC%
    exit /b %RC%
)
echo [*] done
exit /b 0

:layered
echo [!] dream subcommand not available in this copy; falling back to layered consolidation
%PY% %CLI% dreaming --kind session
%PY% %CLI% dreaming --kind experience
%PY% %CLI% dreaming --kind knowledge
echo [*] done
exit /b 0
