@echo off
rem Shared by the kernel wrappers: `call kernel_env.bat HOME_ARG` sets CLONE, KHOME, PY, ROOT
rem and PYTHONPATH, and changes to CLONE. Exit 2 (nothing set) when a path is wrong.
rem CLONE   the kernel checkout (three levels up). Code, thesis files and the venv come from it.
rem KHOME   the data folder: HOME_ARG when it is a folder. HOME_ARG empty: %COUNTERREAD_HOME%.
rem         HOME_ARG an existing file (the shadow task passes the legacy DB path there): this
rem         checkout's data\, as the shadow loop always used. Any other value is refused, so a
rem         task whose home did not expand never writes a database in the wrong place.
rem PY      %COUNTERREAD_PYTHON% when set, else CLONE\.venv\Scripts\python.exe (install it from
rem         src\kernel\requirements.lock). The kernel never uses the legacy runtime's venv.
rem ROOT    KHOME\holdings when it exists (production: outside the clone, so a re-clone or
rem         git clean cannot delete it), else CLONE\micro_thesis\holdings (shadow, development).
rem         The owner's thesis files, with data\ for the tax and cluster files,
rem         also set as KERNEL_THESIS_ROOT so every kernel module reads them from there.
set "CLONE=%~dp0..\..\.."
for %%I in ("%CLONE%") do set "CLONE=%%~fI"
set "KHOME="
if "%~1"=="" goto from_env
if exist "%~1\" set "KHOME=%~1"
if defined KHOME goto python
if exist "%~1" goto shadow
echo kernel: KERNEL_HOME "%~1" is not a folder 1>&2
exit /b 2
:from_env
if not defined COUNTERREAD_HOME goto shadow
if exist "%COUNTERREAD_HOME%\" set "KHOME=%COUNTERREAD_HOME%"
if defined KHOME goto python
echo kernel: COUNTERREAD_HOME is not a folder 1>&2
exit /b 2
:shadow
set "KHOME=%CLONE%\data"
if not exist "%KHOME%" mkdir "%KHOME%"
:python
set "PY=%CLONE%\.venv\Scripts\python.exe"
if defined COUNTERREAD_PYTHON set "PY=%COUNTERREAD_PYTHON%"
if exist "%PY%" goto ready
echo kernel: no kernel Python at "%PY%" (create CLONE\.venv from src\kernel\requirements.lock) 1>&2
exit /b 2
:ready
set "ROOT=%CLONE%\micro_thesis\holdings"
if exist "%KHOME%\holdings\" set "ROOT=%KHOME%\holdings"
set "KERNEL_THESIS_ROOT=%ROOT%"
set "PYTHONPATH=%CLONE%\src"
set "PATH=%APPDATA%\npm;%PATH%"
cd /d "%CLONE%" || exit /b 2
exit /b 0
