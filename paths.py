"""Per-OS locations: the cache folder and bundled resources (works frozen and unfrozen)."""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

APP_NAME = "AMI Meteor Studio"
APP_VERSION = "0.3.0"     # keep equal to pyproject.toml: saved half-done work is not carried over to another version


EXAMPLE_ABS_DIR = r"D:\Astro\meteor_layers" if sys.platform.startswith("win") else "/Volumes/.../meteor_layers"


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def resource_dir() -> Path:
    """Folder that holds static/ : PyInstaller's unpack dir when frozen, else this file's folder."""
    if frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


# ---------------------------------------------------------------- settings file
def config_dir() -> Path:
    """Folder of settings.json. AMI_METEOR_CONFIG overrides it (used by tests)."""
    v = os.environ.get("AMI_METEOR_CONFIG")
    if v:
        return Path(v).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    if sys.platform.startswith("win"):
        return Path(os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")) / APP_NAME
    return Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")) / "ami-meteor-studio"


def log_dir() -> Path:
    """Folder for the log file used when there is no console (windowed Windows app)."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Logs" / APP_NAME
    if sys.platform.startswith("win"):
        return Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")) / APP_NAME / "Logs"
    return Path(os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")) / "ami-meteor-studio"


def ensure_stdio() -> None:
    """A windowed PyInstaller app on Windows has sys.stdout/sys.stderr = None, which makes print(),
    uvicorn's log formatter and traceback.print_exc() raise. Point them at a log file instead
    (no-op whenever a real stream exists, e.g. on macOS or when run from a terminal)."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        d = log_dir()
        d.mkdir(parents=True, exist_ok=True)
        f = open(d / "ami-meteor-studio.log", "a", encoding="utf-8", buffering=1, errors="replace")
    except OSError:
        f = open(os.devnull, "w")
    if sys.stdout is None:
        sys.stdout = f
    if sys.stderr is None:
        sys.stderr = f


def settings_path() -> Path:
    return config_dir() / "settings.json"


def load_settings() -> dict:
    try:
        d = json.loads(settings_path().read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data: dict) -> None:
    """Write the whole settings dict (atomic replace)."""
    p = settings_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), "utf-8")
    tmp.replace(p)


# ---------------------------------------------------------------- cache folder
_ENV_VARS = ("AMI_METEOR_CACHE", "XISF_METEOR_CACHE")
_runtime: Path | None = None      # set in worker processes from the scan config


def set_runtime_cache_dir(p) -> None:
    global _runtime
    _runtime = Path(p) if p else None


def env_override() -> tuple[str, Path] | None:
    for var in _ENV_VARS:
        v = os.environ.get(var)
        if v:
            return var, Path(v).expanduser()
    return None


def default_cache_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / APP_NAME
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_NAME / "Cache"
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "ami-meteor-studio"


def cache_dir() -> Path:
    """Environment override, else the folder chosen in Settings, else the OS cache location."""
    if _runtime is not None:
        return _runtime
    ov = env_override()
    if ov:
        return ov[1]
    s = load_settings().get("cache_dir")
    if isinstance(s, str) and s.strip():
        return Path(s.strip()).expanduser()
    return default_cache_dir()


# Files the app itself writes into the cache folder (and only these are ever moved or deleted).
_CACHE_GLOBS = ("refc_*.npy", "refc_*.tmp.npy", "ckpt_own_*.npz")     # ckpt_: a half-made master
_SCAN_GLOBS = ("master_*.npy", "mask_*.npy", "stars_*.npz", "master_*.tmp.npy", "mask_*.tmp.npy", "stars_*.tmp.npz")


_RAWTMP_GLOBS = ("*.npy",)     # rawtmp/: decoded copies of camera raw subs (raw.py)


def _own_files(root: Path, include_sessions: bool):
    """Yield (path, size) of the app's own files under root, never following symlinks."""
    def plain(p: Path) -> bool:
        return p.is_file() and not p.is_symlink()
    for g in _CACHE_GLOBS:
        for f in root.glob(g):
            if plain(f):
                yield f
    rd = root / "rawtmp"
    if rd.is_dir() and not rd.is_symlink():
        for g in _RAWTMP_GLOBS:
            for f in rd.glob(g):
                if plain(f):
                    yield f
    ld = root / "lineup"        # star lists of subs, kept so that a stopped line-up can carry on
    if ld.is_dir() and not ld.is_symlink():
        for f in ld.glob("*.npz"):
            if plain(f):
                yield f
    hd = root / "heic"          # copies of HEIC photos (composite.py): removed at once, unless the app was stopped
    if hd.is_dir() and not hd.is_symlink():
        for f in hd.glob("sips_*.png"):
            if plain(f):
                yield f
    sd = root / "scan"
    if sd.is_dir() and not sd.is_symlink():
        for g in _SCAN_GLOBS:
            for f in sd.glob(g):
                if plain(f):
                    yield f
    sess = root / "sessions"
    if include_sessions and sess.is_dir() and not sess.is_symlink():
        for d in sess.iterdir():
            if d.is_dir() and not d.is_symlink() and len(d.name) == 16:
                for f in d.iterdir():
                    if plain(f):
                        yield f


def cache_files(root: Path, include_sessions: bool = True) -> list[Path]:
    return list(_own_files(Path(root), include_sessions)) if Path(root).is_dir() else []


def cache_usage(root: Path) -> dict:
    root = Path(root)
    files = cache_files(root)
    size = 0
    for f in files:
        try:
            size += f.stat().st_size
        except OSError:
            pass
    free = None
    probe = root
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError:
        pass
    return {"path": str(root), "exists": root.is_dir(), "files": len(files), "bytes": size, "free_bytes": free}


def _prune(root: Path, rels: list[str]) -> None:
    for r in rels:
        d = root / r
        try:
            if d.is_dir() and not d.is_symlink():
                d.rmdir()            # only if empty: never touches foreign content
        except OSError:
            pass


def clear_cache(root: Path) -> int:
    """Delete the app's own rebuildable cache files (references, masters, masks, star files).
    Fallback sessions (saved accept/reject decisions of read-only folders) are kept."""
    root = Path(root)
    n = 0
    for f in cache_files(root, include_sessions=False):
        try:
            f.unlink()
            n += 1
        except OSError:
            pass
    _prune(root, ["scan", "rawtmp", "lineup", "heic"])
    return n


def move_cache(src: Path, dst: Path) -> int:
    """Move the app's own cache files (including fallback sessions) from src to dst."""
    src, dst = Path(src), Path(dst)
    if not src.is_dir() or src.resolve() == dst.resolve():
        return 0
    n = 0
    for f in cache_files(src, include_sessions=True):
        rel = f.relative_to(src)
        t = dst / rel
        t.parent.mkdir(parents=True, exist_ok=True)
        if t.exists():
            f.unlink()               # same content-addressed name already there
        else:
            shutil.move(str(f), str(t))
        n += 1
    rels = ["scan", "rawtmp", "lineup", "heic"]
    if (src / "sessions").is_dir():
        rels += [f"sessions/{d.name}" for d in (src / "sessions").iterdir() if d.is_dir()] + ["sessions"]
    _prune(src, rels)
    return n


def check_writable(p: Path) -> str | None:
    """Create the folder if needed and test writing in it. Returns an error message or None."""
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return f"Cannot create the folder: {e.strerror or e}"
    if not p.is_dir():
        return "Not a folder"
    try:
        t = p / f".write_test_{os.getpid()}"
        t.write_text("ok")
        t.unlink()
    except OSError as e:
        return f"The folder is not writable: {e.strerror or e}"
    return None
