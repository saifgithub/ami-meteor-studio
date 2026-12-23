"""How long a scan takes, what it needs (memory, disk space) and how long it has left.

Times are seconds per sub and per megapixel for each step.  The figures below were measured on one
computer (10-core Apple Silicon Mac); what this computer really does on its own runs is remembered
(speeds.json next to the settings) and used instead.  Everything here is a guide: it only warns.
"""
from __future__ import annotations

import json
import math
import shutil
import time
from pathlib import Path

import paths
import raw

TRY_OVER = 300       # more raw subs than this: offer to try a part first
TRY_N = 100
MARGIN = 1.15        # round generously

# seconds per sub per megapixel (scan: per worker; prep and finish: see _per)
DEFAULT = {
    "stars": {"raw": 0.055, "xisf": 0.020, "compressed": 0.045, "tiff": 0.028, "fits": 0.022},
    "match": {"raw": 0.002, "xisf": 0.002, "compressed": 0.002, "tiff": 0.002, "fits": 0.002},
    "small": {"raw": 0.20, "xisf": 0.13, "compressed": 0.17, "tiff": 0.15, "fits": 0.14},
    "pass1": {"raw": 0.150, "xisf": 0.100, "compressed": 0.130, "tiff": 0.110, "fits": 0.105},
    "pass2": {"raw": 0.130, "xisf": 0.090, "compressed": 0.120, "tiff": 0.100, "fits": 0.095},
    "median": {"raw": 0.120, "xisf": 0.040, "compressed": 0.090, "tiff": 0.060, "fits": 0.050},
    "scan": {"raw": 0.50, "xisf": 0.45, "compressed": 0.48, "tiff": 0.46, "fits": 0.46},
    "roll": {"raw": 1.40, "xisf": 0.90, "compressed": 1.20, "tiff": 1.00, "fits": 0.95},
    "prep": {"raw": 0.27, "xisf": 0.27, "compressed": 0.27, "tiff": 0.27, "fits": 0.27},
}
STARTUP = 12.0           # reading headers, noise of a few subs, starting the workers
FINISH_PER_SUB = 0.01    # looking across the frames, not by megapixel

KIND_WORDS = {"raw": "camera raw", "xisf": "XISF", "compressed": "compressed XISF", "tiff": "TIFF", "fits": "FITS"}


# ---------------------------------------------------------------- remembered speeds
def _speeds_path() -> Path:
    return paths.config_dir() / "speeds.json"


def speeds() -> dict:
    try:
        d = json.loads(_speeds_path().read_text("utf-8"))
        return {k: float(v) for k, v in d.items() if isinstance(v, (int, float)) and v > 0}
    except (OSError, ValueError, AttributeError):
        return {}


def remember(step: str, kind: str, value: float):
    if not (0 < value < 1000):
        return
    d = speeds()
    key = f"{step}:{kind}"
    d[key] = round((d[key] + value) / 2 if key in d else value, 6)
    try:
        p = _speeds_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(d, indent=1), "utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _per(step: str, kind: str, mp: float, known: dict | None = None) -> float:
    """Seconds for one item of a step."""
    if step == "finish":
        return FINISH_PER_SUB
    known = speeds() if known is None else known
    return known.get(f"{step}:{kind}", DEFAULT[step][kind]) * mp


# ---------------------------------------------------------------- words
def about(seconds: float) -> str:
    """'about 2 h 10 min': rounded up, never to the second."""
    if seconds < 50:
        return "less than a minute"
    m = seconds / 60.0
    if m <= 10:
        m = math.ceil(m)
    elif m <= 60:
        m = 5 * math.ceil(m / 5)
    else:
        m = 10 * math.ceil(m / 10)
    if m < 60:
        return f"about {m} min"
    h, m = divmod(int(m), 60)
    return f"about {h} h {m} min" if m else f"about {h} h"


def _gb(n: float) -> str:
    g = n / 1e9
    return f"{math.ceil(g * 10) / 10:.1f} GB" if g < 3 else f"{math.ceil(g):.0f} GB"


