@echo off
cd /d "%~dp0"
title 묘캣 편집이 워커 자동 실행 등록

rem ---- 관리자 권한 확인 (PC 부팅 때 로그인 없이 실행하려면 필요) ----
net session > nul 2>&1
if not errorlevel 1 goto admin
echo 관리자 권한이 필요합니다. 잠시 후 뜨는 창에서 '예'를 눌러 주세요.
powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
goto end

:admin
if exist ".venv\Scripts\python.exe" goto check_env
echo 먼저 워커실행.bat 을 한 번 더블클릭해서 설치와 설정을 끝내 주세요.
goto fail

:check_env
if exist ".env" goto register
echo 먼저 워커실행.bat 을 한 번 더블클릭해서 .env 설정을 끝내 주세요.
goto fail

:register
schtasks /create /tn "MyocatEditorWorker" /tr "\"%~dp0워커_자동.bat\"" /sc onstart /delay 0001:00 /ru SYSTEM /rl HIGHEST /f
if errorlevel 1 goto regfail
schtasks /run /tn "MyocatEditorWorker" > nul
echo.
echo 등록 완료! 이제 PC를 켜면 로그인하지 않아도 1분 뒤 편집이 워커가 자동으로 시작됩니다.
echo 지금도 백그라운드에서 시작했습니다. 진행 기록은 worker 폴더의 worker.log 에 남습니다.
echo 끄고 싶으면 자동실행_해제.bat 을 실행하세요.
goto fail

:regfail
echo.
echo 등록에 실패했습니다. 이 창의 메시지를 캡처해서 알려 주세요.

:fail
echo.
pause

:end
