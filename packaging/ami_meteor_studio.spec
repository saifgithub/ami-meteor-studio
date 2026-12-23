# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for AMI Meteor Studio (macOS .app, onedir). Build with packaging/build_mac.sh
import os
import re
from PyInstaller.utils.hooks import collect_submodules, copy_metadata

ROOT = os.path.abspath(os.path.join(SPECPATH, os.pardir))
# version from pyproject.toml (single source of truth)
VERSION = re.search(r'^version\s*=\s*"([^"]+)"', open(os.path.join(ROOT, "pyproject.toml")).read(), re.M).group(1)
# set by build_mac.sh: arm64 (default) or x86_64; MIN_OS = highest macOS the bundled wheels need
TARGET_ARCH = os.environ.get("AMI_TARGET_ARCH", "arm64")
MIN_OS = os.environ.get("AMI_MIN_OS", "14.0")
assert TARGET_ARCH in ("arm64", "x86_64"), TARGET_ARCH

hidden = (
    collect_submodules("uvicorn")            # loops/protocols/lifespan are imported by name
    + collect_submodules("webview")
    + ["app", "align", "scan", "reference", "register", "session", "detect", "colour", "estimate", "export", "finish", "formats", "xisf",
       "meteor_layer", "meteor_view", "composite", "cutout", "PIL.ImageCms", "paths", "raw", "rawpy", "lz4.block", "lz4.frame", "zstandard"]
)
for opt in ("lz4", "zstandard", "rawpy"):      # optional: bundle them if the build venv has them
    try:
        __import__(opt)
    except ImportError:
        hidden = [h for h in hidden if not h.startswith(opt)]

datas = [(os.path.join(ROOT, "static"), "static")]
if "rawpy" in hidden:                      # its dylibs (LibRaw and friends) are found as dependencies
    datas += copy_metadata("rawpy")        # carries the rawpy and LibRaw licence texts

a = Analysis(
    [os.path.join(ROOT, "desktop.py")],
    pathex=[ROOT],
    datas=datas,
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
    target_arch=TARGET_ARCH,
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
        "LSMinimumSystemVersion": MIN_OS,
        "NSHighResolutionCapable": True,
        "NSHumanReadableCopyright": "AMI Meteor Studio",
        "LSApplicationCategoryType": "public.app-category.photography",
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
    },
)
