@echo off
rem Counterread monthly model eval, day 1 20:00 PT (task counterread_eval;
rem src/kernel/schedule/registry.json). Usage:
rem run_kernel_eval.bat RUNTIME_DIR CASES_DIR CANDIDATE_MODEL KERNEL_HOME ("" for a default:
rem CASES_DIR KERNEL_HOME\eval_cases, CANDIDATE_MODEL claude-opus-5-6)
rem RUNTIME_DIR is accepted and not used; code, venv and thesis files come from this checkout
rem (kernel_env.bat). Freezes this month's cases into CASES_DIR (outside the repository: the
rem prompts hold owner data), runs the incumbent against CANDIDATE_MODEL with the brand-blind
rem judge, prints the verdict status, then runs the style-drift eval set and grades the latest
rem style-drift attack against its rubric. Every call goes through a subscription CLI first
rem (src/kernel/llm.py); Claude falls back to Vertex AI (metered, outside --spend-cap) when
rem that is configured. A candidate named gemini-4-neon is metered instead: llm.gemini reads
rem GEMINI_API_KEY from the secrets .env itself (never passed here) and the run stops its
rem calls at the $25 --spend-cap. The kernel refuses LLM work in 03:55-05:05.
setlocal
set "CASES=%~2"
set "CANDIDATE=%~3"
rem Owner decision 2026-12-28: claude-opus-5-6 (Claude) is the candidate against
rem gemini-4-neon-high (Gemini, the pin).
if "%CANDIDATE%"=="" set "CANDIDATE=claude-opus-5-6"
call "%~dp0kernel_env.bat" "%~4" || exit /b 2
if "%CASES%"=="" set "CASES=%KHOME%\eval_cases"
set "DB=%KHOME%\counterread.db"
set "LOG=%KHOME%\eval.log"
for /f %%D in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM"') do set "MONTH=%%D"
"%PY%" -m kernel eval capture --db "%DB%" --cases "%CASES%\%MONTH%" --per-purpose 4 >> "%LOG%" 2>&1
if errorlevel 2 exit /b %ERRORLEVEL%
"%PY%" -m kernel eval run --db "%DB%" --cases "%CASES%\%MONTH%" --candidate "%CANDIDATE%" --spend-cap 25 >> "%LOG%" 2>&1
set "RUN=%ERRORLEVEL%"
"%PY%" -m kernel eval status --db "%DB%" >> "%LOG%" 2>&1
"%PY%" -m kernel eval style --db "%DB%" --grade >> "%LOG%" 2>&1
set "STYLE=%ERRORLEVEL%"
if not "%RUN%"=="0" exit /b %RUN%
exit /b %STYLE%
