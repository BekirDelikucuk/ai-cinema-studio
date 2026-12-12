@echo off
cd /d "%~dp0"
"..\ai-film-studio\.venv\Scripts\python.exe" launch.py
if errorlevel 1 pause
