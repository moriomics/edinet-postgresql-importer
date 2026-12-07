@echo off
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    where py >nul 2>&1
    if errorlevel 1 (
        python -m venv .venv || goto :failed
    ) else (
        py -3 -m venv .venv || goto :failed
    )
)
set "EDINET_RUN_PY=.venv\Scripts\python.exe"
"%EDINET_RUN_PY%" -c "import sys, tkinter; sys.exit(sys.version_info < (3, 10))" || goto :failed
"%EDINET_RUN_PY%" -c "import requests, psycopg, defusedxml" >nul 2>&1
if errorlevel 1 (
    "%EDINET_RUN_PY%" -m pip install -r requirements.txt || goto :failed
)
if not exist ".env" (
    copy /-y ".env.example" ".env" || goto :failed
)
"%EDINET_RUN_PY%" edinet_gui.py || goto :failed
popd
exit /b 0

:failed
echo Startup failed. Check the error above. Python 3.10+ with Tcl/Tk is required.
pause
popd
exit /b 1
