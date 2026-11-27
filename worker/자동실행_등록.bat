@echo off
cd /d "%~dp0"
title 묘캣 편집이 워커 자동 실행 등록

rem ---- 관리자 권한 확인 (작업 스케줄러 등록에 필요) ----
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
rem 프리미어 편집은 화면(로그인한 내 계정)이 있어야 해서 "로그인할 때" 내 계정으로 실행한다
schtasks /create /tn "MyocatEditorWorker" /tr "\"%~dp0워커_자동.bat\"" /sc onlogon /delay 0000:30 /ru "%USERDOMAIN%\%USERNAME%" /it /rl HIGHEST /f
if errorlevel 1 goto regfail
schtasks /run /tn "MyocatEditorWorker" > nul
echo.
echo 등록 완료! 이제 PC를 켜고 내 계정으로 로그인하면 30초 뒤 편집이 워커가 자동으로 시작됩니다.
echo 원격으로 켤 때도 로그인까지 되어야 프리미어 편집이 됩니다. 자동 로그인을 켜 두면 편합니다.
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
