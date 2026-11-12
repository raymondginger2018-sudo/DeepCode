@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
rem Prediction-error driven dreaming (Memento 3 error-axis proxy): verifier
rem ledger predict+observe miss above threshold -> experience consolidation.
rem ASCII-only on purpose: cmd.exe batch parsing of UTF-8 files with multibyte
rem chars desyncs the line reader and executes garbage commands. Keep this
rem file pure ASCII; the Python child prints Chinese under chcp 65001.
rem Repo root = parent of this script's directory; never hardcode an absolute path.
cd /d "%~dp0.."
if errorlevel 1 (
    echo [X] cd to repo root failed: %~dp0..
    exit /b 2
)
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python3 >nul 2>nul && set "PY=python3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
    echo [X] no python interpreter found: py / python3 / python not on PATH
    exit /b 2
)
echo [*] dreaming_from_verifier: verifier ledger -^> experience consolidation
rem Thresholds come from env (CEREBELLUM_VERIFIER_ERROR_THRESHOLD /
rem CEREBELLUM_VERIFIER_MIN_OBSERVED); no hardcoded params here.
%PY% .deepcode\skills\deepcode-cerebellum\cerebellum_cli.py dreaming_from_verifier
set "RC=%errorlevel%"
if not "%RC%"=="0" (
    echo [X] dreaming_from_verifier failed rc=%RC%
    exit /b %RC%
)
echo [*] done
exit /b 0
