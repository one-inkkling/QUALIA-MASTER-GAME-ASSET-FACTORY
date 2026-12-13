@echo off
setlocal EnableExtensions
title QUALIA Studio
cd /d "%~dp0"
echo.
echo  ================================================================
echo    QUALIA STUDIO  -  one-click launcher
echo    Opens in its own desktop window (engine on 127.0.0.1:8717)
echo  ================================================================
echo.

set "VENV=%~dp0.venv"
set "PYEXE=%VENV%\Scripts\python.exe"
if exist "%PYEXE%" goto have_venv

rem ---------- find a Python 3.10+ ----------
set "PYCMD="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3"
if defined PYCMD goto have_python
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if not errorlevel 1 set "PYCMD=python"
if defined PYCMD goto have_python

echo  Python was not found. Installing Python 3.12 automatically (one time)...
winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PYCMD="%LOCALAPPDATA%\Programs\Python\Python312\python.exe""
if defined PYCMD goto have_python
py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3"
if defined PYCMD goto have_python
echo.
echo  Could not install Python automatically.
echo  Install Python 3.12 from https://www.python.org/downloads/ (tick "Add to PATH"),
echo  then double-click START_QUALIA_STUDIO.bat again.
goto end

:have_python
echo  [1/4] Creating the private Python environment (.venv) ...
%PYCMD% -m venv "%VENV%"
if errorlevel 1 goto fail_venv

:have_venv
if exist "%VENV%\.qualia_deps_v4" goto deps_ok
echo  [2/4] Installing packages (first run only - needs internet once) ...
"%PYEXE%" -m pip install --upgrade pip >nul 2>nul
"%PYEXE%" -m pip install fastapi "uvicorn[standard]" websockets opencv-python numpy pillow requests python-multipart pywebview trimesh scipy fast-simplification
if errorlevel 1 goto fail_pip
echo ok> "%VENV%\.qualia_deps_v4"
echo        optional: AI clothing segmentation (rembg) ...
"%PYEXE%" -m pip install rembg onnxruntime
if errorlevel 1 echo        rembg could not be installed - the built-in OpenCV method will be used instead.
echo        optional: mesh tools for the existing compiler API ...
"%PYEXE%" -m pip install trimesh shapely scipy mapbox-earcut
if errorlevel 1 echo        mesh tools could not be installed - the legacy /api routes stay off, everything else works.
echo        background: building 4K realistic skin maps (pores, wrinkles, SSS) ...
start "QUALIA skin maps" /min /low "%PYEXE%" qualia_skin_maps.py --size 4096
goto addon

:deps_ok
echo  [2/4] Packages already installed (works offline).

:addon
echo  [3/4] Registering the QUALIA Blender add-on ...
"%PYEXE%" qualia_local_bridge.py --install-addon

echo  [4/4] Starting the Coordinator ^& App Broker (127.0.0.1:8700, minimized) and QUALIA Studio ...
start "Coordinator & App Broker" /min "%PYEXE%" coordinator\broker_server_v2.py --no-browser
echo.
echo        Close the QUALIA Studio window to stop the studio.
echo        The broker keeps running in its own minimized window; close that window to stop it.
echo.
"%PYEXE%" qualia_local_bridge.py %*
echo.
echo  QUALIA Studio stopped.
goto end

:fail_venv
echo.
echo  Could not create the Python environment. Make sure this folder is not read-only.
goto end

:fail_pip
echo.
echo  Package installation failed. The first run needs an internet connection.
echo  Connect once, then double-click START_QUALIA_STUDIO.bat again.
goto end

:end
echo.
pause
endlocal
