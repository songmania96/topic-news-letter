@echo off
setlocal DisableDelayedExpansion
set "MOBILE_PAUSE_ON_FAILURE=1"
for %%A in (%*) do if /I "%%~A"=="--check" set "MOBILE_PAUSE_ON_FAILURE="
for %%A in (%*) do if /I "%%~A"=="--help" set "MOBILE_PAUSE_ON_FAILURE="
for %%A in (%*) do if /I "%%~A"=="-h" set "MOBILE_PAUSE_ON_FAILURE="
chcp 65001 >nul
pushd "%~dp0"
if errorlevel 1 goto directory_error
if not exist "logs" mkdir "logs"
if not exist "logs" goto log_error
set "BOOT_LOG=%CD%\logs\mobile-launcher-bootstrap.log"
>>"%BOOT_LOG%" echo [%DATE% %TIME%] Starting mobile reader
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
"%PY_EXE%" %PY_ARGS% -X utf8 -I "%CD%\mobile_launcher.py" --wait-on-exit %*
if errorlevel 1 goto failure
popd
endlocal
exit /b 0

:directory_error
echo Cannot open the program folder. Extract the full ZIP first.
goto failure

:log_error
echo Cannot write the logs folder. Check folder write access.
goto failure

:failure
echo.
echo The mobile reader could not start. Error details are in the logs folder.
if defined MOBILE_PAUSE_ON_FAILURE echo This window stays open so you can read the error.
if defined MOBILE_PAUSE_ON_FAILURE pause
popd
endlocal
exit /b 1
