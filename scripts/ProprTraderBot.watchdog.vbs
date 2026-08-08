' ProprTraderBot watchdog - run the launcher hidden (used by Task Scheduler every 5 min)
' Edit the path below to point at your copy of ProprTraderBot.bat.
' Example: C:\path\to\propr-bot\scripts\ProprTraderBot.bat
Set WshShell = CreateObject("WScript.Shell")
WshShell.Run """C:\path\to\propr-bot\scripts\ProprTraderBot.bat""", 0, False
