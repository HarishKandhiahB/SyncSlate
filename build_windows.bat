@echo off
REM Builds the two standalone executables. Needs internet ONCE (to install Pillow,
REM sounddevice and PyInstaller); the resulting .exe files run fully offline.
cd /d "%~dp0"
python -m pip install --upgrade pillow sounddevice pyinstaller || goto :error

REM syncslate.manifest = Windows "System (Enhanced)" scaling for sharp text on 125-150%% displays.
cd server
python -m PyInstaller --noconfirm --clean --onefile --windowed --manifest ..\syncslate.manifest ^
    --distpath ..\dist --name SyncSlateServer run_server.py || ^
python -m PyInstaller --noconfirm --clean --onefile --windowed --distpath ..\dist --name SyncSlateServer run_server.py || goto :error
cd ..

cd client
python -m PyInstaller --noconfirm --clean --onefile --windowed --manifest ..\syncslate.manifest ^
    --hidden-import PIL.ImageTk --collect-all sounddevice --distpath ..\dist --name SyncSlate run_client.py || ^
python -m PyInstaller --noconfirm --clean --onefile --windowed --hidden-import PIL.ImageTk --collect-all sounddevice --distpath ..\dist --name SyncSlate run_client.py || goto :error
cd ..

echo.
echo  Done:  dist\SyncSlateServer.exe   (run on the host machine)
echo         dist\SyncSlate.exe         (run on every participant's machine)
echo.
pause
exit /b 0

:error
echo Build failed - is Python 3.9+ installed and on PATH?
pause
exit /b 1
