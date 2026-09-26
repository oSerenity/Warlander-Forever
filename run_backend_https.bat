@echo off
REM ==========================================================================
REM  Start the local PlayFab backend as HTTPS on port 443, for the hosts-file
REM  redirect method (hosts maps 2377d.playfabapi.com -> 127.0.0.1).
REM  No Fiddler needed. Make sure Fiddler capture is OFF so it doesn't intercept.
REM  Pass a .saz path to override the default capture.
REM ==========================================================================
setlocal
set "PY=C:\Program Files\Python314\python.exe"
if not exist "%PY%" set "PY=python"

set "SAZ=%~1"
if "%SAZ%"=="" set "SAZ=%USERPROFILE%\Downloads\Warlander_Manifest_832939599428164527_API_Complete.saz"

"%PY%" "%~dp0backend\saz_backend.py" "%SAZ%" --https --host 127.0.0.1 --port 443
endlocal
