@echo off
REM ==========================================================================
REM  Deploy the proxy next to warlander.exe.
REM   1. copies the genuine system d3d12.dll  to  d3d12_real.dll
REM   2. copies our build\d3d12.dll           to  d3d12.dll
REM   3. copies proxy.ini                      to  proxy.ini  (if absent)
REM
REM  Usage:  install.bat "C:\path\to\warlander\folder"
REM          (defaults to two levels up from tools\proxy)
REM ==========================================================================
setlocal

set "GAME=%~1"
if "%GAME%"=="" set "GAME=%~dp0..\.."
for %%I in ("%GAME%") do set "GAME=%%~fI"

if not exist "%GAME%\warlander.exe" (
    echo [!] warlander.exe not found in: %GAME%
    echo     Pass the game folder explicitly:  install.bat "C:\path\to\game"
    exit /b 1
)

if not exist "%~dp0build\d3d12.dll" (
    echo [!] build\d3d12.dll missing - run build.bat first.
    exit /b 1
)

echo [*] Game folder: %GAME%

REM 1) genuine system d3d12.dll  ==>  d3d12_real.dll
REM    Re-copy if missing OR if the existing file is too small to be a real DLL
REM    (guards against an earlier broken install that left a stub there).
set "NEEDREAL=1"
if exist "%GAME%\d3d12_real.dll" (
    for %%I in ("%GAME%\d3d12_real.dll") do if %%~zI GEQ 100000 set "NEEDREAL=0"
)
if "%NEEDREAL%"=="0" (
    echo [=] d3d12_real.dll already valid, leaving it.
) else (
    copy /y "%WINDIR%\System32\d3d12.dll" "%GAME%\d3d12_real.dll" >nul
    if errorlevel 1 ( echo [!] Could not copy system d3d12.dll & exit /b 1 )
    echo [+] Copied genuine d3d12.dll to d3d12_real.dll
)

REM 2) proxy
copy /y "%~dp0build\d3d12.dll" "%GAME%\d3d12.dll" >nul
if errorlevel 1 ( echo [!] Could not copy proxy d3d12.dll & exit /b 1 )
echo [+] Installed proxy d3d12.dll

REM 3) config
if exist "%GAME%\proxy.ini" (
    echo [=] proxy.ini already present, leaving your settings.
) else (
    copy /y "%~dp0proxy.ini" "%GAME%\proxy.ini" >nul
    echo [+] Installed proxy.ini
)

echo.
echo [+] Done. Launch warlander.exe - the Warlander Proxy log window will appear.
echo     To uninstall: delete d3d12.dll from the game folder.
endlocal
