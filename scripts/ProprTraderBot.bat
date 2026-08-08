@echo off
title ProprTraderBot
cd /d "%~dp0.."

rem ============================================================
rem  ProprTraderBot launcher (single-instance, hidden, logging)
rem  Edit PYTHONW below to point at your pythonw.exe (e.g. the
rem  one inside your project venv or uv-managed Python install).
rem  Example: C:\path\to\propr-bot\.venv\Scripts\pythonw.exe
rem ============================================================
set PYTHONW=C:\path\to\propr-bot\.venv\Scripts\pythonw.exe

rem --- single-instance guard: if bot.pid points at a live process, exit ---
if exist bot.pid (
  for /f %%p in (bot.pid) do (
    tasklist /FI "PID eq %%p" 2>nul | findstr "%%p" >nul
    if not errorlevel 1 (
      echo [ProprTraderBot] already running ^(PID %%p^)
      ping -n 2 127.0.0.1 >nul
      exit /b 0
    )
  )
  del bot.pid
)

echo [ProprTraderBot] starting...
start "" /b "%PYTHONW%" -u propr_bot.py >> "%~dp0..\bot_autostart.log" 2>&1
ping -n 2 127.0.0.1 >nul
exit /b 0
