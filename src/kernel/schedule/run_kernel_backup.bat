@echo off
rem Counterread backup, off-host copy, restore drill and doctor, daily 02:40 (task
rem counterread_backup; takes over legacy backup_db 02:45 and the monthly restore_drill).
rem Usage: run_kernel_backup.bat RUNTIME_DIR KERNEL_HOME
rem RUNTIME_DIR is accepted and not used (kernel_env.bat). Steps, all logged to backup.log:
rem 1. kernel backup: a consistent copy of counterread.db and its blobs in
rem    KERNEL_HOME\backups\daily, with the thesis files under ROOT and data\tax_profile.json and
rem    data\failure_clusters.json; the newest 14 stay (owner decision 2026-11-29).
rem 2. kernel offsite: the newest backup, gzip + AES-256-GCM with the legacy backup key, to the
rem    owner's Google Drive (drive.file scope, legacy sign-in files); the newest 30 stay there.
rem 3. kernel drill: when the last drill is 30 days old, restore the newest backup to
rem    KERNEL_HOME\drill-scratch, check it, delete the copy. It never opens the live database.
rem 4. kernel doctor --backups: integrity, blobs, CLI sign-in, overdue readouts, and a stale or
rem    failed backup (36 hours), off-host copy (36 hours) or drill (40 days).
rem No LLM call (the doctor only checks the CLI sign-in). The exit code is the first failure.
setlocal
call "%~dp0kernel_env.bat" "%~2" || exit /b 2
set "DB=%KHOME%\counterread.db"
set "BACKUPS=%KHOME%\backups\daily"
set "LOG=%KHOME%\backup.log"
"%PY%" -m kernel backup --db "%DB%" --to "%BACKUPS%" --keep 14 --root "%ROOT%" >> "%LOG%" 2>&1
set "BACKUP=%ERRORLEVEL%"
"%PY%" -m kernel offsite --from "%BACKUPS%" --keep 30 >> "%LOG%" 2>&1
set "OFFSITE=%ERRORLEVEL%"
"%PY%" -m kernel drill --from "%BACKUPS%" --scratch "%KHOME%\drill-scratch" >> "%LOG%" 2>&1
set "DRILL=%ERRORLEVEL%"
"%PY%" -m kernel doctor --db "%DB%" --since 2026-09-30 --root "%ROOT%" --backups "%BACKUPS%" >> "%LOG%" 2>&1
set "DOCTOR=%ERRORLEVEL%"
if not "%BACKUP%"=="0" exit /b %BACKUP%
if not "%OFFSITE%"=="0" exit /b %OFFSITE%
if not "%DRILL%"=="0" exit /b %DRILL%
exit /b %DOCTOR%
