"""Per-OS locations: the cache folder and bundled resources (works frozen and unfrozen)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "AMI Meteor Studio"


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def resource_dir() -> Path:
    """Folder that holds static/ : PyInstaller's unpack dir when frozen, else this file's folder."""
    if frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


def cache_dir() -> Path:
    """AMI_METEOR_CACHE / XISF_METEOR_CACHE override; otherwise the OS cache location."""
    for var in ("AMI_METEOR_CACHE", "XISF_METEOR_CACHE"):
        v = os.environ.get(var)
        if v:
            return Path(v).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / APP_NAME
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_NAME / "Cache"
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "ami-meteor-studio"
