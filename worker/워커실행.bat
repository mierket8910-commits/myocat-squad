@echo off
cd /d "%~dp0"
title 묘캣 편집이 워커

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
echo [2/3] 필요한 프로그램을 확인합니다. 처음에는 1~2분 걸립니다...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto pipfail

rem ---- 3. 설정 파일 확인 ----
if exist ".env" goto run
copy ".env.example" ".env" > nul
echo.
echo [3/3] 설정 파일 .env 를 만들었습니다.
echo 메모장에서 SERVER_URL, MYOCAT_PIN, SOURCE_DIRS 를 넣고 Ctrl+S 로 저장한 뒤 메모장을 닫으세요.
notepad ".env"

:run
echo.
echo 편집이 워커를 시작합니다. 이 창을 닫으면 워커가 멈춥니다.
echo 30초마다 서버에 편집 대기 작업이 있는지 확인합니다.
echo.
".venv\Scripts\python.exe" editor_worker.py
echo.
echo 워커가 멈췄습니다. 위 메시지나 worker.log 파일을 확인하세요.
goto fail

:pipfail
echo.
echo 프로그램 설치에 실패했습니다. 인터넷 연결을 확인하고 다시 실행하세요.
echo 계속 안 되면 worker 폴더 안의 .venv 폴더를 지우고 다시 실행하세요.

:fail
echo.
pause
