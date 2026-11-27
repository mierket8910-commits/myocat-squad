@echo off
cd /d "%~dp0"
title 묘캣 편집이 워커 자동 실행 해제

net session > nul 2>&1
if not errorlevel 1 goto admin
echo 관리자 권한이 필요합니다. 잠시 후 뜨는 창에서 '예'를 눌러 주세요.
powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
goto end

:admin
schtasks /end /tn "MyocatEditorWorker" > nul 2>&1
schtasks /delete /tn "MyocatEditorWorker" /f
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*editor_worker.py*' } | ForEach-Object { Invoke-CimMethod -InputObject $_ -MethodName Terminate | Out-Null }"
echo.
echo 자동 실행을 해제하고 실행 중이던 워커를 멈췄습니다.
echo.
pause

:end
