# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build spec for the NiceGUI Video Converter.

Build from the repository root with:

    pyinstaller --noconfirm --clean video_converter.spec

Notes:
- Bundles NiceGUI's static frontend assets (required for ui.run).
- Bundles ui/assets/logo.svg so the favicon renders inside the frozen exe.
- Bundles ffmpeg/ffprobe AND any sibling shared FFmpeg DLLs at the _MEIPASS root
  so shared Windows builds (like C:\\ffmpeg_gpu\\bin) work standalone.
- Bundles the MakeMKV CLI runtime files from vendor/makemkv/ into _MEIPASS/makemkv/
  and the activation key data from vendor/makemkv_data/ into _MEIPASS/makemkv_data/
  (no MakeMKV GUI or personal portable settings).
- Excludes unused global ML/scientific/GUI packages to prevent bundle bloat.
- settings.json is stored next to the executable (core/settings.py handles sys.frozen).
"""

import shutil
from pathlib import Path

import nicegui

# Media binaries and sibling shared DLLs must keep their basenames at _MEIPASS root.
media_binaries = []
seen_binary_paths = set()
ffmpeg_dirs = set()

for media_name in ("ffmpeg", "ffprobe"):
    resolved = shutil.which(media_name)
    if resolved:
        resolved_path = Path(resolved).resolve()
        key = str(resolved_path).lower()
        if key not in seen_binary_paths:
            seen_binary_paths.add(key)
            media_binaries.append((str(resolved_path), "."))
        ffmpeg_dirs.add(resolved_path.parent)

# Shared FFmpeg builds store avcodec/avformat/avutil/swscale/etc. next to ffmpeg.exe.
for folder in ffmpeg_dirs:
    for dll in folder.glob("*.dll"):
        key = str(dll.resolve()).lower()
        if key not in seen_binary_paths:
            seen_binary_paths.add(key)
            media_binaries.append((str(dll.resolve()), "."))

# Bundled MakeMKV CLI runtime files; they must stay together in one folder so
# makemkvcon64.exe can find its sibling DLLs at _MEIPASS/makemkv/.
makemkv_dir = Path(SPECPATH) / "vendor" / "makemkv"
if not makemkv_dir.is_dir():
    raise SystemExit(f"Bundled MakeMKV directory not found: {makemkv_dir}")
makemkv_binaries = []
for entry in sorted(makemkv_dir.iterdir()):
    if entry.is_file():
        makemkv_binaries.append((str(entry), "makemkv"))

datas = [
    (str(Path(nicegui.__file__).parent), "nicegui"),
    ("ui/assets/logo.svg", "ui/assets"),
]

# Bundled MakeMKV activation key data applied to the registry at startup if needed.
makemkv_data_dir = Path(SPECPATH) / "vendor" / "makemkv_data"
if not makemkv_data_dir.is_dir():
    raise SystemExit(f"Bundled MakeMKV data directory not found: {makemkv_data_dir}")
datas.append((str(makemkv_data_dir), "makemkv_data"))

hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
]

excludes = [
    # Unused GUI toolkits
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
    "wx",
    "webview",
    "pywebview",
    # Unused NiceGUI optional integrations
    "matplotlib",
    "plotly",
    "pyecharts",
    "pandas",
    "polars",
    "pyarrow",
    "sqlalchemy",
    "altair",
    "bokeh",
    "seaborn",
    # Unused heavy ML / scientific packages often present in global site-packages
    "torch",
    "torchaudio",
    "torchvision",
    "torchtext",
    "torchmetrics",
    "triton",
    "bitsandbytes",
    "onnx",
    "onnxruntime",
    "tensorflow",
    "keras",
    "jax",
    "jaxlib",
    "transformers",
    "timm",
    "accelerate",
    "diffusers",
    "datasets",
    "safetensors",
    "huggingface_hub",
    "tokenizers",
    "peft",
    "sentencepiece",
    "scipy",
    "numpy",
    "cv2",
    "sklearn",
    "skimage",
    "sympy",
    "numba",
    "llvmlite",
    "PIL",
    "pillow",
    "librosa",
    "soundfile",
    "nltk",
    "spacy",
    "IPython",
    "ipykernel",
    "jupyter",
    "notebook",
    "pytest",
    "unittest",
]

a = Analysis(
    ["run.py"],
    pathex=[],
    binaries=media_binaries + makemkv_binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="VideoConverter",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=["makemkv/*"],
    name="VideoConverter",
)
