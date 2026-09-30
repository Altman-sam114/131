@echo off
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
if "%PYTHON_BIN%"=="" set PYTHON_BIN=python
"%PYTHON_BIN%" start_service.py %*
