@echo off
setlocal
set BRAND=%1
if "%BRAND%"=="" set BRAND=kt
echo Applying brand pack %BRAND%...
backend\venv\Scripts\python.exe scripts\apply_brand.py %BRAND%
if errorlevel 1 exit /b 1
call build_exe.bat
if errorlevel 1 exit /b 1
call license-manager\build_exe.bat
if errorlevel 1 exit /b 1
if /I not "%BRAND%"=="kt" (
  backend\venv\Scripts\python.exe scripts\scan_brand_leaks.py frontend\build
  if errorlevel 1 exit /b 1
)
echo Brand build complete for %BRAND%
