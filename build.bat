@echo off
REM ==========================================================================
REM  Build the Warlander d3d12.dll proxy (network redirect + D3D12 overlay).
REM  Produces:  build\d3d12.dll
REM ==========================================================================
setlocal

set "VCVARS=C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat"
if not exist "%VCVARS%" (
    echo [!] vcvars64.bat not found at:
    echo     %VCVARS%
    echo     Edit build.bat and point VCVARS at your Visual Studio install.
    exit /b 1
)
call "%VCVARS%" >nul
if errorlevel 1 ( echo [!] Failed to initialise the MSVC environment. & exit /b 1 )

cd /d "%~dp0"
if not exist build mkdir build

set "TP=thirdparty"
set "IMGUI=%TP%\imgui"
set "KIERO=%TP%\kiero"
set "MH=%KIERO%\minhook\src"

echo [*] Compiling d3d12.dll (proxy + ImGui overlay) ...
cl /nologo /LD /O2 /MT /EHsc /std:c++17 /W3 ^
   /DWIN32_LEAN_AND_MEAN /D_CRT_SECURE_NO_WARNINGS ^
   /I"%IMGUI%" /I"%IMGUI%\backends" /I"%KIERO%" ^
   d3d12_proxy.cpp ^
   "%IMGUI%\imgui.cpp" "%IMGUI%\imgui_draw.cpp" "%IMGUI%\imgui_tables.cpp" ^
   "%IMGUI%\imgui_widgets.cpp" ^
   "%IMGUI%\backends\imgui_impl_dx12.cpp" "%IMGUI%\backends\imgui_impl_win32.cpp" ^
   "%KIERO%\kiero.cpp" ^
   "%MH%\hook.c" "%MH%\buffer.c" "%MH%\trampoline.c" "%MH%\hde\hde64.c" ^
   /Fo:build\ /Fd:build\ ^
   /link /DLL /OUT:build\d3d12.dll ^
   winhttp.lib d3d12.lib dxgi.lib user32.lib gdi32.lib

if errorlevel 1 ( echo [!] Build failed. & exit /b 1 )

del /q build\*.obj build\*.exp build\*.lib build\*.pdb 2>nul
del /q d3d12_proxy.exp d3d12_proxy.lib 2>nul
echo.
echo [+] Built  build\d3d12.dll
echo     Next:  install.bat  then launch warlander.exe (INSERT toggles the overlay)
endlocal
