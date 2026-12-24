"""AMI Meteor Studio — local web app.

Run:   python3 app.py [optional/path/to/file.xisf]
Open:  http://127.0.0.1:8765
"""
from __future__ import annotations

import base64
import hashlib
import io
import itertools
import json
import math
import re
import os
import sys
import threading
import time
import warnings
import webbrowser
from dataclasses import asdict
from pathlib import Path

import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from PIL import Image
from pydantic import BaseModel, Field
from scipy import ndimage as ndi

from detect import DetectParams, Streak, detect, radiant, reference_params, streak_mask
from formats import BASE_EXTS, IMAGE_EXTS, SUB_EXTS, check_orientation, open_image, pick_subs, read_base_picture
import estimate
import raw
from reference import _key as ref_key, build_reference, build_rolling_reference, neighbour_indices, own_master_path
import register
import scan as scan_mod
from session import (DIRNAME, Session, file_id, misaligned_reason, params_key, rebuild_from_exports,
                     streak_masked)
from meteor_layer import meteor_layer
from xisf import FITSKeyword, XISFFile, open_xisf
import align as align_mod
import colour as colour_mod
import meteor_view
import composite as composite_mod
import cutout
import export as export_mod
import finish as finish_mod

warnings.filterwarnings("ignore", category=RuntimeWarning)

import paths
from paths import cache_dir, resource_dir

HERE = resource_dir()
app = FastAPI(title="AMI Meteor Studio")
LOCK = threading.Lock()


class State:
    doc: XISFFile | None = None
    stretch: dict[tuple[int, str], tuple] = {}
    originals: dict[int, np.ndarray] = {}   # pre-edit copies for revert
    dirty: set[int] = set()
    ref: np.ndarray | None = None          # median luminance of a frame set
    ref_info: dict | None = None
    roll: dict | None = None               # rolling median: {"files": ordered paths, "flip", "index", "shape"}
    batch: dict = {"state": "idle"}
    export: dict = {"state": "idle"}


S = State()
BATCH_CANCEL = threading.Event()
EXPORT_CANCEL = threading.Event()
HIST_CACHE: dict = {}


# ---------------------------------------------------------------- helpers
def _doc() -> XISFFile:
    if S.doc is None:
        raise HTTPException(400, "No file open")
    return S.doc


def _is_rejection(img) -> bool:
    return (img.image_type or "").lower().startswith("rejection") or (img.id or "").startswith("rejection")


def _mtf(m, x):
    return ((m - 1) * x) / (((2 * m - 1) * x) - m)


def _stretch_params(i: int, mode: str):
    key = (i, mode)
    if key in S.stretch:
        return S.stretch[key]
    img = _doc().images[i]
    d = img.normalized()
    sub = d[:, ::4, ::4]
    params = []
    for c in sub:
        if mode == "linear":
            lo, hi = np.percentile(c, [0.5, 99.9])
            params.append((float(lo), float(max(hi, lo + 1e-6)), 0.5))
            continue
        med = float(np.median(c))
        mad = float(np.median(np.abs(c - med))) * 1.4826
        if _is_rejection(img):
            # rejection maps: show fraction rejected, saturating at ~2 frames
            hi = float(np.percentile(c, 99.99)) or 1.0
            params.append((0.0, max(hi * 0.5, 1e-6), 0.5))
            continue
        lo = max(med - 2.8 * mad, float(c.min()))
        hi = 1.0 if img.bounds in (None, (0.0, 1.0)) else float(c.max())
        hi = max(hi, med + 1e-6)
        x = (med - lo) / (hi - lo)
        m = float(_mtf(0.25, x)) if 0 < x < 1 else 0.5
        params.append((lo, hi, m))
    S.stretch[key] = params
    return params


