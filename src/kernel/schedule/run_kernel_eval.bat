@echo off
rem Counterread monthly writing-style check, day 1 20:00 PT (task counterread_eval;
rem src/kernel/schedule/registry.json). Usage:
rem run_kernel_eval.bat - - - KERNEL_HOME
rem The first three arguments are accepted and not used; code, venv and thesis files come from
rem this checkout (kernel_env.bat). Grades the latest style-drift attack against its rubric.
rem Owner decision 2026-12-31: no scheduled model comparison. "kernel eval capture" and
rem "kernel eval run" compare two models when asked. The kernel refuses LLM work in 03:55-05:05.
setlocal
call "%~dp0kernel_env.bat" "%~4" || exit /b 2
set "DB=%KHOME%\counterread.db"
set "LOG=%KHOME%\eval.log"
"%PY%" -m kernel eval style --db "%DB%" --grade >> "%LOG%" 2>&1
exit /b %ERRORLEVEL%
