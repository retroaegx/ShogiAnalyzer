@echo off
setlocal
cd /d "%~dp0"
if exist "%~dp0ShogiAnalyzer.exe" (
    "%~dp0ShogiAnalyzer.exe" --change-engines
) else (
    python "%~dp0installer\run.py" --change-engines
)
set "SA_RESULT=%ERRORLEVEL%"
if /i not "%~1"=="--no-pause" pause >nul
exit /b %SA_RESULT%
