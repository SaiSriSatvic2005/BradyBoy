# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)

ROOT = Path(SPECPATH).resolve().parent

datas = [
    (str(ROOT / "database" / "schema.sql"), "database"),
    (str(ROOT / "packaging" / "Brady.ico"), "packaging"),
    (str(ROOT / "packaging" / "Brady_tray.png"), "packaging"),
    (str(ROOT / "packaging" / "Brady_logo.png"), "packaging"),
]
binaries = []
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
    "win32timezone",
    "win32com.client",
    "pythoncom",
    "pywintypes",
    "win32gui",
    "win32api",
    "win32con",
    "win32process",
    "pywinauto.controls.uiawrapper",
    "pywinauto.controls.hwndwrapper",
    "pywinauto.findwindows",
    "pywinauto.keyboard",
    "pywinauto.mouse",
    "webrtcvad",
    "miniaudio",
    "pyperclip",
    "mss",
    "pystray._win32",
    "tkinter",
    "PIL.ImageTk",
    "websocket",
]

for pkg in (
    "agent",
    "config",
    "core",
    "intelligence",
    "interfaces",
    "memory",
    "personalization",
    "tools",
):
    hiddenimports.extend(collect_submodules(pkg))

# Collect data files & native binaries required by ML/audio/document/web libraries
for data_pkg in (
    "certifi",
    "piper_tts",
    "piper",
    "faster_whisper",
    "tokenizers",
    "huggingface_hub",
    "docx",
    "pptx",
    "openpyxl",
    "google.genai",
    "edge_tts",
    "pystray",
    "_sounddevice_data",
):
    try:
        datas.extend(collect_data_files(data_pkg))
    except Exception:
        pass

for bin_pkg in (
    "sherpa_onnx",
    "onnxruntime",
    "ctranslate2",
    "av",
    "cv2",
    "sounddevice",
    "_sounddevice_data",
    "miniaudio",
    "webrtcvad",
    "piper_tts",
    "piper",
):
    try:
        binaries.extend(collect_dynamic_libs(bin_pkg))
    except Exception:
        pass

# Ensure sherpa_onnx / onnxruntime / ctranslate2 / faster_whisper / uvicorn submodules are present
for sub_pkg in (
    "sherpa_onnx",
    "onnxruntime",
    "ctranslate2",
    "faster_whisper",
    "piper_tts",
    "piper",
    "av",
    "uvicorn",
    "fastapi",
    "starlette",
    "websockets",
    "anyio",
    "pywinauto",
    "comtypes",
    "pystray",
):
    try:
        hiddenimports.extend(collect_submodules(sub_pkg))
    except Exception:
        pass

# Deduplicate while preserving order
hiddenimports = list(dict.fromkeys(hiddenimports))

excludes = [
    "pytest",
    "_pytest",
    "playwright",
    "matplotlib",
    "scipy",
    "torch",
    "tensorflow",
    "IPython",
    "notebook",
]

a = Analysis(
    [str(ROOT / "packaging" / "brady_launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Brady",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / "packaging" / "Brady.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Brady",
)
