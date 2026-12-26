# -*- mode: python -*-
"""PyInstaller spec for the GYB desktop GUI.

Build on Windows (produces dist/GYB-Backup.exe):
    pip install -r requirements.txt -r requirements-gui.txt pyinstaller
    pyinstaller gyb_gui.spec

The GUI re-invokes itself with --gyb-core to run the backup core, so a
single executable contains both the window and gyb.py.

Built-in OAuth client (optional): if embedded_client_secrets.json exists
next to this spec at build time, it is bundled as a data file and personal
mode works by just clicking "authorize" (a user-picked client file still
overrides it).  The real file lives only on the build machine: it is
git-ignored and must never be committed to the public repo (GitHub secret
scanning may revoke it).  Without the file the build behaves as before.
"""
import os
import re
import sys
from PyInstaller.utils.hooks import collect_data_files

with open("gyb.py", encoding="utf-8") as f:
    version = re.search(r"^__version__ = ['\"]([^'\"]*)['\"]", f.read(), re.M).group(1)
version_tuple = tuple((list(map(int, version.split("."))) + [0, 0, 0, 0])[:4])

with open("version_info.txt.in", encoding="utf-8") as f:
    version_info = f.read()
version_info = version_info.replace("{VERSION}", version).replace(
    "{VERSION_TUPLE}", str(version_tuple))
with open("version_info.txt", "w", encoding="utf-8") as f:
    f.write(version_info)

datas = [("cacerts.pem", ".")]
# Batch workers build isolated clients using only these two discovery docs.
datas += collect_data_files("googleapiclient.discovery_cache", includes=[
    "documents/admin.directory_v1.json", "documents/gmail.v1.json"])
if os.path.isfile("embedded_client_secrets.json"):
    datas.append(("embedded_client_secrets.json", "."))

a = Analysis(
    ["gyb_gui.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=["socks", "gyb", "gyb_gui_logic", "gyb_ui_theme", "gyb_batch_gui", "gyb_directory_gui", "PySide6.QtSvg"],
    hookspath=["tools/hooks"],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "Tkinter", "_tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="GYB-Backup",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # windowed app; core output is captured by the GUI
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    manifest="gyb.exe.manifest" if sys.platform.startswith("win") else None,
    version="version_info.txt" if sys.platform.startswith("win") else None,
)
