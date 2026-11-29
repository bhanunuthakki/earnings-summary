@echo off
rem Kernel shadow earnings loop (P4). Usage: run_kernel_loop.bat RUNTIME_DIR LIVE_DB
rem Kernel code comes from this shadow checkout (three levels up); thesis files from RUNTIME_DIR (the
rem working directory). LIVE_DB is no longer read: the kernel finds its own transcripts. Writes only data\ here.
rem It does not use run_python.bat: the kernel has no provider fallback to disable
rem and imports nothing from the legacy job runtime.
setlocal
set "SHADOW=%~dp0..\..\.."
set "RUNTIME=%~1"
set "LIVE_DB=%~2"
if not exist "%SHADOW%\data" mkdir "%SHADOW%\data"
set "PATH=%APPDATA%\npm;%PATH%"
rem Load the SEC contact only, never the rest of the secrets file.
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%APPDATA%\earnings-summary\secrets\.env") do if /i "%%A"=="EDGAR_USER_AGENT" set "EDGAR_USER_AGENT=%%~B"
set "PYTHONPATH=%SHADOW%\src"
cd /d "%RUNTIME%" || exit /b 2
"%RUNTIME%\venv\Scripts\python.exe" -m kernel loop --db "%SHADOW%\data\counterread.db" --since 2026-09-30 >> "%SHADOW%\data\loop.log" 2>&1
exit /b %ERRORLEVEL%
