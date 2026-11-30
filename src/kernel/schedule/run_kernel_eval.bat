@echo off
rem Kernel monthly model eval (day 1, 20:00 PT; directives/llm_quota_scheduling.md).
rem Usage: run_kernel_eval.bat RUNTIME_DIR CASES_DIR CANDIDATE_MODEL
rem Freezes this month's cases into CASES_DIR (outside the repository: the prompts hold owner
rem data), runs the incumbent against CANDIDATE_MODEL with the brand-blind judge, prints the
rem verdict status, then runs the style-drift eval set and grades the latest style-drift
rem attack against its rubric. All calls go through the membership CLI (src/kernel/llm.py);
rem the kernel refuses LLM work in 03:55-05:05. It does not use run_python.bat: the kernel
rem has no provider fallback to disable and imports nothing from the legacy job runtime.
setlocal
set "SHADOW=%~dp0..\..\.."
set "RUNTIME=%~1"
set "CASES=%~2"
set "CANDIDATE=%~3"
if "%CANDIDATE%"=="" exit /b 2
if not exist "%SHADOW%\data" mkdir "%SHADOW%\data"
set "PATH=%APPDATA%\npm;%PATH%"
set "PYTHONPATH=%SHADOW%\src"
set "DB=%SHADOW%\data\counterread.db"
set "LOG=%SHADOW%\data\eval.log"
set "PY=%RUNTIME%\venv\Scripts\python.exe"
cd /d "%RUNTIME%" || exit /b 2
for /f %%D in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM"') do set "MONTH=%%D"
"%PY%" -m kernel eval capture --db "%DB%" --cases "%CASES%\%MONTH%" >> "%LOG%" 2>&1
if errorlevel 2 exit /b %ERRORLEVEL%
"%PY%" -m kernel eval run --db "%DB%" --cases "%CASES%\%MONTH%" --candidate "%CANDIDATE%" >> "%LOG%" 2>&1
set "RUN=%ERRORLEVEL%"
"%PY%" -m kernel eval status --db "%DB%" >> "%LOG%" 2>&1
"%PY%" -m kernel eval style --db "%DB%" --grade >> "%LOG%" 2>&1
set "STYLE=%ERRORLEVEL%"
if not "%RUN%"=="0" exit /b %RUN%
exit /b %STYLE%
