@echo off
rem Visible foreground launcher for the Telegram Automator.
rem
rem Manual use:
rem   "C:\path with spaces\launch-automator.cmd"
rem   "C:\path with spaces\launch-automator.cmd" "D:\custom env with spaces"
rem
rem Task Scheduler action fields for sign-in:
rem   Program/script: C:\Windows\System32\cmd.exe
rem   Add arguments: /d /c ""C:\path with spaces\launch-automator.cmd" "D:\custom env with spaces""
rem   Start in: C:\path with spaces
rem Omit the optional environment argument to use the checkout's .venv.
rem
rem The checkout is the folder holding this file. The selected console Python
rem runs in the foreground and its exit status is returned unchanged. Settings
rem come from the checkout's .env; inherited process values take precedence.

setlocal EnableExtensions DisableDelayedExpansion

set "CHECKOUT=%~dp0"
if "%CHECKOUT:~-1%"=="\" if not "%CHECKOUT:~3%"=="" set "CHECKOUT=%CHECKOUT:~0,-1%"

rem One short per-user diagnostic, replaced on each launch, holds no secrets.
set "DIAG_DIR=%LOCALAPPDATA%\tg-ui-automation"
if not defined LOCALAPPDATA set "DIAG_DIR=%TEMP%\tg-ui-automation"
set "DIAG_FILE=%DIAG_DIR%\launcher-startup.log"
if not exist "%DIAG_DIR%" mkdir "%DIAG_DIR%" >nul 2>nul
> "%DIAG_FILE%" echo [%DATE% %TIME%] launcher started
>>"%DIAG_FILE%" echo checkout: %CHECKOUT%

cd /d "%CHECKOUT%"
if errorlevel 1 goto fail_cwd

if not "%~1"=="" goto have_first
if not "%*"=="" goto fail_usage
set "ENV_DIR="
goto default_interpreter

:have_first
if not "%~2"=="" goto fail_usage
set "ENV_DIR=%~1"
rem Accept only an absolute Windows path: drive letter plus slash, or UNC.
if "%ENV_DIR:~0,2%"=="\\" goto custom_interpreter
if not "%ENV_DIR:~1,1%"==":" goto fail_usage
if "%ENV_DIR:~2,1%"=="\" goto custom_interpreter
if "%ENV_DIR:~2,1%"=="/" goto custom_interpreter
goto fail_usage

:custom_interpreter
if "%ENV_DIR:~-1%"=="\" if not "%ENV_DIR:~3%"=="" set "ENV_DIR=%ENV_DIR:~0,-1%"
if "%ENV_DIR:~-1%"=="/" if not "%ENV_DIR:~3%"=="" set "ENV_DIR=%ENV_DIR:~0,-1%"
set "PYTHON=%ENV_DIR%\Scripts\python.exe"
goto check_interpreter

:default_interpreter
set "PYTHON=%CHECKOUT%\.venv\Scripts\python.exe"

:check_interpreter
if not exist "%PYTHON%" goto fail_missing
"%PYTHON%" -c "import sys; sys.exit(0)" >nul 2>nul
if not "%ERRORLEVEL%"=="0" goto fail_unusable

>>"%DIAG_FILE%" echo interpreter: %PYTHON%
>>"%DIAG_FILE%" echo starting main.py
"%PYTHON%" "%CHECKOUT%\main.py"
set "LAUNCHER_STATUS=%ERRORLEVEL%"
>>"%DIAG_FILE%" echo automator exit: %LAUNCHER_STATUS%
endlocal & exit /b %LAUNCHER_STATUS%

:fail_cwd
set "LAUNCHER_STATUS=2"
>&2 echo Launcher could not change to checkout folder: %CHECKOUT%
>>"%DIAG_FILE%" echo error: could not change to checkout folder
goto finish_failure

:fail_usage
set "LAUNCHER_STATUS=2"
>&2 echo Launcher usage: launch-automator.cmd [absolute-venv-folder]
>&2 echo Give no argument for the checkout .venv, or one absolute virtual-environment folder.
>>"%DIAG_FILE%" echo error: invalid argument; usage: launch-automator.cmd [absolute-venv-folder]
goto finish_failure

:fail_missing
set "LAUNCHER_STATUS=2"
>&2 echo Python interpreter not found: %PYTHON%
>&2 echo Create the virtual environment, or pass one absolute virtual-environment folder.
>>"%DIAG_FILE%" echo error: interpreter not found: %PYTHON%
goto finish_failure

:fail_unusable
set "LAUNCHER_STATUS=2"
>&2 echo Python interpreter could not be started: %PYTHON%
>>"%DIAG_FILE%" echo error: interpreter could not be started: %PYTHON%
goto finish_failure

:finish_failure
>>"%DIAG_FILE%" echo launcher exit: %LAUNCHER_STATUS%
endlocal & exit /b %LAUNCHER_STATUS%
