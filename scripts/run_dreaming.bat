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
echo [*] cerebellum dreaming, layered consolidation: session -^> experience -^> knowledge
%PY% .deepcode\skills\deepcode-cerebellum\cerebellum_cli.py dreaming --kind session
%PY% .deepcode\skills\deepcode-cerebellum\cerebellum_cli.py dreaming --kind experience
%PY% .deepcode\skills\deepcode-cerebellum\cerebellum_cli.py dreaming --kind knowledge
echo [*] done
exit /b 0
