@echo off
REM ==========================================================================
REM  Start the local PlayFab replay backend on 127.0.0.1:8080.
REM  Pass a .saz path to override the default capture.
REM ==========================================================================
setlocal
set "PY=C:\Program Files\Python314\python.exe"
if not exist "%PY%" set "PY=python"

set "SAZ=%~1"
if "%SAZ%"=="" set "SAZ=%USERPROFILE%\Downloads\Warlander_Manifest_832939599428164527_API_Complete.saz"

REM Port 8099 (Fiddler Classic already uses 8080 on this machine).
"%PY%" "%~dp0backend\saz_backend.py" "%SAZ%" --host 127.0.0.1 --port 8099
endlocal
