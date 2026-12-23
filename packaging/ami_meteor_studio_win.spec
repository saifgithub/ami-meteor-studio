# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for AMI Meteor Studio on Windows (onedir, windowed). Build with packaging\build_windows.ps1
# Output: dist\AMI Meteor Studio\AMI Meteor Studio.exe
import os
import re
from PyInstaller.utils.hooks import collect_all, collect_dynamic_libs, collect_submodules, copy_metadata
from PyInstaller.utils.win32.versioninfo import (FixedFileInfo, StringFileInfo, StringStruct, StringTable,
                                                  VarFileInfo, VarStruct, VSVersionInfo)

ROOT = os.path.abspath(os.path.join(SPECPATH, os.pardir))
VERSION = re.search(r'^version\s*=\s*"([^"]+)"', open(os.path.join(ROOT, "pyproject.toml")).read(), re.M).group(1)
_v = [int(x) for x in (re.findall(r"\d+", VERSION) + ["0", "0", "0", "0"])[:4]]
VTUP = tuple(_v)

hidden = (
    collect_submodules("uvicorn")            # loops/protocols/lifespan are imported by name
    + ["app", "align", "scan", "reference", "register", "session", "detect", "colour", "estimate", "export", "finish", "formats", "xisf",
       "meteor_layer", "meteor_view", "composite", "cutout", "PIL.ImageCms", "paths", "raw", "rawpy", "lz4.block", "lz4.frame", "zstandard"]
)
datas = [(os.path.join(ROOT, "static"), "static")]
binaries = []
# pywebview's Windows backend (EdgeChromium / WebView2, falling back to MSHTML) runs on pythonnet + clr_loader:
# collect_all picks up their data files and native DLLs (WebBrowserInterop.dll, Microsoft.Web.WebView2.*.dll,
# Python.Runtime.dll, ClrLoader.dll, ...) and the submodules that are imported by name.
for pkg in ("webview", "clr_loader", "pythonnet", "proxy_tools", "bottle"):
    try:
        d, b, h = collect_all(pkg)
    except Exception:                          # noqa: BLE001  package not installed in the build env
        continue
    datas += d
    binaries += b
    hidden += [m for m in h if not m.startswith("webview.platforms.") or m.endswith(("winforms", "edgechromium", "mshtml", "cef"))]
hidden += ["clr", "webview.platforms.winforms", "webview.platforms.edgechromium"]
for opt in ("lz4", "zstandard", "rawpy"):      # optional: bundle them if the build venv has them
    try:
        __import__(opt)
    except ImportError:
        hidden = [h for h in hidden if not h.startswith(opt)]

if "rawpy" in hidden:                          # LibRaw's DLLs; the metadata carries the licence texts
    binaries += collect_dynamic_libs("rawpy")
    datas += copy_metadata("rawpy")

a = Analysis(
    [os.path.join(ROOT, "desktop.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hidden)),
    excludes=["tkinter", "matplotlib", "IPython", "pytest", "PyQt5", "PyQt6", "PySide2", "PySide6", "wx", "gi"],
    noarchive=False,
)
pyz = PYZ(a.pure)

version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=VTUP, prodvers=VTUP, mask=0x3F, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("CompanyName", "AMI"),
            StringStruct("FileDescription", "AMI Meteor Studio"),
            StringStruct("FileVersion", VERSION),
            StringStruct("InternalName", "AMI Meteor Studio"),
            StringStruct("LegalCopyright", "AMI Meteor Studio"),
            StringStruct("OriginalFilename", "AMI Meteor Studio.exe"),
            StringStruct("ProductName", "AMI Meteor Studio"),
            StringStruct("ProductVersion", VERSION),
        ])]),
        VarFileInfo([VarStruct("Translation", [0x409, 1200])]),
    ],
)

exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="AMI Meteor Studio",
    console=False,                             # windowed: no console window
    icon=os.path.join(SPECPATH, "AppIcon.ico"),
    version=version_info,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="AMI Meteor Studio")
