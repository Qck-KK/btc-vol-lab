@echo off
rem Phone SSH targets for the .cmd helpers. Copy to phones.local.cmd and fill in.
rem Usage: call phones.local.cmd phone^|phone2
if /i "%~1"=="phone"  (set "PHONE_USER=<termux-user-phone1>" & set "PHONE_HOST=<lan-ip-phone1>")
if /i "%~1"=="phone2" (set "PHONE_USER=<termux-user-phone2>" & set "PHONE_HOST=<tailscale-ip-phone2>")
