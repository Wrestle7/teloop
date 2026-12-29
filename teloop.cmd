@echo off
setlocal
set "PYTHONUTF8=1"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
set "PY=python"
for %%I in (conda.exe) do set "CONDA_BIN=%%~$PATH:I"
if defined CONDA_BIN for %%I in ("%CONDA_BIN%") do if exist "%%~dpI..\envs\agentforge\python.exe" set "PY=%%~dpI..\envs\agentforge\python.exe"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
"%PY%" -m agent_harness.cli %*
exit /b %errorlevel%