def _render(i: int, region=None, outw: int = 1600, mode: str = "auto", channel: str = "rgb", exp=None) -> bytes:
    img = _doc().images[i]
    d = img.normalized()
    H, W = d.shape[1:]
    x, y, w, h = region or (0, 0, W, H)
    x, y = max(0, int(x)), max(0, int(y))
    w, h = min(int(w), W - x), min(int(h), H - y)
    if w <= 0 or h <= 0:
        raise HTTPException(400, "empty region")
    step = max(1, int(w // max(outw, 1)))
    view = d[:, y:y + h, x:x + w]
    if step > 1:
        hh, ww = (h // step) * step, (w // step) * step
        view = view[:, :hh, :ww].reshape(view.shape[0], hh // step, step, ww // step, step).mean(axis=(2, 4))
    out = []
    if mode == "export":       # the shared export stretch on the (downsampled) frame shown
        if not exp or not exp.get("factor", 0) > 0:
            raise HTTPException(400, "Export stretch needs a factor")
        bl = np.asarray(exp["black"], np.float32)
        if bl.size != view.shape[0]:
            bl = np.full(view.shape[0], float(bl.mean()), np.float32)
        g = exp.get("gains")
        g = np.asarray(g, np.float32) if g is not None and len(g) == view.shape[0] else None
        out = list(colour_mod.arcsinh_stretch(view, bl, exp["factor"], gains=g))
    else:
        for c, (lo, hi, m) in zip(view, _stretch_params(i, mode)):
            v = np.clip((c - lo) / (hi - lo), 0, 1)
            if mode != "linear" and abs(m - 0.5) > 1e-6:
                v = _mtf(m, v)
            out.append(v)
    if channel in ("r", "g", "b") and len(out) == 3:
        out = [out["rgb".index(channel)]]
    if channel == "lum" or len(out) == 1:
        arr = np.mean(out, axis=0) if len(out) > 1 else out[0]
        pil = Image.fromarray((arr * 255).astype(np.uint8), "L")
    else:
        arr = np.stack(out[:3], axis=-1)
        pil = Image.fromarray((arr * 255).astype(np.uint8), "RGB")
    if pil.width > outw:
        pil = pil.resize((outw, max(1, round(pil.height * outw / pil.width))), Image.LANCZOS)
    buf = io.BytesIO()
    pil.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def _info():
    doc = _doc()
    images = []
    for i, im in enumerate(doc.images):
        props = {}
        for k, v in im.properties.items():
            sv = v if isinstance(v, str) else json.dumps(v)
            props[k] = sv if len(sv) < 400 else sv[:400] + f"… ({len(sv)} chars)"
        images.append({
            "index": i, "id": im.id, "width": im.width, "height": im.height,
            "channels": im.channels, "sampleFormat": im.sample_format,
            "colorSpace": im.color_space, "imageType": im.image_type,
            "rejection": _is_rejection(im), "edited": i in S.dirty,
            "keywords": [k.__dict__ for k in im.keywords], "properties": props,
        })
    saved = None
    for im in doc.images:
        if "Meteor:Streaks" in im.properties:
            try:
                saved = json.loads(im.properties["Meteor:Streaks"])
            except Exception:
                pass
    return {"path": str(doc.path), "folder": str(doc.path.parent), "name": doc.path.name,
            "out_dir": str(doc.path.parent / "meteor_layers"), "size": doc.path.stat().st_size, "images": images,
            "properties": {k: (v if isinstance(v, str) else json.dumps(v)) for k, v in doc.properties.items()},
            "savedStreaks": saved,
            "refMatch": any(_ref_for(im, build=False) is not None for im in doc.images),
            "reference": S.ref_info}


def _streaks_from(payload: list[dict]) -> list[Streak]:
    out = []
    for d in payload:
        d = dict(d)
        d.setdefault("id", len(out) + 1)
        d.setdefault("accepted", True)
        d.setdefault("line_snr", 0.0)
        d.setdefault("coverage", 0.0)
        d.setdefault("mean_signal", 0.0)
        d.setdefault("snr", 0.0)
        d.setdefault("source", "manual")
        d.setdefault("width", 4.0)
        d["length"] = float(np.hypot(d["x2"] - d["x1"], d["y2"] - d["y1"]))
        d["angle"] = float(np.degrees(np.arctan2(d["y2"] - d["y1"], d["x2"] - d["x1"])))
        allowed = Streak.__dataclass_fields__.keys()
        out.append(Streak(**{k: v for k, v in d.items() if k in allowed}))
    return out


# ---------------------------------------------------------------- routes
@app.get("/")
def index():
    return FileResponse(HERE / "static" / "index.html")


DRIVES_TOKEN = "::drives::"


def _drives() -> list[str]:
    """Windows drive roots (os.listdrives on 3.12+, else probe A:..Z:)."""
    import string
    if hasattr(os, "listdrives"):
        try:
            return sorted(os.listdrives())
        except OSError:
            pass
    return [f"{c}:\\" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]


@app.get("/api/browse")
def browse(path: str = "", pictures: bool = False, photos: bool = False):
    if path == DRIVES_TOKEN and os.name == "nt":
        return {"path": "", "parent": "", "dirs": _drives(), "files": [], "roots": True, "sep": os.sep}
    p = Path(path).expanduser() if path else (S.doc.path.parent if S.doc else Path.cwd())
    if p.is_file():
        p = p.parent
    if not p.is_dir():
        raise HTTPException(404, f"Not a folder: {p}")
    dirs, files = [], []
    try:
        for e in sorted(p.iterdir(), key=lambda e: e.name.lower()):
            if e.name.startswith("."):
                continue
            try:
                if e.is_dir():
                    dirs.append(e.name)
                elif e.suffix.lower() in (composite_mod.PHOTO_EXTS | composite_mod.HEIC_EXTS if photos   # HEIC: to say why not
                                          else BASE_EXTS if pictures else SUB_EXTS):
                    files.append({"name": e.name, "size": e.stat().st_size})
            except OSError:
                continue
    except PermissionError:
        raise HTTPException(403, "Permission denied")
    parent = str(p.parent)
    if os.name == "nt" and p.parent == p:       # at a drive root: ".." lists the drives
        parent = DRIVES_TOKEN
    return {"path": str(p), "parent": parent, "dirs": dirs, "files": files, "sep": os.sep}


class OpenReq(BaseModel):
    path: str


@app.post("/api/open")
def open_file(req: OpenReq):
    with LOCK:
        try:
            doc = open_image(Path(req.path).expanduser(), _sub_flip(req.path))
            if raw.is_raw(doc.path):
                doc.images[0].data          # decode now, so a damaged file is reported here
        except Exception as e:
            raise HTTPException(400, f"Cannot open: {e}")
        S.doc, S.stretch, S.originals, S.dirty = doc, {}, {}, set()
        return _info()


@app.get("/api/info")
def info():
    return _info()


@app.get("/api/preview")
def preview(image: int = 0, outw: int = 2000, stretch: str = "auto", channel: str = "rgb",
            black: str = "", factor: float = 0.0, neutral: bool = False, base: str = ""):
    """stretch=export: the shared export stretch (black = comma list 0..1, empty = auto; factor =
    arcsinh factor; neutral = the base white balance gains; base = the base file the export uses,
    default the set's reference) applied to the downsampled frame."""
    with LOCK:
        exp = _export_stretch(black, factor, neutral, base) if stretch == "export" else None
        return Response(_render(image, None, outw, stretch, channel, exp), media_type="image/jpeg",
                        headers={"Cache-Control": "no-store"})


@app.get("/api/crop")
def crop(image: int, x: float, y: float, w: float, h: float, outw: int = 1200,
         stretch: str = "auto", channel: str = "rgb",
         black: str = "", factor: float = 0.0, neutral: bool = False, base: str = ""):
    with LOCK:
        exp = _export_stretch(black, factor, neutral, base) if stretch == "export" else None
        return Response(_render(image, (x, y, w, h), outw, stretch, channel, exp), media_type="image/jpeg",
                        headers={"Cache-Control": "no-store"})


@app.get("/api/pixel")
def pixel(image: int, x: int, y: int):
    im = _doc().images[image]
    if not (0 <= x < im.width and 0 <= y < im.height):
        return {"values": None}
    return {"values": [float(c[y, x]) for c in im.data]}


class DetectReq(BaseModel):
    image: int
    params: dict = {}
    reference: bool = False


ROLL_CACHE: list = []          # [(key, array)], most recent last: each entry is one sub's reference (~240 MB at full size)
ROLL_LOCK = threading.Lock()
ROLL_KEEP = 2


def _roll_index(roll: dict, path) -> int | None:
    ix = roll["index"]
    p = Path(path)
    for k in (str(p), str(p.expanduser().resolve()), p.name):
        if k in ix:
            return ix[k]
    return None


def _roll_ref(roll: dict, path) -> np.ndarray:
    """The rolling-median reference of one sub: the median of its neighbours in the scan's file order,
    built strip by strip (see reference.build_rolling_reference). A small cache keeps the last few."""
    i = _roll_index(roll, path)
    if i is None:
        raise HTTPException(400, f"{Path(path).name} is not one of the subs of the rolling scan")
    key = (id(roll), i)
    with ROLL_LOCK:
        for k, a in ROLL_CACHE:
            if k == key:
                ROLL_CACHE.remove((k, a))
                ROLL_CACHE.append((k, a))
                return a
        files = roll["files"]
        nb = neighbour_indices(i, len(files), scan_mod.ScanOpts().rolling_neighbours)
        a = build_rolling_reference([Path(files[j]) for j in nb], flip=roll["flip"], shape=tuple(roll["shape"]))
        ROLL_CACHE.append((key, a))
        del ROLL_CACHE[:-ROLL_KEEP]
        return a


def _have_ref() -> bool:
    return S.roll is not None or (S.ref is not None and S.ref.ndim == 3)


def _ref_shape() -> tuple:
    return tuple(S.roll["shape"]) if S.roll is not None else tuple(S.ref.shape)


def _ref_for_frame(path) -> np.ndarray:
    """The reference for one sub: the set's shared reference (median or master), or in a rolling
    median scan the median of that sub's neighbours."""
    if S.roll is not None:
        return _roll_ref(S.roll, path)
    if S.ref is None or S.ref.ndim != 3:
        raise HTTPException(400, "No colour reference: scan the subs folder first (Batch tab)")
    return S.ref


def _stretch_ref(roll: dict | None = None) -> np.ndarray:
    """What the shared stretch / white balance is judged on when there is no base file: the shared
    reference, or in a rolling scan the reference of the middle sub of the set."""
    roll = roll or S.roll
    if roll is None:
        return S.ref
    return _roll_ref(roll, roll["files"][len(roll["files"]) // 2])


def _ref_for(im, build: bool = True) -> np.ndarray | bool | None:
    if _is_rejection(im):
        return None
    if S.roll is not None:
        if tuple(S.roll["shape"][-2:]) != (im.height, im.width) or _roll_index(S.roll, _doc().path) is None:
            return None
        return _roll_ref(S.roll, _doc().path) if build else True
    if S.ref is None or S.ref.shape[-2:] != (im.height, im.width):
        return None
    if (S.ref_info or {}).get("kind") == "master":     # a master needs the scan's per-frame fit
        return None
    return S.ref


@app.post("/api/detect")
def run_detect(req: DetectReq):
    with LOCK:
        doc = _doc()
        im = doc.images[req.image]
        ref = _ref_for(im) if req.reference else None
        if req.reference and ref is None:
            raise HTTPException(400, "No matching reference: scan this frame's folder first (Batch tab)")
        base = reference_params() if ref is not None else DetectParams()
        fields = DetectParams.__dataclass_fields__
        p = DetectParams(**{**base.__dict__, **{k: type(getattr(base, k))(v) for k, v in req.params.items() if k in fields}})
        t = time.time()
        streaks, inf = detect(im.data, "rejection" if _is_rejection(im) else "image", p,
                              source=im.id or str(req.image), reference=ref)
        inf["reference"] = ref is not None
        inf["seconds"] = round(time.time() - t, 2)
        return {"streaks": [s.to_dict() for s in streaks], "info": inf}


PROFILE_CACHE: dict = {}


def _profile_map(im) -> tuple[np.ndarray, bool]:
    """Luminance for the brightness profile: the frame minus the scan's reference (scaled by the
    median ratio, as detect does) when one matches, else the frame itself. Cached per frame."""
    ref = _ref_for(im)
    key = (id(im), id(im.data), id(ref) if ref is not None else None)
    hit = PROFILE_CACHE.get(key)
    if hit is not None:
        return hit
    data = im.data
    lum = data.mean(axis=0, dtype=np.float32) if data.ndim == 3 else data.astype(np.float32)
    invalid = (data == 0).all(axis=0) if data.ndim == 3 else (data == 0)
    diff = False
    if ref is not None:
        r = ref.mean(axis=0, dtype=np.float32) if ref.ndim == 3 else ref.astype(np.float32)
        ok = ~invalid & (r != 0)
        if ok.any():
            k = float(np.median(lum[ok][::50]) / max(np.median(r[ok][::50]), 1e-12))
            lum = lum - k * r
            invalid = invalid | (r == 0)
            diff = True
    if invalid.any():
        lum = np.where(invalid, np.nan, lum).astype(np.float32)
    PROFILE_CACHE.clear()
    PROFILE_CACHE[key] = (lum, diff)
    return lum, diff


def _line_profile(lum: np.ndarray, x1: float, y1: float, x2: float, y2: float, ext: float, step: float):
    """Sample the brightness profile along (x1,y1)->(x2,y2), extended `ext` px past both ends: core
    (5 px across) minus the median of side bands 8-10 px out. Returns t (px from (x1, y1)), d, the
    noise of one sample, the unit direction and the line length."""
    H, W = lum.shape
    v = np.array([x2 - x1, y2 - y1], float)
    L = float(np.hypot(*v))
    if L < 1:
        raise HTTPException(400, "Line too short")
    u = v / L
    nrm = np.array([-u[1], u[0]])
    t = np.arange(-ext, L + ext + 1e-6, max(step, 0.5))
    core_o = np.arange(-2, 3, 1.0)
    side_o = np.array([-10, -9, -8, 8, 9, 10], float)
    offs = np.concatenate([core_o, side_o])
    xs = x1 + t[:, None] * u[0] + offs[None, :] * nrm[0]
    ys = y1 + t[:, None] * u[1] + offs[None, :] * nrm[1]
    inside = (xs >= 0) & (xs <= W - 1) & (ys >= 0) & (ys <= H - 1)
    vals = ndi.map_coordinates(lum, [ys.clip(0, H - 1), xs.clip(0, W - 1)], order=1, mode="nearest")
    vals = np.where(inside, vals, np.nan)
    core, side = vals[:, :5], vals[:, 5:]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        d = np.nanmean(core, axis=1) - np.nanmedian(side, axis=1)
    sv = side[np.isfinite(side)]
    sig_px = float(np.median(np.abs(sv - np.median(sv))) * 1.4826) if sv.size > 20 else 0.0
    # noise of one profile sample: mean of 5 core px minus the median of 6 side px
    noise = sig_px * float(np.sqrt(1 / 5 + 1.57 / 6))
    return t, d, noise, u, L


@app.get("/api/profile")
def api_profile(x1: float, y1: float, x2: float, y2: float, image: int = 0, step: float = 2.0):
    """Brightness along a line, extended past both ends. t = distance in px from (x1, y1); `ends`
    are the t of the two ends."""
    with LOCK:
        im = _doc().images[image]
        lum, diff = _profile_map(im)
    L0 = float(np.hypot(x2 - x1, y2 - y1))
    t, d, noise, u, L = _line_profile(lum, x1, y1, x2, y2, max(40.0, 0.3 * L0), step)
    return {"t": [round(float(a), 2) for a in t],
            "d": [None if not np.isfinite(a) else float(a) for a in d],
            "noise": noise, "ends": [0.0, L], "length": L, "diff": diff}


def _fit_run(t, d, noise, L, step, penalty=0.7, min_score=8.0):
    """Where the trail starts and ends along the profile. Maximum-scoring segment of the per-sample
    significance (d / noise - penalty): a segment is worth extending while its samples average more
    than `penalty` sigma, so the ends sit where the trail fades to the noise and short dips or
    patches of correlated background do not move them. This is equivalent to the 30 px running-mean
    > ~3 sigma criterion for a flat trail but does not depend on where an exact threshold crossing
    falls in the noise. Prefers the segment that covers the middle of the line; failing that, the
    best one overlapping the line. Returns (i0, i1) sample indices or None."""
    n = len(d)
    ok = np.isfinite(d)
    z = np.where(ok, np.nan_to_num(d) / noise, 0.0) - penalty
    z[~ok] = -penalty
    S = np.concatenate([[0.0], np.cumsum(z)])          # S[k] = sum of z[:k]
    m = int(np.argmin(np.abs(t - L / 2)))
    a = int(np.argmin(S[:m + 1]))                      # segment start: lowest cumulative before the middle
    b = int(np.argmax(S[m + 1:])) + m + 1              # end (exclusive index into S): highest after it
    if S[b] - S[a] >= min_score and ok[a:b].any():
        i0, i1 = a, b - 1
    else:                                              # best segment anywhere (Kadane)
        best, cur, st0, bs, be = 0.0, 0.0, 0, -1, -1
        for i in range(n):
            if cur <= 0:
                cur, st0 = 0.0, i
            cur += z[i]
            if cur > best:
                best, bs, be = cur, st0, i
        if best < min_score or bs < 0:
            return None
        i0, i1 = bs, be
    while i0 < i1 and not ok[i0]:
        i0 += 1
    while i1 > i0 and not ok[i1]:
        i1 -= 1
    if min(t[i1], L) - max(t[i0], 0.0) <= 0:           # nothing on the line itself
        return None
    return i0, i1


@app.get("/api/fit_ends")
def api_fit_ends(x1: float, y1: float, x2: float, y2: float, image: int = 0, step: float = 2.0,
                 penalty: float = 0.7):
    """Move both ends of a line to where the trail fades into the noise, along the line direction."""
    with LOCK:
        im = _doc().images[image]
        lum, _ = _profile_map(im)
    H, W = lum.shape
    L0 = float(np.hypot(x2 - x1, y2 - y1))
    ext = max(40.0, 0.3 * L0)
    for _ in range(5):
        t, d, noise, u, L = _line_profile(lum, x1, y1, x2, y2, ext, step)
        if noise <= 0:
            raise HTTPException(422, "Cannot fit: no usable noise estimate here")
        r = _fit_run(t, d, noise, L, max(step, 0.5), penalty=penalty)
        if r is None:
            raise HTTPException(422, "Cannot fit ends: no trail brighter than the noise along this line")
        i0, i1 = r
        if (i0 > 0 and i1 < len(t) - 1) or ext > 4 * max(H, W):
            break
        ext *= 2
    ta, tb = float(t[i0]), float(t[i1])
    if tb - ta < 10:
        raise HTTPException(422, f"Cannot fit ends: the trail found is only {tb - ta:.0f} px long")
    nx1, ny1 = x1 + ta * u[0], y1 + ta * u[1]
    nx2, ny2 = x1 + tb * u[0], y1 + tb * u[1]
    return {"x1": nx1, "y1": ny1, "x2": nx2, "y2": ny2, "length": float(np.hypot(nx2 - nx1, ny2 - ny1)),
            "angle": float(np.degrees(np.arctan2(ny2 - ny1, nx2 - nx1)))}


class StreakList(BaseModel):
    streaks: list[dict]


@app.post("/api/radiant")
def calc_radiant(req: StreakList):
    return {"radiant": radiant(_streaks_from(req.streaks))}


class RemoveReq(BaseModel):
    image: int
    streaks: list[dict]
    pad: float = 4.0


@app.post("/api/remove_streaks")
def remove_streaks(req: RemoveReq):
    """Replace pixels under accepted streaks with local background + noise."""
    with LOCK:
        im = _doc().images[req.image]
        st = _streaks_from(req.streaks)
        data = im.data
        if req.image not in S.originals:
            S.originals[req.image] = data.copy()
        data = data.copy()
        rng = np.random.default_rng(0)
        H, W = data.shape[1:]
        n = 0
        for s in st:
            if not s.accepted:
                continue
            m = streak_mask((H, W), [s], pad=req.pad)
            ys, xs = np.nonzero(m)
            if ys.size == 0:
                continue
            y0, y1 = max(ys.min() - 40, 0), min(ys.max() + 41, H)
            x0, x1 = max(xs.min() - 40, 0), min(xs.max() + 41, W)
            mm = m[y0:y1, x0:x1]
            ring = ndi.binary_dilation(mm, iterations=12) & ~mm
            for c in range(data.shape[0]):
                blk = data[c, y0:y1, x0:x1].astype(np.float32)
                # nearest-valid fill, then smooth -> background estimate
                idx = ndi.distance_transform_edt(mm, return_distances=False, return_indices=True)
                filled = blk[idx[0], idx[1]]
                bg = ndi.median_filter(filled, size=9)
                vals = blk[ring]
                sig = float(np.median(np.abs(vals - np.median(vals)))) * 1.4826 if vals.size else 0.0
                noise = rng.normal(0, sig, size=int(mm.sum())).astype(np.float32)
                blk[mm] = bg[mm] + noise
                if np.issubdtype(data.dtype, np.integer):
                    info = np.iinfo(data.dtype)
                    blk = np.clip(np.round(blk), info.min, info.max)
                data[c, y0:y1, x0:x1] = blk.astype(data.dtype)
            n += 1
        im.data = data
        S.dirty.add(req.image)
        S.stretch = {k: v for k, v in S.stretch.items() if k[0] != req.image}
        return {"removed": n}


class RevertReq(BaseModel):
    image: int


@app.post("/api/revert")
def revert(req: RevertReq):
    with LOCK:
        if req.image in S.originals:
            _doc().images[req.image].data = S.originals.pop(req.image)
            S.dirty.discard(req.image)
            S.stretch = {k: v for k, v in S.stretch.items() if k[0] != req.image}
        return {"ok": True}


class KeywordsReq(BaseModel):
    image: int
    keywords: list[dict]


@app.post("/api/keywords")
def set_keywords(req: KeywordsReq):
    with LOCK:
        im = _doc().images[req.image]
        im.keywords = [FITSKeyword(str(k.get("name", "")).upper()[:8], str(k.get("value", "")),
                                   str(k.get("comment", ""))) for k in req.keywords if k.get("name")]
        S.dirty.add(req.image)
        return {"ok": True, "count": len(im.keywords)}


class SaveReq(BaseModel):
    path: str
    images: list[int] | None = None
    streaks: list[dict] = []
    embed_streaks: bool = True
    overwrite: bool = False


@app.post("/api/save")
def save(req: SaveReq):
    with LOCK:
        doc = _doc()
        out = Path(req.path).expanduser()
        if out.suffix.lower() != ".xisf":
            out = out.with_suffix(".xisf")
        if out.exists() and not req.overwrite:
            raise HTTPException(409, f"{out.name} already exists")
        if out.resolve() == doc.path.resolve():
            raise HTTPException(409, "Refusing to overwrite the open source file; choose a new name")
        if register.get(doc.path) and out.exists() and (register.get(out) or out.parent.resolve() == doc.path.parent.resolve()):
            raise HTTPException(409, "This sub is shown lined up: saving it over a file of the subs folder would "
                                     "change your original. Choose a new name")
        idx = req.images if req.images else list(range(len(doc.images)))
        imgs = [doc.images[i] for i in idx]
        extra = None
        if req.embed_streaks:
            st = [s for s in req.streaks if s.get("accepted", True)]
            extra = {"Meteor:Streaks": json.dumps(st), "Meteor:Count": str(len(st))}
            kw = [k for k in imgs[0].keywords if k.name not in ("METEORS", "CREATOR")]
            kw.append(FITSKeyword("METEORS", str(len(st)), "Meteor streaks identified"))
            kw.append(FITSKeyword("CREATOR", "'AMI Meteor Studio'", "Software that wrote this file"))
            imgs[0].keywords = kw
        t = time.time()
        doc.save(out, imgs, extra)
        return {"path": str(out), "bytes": out.stat().st_size, "seconds": round(time.time() - t, 1)}


class MaskReq(BaseModel):
    path: str
    image: int
    streaks: list[dict]
    pad: float = 4.0
    fmt: str = "png"


@app.post("/api/export_mask")
def export_mask(req: MaskReq):
    with LOCK:
        im = _doc().images[req.image]
        m = streak_mask((im.height, im.width), _streaks_from(req.streaks), pad=req.pad)
        out = Path(req.path).expanduser()
        if req.fmt == "xisf":
            # minimal standalone XISF mask (Float32 gray)
            from xisf import SIGNATURE
            import struct
            data = m.astype(np.float32)
            xml = (f'<?xml version="1.0" encoding="UTF-8"?><xisf version="1.0" xmlns="http://www.pixinsight.com/xisf">'
                   f'<Image geometry="{im.width}:{im.height}:1" sampleFormat="Float32" bounds="0:1" colorSpace="Gray" '
                   f'location="attachment:4096:{data.nbytes}"/></xisf>').encode()
            out = out.with_suffix(".xisf")
            if register.get(out):
                raise HTTPException(409, "Refusing to write the mask over one of your subs; choose a new name")
            with open(out, "wb") as f:
                f.write(SIGNATURE + struct.pack("<I", len(xml)) + b"\0" * 4 + xml)
                f.write(b"\0" * (4096 - f.tell()))
                f.write(data.tobytes())
        else:
            out = out.with_suffix(".png")
            Image.fromarray((m * 255).astype(np.uint8)).save(out)
        return {"path": str(out), "pixels": int(m.sum())}


# ---------------------------------------------------------------- batch
class BatchReq(BaseModel):
    folder: str
    pattern: str = ""   # empty = every image file in the folder
    use_cache: bool = True
    force: bool = False  # rescan every frame, even those already scanned with the same settings
    reset_decisions: bool = False   # forget the per-frame edits of the earlier scan before scanning
    reference: str = "median"   # median (of these frames) | rolling (median of the nearest subs per sub) | master (a file)
    master: str = ""            # path of the master when reference == "master"
    workers: int | None = None  # None = automatic
    flip: bool = False          # read FITS/TIFF frames flipped vertically
    radiant_x: float | None = None
    radiant_y: float | None = None
    # "register" in requests: line up the subs, auto (when their stars say they are not) | on | off
    lineup: str = Field("auto", alias="register")
    limit: int = 0              # try first: only this many subs, one after the other from the middle (0: all)


def _frame_set(folder: Path, pattern: str) -> list[Path]:
    """The frames the user asked for, taken at face value: every image or camera raw file in the folder
    (formats.SUB_EXTS), or the files matching `pattern`. No guessing from file names. Without a
    pattern a folder holding both raw and other files gives one of the two kinds (formats.pick_subs).
    All frames must have the same size; if they don't, say so rather than drop files."""
    cand = sorted(folder.glob(pattern)) if pattern else sorted(folder.iterdir())
    files = [f for f in cand if f.is_file() and not f.name.startswith(".")
             and f.suffix.lower() in SUB_EXTS]
    if not pattern:
        files = pick_subs(files)[0]
    if any(raw.is_raw(f) for f in files) and not raw.available():
        raise ValueError(raw.MISSING)
    geo: dict[Path, tuple] = {}
    bad: list[str] = []
    for f in files:
        try:
            im = open_image(f, registered=False).images[0]
            geo[f] = (im.width, im.height, im.channels)
        except Exception as e:
            bad.append(f"{f.name} ({e})")
    if bad:
        raise ValueError(f"Can't read {len(bad)} file(s): " + "; ".join(bad[:5]))
    sizes: dict[tuple, list[str]] = {}
    for f, g in geo.items():
        sizes.setdefault(g, []).append(f.name)
    if len(sizes) > 1:
        desc = "; ".join(f"{len(n)} at {g[0]}x{g[1]}x{g[2]} (e.g. {n[0]})"
                         for g, n in sorted(sizes.items(), key=lambda kv: -len(kv[1])))
        raise ValueError(f"The selected files are not all the same size: {desc}. "
                         "Use the Files pattern to pick one set of registered frames.")
    return list(geo)


def _left_aside(folder: Path, pattern: str, files: list[Path]) -> str:
    """Words for the files of the other kind that a mixed raw folder has."""
    if pattern or not any(raw.is_raw(f) for f in folder.iterdir()):
        return ""
    cand = [f for f in folder.iterdir() if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in SUB_EXTS]
    n = len(cand) - len(files)
    what = "other image" if raw.is_raw(files[0]) else "raw"
    return f" ({n} {what} file{'' if n == 1 else 's'} not used; set Files to choose them)" if n else ""


# ---- sessions (results and edits saved next to the frames)
SESSIONS: dict[str, Session] = {}


def _folder_of(folder: str) -> Path:
    p = Path(folder).expanduser()
    if p.is_file():
        p = p.parent
    if not p.is_dir():
        raise HTTPException(404, f"Not a folder: {p}")
    return p.resolve()


def get_session(folder: str | Path) -> Session:
    p = Path(folder).expanduser().resolve()
    old = SESSIONS.get(str(p))
    if old is not None and not old.dir.is_dir():
        # The session folder vanished since it was opened (e.g. the subs folder was
        # deleted and recreated by a new registration run): start a fresh session.
        old = None
    if old is None:
        SESSIONS[str(p)] = Session(p)
    return SESSIONS[str(p)]


def _sub_flip(path) -> bool | None:
    """True for a sub whose folder was scanned with "Flip frames": its streaks are in flipped pixels, so
    the viewer, the colour tools and export must read it the same way. None: the file's own row order."""
    p = Path(path).expanduser()
    try:
        if not _session_exists_on_disk(p.parent.resolve()):
            return None
        sess = get_session(p.parent)
    except Exception:
        return None
    return True if p.name in sess.scan and (sess.data.get("setup", {}).get("ui") or {}).get("flip") else None


def _session_exists_on_disk(folder: Path) -> bool:
    if str(folder) in SESSIONS:
        return SESSIONS[str(folder)].exists()
    d = folder / DIRNAME
    if (d / "session.json").exists() or (d / "scan.jsonl").exists():
        return True
    d = cache_dir() / "sessions" / hashlib.sha1(str(folder).encode()).hexdigest()[:16]
    return (d / "session.json").exists() or (d / "scan.jsonl").exists()


def _keyword(im, name: str) -> str | None:
    for k in im.keywords:
        if k.name.upper() == name:
            return str(k.value).strip().strip("'").strip() or None
    return None


def _json_safe(o):
    return json.loads(json.dumps(o, default=lambda v: v.item() if hasattr(v, "item") else str(v)))


# ---- lined-up subs (register.py)
def _set_registry(entries: dict):
    """Change which files are read lined up, and drop everything worked out from the other pixels."""
    with LOCK:
        old = register.entries()
        if old == entries:
            return
        if S.export.get("state") == "running" and any(entries.get(k) != v for k, v in old.items()):
            raise ValueError("An export is running: wait until it finishes")
        _look_stop()
        register.set_registry(entries)
        for c in (HIST_CACHE, NEU_CACHE, EXP_AUTO, PREV_CACHE, PROFILE_CACHE, align_mod._CACHE):
            c.clear()
        if S.doc is not None:
            k = str(Path(S.doc.path).resolve())
            if old.get(k) != entries.get(k):      # the open picture is one of them: read it again
                try:
                    S.doc = open_image(S.doc.path, _sub_flip(S.doc.path))
                except Exception:
                    S.doc = None
                S.stretch, S.originals, S.dirty = {}, {}, set()


def _restore_registration(folder: Path, sess: Session) -> dict | None:
    """Put the line-up of this folder's last scan back (nothing when it had none): afterwards the viewer,
    previews and export see the same pixels as the scan did. Returns the registration or None."""
    info = sess.data.get("setup", {}).get("registration")
    reg = register.load(sess.dir) if info and info.get("active") else None
    entries = {}
    if reg and register.identity_of(reg) == info.get("id"):
        for name, stamp in reg["files"].items():
            try:
                if register.file_stamp(folder / name) != stamp:      # the file changed: its transform is stale
                    reg["records"].pop(name, None)
            except OSError:
                reg["records"].pop(name, None)
        entries = register.entries_for(reg, folder)
    else:
        reg = None
    _set_registry(entries)
    return reg


def _load_reference(folder: Path, files: list[Path], sess: Session) -> bool:
    """Put the reference the last scan used into S.ref (median or master) so export, the
    histogram and colour measurement use the same one. Returns True if one was loaded."""
    setup = sess.data.get("setup", {})
    ui = setup.get("ui") or {}
    flip = bool(ui.get("flip"))
    reg = _restore_registration(folder, sess)
    S.roll = None
    ROLL_CACHE.clear()
    if setup.get("mode") == "rolling":      # one reference per sub, none kept: remember the scan's file order
        fl = [folder / n for n in (setup.get("order") or [])]
        fl = [f for f in fl if f.is_file()]
        if len(fl) < scan_mod.ScanOpts().rolling_min + 1:
            return False
        try:
            im = open_image(fl[0], True if flip else None).images[0]
        except Exception:
            return False
        shape = [im.channels, im.height, im.width]
        index = {}
        for i, f in enumerate(fl):
            index[str(f)] = i
            index[str(f.resolve())] = i
            index.setdefault(f.name, i)
        S.ref = None
        S.roll = {"files": [str(f) for f in fl], "flip": flip, "shape": shape, "index": index}
        S.ref_info = {"folder": str(folder), "frames": len(fl), "shape": shape, "kind": "rolling", "master": None,
                      "description": setup.get("reference")}
        return True
    cands = []
    if setup.get("reference_file"):
        cands.append(Path(setup["reference_file"]))
    if reg is not None:       # a cached plain median is of the subs as they are on disk: not these pixels
        if str(setup.get("reference_ident", "")).startswith("own:"):
            ok = [f for f in files if reg["records"].get(f.name, {}).get("ok")]
            if len(ok) >= 3:
                cands.append(own_master_path(ok, flip or None))
    elif len(files) >= 3:
        cands.append(cache_dir() / f"refc_{ref_key(files, flip)}.npy")
    for c in cands:
        if c.exists():
            arr = np.load(c)
            if arr.ndim == 3:
                master = setup.get("mode") == "master"
                S.ref = arr
                S.ref_info = {"folder": str(folder), "frames": len(files), "shape": list(arr.shape),
                              "kind": "master" if master else "median",
                              "master": ui.get("master") or setup.get("master") if master else None,
                              "description": setup.get("reference")}
                return True
    return False


LINE_SEEN: dict = {}      # what the quick line-up check last said: (folder, pattern, master, flip) -> line up?


def _line_key(folder, pattern: str, master, flip) -> tuple:
    return str(folder), pattern, str(master or ""), bool(flip)


def _listing(folder: Path, pattern: str, master: Path | None = None) -> list[Path]:
    """The subs of a folder by their names only (nothing is opened)."""
    cand = sorted(folder.glob(pattern)) if pattern else sorted(folder.iterdir())
    files = [x for x in cand if x.is_file() and not x.name.startswith(".") and x.suffix.lower() in SUB_EXTS
             and (master is None or x.resolve() != master.resolve())]
    return files if pattern else pick_subs(files)[0]


@app.post("/api/batch/estimate")
def batch_estimate(req: BatchReq):
    """"Before you start": how many subs, how long, how much memory and cache space.  Writes nothing."""
    none = {"lines": [], "warnings": []}
    try:
        folder = _folder_of(req.folder)
        if not req.folder.strip() or S.batch.get("state") == "running":
            return none
        master = None
        if req.reference == "master":
            master = Path(req.master).expanduser()
            if not req.master or not master.is_file() or master.suffix.lower() not in IMAGE_EXTS:
                return none
        files = _listing(folder, req.pattern, master)
        if len(files) < (1 if master else 3):
            return none
        total = len(files)
        files = estimate.middle(files, req.limit)
        sess = get_session(folder) if _session_exists_on_disk(folder) else None
        lineup = req.lineup == "on"
        if req.lineup == "auto" and req.reference != "rolling":
            seen = LINE_SEEN.get(_line_key(folder, req.pattern, master, req.flip))
            if any(raw.is_raw(f) for f in files):
                lineup = True
            elif seen is not None:
                lineup = seen
            elif sess is not None:
                lineup = register.reusable(register.load(sess.dir), files, master, req.flip)
        p = estimate.plan(files, req.reference, master, req.flip, lineup, sess, req.workers, req.force)
        out = estimate.describe(p, scan_mod._free_ram(), estimate.free_disk(), total)
        if p["kind"] == "raw" and total > estimate.TRY_OVER and len(files) == total:
            out["try"] = {"n": estimate.TRY_N, "of": total}
        if len(files) < total:
            out["trying"] = {"n": len(files), "of": total}
        return out
    except Exception as e:  # noqa: BLE001  only a guide: a scan will say what is wrong
        return {**none, "error": f"{type(e).__name__}: {e}"}


def _plan_tracker(files, req: BatchReq, master, line_up: bool, sess: Session):
    try:
        estimate.TRACK = estimate.Tracker(estimate.plan(files, req.reference, master, bool(req.flip), line_up, sess,
                                                        req.workers, req.force))
    except Exception:  # noqa: BLE001  no time left is shown; the scan goes on
        import traceback
        traceback.print_exc()
        estimate.TRACK = None


def _batch_run(folder: Path, req: BatchReq):
    B = S.batch
    pattern, force = req.pattern, req.force
    finished = False
    try:
        files = _frame_set(folder, pattern)
        aside = _left_aside(folder, pattern, files) if files else ""
        total = len(files)
        files = estimate.middle(files, req.limit)
        master_mode = req.reference == "master"
        rolling_mode = req.reference == "rolling"
        master = None
        if master_mode:
            master = Path(req.master).expanduser()
            if not master.is_file():
                raise ValueError(f"Master file not found: {master}")
            if master.suffix.lower() not in IMAGE_EXTS:
                raise ValueError(f"Master must be one of {', '.join(sorted(IMAGE_EXTS))}")
        need = 1 if master_mode else (scan_mod.ScanOpts().rolling_min + 1 if rolling_mode else 3)
        if len(files) < need:
            raise ValueError(f"Found {len(files)} matching frames in {folder}; need at least {need}"
                             + ("" if master_mode else " subs (or choose a master)" if rolling_mode else " registered subs (or choose a master)"))
        sess = get_session(folder)
        ui = {"mode": "master" if master_mode else ("rolling" if rolling_mode else "median"), "master": str(master) if master else "",
              "workers": req.workers, "flip": bool(req.flip), "pattern": pattern, "register": req.lineup}
        B.update(total=len(files), files=[str(f) for f in files], message="Preparing the reference", ui=ui,
                 using=(f"{len(files)} of {total} subs (a try, from the middle)" if len(files) < total
                        else f"{len(files)} files like {files[0].name}") + aside)
        sess.set_setup(ui=ui, pattern=pattern)
        flip = bool(req.flip)

        # ---- line the subs up first, when they are not (never for a rolling median)
        reg = None
        done_before = 0.0              # share of the progress bar used before the scan
        _set_registry({})
        if not rolling_mode and req.lineup != "off":
            saved = register.load(sess.dir)
            usable = register.reusable(saved, files, master, flip)
            line_up = req.lineup == "on"
            if not line_up:
                B.update(message="Checking whether the subs are lined up")
                chk = register.check_registered(files, master, flip, cancel=BATCH_CANCEL.is_set)
                B["lined_up"] = chk
                line_up = chk["register"] or (chk["lined_up"] is None and usable)
            _plan_tracker(files, req, master, line_up, sess)
            if line_up:
                if usable:
                    reg = saved
                else:
                    def reg_prog(f, m):
                        B.update(progress=round(0.3 * float(f), 4), message=m)
                    reg = register.compute_registration(files, target=master, flip=flip, progress=reg_prog,
                                                        cancel=BATCH_CANCEL)
                    register.save(sess.dir, reg)
                    done_before = 0.3
                n_ok = sum(1 for r in reg["records"].values() if r.get("ok"))
                if n_ok < (1 if master_mode else 3):
                    why = next((r["reason"] for r in reg["records"].values() if not r.get("ok")), "")
                    raise ValueError(f"Only {n_ok} of {len(files)} subs could be lined up, too few to go on"
                                     + (f" ({why})" if why else "")
                                     + ". If they are lined up already, switch 'Line up the subs' off.")
                _set_registry(register.entries_for(reg, folder))

        if master_mode and reg is not None:
            mim = open_image(master).images[0]
            first = next(f for f in files if reg["records"].get(f.name, {}).get("ok"))
            fim = open_image(first, True if flip else None).images[0]
            if mim.channels != fim.channels:
                raise ValueError(f"Master has {mim.channels} channels but the frames have {fim.channels}")
        elif master_mode:
            B.update(message="Checking the master against the frames")
            mim = open_image(master).images[0]
            fim = open_image(files[0], True if flip else None).images[0]
            if (mim.width, mim.height, mim.channels) != (fim.width, fim.height, fim.channels):
                raise ValueError(f"Master is {mim.width}x{mim.height}x{mim.channels} but the frames are "
                                 f"{fim.width}x{fim.height}x{fim.channels}; use a master registered to them")
            if files[0].suffix.lower() != ".xisf":      # FITS / TIFF row order is a guess: look at the stars
                chk = check_orientation(fim.normalized(), mim.normalized())
                B["orientation"] = {**{k: (round(v, 3) if isinstance(v, float) else v) for k, v in chk.items()},
                                    "flip_applied": flip}
                if chk["result"] in ("flipped", "mirrored"):
                    what = ("upside down (flipped vertically)" if chk["result"] == "flipped"
                            else "mirrored left-right (a flip cannot fix this; check the file or the master)")
                    if chk["result"] == "flipped":
                        raise _NeedFlip(f"The frames look {what} compared with the master"
                                        + (" even after flipping" if flip else "")
                                        + ("" if flip else ". Tick 'Flip frames vertically' and scan again."),
                                        chk, can_flip=not flip)
                    raise _NeedFlip(f"The frames look {what} compared with the master.", chk, can_flip=False)
                if chk["result"] == "mismatch":
                    B["orientation_note"] = f"Could not confirm the orientation ({chk.get('reason') or 'no match'})"

        def prog(f, m):
            B.update(progress=round(done_before + (1 - done_before) * float(f), 4), message=m)

        if estimate.TRACK is None:
            _plan_tracker(files, req, master, False, sess)

        if req.reset_decisions:
            n, keep = sess.reset_decisions()
            B.update(reset=n, reset_backup=keep)

        rad = (req.radiant_x, req.radiant_y) if req.radiant_x is not None and req.radiant_y is not None else None
        res = scan_mod.run_scan(folder, files, sess, master=master, workers=req.workers, progress=prog,
                                cancel=BATCH_CANCEL, force=force, radiant=rad, flip=flip,
                                rolling=rolling_mode, registration=reg)
        finished = True
        T = estimate.TRACK
        if T is not None and res.get("sec_per_frame") and res.get("scanned", 0) >= 3:
            estimate.remember("roll" if rolling_mode else "scan", T.kind, res["sec_per_frame"] / T.mp)
        sess.prune_left_out()
        S.ref = S.ref_info = S.roll = None
        loaded = _load_reference(folder, files, sess)
        note = (f"{res['scanned']} scanned, {res['skipped']} already done" if res.get("skipped") or force
                else f"{res['scanned']} scanned")
        B.update(scan=_json_safe(res), note=note, skipped=res.get("skipped", 0), to_scan=res.get("scanned", 0),
                 workers=res.get("workers"))
        if res.get("cancelled"):
            B.update(state="cancelled", message=f"Stopped after {res['scanned']} frame{'s' if res['scanned'] != 1 else ''}"
                     + (f" ({res['frames'] - res['scanned'] - res['skipped']} not scanned)" if res.get("frames") else "")
                     + ". Scan folder carries on from here.")
        else:
            B.update(state="done", progress=1.0,
                     message=f"Done: {len(files)} frames ({note}); {res['accepted']} accepted"
                     + (f"; {res['left_out']} sub{'' if res['left_out'] == 1 else 's'} left out (see the list)" if res.get("left_out") else "")
                     + (f"; {res['misaligned']} subs do not line up with the reference" if res.get("misaligned") else "")
                     + ("" if loaded else "; reference not loaded"))
    except _NeedFlip as e:
        B.update(state="orientation", message=str(e), orientation={**e.check, "can_flip": e.can_flip})
    except InterruptedError:
        B.update(state="cancelled",
                 message="Stopped before any frame was scanned. The work so far is kept: Scan folder carries on.")
    except Exception as e:
        import traceback
        traceback.print_exc()
        B.update(state="error", message=f"{type(e).__name__}: {e}" if not isinstance(e, ValueError) else str(e))
    finally:
        T, estimate.TRACK = estimate.TRACK, None
        if T is not None:
            T.finish(finished)


class _NeedFlip(Exception):
    def __init__(self, msg: str, check: dict, can_flip: bool):
        super().__init__(msg)
        self.check, self.can_flip = check, can_flip


@app.post("/api/batch/start")
def batch_start(req: BatchReq):
    folder = _folder_of(req.folder)
    if S.batch.get("state") == "running":
        raise HTTPException(409, "A batch is already running")
    if req.reference not in ("median", "rolling", "master"):
        raise HTTPException(400, "reference must be 'median', 'rolling' or 'master'")
    if req.reference == "master" and not req.master:
        raise HTTPException(400, "Choose the master file")
    if req.lineup not in ("auto", "on", "off"):
        raise HTTPException(400, "register must be 'auto', 'on' or 'off'")
    if S.export.get("state") == "running" and register.active():
        raise HTTPException(409, "An export is running: wait until it finishes")
    if _comp_running():
        raise HTTPException(409, "A composite picture is being made: wait until it finishes")
    BATCH_CANCEL.clear()
    estimate.TRACK = None
    _look_stop()
    S.batch = {"state": "running", "folder": str(folder), "progress": 0.0, "message": "Reading headers",
               "total": 0, "files": [], "started": time.time()}
    threading.Thread(target=_batch_run, args=(folder, req), daemon=True).start()
    return batch_status()


def _frames_for(B: dict) -> list[dict]:
    folder = B.get("folder")
    if not folder:
        return []
    sess = get_session(folder)
    files = [Path(f) for f in B.get("files", [])]
    return sess.frames(files if files else None)


@app.get("/api/batch")
def batch_status():
    out = {k: v for k, v in S.batch.items() if k != "files"}
    if out.get("folder"):
        out["out_dir"] = str(Path(out["folder"]) / "meteor_layers")
    out["frames"] = _frames_for(S.batch)
    out["reference"] = S.ref_info
    out["default_workers"] = scan_mod.default_workers()
    T = estimate.TRACK
    if T is not None and out.get("state") == "running":
        left = T.left()
        if left is not None and time.time() - S.batch.get("started", 0) >= 8 \
                and sum(n * p for _, n, p in T.plan) >= 30:
            out["left"] = estimate.about(left) + " left"
        if T.carry:
            out["carry"] = T.carry
    if S.batch.get("folder"):
        out["session"] = get_session(S.batch["folder"]).summary()
    return JSONResponse(out)


CHECK_LOCK = threading.Lock()
CHECK_GEN = [0]


@app.get("/api/registration_check")
def registration_check(folder: str, pattern: str = "", master: str = "", flip: bool = False):
    """Are the subs of a folder lined up? Looks at a few of them; writes nothing. Runs off the UI thread;
    a newer request makes an older one give up ({stale: true})."""
    CHECK_GEN[0] += 1
    gen = CHECK_GEN[0]
    f = _folder_of(folder)
    stale = lambda: gen != CHECK_GEN[0]  # noqa: E731
    with CHECK_LOCK:
        if stale():
            return {"stale": True}
        if S.batch.get("state") == "running":
            return {"message": ""}
        try:
            m = Path(master).expanduser() if master.strip() else None
            if m is not None and not (m.is_file() and m.suffix.lower() in IMAGE_EXTS):
                m = None
            files = _listing(f, pattern, m)
            if len(files) < (1 if m else 2):
                return {"message": ""}
            out = register.check_registered(files, m, flip, cancel=stale)
            LINE_SEEN[_line_key(f, pattern, m, flip)] = bool(out["register"])
            return out
        except InterruptedError:
            return {"stale": True}
        except Exception as e:  # noqa: BLE001
            return {"message": "", "error": f"{type(e).__name__}: {e}"}


@app.post("/api/batch/precheck")
def batch_precheck(req: BatchReq):
    """Before a scan: how many frames you edited in this folder's session, and whether the
    reference is a different one from the last scan's (then the edits may not fit)."""
    folder = _folder_of(req.folder)
    sess = get_session(folder)
    setup = sess.data.get("setup", {})
    changed = False
    if sess.scan and setup.get("reference_ident"):
        if req.reference == "master" and req.master:
            try:
                new = "master:" + scan_mod._ident(Path(req.master).expanduser())
            except OSError:
                new = None
            changed = new is not None and new != setup["reference_ident"]
        elif req.reference == "rolling":
            changed = not str(setup["reference_ident"]).startswith("rolling")
        else:
            changed = not str(setup["reference_ident"]).startswith(("median", "own"))
    if sess.scan and setup.get("registration") and req.lineup == "off":
        changed = True            # edits were made on lined-up pixels
    return {"edited": len(sess.data["decisions"]), "reference_changed": changed}


@app.post("/api/batch/cancel")
def batch_cancel():
    BATCH_CANCEL.set()
    return {"ok": True}


# ---------------------------------------------------------------- session endpoints
@app.get("/api/session")
def session_open(folder: str, pattern: str = "", only_existing: bool = False):
    """Load a folder's saved session (no scanning): summary + frame list. Also
    loads the cached median reference if there is one, so export works."""
    f = _folder_of(folder)
    if only_existing and not _session_exists_on_disk(f):
        return {"exists": False}
    if S.batch.get("state") == "running":
        raise HTTPException(409, "A batch is running")
    sess = get_session(f)
    pattern = pattern or sess.data.get("setup", {}).get("pattern", "")
    if S.export.get("state") == "running" and register.active():
        raise HTTPException(409, "An export is running: wait until it finishes")
    _set_registry({})          # another folder: its line-up must not carry over
    try:
        files = _frame_set(f, pattern)
    except ValueError as e:
        raise HTTPException(400, str(e))
    ref_loaded = False
    if len(files) >= 1:
        ref_loaded = _load_reference(f, files, sess)
    if not ref_loaded and S.ref_info and S.ref_info.get("folder") != str(f):
        S.ref, S.ref_info, S.roll = None, None, None
    S.batch = {"state": "loaded", "folder": str(f), "progress": 1.0, "total": len(files),
               "files": [str(x) for x in files], "pattern": pattern,
               "message": f"Opened session: {sum(1 for x in files if x.name in sess.scan)} of {len(files)} frames scanned"}
    return {"exists": sess.exists(), "summary": sess.summary(), "frames": _frames_for(S.batch),
            "reference_loaded": ref_loaded, "reference": S.ref_info, "files": len(files),
            "ui": sess.data.get("setup", {}).get("ui"), "default_workers": scan_mod.default_workers(),
            "message": S.batch["message"]}


class RescoreReq(BaseModel):
    folder: str
    radiant_x: float | None = None
    radiant_y: float | None = None


@app.post("/api/session/rescore")
def session_rescore(req: RescoreReq):
    """Recurrence veto, plane/satellite continuation and radiant ranking again over the saved scan
    results (no pixels read). Optional radiant position in image pixels."""
    if S.batch.get("state") == "running":
        raise HTTPException(409, "A batch is running")
    f = _folder_of(req.folder)
    sess = get_session(f)
    files = [Path(x) for x in S.batch.get("files", [])] if S.batch.get("folder") == str(f) else []
    names = {x.name for x in files} or None
    if (req.radiant_x is None) != (req.radiant_y is None):
        raise HTTPException(400, "Give both radiant x and y, or neither")
    rad = (req.radiant_x, req.radiant_y) if req.radiant_x is not None else None
    res = scan_mod.rescore(sess, radiant=rad, names=names)
    sess.prune_left_out()
    S.batch["frames_rev"] = S.batch.get("frames_rev", 0) + 1
    summ = scan_mod.summarize(sess, files or [Path(n) for n in sess.scan])
    return {"result": _json_safe(res), "counts": summ, "summary": sess.summary(),
            "frames": sess.frames(files if files else None)}


class FrameDecision(BaseModel):
    folder: str
    name: str
    streaks: list[dict]


@app.post("/api/session/frame")
def session_frame(req: FrameDecision):
    f = _folder_of(req.folder)
    sess = get_session(f)
    sess.set_decision(req.name, req.streaks)
    streaks, edited = sess.frame_streaks(req.name)
    shown = [t for t in streaks if t.get("accepted")]
    left = [shown[i].get("id") for i in sorted(sess.left_out_indices(req.name, shown))]
    return {"ok": True, "saved": sess.data.get("saved"), "dir": str(sess.dir), "fallback": sess.fallback,
            "left_out": left}


class LeftOutReq(BaseModel):
    folder: str
    items: list[dict]        # [{name, id}]
    out: bool


@app.post("/api/session/left_out")
def session_left_out(req: LeftOutReq):
    """Leave meteors out of the export (they stay accepted), or take them in again."""
    sess = get_session(_folder_of(req.folder))
    try:
        sess.set_left_out(req.items, req.out)
    except (KeyError, TypeError) as e:
        raise HTTPException(400, f"Bad list: {e}")
    names = {i["name"] for i in req.items}
    files = [Path(x) for x in S.batch.get("files", [])] if S.batch.get("folder") == str(sess.folder) else None
    return {"left_out": {f["name"]: f["left_out"] for f in sess.frames(files) if f["name"] in names}}


class FolderReq(BaseModel):
    folder: str


class FgMaskReq(BaseModel):
    folder: str
    mask: dict | None = None


def _fg_reply(sess: Session) -> dict:
    files = [Path(x) for x in S.batch.get("files", [])] if S.batch.get("folder") == str(sess.folder) else []
    frames = _frames_for(S.batch) if files else []
    return {"fg_mask": sess.fg_mask(), "frames": frames, "masked": sum(f.get("masked", 0) for f in frames),
            "summary": sess.summary()}


@app.get("/api/fgmask")
def fgmask_get(folder: str):
    """The folder's moving foreground mask (or null) with the frame list recomputed against it."""
    return _fg_reply(get_session(_folder_of(folder)))


@app.post("/api/fgmask")
def fgmask_set(req: FgMaskReq):
    """Store the mask (keys with equal vertex counts, margin, enabled). Detections inside it are hidden
    at load time; nothing is rescanned."""
    sess = get_session(_folder_of(req.folder))
    try:
        sess.set_fg_mask(req.mask)
    except (ValueError, KeyError, TypeError, IndexError) as e:
        raise HTTPException(400, f"Bad mask: {e}")
    if S.batch.get("folder") == str(sess.folder):
        S.batch["frames_rev"] = S.batch.get("frames_rev", 0) + 1
    return _fg_reply(sess)


@app.post("/api/fgmask/clear")
def fgmask_clear(req: FolderReq):
    sess = get_session(_folder_of(req.folder))
    sess.set_fg_mask(None)
    return _fg_reply(sess)


@app.post("/api/session/clear")
def session_clear(req: FolderReq):
    if S.batch.get("state") == "running":
        raise HTTPException(409, "A batch is running")
    sess = get_session(_folder_of(req.folder))
    bak = sess.clear()
    return {"backup": bak, "summary": sess.summary(), "frames": _frames_for(S.batch) if S.batch.get("folder") == str(sess.folder) else []}


class RebuildReq(BaseModel):
    folder: str
    export_dir: str


@app.post("/api/session/rebuild")
def session_rebuild(req: RebuildReq):
    sess = get_session(_folder_of(req.folder))
    d = Path(req.export_dir).expanduser()
    if not d.is_dir():
        raise HTTPException(404, f"Not a folder: {d}")
    n = rebuild_from_exports(sess, d)
    return {"restored": n, "summary": sess.summary(),
            "frames": _frames_for(S.batch) if S.batch.get("folder") == str(sess.folder) else []}


# ---------------------------------------------------------------- export job
class ExportFrame(BaseModel):
    path: str
    streaks: list[dict]
    name: str = ""
    time: str = ""


class ExportReq(BaseModel):
    frames: list[ExportFrame]
    out_dir: str
    folder: str = ""
    # old fields (kept working): per_frame -> layers, combined -> meteors composite
    per_frame: bool | None = None
    combined: bool | None = None
    combine: str = "max"        # max | sum
    pad: float = 8.0
    extend: float = 15.0
    feather: float = 3.0
    overwrite: bool = False
    # new: everything in ExportOptions (preset, layers, base_path, linear_format, ...)
    options: dict = {}


def _export_options(req: ExportReq) -> dict:
    o = dict(req.options or {})
    for k in ("combine", "pad", "extend", "feather", "overwrite"):
        o.setdefault(k, getattr(req, k))
    if req.per_frame is not None:
        o.setdefault("layers", req.per_frame)
    if req.combined is not None:
        o.setdefault("meteors_composite", req.combined)
    return o


def _export_frames(req: ExportReq) -> list[dict]:
    """The frames to export: _export_candidates without the meteors you left out.  Export, estimate,
    "This frame" and the crop window all go through here."""
    out = _export_candidates(req)
    sess = _req_session(req)
    if sess is None or not sess.data.get("left_out"):
        return out
    for f in out:
        if sess.left_out(f["name"]):
            acc = export_mod._accepted(f)
            drop = sess.left_out_indices(f["name"], acc)
            f["left_out"] = len(drop)
            f["streaks"] = [s for i, s in enumerate(acc) if i not in drop]
    return out


def _none_to_export(frames: list[dict]) -> str:
    n = sum(f.get("left_out", 0) for f in frames)
    if not n:
        return "No accepted streaks to export"
    what = "The meteor here is" if n == 1 else f"All {n} meteors here are"
    return f"{what} left out of the export. Tick at least one in Select Meteors\u2026"


def _req_session(req: ExportReq) -> Session | None:
    try:
        return get_session(req.folder or str(Path(req.frames[0].path).parent)) if req.frames else None
    except Exception:
        return None


def _export_candidates(req: ExportReq) -> list[dict]:
    """Every meteor an export could write. A sub that does not line up with the reference has star residues, not
    meteors: whatever the client sends, only streaks drawn by hand survive for such a frame."""
    sess = _req_session(req)
    order = {Path(x).name: i for i, x in enumerate(S.batch.get("files", []))} if sess is not None and S.batch.get("folder") == str(sess.folder) else {}
    out = []
    for i, f in enumerate(req.frames):
        name = f.name or Path(f.path).name
        st = f.streaks
        if sess is not None and (sess.scan.get(name) or {}).get("status") == "left_out":
            st = []                                    # not lined up: nothing on it can be placed
        elif sess is not None and misaligned_reason(sess.scan.get(name)):
            st = [s for s in st if s.get("manual")]
        elif sess is not None and sess.fg_mask():      # detections inside the foreground mask: never exported
            poly, mg = sess.fg_poly(name, order.get(name, i))
            st = [s for s in st if not streak_masked(s, poly, mg)]
        out.append({"path": f.path, "name": name, "streaks": st, "time": f.time})
    return out


def _export_fits(req: ExportReq) -> dict | None:
    """Per-frame master fit (scale/offset per channel) from the scan, when the scan used a master:
    the export then differences each frame against the same fitted master the scan used."""
    if (S.ref_info or {}).get("kind") != "master":
        return None
    try:
        sess = get_session(req.folder or str(Path(req.frames[0].path).parent))
    except Exception:
        return None
    out = {n: r["match"] for n, r in sess.scan.items() if r.get("match") and r["match"].get("scale")}
    return out or None


ROLL_LINED: dict = {}       # are the subs of a rolling-median scan lined up after all?


def _base_own(o, ctx: dict | None) -> dict | None:
    """With a crop set: tell the estimate whether the base picture has its own size or framing, when it
    has been lined up already (it has, once it was chosen or the crop window was opened)."""
    if not (o.crop and o.base_path):
        return ctx
    try:
        p = Path(o.base_path).expanduser()
        al = align_mod._CACHE.get((str(p.resolve()), p.stat().st_mtime, o.base_image, _align_ref_id()))
    except OSError:
        al = None
    if al is None:
        return ctx
    own = al.ok and not al.aligned
    return {**(ctx or {}), "base_own": tuple(al.base_shape[-2:]) if own else None, "base_M": al.M() if own else None}


def _export_context(req: ExportReq, o) -> dict | None:
    """What the export needs to know about the whole set, for a clean master and lined-up subs:
    every usable sub of the scan (not just those with meteors) and who lined them up."""
    if not req.frames or not (o.clean_master or o.registered_subs or o.registered_all):
        return None
    try:
        sess = get_session(req.folder or str(Path(req.frames[0].path).parent))
        setup = sess.data.get("setup", {})
        if S.batch.get("folder") == str(sess.folder) and S.batch.get("files"):
            files = [Path(f) for f in S.batch["files"]]
        else:
            files = _frame_set(sess.folder, setup.get("pattern", ""))
    except Exception:
        return None
    flip = bool((setup.get("ui") or {}).get("flip"))
    done = [f for f in files if f.is_file() and (sess.scan.get(f.name) or {}).get("status") == "done"]
    subs = [f for f in done if not misaligned_reason(sess.scan[f.name])]
    lined = bool((setup.get("registration") or {}).get("active"))
    if lined:
        subs = [f for f in subs if register.get(f) is not None]    # changed since the scan: left out
    why = None
    if setup.get("mode") == "rolling":
        key = (flip, tuple((str(f), *register.file_stamp(f)) for f in done))
        if key not in ROLL_LINED:
            try:      # all of them: in a set that is not lined up every sub counts as "does not line up"
                ROLL_LINED[key] = len(done) > 1 and register.check_registered(done, None, flip)["lined_up"] is True
            except Exception:
                ROLL_LINED[key] = False
        if not ROLL_LINED[key]:
            why = export_mod.ROLLING_REASON
    ours = (str(setup.get("reference_ident", "")).startswith("own:") and S.ref is not None
            and (S.ref_info or {}).get("folder") == str(sess.folder))
    return {"subs": [{"path": str(f), "name": f.name} for f in subs], "lined_by_us": lined, "flip": flip,
            "unlined_reason": why, "clean_from_reference": ours,
            "user_master": str(setup.get("reference_ident", "")).startswith("master:")}


def _reference_args(sess: Session | None, roll: dict | None, ref_id) -> dict:
    """run_export's arguments that say what the subs are compared with.  The export and the sky picture
    of "Create Composite" both use these."""
    extra = {"ref_id": ref_id}
    if sess is not None and str(sess.data.get("setup", {}).get("reference_ident", "")).startswith("own:"):
        extra["ref_label"] = "our own stacked master"
    if roll is not None:      # a reference per sub, built one at a time
        extra = {"ref_for": lambda fr: _roll_ref(roll, fr["path"]), "stretch_ref": lambda: _stretch_ref(roll),
                 "shape": tuple(roll["shape"])}
    extra["flip"] = bool(sess is not None and (sess.data.get("setup", {}).get("ui") or {}).get("flip"))
    return extra


def _export_run(req: ExportReq, opts: dict, ref: np.ndarray | None, fits: dict | None = None, roll: dict | None = None,
                ref_id=None, ctx: dict | None = None):
    folder = req.folder or str(Path(req.frames[0].path).parent)
    try:
        sess = get_session(folder)
    except Exception:
        sess = None

    def prog(f, msg):
        S.export.update(progress=round(f, 3), message=msg)

    try:
        res = export_mod.run_export(_export_frames(req), ref, req.out_dir, opts, session=sess,
                                    progress=prog, cancel=EXPORT_CANCEL, fits=fits, ctx=ctx,
                                    **_reference_args(sess, roll, ref_id))
        S.export.update(state="cancelled" if res["cancelled"] else "done", result=res,
                        message="Cancelled" if res["cancelled"] else
                        f"Wrote {res['n_files']} files, {res['bytes'] / 1e6:.1f} MB in {res['seconds']} s")
        if sess is not None and not opts.get("single"):      # "This frame" is a test: keep the set's choices
            try:
                # the crop and the finishing touches are remembered by the page (per folder), so that
                # Factory reset clears them
                sess.set_settings(export={**{k: v for k, v in res["options"].items()
                                             if k not in ("overwrite", "crop", "crop_linear", "finish")},
                                          "out_dir": str(req.out_dir)})
            except Exception as e:
                print("session settings failed:", e)
    except export_mod.ExportError as e:
        S.export.update(state="error", error=str(e), code=e.code, message=str(e))
    except Exception as e:
        import traceback
        traceback.print_exc()
        S.export.update(state="error", error=f"{type(e).__name__}: {e}", code="internal",
                        message=f"{type(e).__name__}: {e}")
    S.export["finished"] = time.time()


@app.post("/api/export/start")
@app.post("/api/export_meteors")
def export_start(req: ExportReq):
    """Start the export as a background job; poll GET /api/export."""
    if not _have_ref():
        raise HTTPException(400, "No colour reference: scan the subs folder first (Batch tab)")
    if S.export.get("state") == "running":
        raise HTTPException(409, "An export is already running")
    if _comp_running():
        raise HTTPException(409, "A composite picture is being made: wait until it finishes")
    opts = _export_options(req)
    try:  # fail fast on the checks that do not need the pixels
        o = export_mod.ExportOptions.from_dict(opts)
        out_dir = Path(req.out_dir).expanduser()
        if not out_dir.is_absolute():
            raise export_mod.ExportError(f"Give the output folder as a full path, e.g. {paths.EXAMPLE_ABS_DIR}")
        frames = _export_frames(req)
        fr = [f for f in frames if export_mod._accepted(f)]
        if not fr:
            raise export_mod.ExportError(_none_to_export(frames))
        ctx = _base_own(o, _export_context(req, o))
        sources = {Path(f["path"]).resolve() for f in fr + list((ctx or {}).get("subs", []))}
        if o.base_path:
            sources.add(Path(o.base_path).expanduser().resolve())
        plan = export_mod.plan_outputs(fr, o, out_dir, ctx)
        for _, p in plan:
            if p.resolve() in sources:
                raise export_mod.ExportError(f"Refusing to write over a source file: {p}", "source")
        clash = [p for _, p in plan if p.exists()]
        if clash and not o.overwrite:
            raise export_mod.ExportError(f"{clash[0].name} already exists in {out_dir} (tick 'Replace existing')", "exists")
        est = export_mod.estimate_export(fr, o, out_dir, _ref_shape(), ctx)
        if o.check_space and not est["ok"]:
            raise export_mod.ExportError(
                f"Not enough free space: about {est['bytes_estimate'] / 1e9:.2f} GB needed, {est['free_bytes'] / 1e9:.2f} GB free "
                f"(a {export_mod.SPACE_MARGIN / 1e9:.0f} GB margin is kept)", "space")
    except export_mod.ExportError as e:
        raise HTTPException(409 if e.code in ("exists", "space") else 400, str(e))
    EXPORT_CANCEL.clear()
    _look_stop()
    S.export = {"state": "running", "progress": 0.0, "message": "Starting", "out_dir": str(out_dir),
                "started": time.time(), "estimate": est}
    threading.Thread(target=_export_run, args=(req, opts, S.ref, _export_fits(req), S.roll, _align_ref_id(), ctx), daemon=True).start()
    return export_status()


@app.get("/api/export")
def export_status():
    out = dict(S.export)
    if out.get("state") == "running":
        out["elapsed"] = round(time.time() - out.get("started", time.time()), 1)
    return JSONResponse(out)


@app.post("/api/export/cancel")
def export_cancel():
    EXPORT_CANCEL.set()
    return {"ok": True}


@app.post("/api/export_estimate")
def export_estimate(req: ExportReq):
    if not _have_ref():
        raise HTTPException(400, "No colour reference: scan the subs folder first (Batch tab)")
    try:
        o = export_mod.ExportOptions.from_dict(_export_options(req))
        out = Path(req.out_dir).expanduser() if req.out_dir else Path(req.frames[0].path).parent
        frames, ctx = _export_frames(req), _base_own(o, _export_context(req, o))
        est = export_mod.estimate_export(frames, o, out, _ref_shape(), ctx)
        est["plan"] = [{"kind": k, "name": str(p.relative_to(out)) if out in p.parents else str(p), "exists": p.exists()}
                       for k, p in export_mod.plan_outputs(frames, o, out, ctx)]
        est["clashes"] = sum(1 for x in est["plan"] if x["exists"])
        if not est["frames"]:
            est["message"] = _none_to_export(frames)
        return est
    except export_mod.ExportError as e:
        raise HTTPException(400, str(e))


# ---------------------------------------------------------------- crop window
CROP_PREVIEW = 1600
CROP_COVER = 0.9          # "Trim edges" keeps what at least this share of the lined-up subs cover


def _covered(shape: tuple):
    """For trim_box: which positions enough of the lined-up subs cover, from their transforms alone
    (subs are taken to be the size of the frames). None when the app did not line the subs up."""
    ts = [e["transform"] for e in register.entries().values()]
    H, W = shape
    if len(ts) < 2:
        return None
    need = int(np.ceil(CROP_COVER * len(ts) - 1e-9))

    def covered(X, Y):
        P = np.stack([X.ravel(), Y.ravel()], 1).astype(np.float64)
        n = np.zeros(len(P), np.int32)
        for tr in ts:
            q = register.apply_transform(tr, P)
            n += (q[:, 0] >= -0.01) & (q[:, 0] <= W - 0.99) & (q[:, 1] >= -0.01) & (q[:, 1] <= H - 0.99)
        return (n >= need).reshape(X.shape)

    return covered


@app.post("/api/crop_view")
def crop_view(req: ExportReq):
    """What the crop window shows: a small copy of the picture the finished one is based on (the base
    picture if given, else the scan's reference) with the shared stretch, its full size, the meteors in
    its pixels and the "Trim edges" box."""
    if not _have_ref():
        raise HTTPException(400, "No picture yet: scan the subs folder first (Batch tab)")
    try:
        o = export_mod.ExportOptions.from_dict({**_export_options(req), "crop": None})
    except export_mod.ExportError as e:
        raise HTTPException(400, str(e))
    view = _view_picture(o, CROP_PREVIEW)
    ref, pic, al, src, H, W = (view[k] for k in ("ref", "pic", "al", "src", "H", "W"))
    fh, fw = ref.shape[-2:]
    own = al is not None and not al.aligned

    # --- the meteors, in the picture's pixels
    lines = []
    M = al.M() if own else None
    for f in _export_frames(req):
        for s in export_mod._accepted(f):
            lines.append(_picture_line(s, M))

    # --- trim edges
    limit = 2.5 / 255 if al is not None and al.stretched else 0.0
    blank = src[0] <= limit
    for c in range(1, src.shape[0]):
        blank &= src[c] <= limit
    trim = export_mod.trim_box(blank, None if own else _covered((fh, fw)), cell=max(1, -(-max(H, W) // 1400)))
    return {"image": view["image"],
            "width": int(W), "height": int(H), "lines": lines, "own": own, "stretched": bool(al is not None and al.stretched),
            "name": view["name"], "note": view["note"], "trim": dict(zip("xywh", trim)) if trim else None}


def _picture_line(s: dict, M=None) -> list[float]:
    """A streak's ends [x1, y1, x2, y2] in the pixels of the picture shown (M: a base with its own framing)."""
    a, b = np.array([s["x1"], s["y1"]], float), np.array([s["x2"], s["y2"]], float)
    if M is not None:
        a, b = M[:, :2] @ a + M[:, 2], M[:, :2] @ b + M[:, 2]
    return [round(float(v), 1) for v in (*a, *b)]


def _jpeg_url(arr: np.ndarray, quality: int, **kw) -> str:
    """A stretched (C, H, W) picture as a data: URL."""
    u = np.rint(np.clip(arr, 0, 1) * 255).astype(np.uint8)
    img = Image.fromarray(u[0], "L") if u.shape[0] == 1 else Image.fromarray(np.ascontiguousarray(u[:3].transpose(1, 2, 0)), "RGB")
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, **kw)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _view_picture(o, max_px: int) -> dict:
    """The picture the crop window and "Select Meteors" show: the base picture if given, else the scan's
    reference, small and with the shared stretch."""
    ref = _stretch_ref()
    pic, al, note, name = None, None, "", "the picture from your scan"
    if o.base_path:
        p = Path(o.base_path).expanduser()
        if not p.is_file():
            raise HTTPException(404, f"Base image not found: {p}")
        try:
            pic, meta = read_base_picture(p, o.base_image)
        except Exception as e:
            raise HTTPException(400, f"Cannot read the substitute background: {e}")
        if pic.shape[0] in (1, ref.shape[0]):
            al = align_mod.align_to_base(ref, pic, meta, (str(p.resolve()), p.stat().st_mtime, o.base_image, _align_ref_id()))
        if al is None or not al.ok:
            pic, al = None, None
            note = "Your substitute background could not be lined up, so this shows the picture from your scan."
        else:
            name = p.name
    src = pic if pic is not None else ref
    H, W = src.shape[-2:]

    # --- the picture, small
    step = max(1, -(-max(H, W) // max_px))
    hh, ww = H // step, W // step
    small = np.empty((src.shape[0], hh, ww), np.float32)
    for c in range(src.shape[0]):
        small[c] = src[c, :hh * step, :ww * step].reshape(hh, step, ww, step).mean(axis=(1, 3))
    if not (al is not None and al.stretched):            # as the export: judged on the base only if it fits the frames
        key, data, full, path = _hist_source(o.base_path.strip() if al is not None and al.aligned else "", 0)
        neu = _neutral_for(key, data, full, path, 0) if o.neutral else None
        auto = colour_mod.auto_stretch_params(data, neutral=neu)
        black = o.black if o.black is not None else auto["black"]
        black = np.broadcast_to(np.asarray(black, np.float32).reshape(-1), (small.shape[0],)) \
            if np.size(black) in (1, small.shape[0]) else np.asarray(auto["black"], np.float32)
        gains = neu["gains"] if neu and len(neu["gains"]) == small.shape[0] else None
        small = colour_mod.arcsinh_stretch(small, black, float(o.stretch or auto["stretch"]), gains=gains)
    return {"image": _jpeg_url(small, 85), "small": small, "ref": ref, "pic": pic, "al": al, "src": src, "H": H, "W": W,
            "name": name, "note": note}


@app.post("/api/finish_histogram")
def finish_histogram(req: ExportReq):
    """For the curve of "Finishing touches": brightness histogram of the stretched picture before them."""
    if not _have_ref():
        raise HTTPException(400, "No picture yet: scan the subs folder first (Batch tab)")
    try:
        o = export_mod.ExportOptions.from_dict({**_export_options(req), "crop": None, "finish": None})
    except export_mod.ExportError as e:
        raise HTTPException(400, str(e))
    return finish_mod.histogram(_view_picture(o, 800)["small"])


# ---------------------------------------------------------------- "Select Meteors" window
METEORS_PREVIEW = 2000


def _window_subs(req: ExportReq) -> list[tuple]:
    """[(frame, its meteors, those not left out)] for every sub with a meteor an export could write."""
    sess = _req_session(req)
    out = []
    for f in _export_candidates(req):
        acc = export_mod._accepted(f)
        if acc:
            drop = sess.left_out_indices(f["name"], acc) if sess is not None else set()
            out.append((f, acc, [s for i, s in enumerate(acc) if i not in drop]))
    return out


@app.post("/api/meteors_view")
def meteors_view(req: ExportReq):
    """The picture of the "Select Meteors" window and every meteor on it, left out or not."""
    if not _have_ref():
        raise HTTPException(400, "No picture yet: scan the subs folder first (Batch tab)")
    try:
        o = export_mod.ExportOptions.from_dict({**_export_options(req), "crop": None})
    except export_mod.ExportError as e:
        raise HTTPException(400, str(e))
    view = _view_picture(o, METEORS_PREVIEW)
    al = view["al"]
    M = al.M() if al is not None and not al.aligned else None
    meteors = []
    for f, acc, inc in _window_subs(req):
        for s in acc:
            meteors.append({"name": f["name"], "path": f["path"], "id": s.get("id"), "time": f["time"],
                            "length": round(float(np.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"]))),
                            "snr": round(float(s.get("line_snr") or 0)), "line": _picture_line(s, M),
                            "included": any(s is t for t in inc)})
    return {"image": view["image"], "width": int(view["W"]), "height": int(view["H"]), "name": view["name"],
            "note": view["note"], "approximate": S.roll is not None, "meteors": meteors}


class LookJob:
    """"Real look" for the window that is open: reads the subs in the background, one at a time."""

    def __init__(self, req: ExportReq, ident: int):
        self.req, self.id = req, ident
        self.cancel = threading.Event()
        self.look: meteor_view.Look | None = None
        self.roll, self.reference = S.roll, S.ref
        self.state, self.message, self.done, self.total = "running", "", 0, 0
        self.failed: dict[str, str] = {}
        self.thread = None

    def status(self) -> dict:
        return {"id": self.id, "state": self.state, "message": self.message, "done": self.done, "total": self.total,
                "failed": self.failed}

    def start(self):
        self.state = "running"
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        try:
            if self.look is None:
                req, roll = self.req, self.roll
                opts = _export_options(req)
                ref_id = _align_ref_id()
                reference = None if roll is not None else self.reference
                self.look = meteor_view.Look(
                    opts, reference, _stretch_ref(roll) if roll is not None else reference, ref_id, _export_fits(req),
                    bool(((getattr(_req_session(req), "data", None) or {}).get("setup", {}).get("ui") or {}).get("flip")),
                    (lambda path: _roll_ref(roll, path)) if roll is not None else (lambda path: reference),
                    METEORS_PREVIEW)
            subs = _window_subs(self.req)
            self.total, self.done = sum(len(acc) for _, acc, _ in subs), 0
            for f, acc, _ in subs:
                if self.cancel.is_set():
                    break
                if _busy_reason():
                    raise RuntimeError(f"Stopped: {_busy_reason().lower()}. Try again when it has finished.")
                inc = next((i for g, _, i in _window_subs(self.req) if g["name"] == f["name"]), [])   # as ticked now
                try:
                    why = self.look.extract(f, acc, inc)
                except Exception as e:  # noqa: BLE001
                    why = f"cannot read: {type(e).__name__}: {getattr(e, 'detail', e)}"
                if why:
                    self.failed[f["name"]] = why
                self.done += len(acc)
            self.state = "stopped" if self.cancel.is_set() else "ready"
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            self.state, self.message = "error", str(getattr(e, "detail", e))


LOOK: LookJob | None = None
LOOK_IDS = itertools.count(1)


def _look_stop():
    global LOOK
    job, LOOK = LOOK, None
    if job is not None:
        job.cancel.set()


@app.post("/api/look/start")
def look_start(req: ExportReq):
    global LOOK
    if not _have_ref():
        raise HTTPException(400, "No picture yet: scan the subs folder first (Batch tab)")
    if _busy_reason():
        raise HTTPException(409, f"{_busy_reason()}: the real look waits until it has finished")
    old = LOOK
    _look_stop()
    if old is not None and old.thread is not None:
        old.thread.join(timeout=30)          # never two readers at once
    LOOK = job = LookJob(req, next(LOOK_IDS))
    job.start()
    return job.status()


def _look_job(ident: int) -> LookJob:
    job = LOOK
    if job is None or job.id != ident:
        raise HTTPException(410, "Stopped")
    return job


@app.get("/api/look")
def look_status(id: int):  # noqa: A002
    return _look_job(id).status()


@app.get("/api/look/image")
def look_image(id: int):  # noqa: A002
    """The preview with the meteors that are ticked now.  pending: subs still to be read for it."""
    job = _look_job(id)
    look = job.look
    if look is None:
        return {**job.status(), "image": None, "pending": 0}
    patches, pending = [], 0
    for f, acc, inc in _window_subs(job.req):
        if not inc or f["name"] in job.failed:
            continue
        try:
            p = look.patch(f, inc)
        except OSError as e:
            job.failed[f["name"]] = str(e)
            continue
        if p is None:
            pending += 1
            p = look.rough(f, acc, inc)
        if p is not None:
            patches.append(p)
    if pending and job.state == "ready":      # a choice on a crowded sub that was not made yet
        job.start()
    # quality 100: "Finishing touches" works on these pixels, and would amplify JPEG errors in the noise
    return {**job.status(), "image": _jpeg_url(look.compose(patches), 100, subsampling=0), "pending": pending}


@app.post("/api/look/stop")
def look_stop():
    _look_stop()
    return {"ok": True}


# ---------------------------------------------------------------- "Create Composite"
COMP_PREVIEW = 2000                  # long side of the two preview pictures
COMP: dict = {"state": "idle"}       # the one job: "sky" (the finished picture) or "save"
COMP_CANCEL = threading.Event()
COMP_PHOTO: dict = {}                # the last photo read: {key, data}
COMP_SKY: dict = {}                  # the last finished picture: {key, data (C, H, W) uint16, notes}
COMP_THREAD: threading.Thread | None = None
COMP_MATTE: dict = {}                # the cut-out being worked on: {key, m: cutout.Matte, k: preview px per photo px}
COMP_MATTE_LOCK = threading.Lock()


def _comp_running() -> bool:
    return COMP.get("state") == "running"


class CompReq(ExportReq):
    photo: str = ""
    place: dict = {}
    light: dict = {}
    box: dict | None = None          # the photo's crop: {x, y, w, h, width, height} in photo pixels
    long_side: int = 0               # 0: the photo's own pixels
    mode: str = "blend"
    soft: float = 20                 # soft edge of the cut-out, 0-100
    replace: bool = False


class MaskReq(BaseModel):
    photo: str = ""
    folder: str = ""
    op: str = "load"                 # load | guess | stroke | undo | redo | soft
    soft: float = 20
    points: list = []                # of a brush stroke, in photo pixels
    radius: float = 0                # photo pixels
    keep: bool = True                # the brush: keep the photo, or sky


class PhotoReq(BaseModel):
    path: str


def _comp_photo(path: str) -> np.ndarray:
    p = Path(path).expanduser()
    if not path or not p.is_file():
        raise HTTPException(404, f"The photo is not there any more: {path or '(none)'}. It may have been moved or "
                                 "renamed. Choose it again.")
    st = p.stat()
    key = (str(p.resolve()), st.st_size, st.st_mtime_ns)
    if COMP_PHOTO.get("key") != key:
        COMP_PHOTO.clear()
        try:
            data = composite_mod.load_photo(p)
        except (ValueError, OSError) as e:
            raise HTTPException(400, str(e))
        COMP_PHOTO.update(key=key, data=data)
    return COMP_PHOTO["data"]


@app.post("/api/composite/photo")
def composite_photo(req: PhotoReq):
    data = _comp_photo(req.path)
    H, W = data.shape[:2]
    im = _comp_small(data)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=95, subsampling=0)
    return {"width": W, "height": H, "name": Path(req.path).name,
            "image": "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()}


def _comp_small(data: np.ndarray) -> Image.Image:
    """The photo's preview: what the page shows and what the cut-out mask is made on."""
    im = Image.fromarray(data)
    im.thumbnail((COMP_PREVIEW, COMP_PREVIEW), Image.LANCZOS)
    return im


# ---- cut-out: which part of the photo is sky (cutout.py)
def _matte(path: str, folder: str, soft: float) -> dict:
    """The mask of this photo in this folder: the one in memory, else the remembered one, else a first guess.
    Call with COMP_MATTE_LOCK held."""
    photo = _comp_photo(path)
    p = Path(path).expanduser()
    key = (folder, COMP_PHOTO["key"])
    soft = min(max(float(soft), 0.0), 100.0) / 100 if math.isfinite(soft) else 0.2
    if COMP_MATTE.get("key") != key:
        COMP_MATTE.clear()
        small = np.asarray(_comp_small(photo))
        h = cutout.load_mask(folder, p, (small.shape[1], small.shape[0]))
        guessed = h is None
        if guessed:
            h = ~cutout.guess_sky(small)
            cutout.save_mask(folder, p, h)
        COMP_MATTE.update(key=key, m=cutout.Matte(small, h, soft), k=small.shape[1] / photo.shape[1], guessed=guessed)
    else:
        COMP_MATTE["m"].set_soft(soft)
    return COMP_MATTE


def _png_url(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=1)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


@app.post("/api/composite/mask")
def composite_mask(req: MaskReq):
    """Look at or change the cut-out mask.  Answers with the part of the preview that changed: alpha (how much
    of the photo stays) and front (the photo with the old sky's colour out of its edge pixels)."""
    if req.op not in ("load", "guess", "stroke", "undo", "redo", "soft"):
        raise HTTPException(400, "unknown operation")
    t0 = time.time()
    with COMP_MATTE_LOCK:
        st = _matte(req.photo, req.folder, req.soft)
        m, k = st["m"], st["k"]
        rect = (0, 0, m.W, m.H)
        if req.op == "stroke":
            try:
                pts = np.asarray(req.points[:20000], float).reshape(-1, 2) * k
                rect = m.stroke(pts, float(req.radius) * k, req.keep)
            except (TypeError, ValueError):
                raise HTTPException(400, "That brush stroke is not valid")
        elif req.op in ("undo", "redo"):
            rect = m.step(req.op == "undo")
        elif req.op == "guess":
            rect = m.replace(~cutout.guess_sky(m.photo))
        if req.op in ("guess", "stroke", "undo", "redo") and rect:
            cutout.save_mask(req.folder, Path(req.photo).expanduser(), m.h)
        out = {"width": m.W, "height": m.H, "rect": None, "can_undo": bool(m.undo_list),
               "can_redo": bool(m.redo_list), "hull": m.hull()}
        if rect:
            x0, y0, x1, y1 = rect
            alpha = np.zeros((y1 - y0, x1 - x0, 2), np.uint8)
            alpha[..., 1] = m.keep[y0:y1, x0:x1]
            front = Image.fromarray(np.ascontiguousarray(m.front[y0:y1, x0:x1]))
            whole = (x1 - x0, y1 - y0) == (m.W, m.H)
            out.update(rect=[x0, y0, x1 - x0, y1 - y0], alpha=_png_url(Image.fromarray(alpha)),
                       front=_jpeg_url_of(front) if whole else _png_url(front))
    out["seconds"] = round(time.time() - t0, 3)
    return out


def _jpeg_url_of(im: Image.Image) -> str:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=95, subsampling=0)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _sky_key(req: ExportReq, frames: list[dict]) -> str:
    """Changes whenever the finished picture would."""
    o = export_mod.ExportOptions.from_dict(_export_options(req))
    def stamp(p):
        try:
            st = Path(p).expanduser().stat()
            return [str(p), st.st_size, st.st_mtime_ns]
        except OSError:
            return [str(p)]
    return json.dumps([[[stamp(f["path"]), export_mod._accepted(f)] for f in frames if export_mod._accepted(f)],
                       [o.combine, o.pad, o.extend, o.feather, o.base_image, o.black, o.stretch, o.neutral,
                        o.colour_mode, o.finish], stamp(o.base_path) if o.base_path else "",
                       req.folder, _align_ref_id()], sort_keys=True, default=str)


def _finished_sky(req: ExportReq, progress) -> dict:
    """The finished stretched Base + meteors, made by the export's own code, before the crop."""
    frames = _export_frames(req)
    if not any(export_mod._accepted(f) for f in frames):
        raise export_mod.ExportError(_none_to_export(frames))
    key = _sky_key(req, frames)
    if COMP_SKY.get("key") != key:
        COMP_SKY.clear()
        sess, got = _req_session(req), {}

        def sink(st):
            u = np.empty(st.shape, np.uint16)
            for y in range(0, st.shape[1], 256):
                u[:, y:y + 256] = np.rint(np.clip(st[:, y:y + 256], 0, 1) * np.float32(65535))
            got["data"] = u

        res = export_mod.run_export(frames, S.ref, req.out_dir or ".", _export_options(req), progress=progress,
                                    cancel=COMP_CANCEL, fits=_export_fits(req), sink=sink,
                                    **_reference_args(sess, S.roll, _align_ref_id()))
        if res["cancelled"]:
            raise export_mod.ExportCancelled
        notes = res["notes"] + [f"Skipped {s['frame']}: {s['reason']}" for s in res["skipped"]]
        COMP_SKY.update(key=key, data=got["data"], notes=notes)
    return COMP_SKY


def _comp_start(kind: str, work):
    global COMP, COMP_THREAD
    COMP_CANCEL.clear()
    _look_stop()
    job = {"state": "running", "kind": kind, "progress": 0.0, "message": "Starting", "started": time.time()}
    COMP = job

    def run():
        try:
            job.update(work(job))
            job.update(state="done", progress=1.0)
        except export_mod.ExportCancelled:
            job.update(state="cancelled", message="Cancelled")
        except export_mod.ExportError as e:
            job.update(state="error", message=str(e))
        except HTTPException as e:
            job.update(state="error", message=str(e.detail))
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            job.update(state="error", message=f"{type(e).__name__}: {e}")

    COMP_THREAD = threading.Thread(target=run, daemon=True)
    COMP_THREAD.start()
    return dict(job)


def _comp_check():
    if not _have_ref():
        raise HTTPException(400, "No finished picture yet: scan the subs folder first (Batch tab)")
    why = _busy_reason()
    if why:
        raise HTTPException(409, f"{why}: wait until it finishes")


@app.post("/api/composite/sky")
def composite_sky(req: ExportReq):
    """Make the finished picture (a job); poll GET /api/composite."""
    # a window that was closed and opened again: its old job is stopped first
    if _comp_running() and (COMP.get("kind") == "sky" or COMP_CANCEL.is_set()):
        COMP_CANCEL.set()
        COMP_THREAD.join(timeout=60)
    _comp_check()

    def work(job):
        sky = _finished_sky(req, lambda f, m: job.update(progress=round(f, 3), message=m))
        a = sky["data"]
        C, H, W = a.shape
        u = [Image.fromarray(np.ascontiguousarray(a[c].astype(np.float32) / 65535.0)) for c in range(C)]
        k = min(1.0, COMP_PREVIEW / max(H, W))
        size = (max(1, round(W * k)), max(1, round(H * k)))
        small = np.stack([np.asarray(im.resize(size, Image.LANCZOS), np.float32) for im in u])
        return {"sky": {"width": W, "height": H, "image": _jpeg_url(small, 95, subsampling=0)}, "notes": sky["notes"]}

    return _comp_start("sky", work)


@app.post("/api/composite/save")
def composite_save(req: CompReq):
    """Write stretched/composite.<format> in the export folder (a job); poll GET /api/composite."""
    _comp_check()
    try:
        o = export_mod.ExportOptions.from_dict(_export_options(req))
        out_dir = Path(req.out_dir).expanduser()
        if not out_dir.is_absolute():
            raise export_mod.ExportError(f"Give the output folder (Export tab) as a full path, e.g. {paths.EXAMPLE_ABS_DIR}")
        photo = _comp_photo(req.photo)
        PH, PW = photo.shape[:2]
        place = composite_mod.normalize_place(req.place)
        light = composite_mod.normalize_light(req.light)
        if req.mode not in ("blend", "cut"):
            raise export_mod.ExportError("Choose Blend or Cut-out")
        box = None
        if req.box:
            box, note = export_mod.resolve_crop({k: int(req.box[k]) for k in ("x", "y", "w", "h", "width", "height")},
                                                (PH, PW))
            if note:
                raise export_mod.ExportError("The crop was drawn on a photo of another size: press Crop… and set it again.")
        out = out_dir / "stretched" / ("composite" + export_mod.STRETCH_EXT[o.stretched_format])
        frames = _export_frames(req)
        sources = [req.photo, o.base_path, *(f["path"] for f in frames)]
        if any(s and Path(s).expanduser().resolve() == out.resolve() for s in sources):
            raise export_mod.ExportError(f"Refusing to write over a source file: {out}", "source")
        if out.exists() and not req.replace:
            raise export_mod.ExportError(f"{out.name} already exists in {out.parent} (tick 'Replace existing')", "exists")
        _, (w, h), _ = composite_mod.output_frame((PW, PH), box, max(req.long_side, 0))
        need = w * h * (2 if o.stretched_format == "jpeg" else 6) + 200 * 10 ** 6
        free = export_mod.free_bytes(out_dir)
        if free is not None and free < need:
            raise export_mod.ExportError(f"Not enough free space: about {need / 1e9:.2f} GB needed, "
                                         f"{free / 1e9:.2f} GB free", "space")
    except export_mod.ExportError as e:
        raise HTTPException(409 if e.code in ("exists", "space") else 400, str(e))
    except (ValueError, KeyError, TypeError) as e:
        raise HTTPException(400, str(e))

    def work(job):
        def stop_check():
            if COMP_CANCEL.is_set():
                raise export_mod.ExportCancelled

        def sky_prog(f, m):
            job.update(progress=round(0.6 * f, 3), message=m)

        sky = _finished_sky(req, sky_prog)
        start = job["progress"]

        def prog(f):
            stop_check()
            job.update(progress=round(start + (0.9 - start) * f, 3), message="Putting the picture together")

        kind = np.uint8 if o.stretched_format == "jpeg" else np.uint16
        front, keep, part = photo, None, None
        if req.mode == "cut":
            job.update(message="Cutting out the sky")
            with COMP_MATTE_LOCK:
                m = _matte(req.photo, req.folder, req.soft)["m"]
                front, keep = m.full(photo, progress=lambda f: stop_check())
                part = m.hull()
        a = composite_mod.composite(front, sky["data"], place, light, req.mode, keep, box, max(req.long_side, 0),
                                    dtype=kind, progress=prog, sky_part=part,
                                    under=photo if req.mode == "cut" else None)
        stop_check()
        job.update(progress=0.92, message=f"Writing {out.name}")
        export_mod._write_stretched(out, a, o.stretched_format, o.jpeg_quality, o.compress_composites,
                                    composite_mod.NOTE)
        return {"result": {"path": str(out), "width": int(a.shape[2]), "height": int(a.shape[1]),
                           "bytes": out.stat().st_size, "seconds": round(time.time() - job["started"], 1)},
                "notes": sky["notes"], "message": "Saved"}

    return _comp_start("save", work)


@app.get("/api/composite")
def composite_status():
    return dict(COMP)


@app.post("/api/composite/cancel")
def composite_cancel():
    COMP_CANCEL.set()
    return {"ok": True}


@app.post("/api/composite/close")
def composite_close():
    """The window was closed: let the photo go.  The finished picture stays (about 120 MB), so that opening
    the window again is quick; _sky_key() tells when it is out of date."""
    global COMP
    if not _comp_running():
        COMP = {"state": "idle"}
        with COMP_MATTE_LOCK:
            COMP_MATTE.clear()
        COMP_PHOTO.clear()
    return {"ok": True}


NEU_CACHE: dict = {}


def _judge_on_base(path: str, image: int) -> bool:
    """Is the shared stretch judged on this base picture, or on the frames' reference?"""
    if not _have_ref():
        return True
    stretched, size = export_mod._base_info(path, image)
    return size is None or (not stretched and size == tuple(_ref_shape()[-2:]))


def _hist_source(path: str, image: int):
    """(cache key, 4x-subsampled data, full-resolution data or None, file path or None) of the
    image the shared stretch is judged on: the file at `path`, else the set's reference.  A base picture
    that is already stretched, or has another size, is not used: as in run_export the meteors come from
    the linear frames, and a factor solved on a finished picture (about 4) would leave them almost black."""
    if path and not _judge_on_base(path, image):
        path = ""
    if path:
        p = Path(path).expanduser()
        if not p.is_file():
            raise HTTPException(404, f"Not found: {p}")
        key = (str(p), image, p.stat().st_mtime)
        data = HIST_CACHE.get(key)
        full = None
        if data is None:
            full = read_base_picture(p, image)[0]
            data = np.ascontiguousarray(full[:, ::4, ::4])
            HIST_CACHE.clear()
            HIST_CACHE[key] = data
        return key, data, full, p
    if S.roll is not None:
        r = _stretch_ref()
        return ("ref", "roll", id(S.roll)), np.ascontiguousarray(r[:, ::4, ::4]), r, None
    if S.ref is not None:
        return ("ref", id(S.ref)), np.ascontiguousarray(S.ref[:, ::4, ::4]), S.ref, None
    raise HTTPException(400, "No image: scan a folder or choose a Substitute Background")


def _neutral_for(key, data, full, p, image: int):
    """Base white balance parameters (cached; star photometry needs the full resolution)."""
    if data.shape[0] != 3:
        return None
    neu = NEU_CACHE.get(key)
    if neu is None:
        if full is None:
            full = read_base_picture(p, image)[0]
        neu = colour_mod.neutralize_params(full)
        NEU_CACHE.clear()
        NEU_CACHE[key] = neu
    return neu


EXP_AUTO: dict = {}


def _export_stretch(black: str, factor: float, neutral: bool, base: str) -> dict:
    """Black / factor / white balance gains for the viewer's export-stretch preview, from the same
    source the export uses (the base file, else the reference).  Gains and the automatic black
    point are cached per source."""
    key, data, full, p = _hist_source(base.strip(), 0)
    neu = _neutral_for(key, data, full, p, 0) if neutral else None
    bl = [float(x) for x in black.split(",") if x.strip()]
    if not bl:
        ak = (key, bool(neu))
        bl = EXP_AUTO.get(ak)
        if bl is None:
            bl = [float(x) for x in colour_mod.auto_stretch_params(data, neutral=neu)["black"]]
            EXP_AUTO.clear()
            EXP_AUTO[ak] = bl
    return {"black": bl, "factor": factor, "gains": neu["gains"] if neu else None}


@app.get("/api/histogram")
def api_histogram(path: str = "", image: int = 0, black: str = "", stretch: float = 0.0, bins: int = 256,
                  log: bool = True, neutral: bool = False, sky: float = 0.0):
    """RGB histogram of a subsampled image: the file at `path` (default: the set's reference).
    The shared arcsinh stretch is applied first when `sky` > 0 or `stretch` > 0 (black = comma
    separated, 0..1 units, default auto).  `sky` (0..1) is the brightness the sky median gets in
    the stretched picture: the factor is solved from it and the black point (the same rule as the
    automatic stretch).  Else `stretch` is the factor and the implied sky level is reported.
    `neutral`: use the base white balance (neutral background, white stars) black and gains.
    The reply has `solved` {stretch, sky}."""
    key, data, full, p = _hist_source(path, image)
    neu = _neutral_for(key, data, full, p, image) if neutral else None
    auto = colour_mod.auto_stretch_params(data, neutral=neu)
    bl = [float(x) for x in black.split(",") if x.strip()] or list(auto["black"])
    if len(bl) == 1:
        bl = bl * data.shape[0]
    # sky level above black, as auto_stretch_params measures it (after the gains when neutral)
    med, _ = colour_mod._sky(np.asarray(data, np.float32))
    gains = np.asarray(neu["gains"], np.float32) if neu else 1.0
    x = float(np.mean((med - np.asarray(bl, np.float32)) * gains))
    low = x < 2e-5                      # black at or above the sky: the factor is meaningless
    x = max(x, 1e-9)
    if sky > 0:
        sf = colour_mod.solve_stretch(x, min(max(sky, 0.01), 0.95))
        solved_sky = min(max(sky, 0.01), 0.95)
    elif stretch > 0:
        sf = stretch
        solved_sky = colour_mod.sky_after_stretch(x, sf)
    else:
        sf, solved_sky = 0.0, None
    shown = data
    if sf > 0:
        shown = colour_mod.arcsinh_stretch(data, bl, sf, gains=neu["gains"] if neu else None)
    h = colour_mod.histogram(shown, bins=bins, log=log, subsample=1)
    h["auto"] = {"black": [float(x) for x in auto["black"]], "stretch": float(auto["stretch"]),
                 "gains": auto.get("gains")}
    h["solved"] = {"stretch": float(sf), "sky": solved_sky, "above_black": x, "warn": "Black point is at or above the sky level: lower it" if low else None}
    h["shape"] = list(data.shape)
    h["judged_on"] = "base" if p is not None else "reference"
    return h


def _align_ref_id():
    return ("roll", id(S.roll)) if S.roll is not None else ("ref", id(S.ref))


@app.get("/api/base_align")
def api_base_align(path: str, image: int = 0):
    """Line a base picture up with the frames by their stars (align.py) and say how it went:
    {ok, aligned, message, inliers, rms, scale, rotation, flipped, stretched, ...}.  Takes a few
    seconds at full size; the result is cached for the export."""
    if not _have_ref():
        raise HTTPException(400, "No colour reference: scan the subs folder first (Batch tab)")
    p = Path(path).expanduser()
    if not p.is_file():
        raise HTTPException(404, f"Not found: {p}")
    try:
        pic, meta = read_base_picture(p, image)
    except Exception as e:
        raise HTTPException(400, f"Cannot read this picture: {e}")
    want = _ref_shape()
    if pic.shape[0] not in (1, want[0]):
        return {"ok": False, "message": f"This picture has {pic.shape[0]} channels but your frames have {want[0]}. "
                                        "Use a picture with the same colour layout as the frames."}
    key = (str(p.resolve()), p.stat().st_mtime, image, _align_ref_id())
    res = align_mod.align_to_base(_stretch_ref(), pic, meta, key)
    del pic
    msg = res.summary()
    if res.ok and res.stretched:
        msg = msg.rstrip(".") + (". This picture is stretched: the meteors are blended onto it (screen) and you get "
                                 "a stretched picture, no linear file.")
    elif res.ok:
        msg = msg.rstrip(".") + (". This picture is linear (not stretched): you get it with the meteors added, as a "
                                 "linear file and as a stretched picture, as far as you ask for both.")
    d = {k: getattr(res, k) for k in ("ok", "aligned", "matched", "inliers", "rms", "scale", "rotation", "flipped",
                                       "affine", "stretched", "sky", "stars_ref", "stars_base")}
    d["message"] = msg
    d["base_shape"], d["frame_shape"] = list(res.base_shape), list(res.frame_shape)
    return d


@app.get("/api/sample_black")
def api_sample_black(x: int, y: int, r: int = 12, path: str = "", image: int = 0, neutral: bool = False,
                     sigmas: float = 2.5):
    """Black point from a sky patch (2r+1 square centred on image pixel x, y) of the base file
    (`path`, else the set's reference): per-channel median and robust sigma, zero pixels ignored,
    stars sigma-clipped.  black = median - `sigmas` * sigma per channel, the rule the automatic
    stretch uses.  With `neutral` it is the neutral-background rule of neutralize_params
    instead: one common headroom (sigmas * mean(sigma * gain)) divided by each channel's gain,
    so the patch comes out neutral exactly like Auto does for the whole image.  0..1 units."""
    key, data, full, p = _hist_source(path, image)
    if full is None:
        full = read_base_picture(p, image)[0]
    try:
        smp = colour_mod.sample_patch(full, x, y, max(2, min(r, 100)))
    except ValueError as e:
        raise HTTPException(400, str(e))
    med = np.array(smp["median"]); sig = np.array(smp["sigma"])
    neu = _neutral_for(key, data, full, p, image) if neutral else None
    if neu:
        g = np.asarray(neu["gains"], np.float64)
        head = max(sigmas * float(np.mean(sig * g)), 1e-9)
        bl = np.maximum(med - head / g, 0.0)
    else:
        bl = np.maximum(med - sigmas * sig, 0.0)
    smp["black"] = [float(v) for v in bl]
    smp["neutral"] = bool(neu)
    return smp


class MeasureReq(BaseModel):
    path: str
    streak: dict
    pad: float = 8.0
    extend: float = 15.0
    feather: float = 3.0


@app.post("/api/measure_colour")
def api_measure_colour(req: MeasureReq):
    """Colour of one meteor (frame minus reference inside its capsule): {rgb, flux, clipped_fraction, profile}."""
    if not _have_ref():
        raise HTTPException(400, "No colour reference: scan the subs folder first (Batch tab)")
    from formats import open_image
    data = open_image(req.path, _sub_flip(req.path)).images[0].normalized()
    ref = _ref_for_frame(req.path)
    if data.shape != ref.shape:
        raise HTTPException(400, "Frame size does not match the reference")
    streak = {**req.streak, "accepted": True}       # candidates too, as in the preview
    layer = meteor_layer(data, ref, [colour_mod._line(streak)], req.pad, req.extend, req.feather)
    m = colour_mod.measure_colour(layer, streak, data)
    return m

PREV_CACHE: dict = {}      # per-reference stretch params and per-frame colour gains for the live colour preview


class ColourPreviewReq(BaseModel):
    path: str
    streak: dict
    mode: str = "none"               # export-wide colour mode (none | auto | manual)
    neutral: bool = True
    black: list[float] | None = None
    stretch: float | None = None
    pad: float = 8.0
    extend: float = 15.0
    feather: float = 3.0
    max_px: int = 520                # longest side of the returned images
    zoom_px: int = 140


def _png_b64(arr: np.ndarray, max_px: int) -> str:
    import base64
    img = Image.fromarray((np.clip(arr, 0, 1).transpose(1, 2, 0) * 255 + 0.5).astype(np.uint8))
    if max(img.size) > max_px:
        k = max_px / max(img.size)
        img = img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


@app.post("/api/colour_preview")
def api_colour_preview(req: ColourPreviewReq):
    """Before/after crop of one meteor: {before, after} PNG base64, stretched like the export's
    stretched composite.  'before' = no colour adjustments; 'after' = the streak's colour settings."""
    if not _have_ref():
        raise HTTPException(400, "No colour reference: scan the subs folder first (Batch tab)")
    if req.mode not in ("none", "auto", "manual"):
        raise HTTPException(400, f"Unknown colour mode {req.mode!r}")
    from formats import open_image
    data = open_image(req.path, _sub_flip(req.path)).images[0].normalized()
    ref = _ref_for_frame(req.path)
    if data.shape != ref.shape:
        raise HTTPException(400, "Frame size does not match the reference")
    C, H, W = data.shape
    st = dict(req.streak)
    st["accepted"] = True                       # preview candidates too
    line = colour_mod._line(st)
    margin = req.pad + req.extend + req.feather + 100
    box = colour_mod._crop_box(line, (H, W), margin, req.extend)
    if box is None:
        raise HTTPException(400, "Streak is outside the frame")
    x0, y0 = box[1].start, box[0].start
    sh = {k: st[k] - (x0 if k.startswith("x") else y0) for k in ("x1", "y1", "x2", "y2")}
    st_c = {**st, **sh}
    line_c = colour_mod._line(st_c)
    dc, rc = data[:, box[0], box[1]], ref[:, box[0], box[1]]
    layer = meteor_layer(dc, rc, [line_c], req.pad, req.extend, req.feather)
    # stretch parameters from the reference (as the export does when no base file is given)
    rid = id(S.roll) if S.roll is not None else id(S.ref)    # rolling: judged on the middle sub's reference, as the export does
    pk = ("stretch", rid, req.neutral)
    if pk not in PREV_CACHE:
        sref = _stretch_ref()
        neu = colour_mod.neutralize_params(sref) if (req.neutral and C == 3) else None
        PREV_CACHE.clear()
        PREV_CACHE[pk] = (neu, colour_mod.auto_stretch_params(sref, neutral=neu))
        del sref
    neu, auto = PREV_CACHE[pk]
    black = req.black or auto["black"]
    if len(black) == 1 and C > 1:
        black = list(black) * C
    strength = req.stretch or auto["stretch"]
    gains = None
    eff = req.mode if st.get("colour_mode") in (None, "") else st["colour_mode"]
    if eff != "none" and C == 3:
        gk = ("gains", rid, req.path)
        if gk not in PREV_CACHE:
            if len([k for k in PREV_CACHE if k[0] == "gains"]) > 8:
                for k in [k for k in PREV_CACHE if k[0] == "gains"]:
                    del PREV_CACHE[k]
            g = colour_mod.colour_gains(data, ref)
            PREV_CACHE[gk] = g["gains"] if g else None
        gains = PREV_CACHE[gk]
    after_l = colour_mod.apply_adjustments(layer, [st_c], frame=dc, gains=gains, global_mode=req.mode,
                                           pad=req.pad, extend=req.extend, feather=req.feather)
    ng = neu["gains"] if neu else None
    show = lambda a: colour_mod.arcsinh_stretch(a, black, strength, gains=ng)
    sb, sa = show(layer), show(after_l)
    # faint meteors vanish under the shared stretch: brighten both images by the same factor (display only)
    pk = float(np.percentile(sb.max(0), 99.9))
    boost = float(np.clip(0.8 / pk, 1.0, 8.0)) if pk > 1e-6 else 8.0
    if boost > 1.05:
        sb, sa = np.minimum(sb * boost, 1.0), np.minimum(sa * boost, 1.0)
    # show the brightest part of the trail at 1:1, so a thin trail's colour is visible
    from scipy.ndimage import uniform_filter
    lm = uniform_filter(np.nan_to_num(layer).mean(0), 9)
    cy, cx = np.unravel_index(int(np.argmax(lm)), lm.shape)
    hw = req.zoom_px // 2
    ys = slice(max(0, min(cy - hw, lm.shape[0] - 2 * hw)), None)
    xs = slice(max(0, min(cx - hw, lm.shape[1] - 2 * hw)), None)
    ys, xs = slice(ys.start, ys.start + 2 * hw), slice(xs.start, xs.start + 2 * hw)
    sb, sa = sb[:, ys, xs], sa[:, ys, xs]
    return {"before": _png_b64(sb, req.max_px), "after": _png_b64(sa, req.max_px), "boost": round(boost, 2),
            "effective_mode": eff, "calibrated": gains is not None, "size": [int(box[1].stop - x0), int(box[0].stop - y0)]}


# ---------------------------------------------------------------- settings: cache folder
def _busy_reason() -> str | None:
    if S.batch.get("state") == "running":
        return "A scan is running"
    if S.export.get("state") == "running":
        return "An export is running"
    if _comp_running():
        return "A composite picture is being made"
    return None


def _cache_state() -> dict:
    ov = paths.env_override()
    cur = cache_dir()
    saved = paths.load_settings().get("cache_dir")
    return {"cache_dir": str(cur), "default": str(paths.default_cache_dir()),
            "custom": bool(saved) and not ov, "env_var": ov[0] if ov else None,
            "env_value": str(ov[1]) if ov else None, "settings_file": str(paths.settings_path()),
            "busy": _busy_reason(), **{k: v for k, v in paths.cache_usage(cur).items() if k != "path"}}


class PrefsReq(BaseModel):
    values: dict = {}


@app.get("/api/prefs")
def get_prefs():
    """The page's settings (folders, master, output folder, options) kept across restarts."""
    return {"values": paths.load_settings().get("prefs", {})}


@app.post("/api/prefs")
def set_prefs(req: PrefsReq):
    d = paths.load_settings()
    d["prefs"] = {str(k): v for k, v in req.values.items() if isinstance(v, (str, bool, int, float))}
    paths.save_settings(d)
    return {"ok": True}


@app.post("/api/prefs/reset")
def reset_prefs():
    """Factory reset: forget the page settings and the cut-out masks. The cache folder setting is kept."""
    with COMP_MATTE_LOCK:
        COMP_MATTE.clear()
        cutout.forget_masks()
    d = paths.load_settings()
    d.pop("prefs", None)
    paths.save_settings(d)
    return {"ok": True}


@app.get("/api/settings")
def get_settings():
    return _cache_state()


@app.get("/api/cache/info")
def cache_info():
    return _cache_state()


class SettingsReq(BaseModel):
    cache_dir: str = ""          # empty: back to the default
    move: bool = True


@app.post("/api/settings")
def set_settings(req: SettingsReq):
    if paths.env_override():
        raise HTTPException(409, "The cache folder is fixed by an environment variable")
    why = _busy_reason()
    if why:
        raise HTTPException(409, f"{why}: wait until it finishes to change the cache folder")
    old = cache_dir()
    raw = req.cache_dir.strip()
    new = Path(raw).expanduser() if raw else paths.default_cache_dir()
    if raw and not new.is_absolute():
        raise HTTPException(400, "Enter a full folder path")
    err = paths.check_writable(new)
    if err:
        raise HTTPException(400, err)
    moved = 0
    if req.move and old.resolve() != new.resolve():
        try:
            moved = paths.move_cache(old, new)
        except OSError as e:
            raise HTTPException(500, f"Could not move the cache files: {e.strerror or e}")
    cfg = paths.load_settings()
    if raw:
        cfg["cache_dir"] = str(new)
    else:
        cfg.pop("cache_dir", None)
    try:
        paths.save_settings(cfg)
    except OSError as e:
        raise HTTPException(500, f"Could not save the settings: {e.strerror or e}")
    for k in [k for k, v in SESSIONS.items() if v.fallback]:     # their files live in the cache folder
        del SESSIONS[k]
    return {**_cache_state(), "moved": moved}


@app.post("/api/cache/clear")
def cache_clear():
    why = _busy_reason()
    if why:
        raise HTTPException(409, f"{why}: wait until it finishes to clear the cache")
    n = paths.clear_cache(cache_dir())
    return {**_cache_state(), "removed": n}


def main():
    import multiprocessing
    paths.ensure_stdio()
    multiprocessing.freeze_support()      # no-op unless running as a frozen (PyInstaller) app
    port = int(os.environ.get("PORT", 8765))
    url = f"http://127.0.0.1:{port}"
    import socket
    with socket.socket() as sk:
        busy = sk.connect_ex(("127.0.0.1", port)) == 0
    if busy:
        print(f"AMI Meteor Studio is already running at {url} - opening it in your browser.\n"
              f"(To run a second copy, use another port, e.g.  PORT=8766 python3 {sys.argv[0]})")
        if os.environ.get("NO_BROWSER") is None:
            webbrowser.open(url)
        return
    if len(sys.argv) > 1:
        S.doc = open_xisf(sys.argv[1])
    print(f"AMI Meteor Studio → {url}")
    if os.environ.get("NO_BROWSER") is None:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
