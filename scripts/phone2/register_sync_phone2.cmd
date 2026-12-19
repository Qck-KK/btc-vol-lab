@echo off
rem Creates the daily 04:31 sync task for phone 2 (phone 1 keeps its own task at ~04:01), then runs it once now.
schtasks /Create /F /TN "btc-sync-phone2" /SC DAILY /ST 04:31 /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -File F:\btc-vol-lab\scripts\sync_phone.ps1 -Name phone2"
echo.
echo Running the first sync now...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File F:\btc-vol-lab\scripts\sync_phone.ps1 -Name phone2 > F:\btc-vol-lab\scripts\phone2\register_sync.out 2>&1
echo exit=%ERRORLEVEL%>> F:\btc-vol-lab\scripts\phone2\register_sync.out
type F:\btc-vol-lab\scripts\phone2\register_sync.out
echo.
pause
