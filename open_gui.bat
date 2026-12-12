@echo off
cd /d "%~dp0"
python agent_orchestrator.py
if errorlevel 1 pause
