@echo off
chcp 65001 >nul
set PYTHONUTF8=1
REM ====================================================================
REM One-Click iPhone -> LAP Library Ingest (Copy -> SHA-256 Verify -> Delete)
REM ====================================================================
set PYTHON_EXE="C:\Program Files\Python314\python.exe"
set SCRIPT="C:\Users\brand\OneDrive\Documents\GitHub\dji-auto-upload\scripts\lap_iphone_ingest.py"
set LIBRARY_ROOT="D:\iPhone_Backup"

if not exist %PYTHON_EXE% (
    set PYTHON_EXE=python
)

%PYTHON_EXE% %SCRIPT% --library-root %LIBRARY_ROOT% --delete yes --wait-for-unlock 180
echo.
pause
