@echo off
setlocal
set BRAND=%1
if "%BRAND%"=="" set BRAND=demo
backend\venv\Scripts\python.exe scripts\export_source.py %BRAND%
