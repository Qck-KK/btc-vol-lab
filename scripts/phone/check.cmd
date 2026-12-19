@echo off
rem Usage: run.cmd NAME, or copy to NAME.cmd and double-click. Runs scripts\phone\NAME.sh on the phone over ssh; output goes to NAME.out.
setlocal
set "NAME=%~1"
if "%NAME%"=="" set "NAME=%~n0"
set "DIR=%~dp0"
set "SSH=%SystemRoot%\System32\OpenSSH\ssh.exe"
call "%DIR%..\phones.local.cmd" phone
"%SSH%" -i "%USERPROFILE%\.ssh\id_ed25519_phone" -p 8022 -o BatchMode=yes -o ConnectTimeout=30 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 %PHONE_USER%@%PHONE_HOST% "bash -s" < "%DIR%%NAME%.sh" > "%DIR%%NAME%.out" 2>&1
>> "%DIR%%NAME%.out" echo exit=%ERRORLEVEL%
echo [%NAME%] done. Output: %DIR%%NAME%.out
endlocal
