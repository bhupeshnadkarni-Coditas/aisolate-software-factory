@echo off

rem Starts the factory control screen and opens it in the browser.

rem Double-click this file, or run:  start-dashboard.bat [port]

rem Close this window (or press Ctrl+C) to stop the dashboard.



setlocal

cd /d "%~dp0"

if "%~1"=="--open-when-ready" goto open_when_ready

set "PORT=%~1"

if "%PORT%"=="" set "PORT=5050"

set "PYTHONIOENCODING=utf-8"

title Software Factory dashboard - port %PORT%



where uv >nul 2>nul

if errorlevel 1 (

  echo uv was not found on PATH. Install it from https://docs.astral.sh/uv/ and try again.

  pause

  exit /b 1

)



rem Already running on this port? Just open the browser.

netstat -ano | findstr /r /c:":%PORT% .*LISTENING" >nul

if not errorlevel 1 (

  echo Something is already listening on port %PORT% - opening it in the browser.

  start "" "http://localhost:%PORT%"

  ping -n 4 127.0.0.1 >nul

  exit /b 0

)



rem Open the browser once the server is actually listening (first start can take a while).

start "" /b cmd /c call "%~f0" --open-when-ready %PORT%



rem The event profile (problem repo, pnpm, Postgres, delivery to main) is used when it exists.
set "PROFILE_ARG="
if exist "profiles\event.yaml" set "PROFILE_ARG=--profile profiles/event.yaml"
uv run factory dashboard --port %PORT% %PROFILE_ARG%



echo.

echo Dashboard stopped.

pause

exit /b 0



:open_when_ready

rem Wait up to ~60 s for the server, then open the browser.

for /l %%i in (1,1,60) do (

  netstat -ano | findstr /r /c:":%~2 .*LISTENING" >nul && (start "" "http://localhost:%~2" & exit /b 0)

  ping -n 2 127.0.0.1 >nul

)

echo The dashboard did not start within a minute - check the messages above.

exit /b 1

