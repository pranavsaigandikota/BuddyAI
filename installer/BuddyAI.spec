# -*- mode: python ; coding: utf-8 -*-
# Optional PyInstaller spec to bundle Buddy AI launcher/core with assets/buddy.ico.
# Build: .\.venv\Scripts\python.exe -m PyInstaller installer\BuddyAI.spec
from pathlib import Path

ROOT = Path(SPECPATH).parent

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / "assets"), "assets"),
        (str(ROOT / "skills"), "skills"),
    ],
    hiddenimports=[
        "truststore",
        "auto_runtime",
        "hw_setup",
        "ollama_client",
        "pc_tools",
        "workspace_ui",
        "brain",
        "swarm",
        "routines",
        "memory_engine",
        "perception",
        "audio_io",
        "phone_chat",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="BuddyAI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(ROOT / "assets" / "buddy.ico"),
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="BuddyAI",
)
