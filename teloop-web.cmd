@echo off
setlocal
pushd "%~dp0" || exit /b 1
call "%~dp0teloop.cmd" web %*
if errorlevel 1 pause
popd
