@echo off
setlocal
cd /d "%~dp0"
py -3 -c "import sys; raise SystemExit(sys.version_info < (3, 9))" >nul 2>&1
if not errorlevel 1 goto launcher
python -c "import sys; raise SystemExit(sys.version_info < (3, 9))" >nul 2>&1
if not errorlevel 1 goto python
echo MDCA requires Python 3.9 or later.
pause
exit /b 1

:launcher
py -3 -B -m mdca.local_server %*
goto done

:python
python -B -m mdca.local_server %*

:done
set "MDCA_EXIT=%ERRORLEVEL%"
if not "%MDCA_EXIT%"=="0" pause
exit /b %MDCA_EXIT%
