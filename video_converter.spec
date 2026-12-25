# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build spec for the video converter.

Build from the repository root with:

    pyinstaller --noconfirm video_converter.spec

ffmpeg/ffprobe are bundled when found on PATH at build time and then resolved from
the PyInstaller _MEIPASS root by utils/ffmpeg.py. Without them the exe falls back to
whatever is on PATH at runtime.
"""

import shutil

# Media binaries must keep their basenames at the _MEIPASS root.
media_binaries = []
for media_name in ("ffmpeg", "ffprobe"):
    resolved = shutil.which(media_name)
    if resolved:
        media_binaries.append((resolved, "."))


a = Analysis(
    ["run.py"],
    pathex=[],
    binaries=media_binaries,
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="VideoConverter",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
