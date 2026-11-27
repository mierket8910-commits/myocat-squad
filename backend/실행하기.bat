@echo off
cd /d "%~dp0"
title 묘캣 AI 스쿼드 백엔드

rem ---- 1. 파이썬 가상환경 확인 ----
if exist ".venv\Scripts\python.exe" goto install
echo [1/3] 처음 실행이라 파이썬 가상환경을 만듭니다...
py -3.12 -m venv .venv 2> nul
if not exist ".venv\Scripts\python.exe" python -m venv .venv
if exist ".venv\Scripts\python.exe" goto install
echo.
echo 파이썬을 찾지 못했습니다. https://www.python.org 에서 Python 3.12 를 설치하세요.
echo 설치 화면에서 Add python.exe to PATH 를 꼭 체크하세요.
goto fail

:install
rem ---- 2. 필요한 프로그램 설치 - 이미 있으면 몇 초 만에 끝남 ----
echo [2/3] 필요한 프로그램을 확인합니다. 처음에는 1~2분 걸립니다...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto pipfail

rem ---- 3. 설정 파일 확인 ----
if exist ".env" goto run
copy ".env.example" ".env" > nul
echo.
echo [3/3] 설정 파일 .env 를 만들었습니다. 메모장이 열리면 API 키를 넣고 Ctrl+S 로 저장한 뒤 닫으세요.
notepad ".env"

:run
rem 서버가 켜질 시간을 3초 준 뒤 브라우저로 대시보드를 엽니다
start "" cmd /c "timeout /t 3 > nul & start http://localhost:8000"
".venv\Scripts\python.exe" server.py
echo.
echo 서버가 멈췄습니다. 위에 나온 오류 내용을 캡처해서 알려 주세요.
goto fail

:pipfail
echo.
echo 프로그램 설치에 실패했습니다. 인터넷 연결을 확인하고 다시 실행하세요.
echo 계속 안 되면 backend 폴더 안의 .venv 폴더를 지우고 다시 실행하세요.

:fail
echo.
pause
