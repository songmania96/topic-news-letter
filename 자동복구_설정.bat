@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0"
if errorlevel 1 goto directory_error
if not exist "logs" mkdir "logs"
if not exist "logs" goto log_error
set "BOOT_LOG=%CD%\logs\recovery-setup-bootstrap.log"
>>"%BOOT_LOG%" echo [%DATE% %TIME%] Starting recovery setup
set "PY_EXE="
set "PY_ARGS="
if defined CO2_NEWS_PYTHON call :try_python "%CO2_NEWS_PYTHON%" ""
if defined PY_EXE goto run
call :try_python "py" "-3"
if defined PY_EXE goto run
call :try_python "python" ""
if defined PY_EXE goto run
call :try_python "%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" ""
if defined PY_EXE goto run
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if not defined PY_EXE call :try_python "%%~fD\python.exe" ""
if defined PY_EXE goto run
echo.
echo Python 3.10 or newer could not be started.
echo No software or system settings have been changed.
echo Install Python from python.org, then open this file again.
echo Or set CO2_NEWS_PYTHON to an existing Python executable.
echo Log: "%BOOT_LOG%"
>>"%BOOT_LOG%" echo ERROR: No usable Python 3.10 or newer.
goto failure

:try_python
if "%~1"=="" exit /b 1
"%~1" %~2 -X utf8 -I -c "import sys; print(sys.executable, sys.version); sys.exit(0 if sys.version_info >= (3,10) else 1)" >>"%BOOT_LOG%" 2>&1
if errorlevel 1 exit /b 1
set "PY_EXE=%~1"
set "PY_ARGS=%~2"
exit /b 0

:run
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
"%PY_EXE%" %PY_ARGS% -X utf8 -I "%CD%\recovery_setup.py"
if errorlevel 1 goto run_failure
popd
endlocal
exit /b 0

:run_failure
rem Python has already displayed its error and paused once.
popd
endlocal
exit /b 1

:directory_error
echo Cannot open the program folder. Extract the full ZIP first.
goto failure

:log_error
echo Cannot write the logs folder. Check folder write access.
goto failure

:failure
echo.
echo Recovery setup could not start. Error details are in the logs folder.
echo This window stays open so you can read the error.
pause
popd
endlocal
exit /b 1
