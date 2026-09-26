@echo off
REM Warlander local PlayFab backend with a live API-call window.
REM Dual-stack HTTPS on 443 (serves both 127.0.0.1 and ::1).
setlocal
set "PY=C:\Program Files\Python314\python.exe"
if not exist "%PY%" set "PY=python"
set "SAZ=C:\Users\owner\Downloads\Warlander_Manifest_832939599428164527_API_Complete.saz"
REM WL_RAW=1 serves the exact captured bytes (EXPIRED token + captured Steam id).
REM Leave it OFF so tokens are re-stamped fresh and idi is remapped to this user.
REM set "WL_RAW=1"
title Warlander backend (live)
"%PY%" -u "%~dp0saz_backend.py" "%SAZ%" --https --host :: --port 443 --gui
endlocal
