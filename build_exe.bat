@echo off
setlocal
cd /d "%~dp0"

python -m pip install -r requirements.txt pyinstaller || goto :err

python -m PyInstaller --noconfirm --onefile --name MiPlugMonitor ^
  --hidden-import=miio ^
  --hidden-import=requests ^
  --hidden-import=Crypto.Cipher.ARC4 ^
  plug_monitor.py || goto :err

echo.
echo Build OK: dist\MiPlugMonitor.exe
exit /b 0

:err
echo.
echo Build failed.
exit /b 1
