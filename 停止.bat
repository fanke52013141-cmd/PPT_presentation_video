@echo off
setlocal EnableExtensions
cd /d "%~dp0"
if exist "%~dp0runtime\python\python.exe" goto portable
if exist "%~dp0.venv\Scripts\python.exe" goto venv
py -3.13 "%~dp0start_server.py" --stop
exit /b %errorlevel%
:portable
"%~dp0runtime\python\python.exe" "%~dp0start_server.py" --stop
exit /b %errorlevel%
:venv
"%~dp0.venv\Scripts\python.exe" "%~dp0start_server.py" --stop
exit /b %errorlevel%
