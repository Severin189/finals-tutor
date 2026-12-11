@echo off
setlocal
set "dshPython=%LOCALAPPDATA%\Programs\DeepSeek Harness\resources\runtime\primary-runtime\dependencies\python\python.exe"
if not exist "%dshPython%" goto system_python
"%dshPython%" "%~dp0preview_dsh_market.py"
goto done
:system_python
where python.exe >nul 2>nul
if errorlevel 1 goto launcher
python.exe "%~dp0preview_dsh_market.py"
goto done
:launcher
py -3 "%~dp0preview_dsh_market.py"
:done
if errorlevel 1 pause
