@echo off
chcp 65001 >nul
title Deep Code Cerebellum Dreaming - install scheduled task
echo Creates a Windows scheduled task: layered dreaming consolidation daily at 02:00.
echo Edit the /st argument below to change the run time.
echo ASCII-only file on purpose: cmd.exe desyncs on UTF-8 batch files.
echo.
echo Right-click this file and choose "Run as administrator".
pause

schtasks /create /tn "DeepCode Cerebellum Dreaming" /tr "%~dp0run_dreaming.bat" /sc daily /st 02:00 /rl highest /f

if %errorlevel% == 0 (
    echo.
    echo [OK] Task created: run_dreaming.bat daily at 02:00
) else (
    echo.
    echo [FAIL] Create failed - run this file as administrator.
)
pause
