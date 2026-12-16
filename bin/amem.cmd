@echo off
setlocal
if defined AMEM_PYTHON (
    "%AMEM_PYTHON%" -I -X utf8 "%~dp0amem_windows.py" %*
) else (
    python -I -X utf8 "%~dp0amem_windows.py" %*
)
exit /b %errorlevel%
