@echo off
rem 작업 스케줄러가 PC 부팅 때 실행하는 파일입니다. 직접 실행할 필요는 없습니다.
cd /d "%~dp0"

:loop
".venv\Scripts\python.exe" editor_worker.py >> worker_console.log 2>&1
rem 워커가 멈추면 1분 뒤 다시 시작합니다
ping -n 61 127.0.0.1 > nul
goto loop
