@echo off
chcp 1254 >nul
cd /d "%~dp0"
echo Windows acilisinda Hava Kahini arka planda baslasin diye Baslangic klasorune kisayol ekleniyor...
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\Hava Kahini.lnk'); $s.TargetPath=(Get-Command pythonw.exe).Source; $s.Arguments='\"%~dp0hava_server.py\"'; $s.WorkingDirectory='%~dp0'; $s.WindowStyle=7; $s.Save(); 'Kisayol: '+$s.FullName"
echo Not: isabet puanlari surekli calistikca birikir; acilista baslatmasi tavsiye edilir.
pause
