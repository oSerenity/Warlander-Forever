@echo off
REM ==========================================================================
REM  Build denuvo-anti-cheat-api-stub.dll  (no-op Denuvo AC integration stub)
REM  Produces:  build\denuvo-anti-cheat-api-stub.dll
REM ==========================================================================
setlocal
set "VCVARS=C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat"
if not exist "%VCVARS%" ( echo [!] vcvars64.bat not found & exit /b 1 )
call "%VCVARS%" >nul
cd /d "%~dp0"
if not exist build mkdir build
echo [*] Compiling denuvo-anti-cheat-api-stub.dll ...
cl /nologo /LD /O2 /MT /EHsc /std:c++17 /W3 /DWIN32_LEAN_AND_MEAN /D_CRT_SECURE_NO_WARNINGS ^
   denuvo_stub.cpp /Fo:build\ /Fe:build\denuvo-anti-cheat-api-stub.dll ^
   /link /DLL
if errorlevel 1 ( echo [!] Build failed. & exit /b 1 )
del /q build\denuvo_stub.obj build\denuvo-anti-cheat-api-stub.exp build\denuvo-anti-cheat-api-stub.lib 2>nul
echo [+] Built build\denuvo-anti-cheat-api-stub.dll
endlocal
