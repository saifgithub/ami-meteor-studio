# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for AMI Meteor Studio (macOS .app, onedir). Build with packaging/build_mac.sh
import os
from PyInstaller.utils.hooks import collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, os.pardir))
VERSION = "0.1.0"

hidden = (
    collect_submodules("uvicorn")            # loops/protocols/lifespan are imported by name
    + collect_submodules("webview")
    + ["app", "scan", "reference", "session", "detect", "colour", "export", "formats", "xisf",
       "meteor_layer", "paths", "lz4.block", "lz4.frame", "zstandard"]
)
for opt in ("lz4", "zstandard"):               # optional codecs: bundle them if the build venv has them
    try:
        __import__(opt)
    except ImportError:
        hidden = [h for h in hidden if not h.startswith(opt)]

a = Analysis(
    [os.path.join(ROOT, "desktop.py")],
    pathex=[ROOT],
    datas=[(os.path.join(ROOT, "static"), "static")],
    hiddenimports=hidden,
    excludes=["tkinter", "matplotlib", "IPython", "pytest", "PyQt5", "PyQt6", "PySide2", "PySide6", "wx", "gi"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="AMI Meteor Studio",
    console=False,
    target_arch="arm64",
    codesign_identity=None,
    entitlements_file=os.path.join(SPECPATH, "entitlements.plist"),
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="AMI Meteor Studio")
app = BUNDLE(
    coll,
    name="AMI Meteor Studio.app",
    icon=os.path.join(SPECPATH, "AppIcon.icns"),
    bundle_identifier="com.ami.meteorstudio",
    version=VERSION,
    info_plist={
        "CFBundleName": "AMI Meteor Studio",
        "CFBundleDisplayName": "AMI Meteor Studio",
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "LSMinimumSystemVersion": "11.0",
        "NSHighResolutionCapable": True,
        "NSHumanReadableCopyright": "AMI Meteor Studio",
        "LSApplicationCategoryType": "public.app-category.photography",
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
    },
)
