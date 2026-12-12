@echo off
setlocal EnableExtensions
title Coordinator & App Broker
cd /d "%~dp0"
echo.
echo  ================================================================
echo    COORDINATOR ^& APP BROKER  -  ecosystem spine on 127.0.0.1:8700
echo    Dashboard opens in your browser. Close this window to stop it.
echo  ================================================================
echo.
set "VENV=%~dp0.venv"
set "PYEXE=%VENV%\Scripts\python.exe"
if exist "%PYEXE%" goto run
set "PYCMD="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3"
if not defined PYCMD python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if not defined PYCMD if not errorlevel 1 set "PYCMD=python"
if not defined PYCMD (
  echo  Python 3.10+ was not found. Run START_QUALIA_STUDIO.bat once ^(it installs Python^), or install it from python.org.
  goto end
)
%PYCMD% -m venv "%VENV%"
if errorlevel 1 goto end

:run
"%PYEXE%" -c "import fastapi, uvicorn" >nul 2>nul
if errorlevel 1 (
  echo  Installing the broker's two packages ^(first run only - needs internet once^) ...
  "%PYEXE%" -m pip install fastapi "uvicorn[standard]"
  if errorlevel 1 goto end
)
"%PYEXE%" coordinator\broker_server_v2.py %*

:end
echo.
pause
endlocal
