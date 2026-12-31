#!/usr/bin/env bash
# Builds SyncSlateServer and SyncSlate binaries into ./dist (Linux / macOS).
set -e
cd "$(dirname "$0")"
python3 -m pip install --upgrade pillow sounddevice pyinstaller
(cd server && python3 -m PyInstaller --noconfirm --clean --onefile --windowed --distpath ../dist --name SyncSlateServer run_server.py)
(cd client && python3 -m PyInstaller --noconfirm --clean --onefile --windowed --hidden-import PIL.ImageTk --collect-all sounddevice --distpath ../dist --name SyncSlate run_client.py)
echo "Done: dist/SyncSlateServer and dist/SyncSlate"
