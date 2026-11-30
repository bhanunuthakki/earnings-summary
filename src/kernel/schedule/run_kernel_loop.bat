@echo off
rem Counterread earnings loop, every 4 hours from 01:20 (task counterread_loop).
rem Usage: run_kernel_loop.bat RUNTIME_DIR KERNEL_HOME
rem RUNTIME_DIR is accepted and not used (the shadow task and the cutover script pass it); code,
rem venv and thesis files come from this checkout (kernel_env.bat). KERNEL_HOME holds
rem counterread.db, its blobs and loop.log. Each pass also runs the daily duties (loop.daily).
setlocal
call "%~dp0kernel_env.bat" "%~2" || exit /b 2
rem Load the SEC contact only, never the rest of the secrets file.
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%APPDATA%\earnings-summary\secrets\.env") do if /i "%%A"=="EDGAR_USER_AGENT" set "EDGAR_USER_AGENT=%%~B"
"%PY%" -m kernel loop --db "%KHOME%\counterread.db" --since 2026-09-30 --root "%ROOT%" >> "%KHOME%\loop.log" 2>&1
exit /b %ERRORLEVEL%
