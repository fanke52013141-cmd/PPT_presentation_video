@echo off
chcp 65001 >nul
title PPT Visualization Studio
setlocal EnableExtensions

REM ---- use this shortcut's installation, not the caller working directory ----
set "PROJ=%~dp0"
if "%PROJ:~-1%"=="\" set "PROJ=%PROJ:~0,-1%"
cd /d "%PROJ%"
set "VENV=%PROJ%\.venv\Scripts\python.exe"

REM ---- ffmpeg discovery ----
set "FF_FOUND=0"
if defined PPT_STUDIO_FFMPEG_DIR (
  if exist "%PPT_STUDIO_FFMPEG_DIR%\ffmpeg.exe" if exist "%PPT_STUDIO_FFMPEG_DIR%\ffprobe.exe" set "FF_FOUND=1"
)
if %FF_FOUND%==0 (
  if exist "%PROJ%\tools\ffmpeg\bin\ffmpeg.exe" if exist "%PROJ%\tools\ffmpeg\bin\ffprobe.exe" (
    set "PPT_STUDIO_FFMPEG_DIR=%PROJ%\tools\ffmpeg\bin"
    set "FF_FOUND=1"
  )
)
if %FF_FOUND%==0 (
  where ffmpeg >nul 2>nul
  if not errorlevel 1 (
    where ffprobe >nul 2>nul
    if not errorlevel 1 set "FF_FOUND=2"
  )
)
if %FF_FOUND%==1 (
  set "PATH=%PPT_STUDIO_FFMPEG_DIR%;%PATH%"
  echo [ffmpeg] using %PPT_STUDIO_FFMPEG_DIR%
) else if %FF_FOUND%==2 (
  for /f "delims=" %%F in ('where ffmpeg') do set "PPT_STUDIO_FFMPEG_DIR=%%~dpF"
  echo [ffmpeg] using PATH: %PPT_STUDIO_FFMPEG_DIR%
) else (
  echo [warn] ffmpeg not found; video color validation / export may fail.
)

py -3.13 "%PROJ%\scripts\bootstrap_dev_environment.py"
if errorlevel 1 (
  echo [error] environment setup did not finish. Re-run this launcher to retry.
  pause
  exit /b 1
)

REM ---- subtitle design fonts: register for the current user (idempotent) ----
REM Remotion resolves subtitle fonts by CSS family NAME only, so the bundled
REM design fonts must exist in the Windows font table or rendering silently
REM falls back to Microsoft YaHei. Failures here must not block startup.
if exist "%PROJ%\scripts\portable_install_fonts.ps1" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%PROJ%\scripts\portable_install_fonts.ps1" -Quiet
)

set "PYTHONPATH=%PROJ%"

if not defined PPT_STUDIO_PORT set "PPT_STUDIO_PORT=8000"

REM ---- digital human service (separate window, default :9001) ----
if not defined PPT_DIGITAL_HUMAN_PORT set "PPT_DIGITAL_HUMAN_PORT=9001"
REM ---- use the independent InfiniteTalk asset directory when it exists ----
if not defined PPT_STUDIO_ASSETS_DIR set "PPT_STUDIO_ASSETS_DIR=D:\PPT_Studio_Assets"
if not defined PPT_DIGITAL_HUMAN_COMFYUI_WORKFLOW set "PPT_DIGITAL_HUMAN_COMFYUI_WORKFLOW=%PPT_STUDIO_ASSETS_DIR%\InfiniteTalk_TTS\InfiniteTalk\workflow\infinitetalk-数字人_api_windows-compatible.json"
if exist "%PPT_DIGITAL_HUMAN_COMFYUI_WORKFLOW%" (
  set "PPT_DIGITAL_HUMAN_BACKEND=comfyui"
  set "PPT_DIGITAL_HUMAN_MOCK=0"
  echo [digital-human] InfiniteTalk workflow: %PPT_DIGITAL_HUMAN_COMFYUI_WORKFLOW%
) else (
  if not defined PPT_DIGITAL_HUMAN_MOCK set "PPT_DIGITAL_HUMAN_MOCK=1"
  echo [digital-human] InfiniteTalk workflow not found; fallback mode=%PPT_DIGITAL_HUMAN_MOCK%
)
echo [server] Keep this window open. Press Ctrl+C to stop the service.
"%VENV%" "%PROJ%\start_server.py" --open-browser --with-presenter
if errorlevel 1 (
  echo [error] server exited with an error. See output above.
  pause
)
endlocal
