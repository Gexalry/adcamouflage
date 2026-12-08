@echo off
REM Render from a terminal on Windows.
REM   scripts\proteusflow.bat mutate clip.mp4 --preset balanced --overlay logo.png

set "ROOT=%~dp0.."
set "PY=%ROOT%\.venv\Scripts\python.exe"

if not exist "%PY%" (
  echo.
  echo   ProteusFlow has no virtualenv yet. From the repository root:
  echo.
  echo     py -3 -m venv .venv
  echo     .venv\Scripts\pip install -r backend\requirements.txt
  echo.
  echo   ffmpeg must also be on PATH.
  echo.
  exit /b 1
)

cd /d "%ROOT%\backend"
"%PY%" -m app.agent_tool %*
exit /b %ERRORLEVEL%