# ---------------------------------------------------------------- what kind of subs
def kind_of(path: Path) -> tuple[str, int, int, int]:
    """(kind, width, height, channels) from one file's header."""
    from formats import open_image
    ext = path.suffix.lower()
    doc = open_image(path, registered=False)
    im = doc.images[0]
    w, h, c = im.width, im.height, im.channels
    if raw.is_raw(path):
        kind = "raw"
    elif ext == ".xisf":
        kind = "compressed" if im.element.get("compression") else "xisf"
    elif ext in (".tif", ".tiff"):
        kind = "tiff"
    else:
        kind = "fits"
    doc.images.clear()
    return kind, w, h, c


def middle(files: list, limit: int) -> list:
    """`limit` subs one after the other from the middle of the set (in name order, as a camera numbers
    them); all of them when there are not more than that."""
    from scan import natural_key
    if limit <= 0 or len(files) <= limit:
        return list(files)
    s = sorted(files, key=natural_key)
    a = (len(s) - limit) // 2
    return s[a:a + limit]


# ---------------------------------------------------------------- the plan of one scan
def plan(files: list, mode: str, master: Path | None, flip: bool, lineup: bool, session=None,
         workers: int | None = None, force: bool = False) -> dict:
    """What a scan of `files` would do, without decoding them.  `mode`: median | master | rolling.
    Returns {n, kind, mp, steps [[name, items, seconds per item]], seconds, memory, disk, workers,
    done {lineup, master, resume, scanned}}."""
    import reference
    import register
    import scan
    n = len(files)
    kind, W, H, C = kind_of(files[n // 2])
    mp = W * H / 1e6
    px = W * H
    known = speeds()
    steps: list = []
    done = {"lineup": False, "master": False, "resume": None, "scanned": 0, "stars": 0}

    def add(name, items, per=None):
        if items > 0:
            steps.append([name, items, _per(name, kind, mp, known) if per is None else per])

    lineup = lineup and mode != "rolling"
    opts = scan.ScanOpts()
    reg, entries, ok = None, {}, list(files)
    ref_bytes = 4.0 * C * px          # the reference, float32
    mem_ref = 0.0
    disk = ref_bytes * (2 if mode != "rolling" else 0)      # our copy (and mask) for the workers
    own = lineup and mode == "median"
    if lineup:
        if session is not None:
            saved = register.load(session.dir)
            if register.reusable(saved, files, master, flip):
                reg = saved
        if reg is None:
            have = sum(1 for p in files if register.stars_cached(p, flip))
            done["stars"] = have
            add("stars", n - have)
            add("match", n)
            mem_ref = 2 * px * 70
        else:
            done["lineup"] = True
            ok = [p for p in files if reg["records"].get(p.name, {}).get("ok")]
            entries = {str(Path(p).resolve()): {"transform": reg["records"][p.name]["transform"],
                                                "shape": list(reg["shape"]), "flip": bool(reg.get("flip"))} for p in ok}
    if own:
        k = len(ok)
        cache = reference.own_master_path(ok, flip or None, entries) if reg is not None else None
        if cache is not None and cache.exists():
            done["master"] = True
        elif k <= reference.OWN_MEDIAN_MAX:
            add("small", k)
            mem_ref = max(mem_ref, k * 4.0 * C * px + 100 * px)
        else:
            ck = reference.checkpoint_info(cache) if cache is not None else None
            i1 = i2 = 0
            if ck:
                i1, i2 = (k, ck["i"]) if ck["phase"] == 2 else (ck["i"], 0)
                done["resume"] = {"phase": ck["phase"], "sub": ck["i"], "of": k}
            add("pass1", k - i1)
            add("pass2", k - i2)
            mem_ref = max(mem_ref, 60.0 * C * px)
            disk += 1.2 * 4.0 * C * px * 4            # the checkpoint: a little over 4 pictures
        disk += ref_bytes
    elif mode == "median":
        sample = files if n <= opts.median_max_frames else files[:opts.sample_frames]
        cached = False
        if n <= opts.median_max_frames:
            cached = (paths.cache_dir() / f"refc_{reference._key(files, flip)}.npy").exists()
        if cached:
            done["master"] = True
        else:
            add("median", len(sample))
            k = len(sample)
            if kind in ("compressed", "tiff", "fits") or lineup:
                per = 2.0 * C * px if kind != "fits" else 4.0 * C * px
                held = k * per
                if held > reference.HOLD_LIMIT:
                    disk += held
                    held = 0
                mem_ref = max(mem_ref, held + 2 * k * C * 128 * W * 4 + 40 * px)
            elif kind == "raw":
                disk += min(k * 6.0 * px, raw.TMP_LIMIT)
                mem_ref = max(mem_ref, 2 * k * C * 128 * W * 4 + 60 * px)
            else:
                mem_ref = max(mem_ref, 2 * k * C * 128 * W * 4 + 40 * px)
        disk += ref_bytes
    elif mode == "master":
        mem_ref = max(mem_ref, 40.0 * C * px)

    # which frames are already scanned with these settings
    todo = len(ok)
    if session is not None and session.scan and not force and (reg is not None or not lineup):
        ident = ("master:" + scan._ident(master)) if mode == "master" else "rolling" if mode == "rolling" else \
            "own" if own else "median-all" if n <= opts.median_max_frames else "median-sample"
        scan_mode = "rolling" if mode == "rolling" else \
            "master" if (mode == "master" or own or n > opts.median_max_frames) else "median"
        key = scan.scan_key(scan_mode, ident, None, flip, register.identity_of(reg) if reg else "")
        todo = sum(1 for p in ok if session.needs_scan(p, key) is not None)
    done["scanned"] = len(ok) - todo
    free = scan._free_ram()
    nw = workers or scan.default_workers()
    per_worker = (95.0 if mode != "rolling" else 130.0) * px + 0.2e9
    if lineup:
        per_worker += 45.0 * px
        if not workers:
            nw = max(1, min(nw, int(free / 3e9)))
    nw = max(1, min(nw, todo or 1))
    if mode != "rolling" and todo and not (mode == "median" and not own and n <= opts.median_max_frames):
        add("prep", 1)
    name = "roll" if mode == "rolling" else "scan"
    add(name, todo, _per(name, kind, mp, known) / nw)
    add("finish", n if todo else 0)
    memory = max(mem_ref, per_worker * nw if todo else 0.0) + 0.3e9
    one = max(mem_ref, per_worker if todo else 0.0) + 0.3e9
    return {"n": n, "kind": kind, "mp": mp, "steps": steps, "workers": nw, "done": done, "todo": todo,
            "seconds": sum(i * p for _, i, p in steps) * MARGIN + (STARTUP if steps else 0),
            "memory": memory, "memory_one_worker": one, "disk": disk if steps else 0.0}


def describe(p: dict, free_ram: float, free_disk: float | None, total: int) -> dict:
    """The words of the "before you start" check: {lines [..], warnings [..]}."""
    n, d = p["n"], p["done"]
    what = f"{n:,} {KIND_WORDS[p['kind']]} sub{'' if n == 1 else 's'}"
    if n < total:
        what = f"{n:,} of {total:,} {KIND_WORDS[p['kind']]} subs (a try, from the middle of the set)"
    had = []
    if d["lineup"]:
        had.append("the line-up")
    elif d["stars"]:
        had.append(f"the stars of {d['stars']:,} subs")
    if d["master"]:
        had.append("the reference picture")
    elif d["resume"]:
        had.append(f"part of our own master (up to sub {d['resume']['sub']:,}, pass {d['resume']['phase']} of 2)")
    if d["scanned"]:
        had.append(f"{d['scanned']:,} scanned sub{'' if d['scanned'] == 1 else 's'}")
    lines = [f"{what}. " + ("Nothing new to scan: this takes a moment." if not p["todo"] and d["scanned"] else
                            f"Time: {about(p['seconds'])}.")]
    if had:
        lines.append("Already done: " + ", ".join(had) + ".")
    if p["todo"]:
        mem = f"Memory: about {_gb(p['memory'])} needed, {_gb(free_ram)} free."
        if free_disk is not None:
            mem += f" Cache drive: about {_gb(p['disk'])} needed, {_gb(free_disk)} free."
        lines.append(mem)
    warnings = []
    if p["todo"] and p["memory"] > free_ram:
        advice = "Close other programs before you start."
        if p["workers"] > 1 and p["memory_one_worker"] <= free_ram:
            advice = "Set Workers to 1, or close other programs."
        warnings.append(f"Memory may run short: the computer can slow down a lot. {advice}")
    if p["todo"] and free_disk is not None and p["disk"] + 1e9 > free_disk:
        warnings.append("The cache drive is nearly full. Free some space, or move the cache in Settings.")
    return {"lines": lines, "warnings": warnings}


def free_disk() -> float | None:
    probe = paths.cache_dir()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return float(shutil.disk_usage(probe).free)
    except OSError:
        return None


# ---------------------------------------------------------------- time left while a scan runs
class Tracker:
    """Fed by tick(step, done, total) from the running scan."""

    def __init__(self, p: dict):
        self.plan, self.kind, self.mp, self.workers = p["steps"], p["kind"], p["mp"], p["workers"]
        self.start = time.time()
        self.cur = None
        self.t0 = self.t_last = self.done0 = self.done = self.total = 0.0
        self.shown = None
        self.shown_at = 0.0
        self.carry = ""          # "Carrying on from sub 812 of 1539"
        self.carry_step = None

    def _close(self, now: float):
        step = self.cur
        # scan: from the workers' own times (app.py); match: the time to the next step holds other things too
        if step in DEFAULT and step not in ("scan", "roll", "match"):
            items, span = self.done - self.done0, self.t_last - self.t0
            if step == "prep":                     # one report at the start only
                items, span = 1, now - self.t0
            if items >= (1 if step == "prep" else 4) and span > 0.5:
                remember(step, self.kind, span / items / self.mp)
        self.cur = None

    def tick(self, step: str, done: float, total: float):
        now = time.time()
        if step not in [s[0] for s in self.plan]:      # not part of this scan (e.g. a preview made meanwhile)
            return
        if step == self.cur and step in ("scan", "roll") and self.done0 == 0 and done >= self.workers:
            self.t0, self.done0, self.done = now, done, done     # count from the end of the first round
        if step != self.cur:
            if self.carry:                    # it is about one step: gone when the next one starts
                if self.carry_step is None:
                    self.carry_step = step
                elif step != self.carry_step:
                    self.carry = ""
            self._close(now)
            self.cur, self.t0, self.t_last, self.done0 = step, now, now, done
        elif done != self.done:
            self.t_last = now
        self.done, self.total = done, total

    def finish(self, ok: bool = True):
        if self.cur:
            self._close(time.time() if ok else self.t_last)

    def left(self, now: float | None = None) -> float | None:
        """Seconds left, or None while it would mean nothing."""
        now = time.time() if now is None else now
        if self.cur is None:
            return None
        names = [s[0] for s in self.plan]
        if self.cur not in names:
            return None
        i = names.index(self.cur)
        per = self.plan[i][2]
        later = sum(n * p for _, n, p in self.plan[i + 1:])
        items = self.done - self.done0
        if self.cur in ("scan", "roll"):
            need = max(self.workers, 4)
            measured_from = self.done0 > 0
        else:
            need, measured_from = 3, True
        measured = measured_from and items >= need and self.t_last - self.t0 >= 3
        if measured:
            rate = (self.t_last - self.t0) / items
            here = max(rate * (self.total - self.done) - (now - self.t_last), 0.0)
        else:
            here = max(per * self.total - (now - self.t0), per * (self.total - self.done) * 0.5, 0.0)
        if not measured and now - self.start < 20:
            return self.shown if self.shown is None else max(self.shown - (now - self.shown_at), 0.0)
        value = here + later * MARGIN
        if self.shown is None:
            shown = value
        else:
            dt = max(now - self.shown_at, 0.0)
            expected = max(self.shown - dt, 0.0)
            shown = expected + (1 - math.exp(-dt / 20.0)) * (value - expected)
        self.shown, self.shown_at = shown, now
        return shown


TRACK: Tracker | None = None


def tick(step: str, done: float, total: float):
    if TRACK is not None:
        TRACK.tick(step, done, total)


def carry(text: str):
    if TRACK is not None:
        TRACK.carry, TRACK.carry_step = text, None
