@echo off
chcp 65001 >nul
title Deep Code Cerebellum Dreaming Verifier - install scheduled task
echo Creates a Windows scheduled task: prediction-error driven dreaming daily at 03:30
echo (verifier ledger miss above threshold -^> experience consolidation queue).
echo Edit the /st argument below to change the run time.
echo ASCII-only file on purpose: cmd.exe desyncs on UTF-8 batch files.
echo.
echo Right-click this file and choose "Run as administrator".
pause

schtasks /create /tn "DeepCode Cerebellum Dreaming Verifier" /tr "%~dp0run_dreaming_verifier.bat" /sc daily /st 03:30 /rl highest /f

if %errorlevel% == 0 (
    echo.
    echo [OK] Task created: run_dreaming_verifier.bat daily at 03:30
) else (
    echo.
    echo [FAIL] Create failed - run this file as administrator.
)
pause
