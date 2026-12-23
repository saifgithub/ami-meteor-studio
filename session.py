"""Per-folder session: scan results, your decisions and settings, on disk.

Layout (next to the frames, falling back to the cache when the folder is
read-only):

    <folder>/meteor_session/
        scan.jsonl          one line per scanned frame, appended as it goes
        session.json        set-up, your decisions, settings, export log
        session.json.bak    previous version of session.json

Rules
  * The detector's output (scan.jsonl) and your decisions (session.json) are
    kept apart. A frame you have edited shows your list; a rescan never
    undoes an accept, a reject, a delete or a hand-drawn streak. New
    detections from a rescan are added as candidates to review.
  * "Leave out of the export" is kept apart from your decisions (data["left_out"]): the meteor stays
    accepted, and the frame does not count as edited, so a rescan still updates it.
  * A frame whose file changed (size or mtime) since it was scanned is stale.
  * Writes are atomic (temp file + rename).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from pathlib import Path

import numpy as np

from paths import cache_dir

DIRNAME = "meteor_session"
VERSION = 1


# ---- sub that does not line up with the reference ------------------------------------------
# Measured on a real set of 150+ subs. Aligned subs: star_resid 0.04-0.11 (median relative residual
# at the master's stars), star_resid_bad 0-0.10 (share of stars off by more than 25%), scale 0.80-0.94.
# Subs registered to a different frame: star_resid 1.9-13, star_resid_bad 0.92-0.97, scale <= 0.014.
# Partly matching ones (an older/other master): star_resid 0.5-0.75, star_resid_bad 0.76-0.89, scale ~0.35,
# 90-120 false streaks each. The limits sit 4-5 times above the aligned cluster and below all of those.
MIS_RESID = 0.4        # median relative star residual at or above this: stars do not cancel
MIS_BAD_FRAC = 0.5     # share of stars with more than 25% residual at or above this
MIS_SCALE = 0.1        # fitted master scale below this (with a residual over 0.25): nothing of the master is there
MIS_MIN_STARS = 15     # fewer measured stars: not enough to judge (poor_match covers it)


def misaligned_reason(rec: dict | None) -> str | None:
    """Why this scan record's frame does not line up with the reference, or None if it does (or
    cannot be judged). Computed from the stored match statistics, so it works on old sessions."""
    m = (rec or {}).get("match") or {}
    n, rs, rb = m.get("n_stars"), m.get("star_resid"), m.get("star_resid_bad")
    if n is None or rs is None or n < MIS_MIN_STARS:
        return None
    sc = m.get("scale") or ([m["star_scale"]] if m.get("star_scale") is not None else [])
    if rs >= MIS_RESID or (rb is not None and rb >= MIS_BAD_FRAC) or (sc and max(sc) < MIS_SCALE and rs >= 0.25):
        return f"stars don't cancel (median star residual {rs:.2f}" + (f", {rb * 100:.0f}% of stars off" if rb is not None else "") + ")"
    return None


# ---- foreground mask that moves over the night ----------------------------------------------
# data["fg_mask"] = {"keys": [{"name", "t", "idx", "points": [[x, y], ...]}], "margin": 30, "enabled": true}
# Every key has the same number of vertices; a sub between two keys gets each vertex interpolated
# linearly in time (scan epoch when every key and the sub have one, else file-order index).
# Before the first / after the last key the nearest key is used unchanged. One key = static mask.
FG_MARGIN = 30.0   # a rolling median smears a moving edge by about +-4 subs of motion; residue reaches ~20 px past it
FG_MIN_FRAC = 0.5        # a streak is masked when at least this share of its length is inside
FG_SAMPLES = 25


def fg_mask_clean(m: dict | None) -> dict | None:
    """Validated copy of a mask dict (raises ValueError), or None for an empty one."""
    if not m or not m.get("keys"):
        return None
    keys = []
    for k in m["keys"]:
        pts = [[float(p[0]), float(p[1])] for p in k.get("points", [])]
        if len(pts) < 3:
            raise ValueError("a mask needs at least 3 points")
        t = k.get("t")
        keys.append({"name": str(k.get("name", "")), "t": float(t) if t is not None else None,
                     "idx": int(k["idx"]) if k.get("idx") is not None else None, "points": pts})
    if len({len(k["points"]) for k in keys}) != 1:
        raise ValueError("all keys need the same number of points")
    if len({k["name"] for k in keys}) != len(keys):
        raise ValueError("two keys on the same sub")
    return {"keys": keys, "margin": max(0.0, float(m.get("margin", FG_MARGIN))), "enabled": bool(m.get("enabled", True))}


def fg_polygon(mask: dict | None, epoch: float | None, idx: int | None) -> np.ndarray | None:
    """The mask polygon (N x 2) for a sub at scan epoch `epoch` / file-order index `idx`, or None."""
    if not mask or not mask.get("enabled", True) or not mask.get("keys"):
        return None
    keys = mask["keys"]
    if len(keys) == 1:
        return np.array(keys[0]["points"], float)
    use_t = epoch is not None and all(k.get("t") is not None for k in keys)
    if use_t:
        ks = sorted(keys, key=lambda k: k["t"]); x = float(epoch); ts = [k["t"] for k in ks]
    else:
        if idx is None or any(k.get("idx") is None for k in keys):
            return np.array(keys[0]["points"], float)
        ks = sorted(keys, key=lambda k: k["idx"]); x = float(idx); ts = [float(k["idx"]) for k in ks]
    if x <= ts[0]:
        return np.array(ks[0]["points"], float)
    if x >= ts[-1]:
        return np.array(ks[-1]["points"], float)
    for i in range(len(ks) - 1):
        if ts[i] <= x <= ts[i + 1]:
            u = (x - ts[i]) / (ts[i + 1] - ts[i]) if ts[i + 1] > ts[i] else 0.0
            a, b = np.array(ks[i]["points"], float), np.array(ks[i + 1]["points"], float)
            return a + u * (b - a)
    return np.array(ks[-1]["points"], float)


def _inside_grown(poly: np.ndarray, pts: np.ndarray, margin: float) -> np.ndarray:
    """Which of `pts` (K x 2) are inside the polygon or within `margin` px of its outline."""
    x, y = pts[:, 0][:, None], pts[:, 1][:, None]
    a, b = poly, np.roll(poly, -1, axis=0)
    ax, ay, bx, by = a[:, 0][None], a[:, 1][None], b[:, 0][None], b[:, 1][None]
    cross = ((ay > y) != (by > y)) & (x < (bx - ax) * (y - ay) / np.where(by == ay, 1e-12, by - ay) + ax)
    inside = (cross.sum(axis=1) % 2) == 1
    if margin > 0:
        dx, dy = bx - ax, by - ay
        L2 = np.maximum(dx * dx + dy * dy, 1e-12)
        u = np.clip(((x - ax) * dx + (y - ay) * dy) / L2, 0, 1)
        d = np.hypot(x - (ax + u * dx), y - (ay + u * dy)).min(axis=1)
        inside |= d <= margin
    return inside


def streak_masked(s: dict, poly: np.ndarray | None, margin: float = FG_MARGIN) -> bool:
    """True when a detected (non-manual) streak lies mostly inside the grown mask polygon."""
    if poly is None or s.get("manual"):
        return False
    t = np.linspace(0.0, 1.0, FG_SAMPLES)
    pts = np.stack([s["x1"] + t * (s["x2"] - s["x1"]), s["y1"] + t * (s["y2"] - s["y1"])], axis=1)
    return float(_inside_grown(poly, pts, margin).mean()) >= FG_MIN_FRAC


def _atomic_write(path: Path, text: str, backup: bool = False):
    tmp = path.with_name(path.name + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)   # the folder may have been deleted and recreated
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    if backup and path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    tmp.replace(path)


def file_id(path: Path) -> dict:
    st = path.stat()
    return {"size": st.st_size, "mtime": int(st.st_mtime)}


def params_key(d: dict) -> str:
    return hashlib.sha1(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()[:12]


def same_trail(a: dict, b: dict, offset: float = 25.0, angle: float = 6.0) -> bool:
    """True if two streak dicts describe the same trail (same line, overlapping)."""
    da = np.array([a["x2"] - a["x1"], a["y2"] - a["y1"]], float)
    db = np.array([b["x2"] - b["x1"], b["y2"] - b["y1"]], float)
    la, lb = np.linalg.norm(da), np.linalg.norm(db)
    if la < 1 or lb < 1:
        return False
    ua, ub = da / la, db / lb
    if abs(float(ua @ ub)) < np.cos(np.radians(angle)):
        return False
    ref, oth, u = (a, b, ua) if la >= lb else (b, a, ub)
    n = np.array([-u[1], u[0]])
    o = np.array([ref["x1"], ref["y1"]], float)
    pts = np.array([[oth["x1"], oth["y1"]], [oth["x2"], oth["y2"]]], float) - o
    if np.abs(pts @ n).max() > offset + 0.5 * max(a.get("width", 4), b.get("width", 4)):
        return False
    t = np.sort(pts @ u)
    L = max(la, lb)
    overlap = min(t[1], L) - max(t[0], 0.0)
    return overlap > 0.3 * min(la, lb)


def match_streaks(marks: list[dict], streaks: list[dict]) -> dict[int, int]:
    """{position in marks: position in streaks}: which streak each mark means, one to one, nearest first."""
    pairs = []
    for i, m in enumerate(marks):
        for j, s in enumerate(streaks):
            if same_trail(m, s, angle=12.0):
                a, b = np.array([[m["x1"], m["y1"]], [m["x2"], m["y2"]]], float), \
                    np.array([[s["x1"], s["y1"]], [s["x2"], s["y2"]]], float)
                d = min(np.linalg.norm(a - b, axis=1).sum(), np.linalg.norm(a - b[::-1], axis=1).sum())
                pairs.append((float(d), i, j))
    out: dict[int, int] = {}
    for _, i, j in sorted(pairs):
        if i not in out and j not in out.values():
            out[i] = j
    return out


class Session:
    def __init__(self, folder: str | Path):
        self.folder = Path(folder).expanduser().resolve()
        self.dir, self.fallback = self._choose_dir()
        self.lock = threading.RLock()
        self.scan: dict[str, dict] = {}      # frame name -> latest scan record
        self.data: dict = {"version": VERSION, "folder": str(self.folder), "created": time.time(),
                           "setup": {}, "decisions": {}, "settings": {}, "exports": []}
        self._load()

    # ------------------------------------------------------------ storage
    def _choose_dir(self) -> tuple[Path, bool]:
        d = self.folder / DIRNAME
        if d.is_dir() and os.access(d, os.W_OK):
            return d, False
        try:
            d.mkdir(exist_ok=True)
            probe = d / ".write_test"
            probe.write_text("ok")
            probe.unlink()
            return d, False
        except OSError:
            h = hashlib.sha1(str(self.folder).encode()).hexdigest()[:16]
            d = cache_dir() / "sessions" / h
            d.mkdir(parents=True, exist_ok=True)
            return d, True

    @property
    def scan_file(self) -> Path:
        return self.dir / "scan.jsonl"

    @property
    def session_file(self) -> Path:
        return self.dir / "session.json"

    def _load(self):
        if self.session_file.exists():
            try:
                self.data.update(json.loads(self.session_file.read_text()))
            except Exception:
                bak = self.session_file.with_name("session.json.bak")
                if bak.exists():
                    self.data.update(json.loads(bak.read_text()))
        if self.scan_file.exists():
            with open(self.scan_file, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except json.JSONDecodeError:
                        continue          # a line cut short by a crash
                    if r.get("type") == "reset":
                        self.scan = {}
                    elif "name" in r:
                        self.scan[r["name"]] = r

    def save(self):
        with self.lock:
            self.data["saved"] = time.time()
            _atomic_write(self.session_file, json.dumps(self.data, indent=1), backup=True)

    def exists(self) -> bool:
        return self.session_file.exists() or self.scan_file.exists()

    # ------------------------------------------------------------ scan records
    def add_scan(self, rec: dict):
        """Append one frame's detector result (crash-safe: one line per frame)."""
        with self.lock:
            rec = {**rec, "t": time.time()}
            self.dir.mkdir(parents=True, exist_ok=True)
            line = json.dumps(rec) + "\n"
            try:                       # a line cut short by a crash must not swallow this record
                with open(self.scan_file, "rb") as f:
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        line = "\n" + line
            except OSError:
                pass
            with open(self.scan_file, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            self.scan[rec["name"]] = rec

    def compact(self):
        """Rewrite scan.jsonl with only the latest record per frame."""
        with self.lock:
            text = "".join(json.dumps(r) + "\n" for r in self.scan.values())
            _atomic_write(self.scan_file, text)

    def needs_scan(self, path: Path, key: str) -> str | None:
        """Why this frame must be (re)scanned, or None if its result is current."""
        r = self.scan.get(path.name)
        if r is None:
            return "new"
        if r.get("status") != "done":
            return "unfinished"
        fid = file_id(path)
        if (r.get("size"), r.get("mtime")) != (fid["size"], fid["mtime"]):
            return "changed"
        if r.get("key") != key:
            return "settings"
        return None

    # ------------------------------------------------------------ decisions
    def set_setup(self, **kw):
        with self.lock:
            self.data["setup"].update(kw)
            self.save()

    def set_decision(self, name: str, streaks: list[dict]):
        """Your full streak list for a frame (accepts, rejects, hand-drawn, colour settings).
        Detections missing from your list count as deleted, so a rescan won't bring them back."""
        with self.lock:
            streaks = [{k: v for k, v in s.items() if k != "masked"} for s in streaks]   # computed at load time
            self._follow_left_out(name, streaks)                                         # before they are replaced
            d = self.data["decisions"].get(name, {})
            d["streaks"] = streaks
            detected = (self.scan.get(name) or {}).get("streaks", [])
            removed = [s for s in d.get("removed", []) if not any(same_trail(s, m) for m in streaks)]
            for s in detected:
                if not any(same_trail(s, m) for m in streaks) and not any(same_trail(s, r) for r in removed):
                    removed.append({k: s[k] for k in ("x1", "y1", "x2", "y2", "width") if k in s})
            d["removed"] = removed
            d["edited"] = time.time()
            r = self.scan.get(name)
            if r:
                d["scan_t"] = r.get("t")
            self.data["decisions"][name] = d
            self.save()

    def reset_decisions(self) -> tuple[int, str | None]:
        """Forget every per-frame decision (a fresh start). The scan results are untouched.
        A copy of session.json as it is now (decisions included) goes to
        session.json.before-reset, because the rolling .bak is overwritten by the next save."""
        with self.lock:
            n = len(self.data["decisions"])
            keep = None
            if n and self.session_file.exists():
                keep = self.session_file.with_name("session.json.before-reset")
                shutil.copy2(self.session_file, keep)
            self.data["decisions"] = {}
            self.save()            # .bak = the file as it was, decisions included
            return n, str(keep) if keep else None

    def frame_streaks(self, name: str) -> tuple[list[dict], bool]:
        """Streaks to show for a frame: your decisions merged with the latest scan."""
        r = self.scan.get(name)
        detected = (r or {}).get("streaks", [])
        d = self.data["decisions"].get(name)
        if not d:
            return [dict(s) for s in detected], False
        mine = [dict(s) for s in d.get("streaks", [])]
        if r and d.get("scan_t") and r.get("t", 0) > d["scan_t"]:
            # rescanned after your edits: add only detections that are new
            removed = d.get("removed", [])
            nid = max([s.get("id", 0) for s in mine] + [0]) + 1
            # A detected streak you only accepted or rejected takes the rescan's line: a better
            # detector may find the trail's full length or join its pieces. Your accept/reject
            # is kept. Streaks drawn by hand or with endpoints you dragged (edited) are yours:
            # a rescan never moves them.
            for s in detected:
                hits = [i for i, m in enumerate(mine)
                        if not m.get("manual") and not m.get("edited")
                        and same_trail(s, m, angle=12.0)]
                if not hits:
                    continue
                first = mine[hits[0]]
                # keep your own fields (per-meteor colour etc.), take the detector's geometry
                upd = {**{k: v for k, v in first.items() if k not in s}, **s, "id": first.get("id"),
                       "accepted": any(mine[i].get("accepted") for i in hits), "note": s.get("note", "")}
                mine = [m for i, m in enumerate(mine) if i not in hits[1:]]
                mine[hits[0]] = upd
            for s in detected:
                if any(same_trail(s, m) for m in mine) or any(same_trail(s, m) for m in removed):
                    continue
                mine.append({**s, "id": nid, "accepted": False, "note": "new in rescan: review"})
                nid += 1
        return mine, True

    # ------------------------------------------------------------ left out of the export
    # data["left_out"] = {frame name: [copy of the streak]}.  Matched back to streaks by their line, so it
    # holds through re-scoring, rescans and new ids.  A mark is only ever on an accepted meteor.
    def left_out(self, name: str) -> list[dict]:
        return (self.data.get("left_out") or {}).get(name) or []

    def left_out_indices(self, name: str, streaks: list[dict]) -> set[int]:
        """Positions in `streaks` of the meteors to leave out of the export."""
        with self.lock:
            return set(match_streaks(self.left_out(name), streaks).values())

    def _store_left_out(self, name: str, marks: list[dict]):
        all_ = self.data.setdefault("left_out", {})
        if marks:
            all_[name] = [{k: v for k, v in m.items() if k != "masked"} for m in marks]
        else:
            all_.pop(name, None)
        if not all_:
            self.data.pop("left_out", None)

    def set_left_out(self, items: list[dict], out: bool):
        """items: [{name, id}].  Leave these meteors out of the export, or take them in again."""
        with self.lock:
            for it in items:
                name = it["name"]
                streaks = self.frame_streaks(name)[0]
                j = next((j for j, s in enumerate(streaks) if s.get("id") == it["id"]), None)
                if j is None:
                    continue
                marks = list(self.left_out(name))
                hit = {v: k for k, v in match_streaks(marks, streaks).items()}.get(j)
                if out and hit is None:
                    marks.append(dict(streaks[j]))
                elif not out and hit is not None:
                    marks.pop(hit)
                self._store_left_out(name, marks)
            self.save()

    def _follow_left_out(self, name: str, new: list[dict]):
        """Your new streak list for a frame is about to replace the old one: keep each mark on its meteor
        (dragged ends, colour), and drop it when the meteor is rejected or deleted, so that a meteor
        accepted again starts included."""
        marks = self.left_out(name)
        if not marks:
            return
        old = self.frame_streaks(name)[0]
        was, now = match_streaks(marks, old), match_streaks(marks, new)
        keep = []
        for i, m in enumerate(marks):
            if i in was:
                p = old[was[i]]
                q = next((s for s in new if s.get("id") == p.get("id")), None)
                if p.get("accepted") and q and q.get("accepted"):
                    keep.append(dict(q))
            elif i not in now:        # not there before and not now: wait for it
                keep.append(m)
        self._store_left_out(name, keep)

    def prune_left_out(self):
        """After a scan or re-score: move each mark to the line now found, drop those on rejected streaks."""
        with self.lock:
            changed = False
            for name, marks in list((self.data.get("left_out") or {}).items()):
                streaks = self.frame_streaks(name)[0]
                hit = match_streaks(marks, streaks)
                keep = [dict(streaks[hit[i]]) if i in hit else m for i, m in enumerate(marks)
                        if i not in hit or streaks[hit[i]].get("accepted")]
                if keep != marks:
                    self._store_left_out(name, keep)
                    changed = True
            if changed:
                self.save()

    # ------------------------------------------------------------ foreground mask
    def fg_mask(self) -> dict | None:
        m = self.data.get("fg_mask")
        return m if m and m.get("keys") else None

    def set_fg_mask(self, mask: dict | None):
        with self.lock:
            clean = fg_mask_clean(mask)
            if clean is None:
                self.data.pop("fg_mask", None)
            else:
                self.data["fg_mask"] = clean
            self.save()

    def fg_poly(self, name: str, idx: int | None):
        m = self.fg_mask()
        if not m:
            return None, 0.0
        return fg_polygon(m, (self.scan.get(name) or {}).get("epoch"), idx), float(m.get("margin", FG_MARGIN))

    def masked_streaks(self, name: str, streaks: list[dict], idx: int | None) -> set[int]:
        """Positions in `streaks` of non-manual ones the foreground mask hides for this sub."""
        poly, mg = self.fg_poly(name, idx)
        if poly is None:
            return set()
        return {i for i, s in enumerate(streaks) if streak_masked(s, poly, mg)}

    # ------------------------------------------------------------ settings / log
    def set_settings(self, **kw):
        with self.lock:
            self.data["settings"].update(kw)
            self.save()

    def log_export(self, entry: dict):
        with self.lock:
            self.data["exports"].append({**entry, "t": time.time()})
            self.save()

    # ------------------------------------------------------------ views
    def frames(self, current: list[Path] | None = None) -> list[dict]:
        """Batch-list entries: one per scanned frame (or per file in `current`)."""
        names = [p.name for p in current] if current is not None else list(self.scan)
        out = []
        for idx, name in enumerate(names):
            r = self.scan.get(name, {})
            # the folder may have been moved or renamed since the scan: prefer the file beside the session
            path = self.folder / name
            if not path.exists() and r.get("path"):
                path = Path(r["path"])
            streaks, edited = self.frame_streaks(name)
            stale = False
            try:
                fid = file_id(path)
                stale = bool(r) and (r.get("size"), r.get("mtime")) != (fid["size"], fid["mtime"])
            except OSError:
                stale = True
            mis = misaligned_reason(r)
            hidden = 0
            if mis:       # detections on a sub that does not line up are not meteors: only hand-drawn streaks count
                hidden = sum(1 for s in streaks if not s.get("manual"))
            msk = self.masked_streaks(name, streaks, idx)      # hidden by the foreground mask
            for i in msk:
                streaks[i]["masked"] = True
            if mis:
                vis = [s for s in streaks if s.get("manual")]
            else:
                vis = [s for i, s in enumerate(streaks) if i not in msk]
            acc = sum(1 for s in vis if s.get("accepted"))
            shown = [s for s in vis if s.get("accepted")]
            left = [shown[i].get("id") for i in sorted(self.left_out_indices(name, shown))] if self.left_out(name) else []
            fl = {**r.get("flags", {}), **({"misaligned": True, "misaligned_reason": mis} if mis else {})}
            out.append({"path": str(path), "name": name, "status": r.get("status", "pending"),
                        "seconds": r.get("seconds"), "streaks": streaks, "edited": edited,
                        "stale": stale, "accepted": acc, "candidates": len(vis) - acc, "left_out": left,
                        "misaligned": bool(mis), "misaligned_reason": mis, "hidden": hidden, "masked": len(msk), "epoch": r.get("epoch"), "idx": idx,
                        "flags": fl, "time": r.get("time"),
                        "match": r.get("match"), "error": r.get("error")})
        return out

    def clear(self) -> str:
        """Move the session aside (kept as a backup) and start empty."""
        with self.lock:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            bak = self.dir.with_name(self.dir.name + f".bak-{stamp}")
            if self.exists():
                shutil.move(str(self.dir), str(bak))
            self.dir.mkdir(parents=True, exist_ok=True)
            self.scan = {}
            self.data = {"version": VERSION, "folder": str(self.folder), "created": time.time(),
                         "setup": {}, "decisions": {}, "settings": {}, "exports": []}
            return str(bak)

    def summary(self) -> dict:
        return {"dir": str(self.dir), "fallback": self.fallback, "folder": str(self.folder),
                "out_dir": str(self.folder / "meteor_layers"),
                "frames": len(self.scan), "edited": len(self.data["decisions"]),
                "fg_mask": self.fg_mask(), "setup": self.data.get("setup", {}), "settings": self.data.get("settings", {}),
                "exports": self.data.get("exports", [])[-20:], "saved": self.data.get("saved")}


def rebuild_from_exports(session: Session, export_dir: Path) -> int:
    """Recreate decisions from exported meteor layers (Meteor:Streaks / .meteors.json).  Meteors you had
    left out of the export are not in those files: they come back from the session, still left out."""
    from xisf import open_xisf
    n = 0
    for f in sorted(export_dir.rglob("*_meteor.*")):
        streaks = crop = None
        if f.suffix.lower() == ".xisf":
            try:
                props = open_xisf(f).images[0].properties
                streaks = json.loads(props.get("Meteor:Streaks", "null"))
                crop = json.loads(props.get("Meteor:Crop", "null"))
            except Exception:
                continue
        elif f.name.endswith(".meteors.json"):
            try:
                side = json.loads(f.read_text())
                streaks, crop = side.get("streaks"), side.get("crop")
            except Exception:
                continue
        if not streaks:
            continue
        if crop:                 # a cropped file: back to the pixels of the full picture
            streaks = [{**s, **{k: round(s[k] + crop["x" if k[0] == "x" else "y"], 6)
                                for k in ("x1", "y1", "x2", "y2") if k in s}} for s in streaks]
        stem = f.name.split("_meteor.")[0]
        for src in session.folder.glob(stem + ".*"):
            if src.is_file() and src.name not in session.data["decisions"]:
                marks = session.left_out(src.name)
                have = match_streaks(marks, streaks)
                nid = max([s.get("id") or 0 for s in streaks] + [0])
                for i, m in enumerate(marks):
                    if i not in have:
                        nid += 1
                        used = any(s.get("id") == m.get("id") for s in streaks)
                        streaks = [*streaks, {**m, "id": nid if used else m.get("id"), "accepted": True}]
                session.data["decisions"][src.name] = {"streaks": streaks, "edited": time.time(),
                                                       "from_export": str(f)}
                n += 1
                break
    if n:
        session.save()
    return n
