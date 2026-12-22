@echo off
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' or Name='python.exe'\" | Where-Object { $_.CommandLine -like '*hava_server.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force; 'Durduruldu: PID ' + $_.ProcessId }"
pause
