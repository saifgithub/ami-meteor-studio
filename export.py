"""Export pipeline: meteor layers, composites, stretched pictures and extras.

    run_export(frames, reference, out_dir, options, session=None, progress=None, cancel=None) -> summary
    estimate_export(frames, options, out_dir=None, shape=None) -> {bytes_estimate, free_bytes, ok, ...}

Folder layout under `out_dir`:

    linear/     <frame>_meteor.<ext> per-frame layers, meteors_combined.<ext>,
                base_plus_meteors.<ext>, meteors_mask.<ext>,
                clean_master.<ext> (no meteors)   (xisf | fits | tiff, float32)
    linear/registered/     <frame>_registered.<ext>: the full sub, lined up by us (16 bit or float32)
    stretched/  <frame>_meteor.<ext>, meteors_combined.<ext>, base_plus_meteors.<ext>,
                clean_master.<ext>   (jpeg | png16 | tiff16)
    stretched/registered/  <frame>_registered.<ext>
    extras/     meteor_sheet.jpg, meteors.csv, pixelmath_recipe.txt

Rules
  * One frame at a time; composites are running maxima (or sums) in float32.  The only exception is
    stacking a clean master, which reads the subs again (reference.own_master, cached).
  * Linear files are never stretched.  Every stretched file uses ONE arcsinh stretch
    (colour.arcsinh_stretch) for the whole export.
  * Nothing is overwritten unless `overwrite` is set, and a source frame (or the base
    image) is never written to, whatever the flags.
"""
from __future__ import annotations

import csv
import dataclasses
import gc
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import finish as finish_mod
import paths
import register
from reference import own_master, own_master_path

import numpy as np

from colour import (apply_adjustments, arcsinh_stretch, auto_stretch_params, colour_gains,
                    describe_settings, measure_colour, neutralize_params, _line)
import align as align_mod
from formats import open_image, read_base_picture, write_fits, write_jpeg, write_png16, write_tiff
from meteor_layer import meteor_layer, soft_mask
from xisf import FITSKeyword, XISFFile, XISFImage

SPACE_MARGIN = 2 * 1024 ** 3          # always keep this much free
WARN_FRACTION = 0.8                   # UI asks for confirmation above this share of free space
#: Test hook: pretend the destination has this many bytes free (env XISF_METEOR_FAKE_FREE too).
FREE_BYTES_OVERRIDE: int | None = None

LINEAR_EXT = {"xisf": ".xisf", "fits": ".fits", "tiff": ".tif"}
STRETCH_EXT = {"jpeg": ".jpg", "png16": ".png", "tiff16": ".tif"}


class ExportError(Exception):
    """A refused or failed export. `code`: input | exists | source | space."""

    def __init__(self, msg: str, code: str = "input"):
        super().__init__(msg)
        self.code = code


class ExportCancelled(Exception):
    pass


ROLLING_REASON = ("this scan compared each sub with its neighbours (Rolling median) because the subs are not "
                  "lined up, so there is no common picture. Scan with Median or a master to get these.")


# --------------------------------------------------------------------------
# options
# --------------------------------------------------------------------------
PRESETS: dict[str, dict] = {
    "layers_composite": dict(layers=True, meteors_composite=True, base_composite=False),
    "everything": dict(layers=True, meteors_composite=True, base_composite=True,
                       linear=True, stretched=True, mask=True, recipe=True, sheet=True, csv=True),
}


@dataclass
class ExportOptions:
    # core outputs
    layers: bool = True                  # per-frame meteor layers (linear)
    meteors_composite: bool = True       # meteors only, max/sum over all layers
    base_composite: bool = False         # base + meteors
    linear: bool = True                  # composites in linear form
    stretched: bool = False              # composites in stretched form
    base_stretched_copy: bool = True     # also a stretched base + meteors when `stretched` is on
    clean_master: bool = False           # the picture without meteors
    registered_subs: bool = False        # full subs, lined up: those with meteors
    registered_all: bool = False         # full subs, lined up: every usable one (big)
    registered_bits: int = 16            # linear lined-up subs: 16 | 32 (float)
    combine: str = "max"                 # max | sum
    # base
    base_path: str = ""                  # master or a chosen sub; empty = use the reference
    base_image: int = 0                  # image index inside base_path
    # formats
    linear_format: str = "xisf"          # xisf | fits | tiff
    compress_layers: bool = True         # XISF zlib+sh, FITS GZIP_2, TIFF Deflate
    compress_composites: bool = False    # same, for composites and the mask
    stretched_format: str = "jpeg"       # jpeg | png16 | tiff16
    jpeg_quality: int = 92
    # shared stretch (None = automatic from the base, else the reference)
    black: list[float] | float | None = None
    stretch: float | None = None
    sky: float | None = None             # UI only: sky brightness target (0..1) the stretch factor was solved from; the export uses `stretch`
    neutral: bool = True                 # base white balance (sky neutral, stars white) for stretched outputs
    # colour
    colour_mode: str = "none"            # none | auto | manual
    # extras
    mask: bool = False
    recipe: bool = False
    sheet: bool = False
    csv: bool = False
    # geometry (as before)
    pad: float = 8.0
    extend: float = 15.0
    feather: float = 3.0
    overwrite: bool = False
    preset: str = ""
    check_space: bool = True
    # crop, when writing only: {x, y, w, h, width, height}, in pixels of the picture it was drawn on
    # (width x height). None = the full picture.
    crop: dict | None = None
    crop_linear: bool = False            # crop the linear files and the mask too (else only stretched pictures)
    # finishing touches {on, saturation, curve}: the stretched Base + meteors only. None = nothing changes
    finish: dict | None = None

    @classmethod
    def from_dict(cls, d: dict | "ExportOptions" | None) -> "ExportOptions":
        if isinstance(d, ExportOptions):
            return d
        d = dict(d or {})
        base = dict(PRESETS.get(d.get("preset") or "", {}))
        names = {f.name for f in dataclasses.fields(cls)}
        base.update({k: v for k, v in d.items() if k in names and v is not None})
        o = cls(**base)
        if o.linear_format not in LINEAR_EXT:
            raise ExportError(f"Unknown linear format {o.linear_format!r} (xisf, fits or tiff)")
        if o.stretched_format not in STRETCH_EXT:
            raise ExportError(f"Unknown stretched format {o.stretched_format!r} (jpeg, png16 or tiff16)")
        if o.colour_mode not in ("none", "auto", "manual"):
            raise ExportError(f"Unknown colour mode {o.colour_mode!r}")
        if o.combine not in ("max", "sum"):
            o.combine = "max"
        o.registered_bits = 32 if str(o.registered_bits) == "32" else 16
        try:
            o.crop = {k: int(round(float(o.crop[k]))) for k in ("x", "y", "w", "h", "width", "height")} if o.crop else None
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ExportError("The crop is not valid: set it again with the Crop button")
        o.crop_linear = bool(o.crop_linear)
        try:
            o.finish = finish_mod.normalize(o.finish)
        except ValueError as e:
            raise ExportError(str(e))
        return o

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def _accepted(frame: dict) -> list[dict]:
    return [dict(s) for s in frame.get("streaks", []) if s.get("accepted", True)]


def _stem(frame: dict) -> str:
    return Path(frame.get("name") or frame["path"]).stem


_BASE_INFO: dict = {}


def _base_info(path: str | Path, image: int = 0) -> tuple[bool, tuple | None]:
    """(is the base picture a stretched one, its (H, W)); (False, None) if it cannot be read."""
    try:
        p = Path(path).expanduser()
        key = (str(p.resolve()), p.stat().st_mtime, image)
        if key not in _BASE_INFO:
            pic, meta = read_base_picture(p, image)
            _BASE_INFO[key] = (align_mod.classify_stretched(pic, meta)[0], tuple(pic.shape[-2:]))
        return _BASE_INFO[key]
    except Exception:
        return False, None                # unreadable: the export itself says why


def base_is_stretched(path: str | Path, image: int = 0) -> bool:
    """Is the base picture a stretched one (then no linear base + meteors can be written)?"""
    return _base_info(path, image)[0]


# --------------------------------------------------------------------------
# crop
# --------------------------------------------------------------------------
MIN_CROP = 64


def resolve_crop(crop: dict | None, hw: tuple) -> tuple[tuple | None, str | None]:
    """(box (x, y, w, h) inside a picture of size hw, or None for the full picture; a note if the crop
    was drawn on a picture of another size and is therefore not used)."""
    if not crop:
        return None, None
    H, W = int(hw[0]), int(hw[1])
    if (crop["width"], crop["height"]) != (W, H):
        return None, (f"The crop was not used: it was drawn on a picture of {crop['width']} x {crop['height']} px, "
                      f"but this one is {W} x {H} px. Press Crop\u2026 and set it again.")
    w = min(max(crop["w"], min(MIN_CROP, W)), W)
    h = min(max(crop["h"], min(MIN_CROP, H)), H)
    x = min(max(crop["x"], 0), W - w)
    y = min(max(crop["y"], 0), H - h)
    return (None if (w, h) == (W, H) else (x, y, w, h)), None


def _crop_boxes(opts: "ExportOptions", frame_hw: tuple, own_hw: tuple | None) -> dict:
    """Which box applies to which files: st and lin (stretched / linear pictures in the frames'
    geometry), base_st and base_lin (base + meteors).  Linear files stay full size unless crop_linear,
    so that they fit a full-size master.  own_hw: size of a base picture with its own size or framing."""
    box, note = resolve_crop(opts.crop, own_hw or frame_hw)
    lin = box if opts.crop_linear else None
    return {"box": box, "note": note, "own": bool(own_hw), "size": tuple(own_hw or frame_hw),
            "st": None if own_hw else box, "lin": None if own_hw else lin, "base_st": box, "base_lin": lin}


def _inside_share(s: dict, box: tuple | None, M=None) -> float:
    """Share (0..1) of a streak's centre line inside the box; 1 without a box."""
    if box is None:
        return 1.0
    a = np.array([s["x1"], s["y1"]], float)
    b = np.array([s["x2"], s["y2"]], float)
    if M is not None:
        M = np.asarray(M, float)
        a, b = M[:, :2] @ a + M[:, 2], M[:, :2] @ b + M[:, 2]
    x, y, w, h = box
    t0, t1 = 0.0, 1.0
    for p0, d, lo, hi in ((a[0], b[0] - a[0], x, x + w - 1), (a[1], b[1] - a[1], y, y + h - 1)):
        if abs(d) < 1e-9:
            if not lo <= p0 <= hi:
                return 0.0
            continue
        u, v = sorted(((lo - p0) / d, (hi - p0) / d))
        t0, t1 = max(t0, u), min(t1, v)
    return max(t1 - t0, 0.0)


def _crop_notes(boxes: dict, frames: list[dict], lay: dict, opts: "ExportOptions", M=None) -> list[str]:
    """What a person should know about the crop of this export."""
    notes = [boxes["note"]] if boxes["note"] else []
    box = boxes["box"]
    if box is None:
        return notes
    sets = opts.layers or lay["reg"]
    some = sets or opts.meteors_composite or lay["clean"]
    if not (lay["base_st"] or (lay["base_lin"] and boxes["base_lin"]) or (boxes["st"] and opts.stretched and some)
            or (boxes["lin"] and ((opts.linear and some) or opts.mask))):
        notes.append("Nothing is cropped: " + (
            "the crop was drawn on your substitute background, and this export has no Base + meteors to crop."
            if boxes["own"] and not lay["base_lin"] else
            "the crop is for stretched pictures and this export has none. Tick 'Crop the linear files too' to crop these."))
        return notes
    if boxes["own"]:
        notes.append("The crop was drawn on your substitute background, which has its own size or framing: only "
                     "Base + meteors is cropped, the other files are full size.")
    if boxes["own"] and M is None:        # not lined up yet: where the meteors fall is not known
        return notes
    streaks = [s for f in frames for s in _accepted(f)]
    out = sum(1 for s in streaks if _inside_share(s, box, M) <= 0)
    if out:
        kept = sets and ((boxes["st"] and opts.stretched) or (boxes["lin"] and opts.linear))
        notes.append(f"{out} of {len(streaks)} meteor(s) fall outside the crop" +
                     (": their layers and lined-up subs are still written, so the set is complete." if kept else "."))
    return notes


def _moved_streaks(streaks: list[dict], box: tuple, M=None) -> list[dict]:
    """Streaks in the pixels of a cropped picture (M: first onto a base picture of its own geometry)."""
    out = []
    for s in streaks:
        s = dict(s)
        if all(k in s for k in ("x1", "y1", "x2", "y2")):
            a, b = np.array([s["x1"], s["y1"]], float), np.array([s["x2"], s["y2"]], float)
            if M is not None:
                m = np.asarray(M, float)
                a, b = m[:, :2] @ a + m[:, 2], m[:, :2] @ b + m[:, 2]
                sc = float(np.sqrt(abs(np.linalg.det(m[:, :2]))))
                d = b - a
                if "length" in s:
                    s["length"] = round(float(np.hypot(*d)), 3)
                if "angle" in s:
                    s["angle"] = round(float(np.degrees(np.arctan2(d[1], d[0]))), 3)
                if s.get("width"):
                    s["width"] = round(s["width"] * sc, 3)
            s.update(x1=round(float(a[0]) - box[0], 6), y1=round(float(a[1]) - box[1], 6),
                     x2=round(float(b[0]) - box[0], 6), y2=round(float(b[1]) - box[1], 6))
        out.append(s)
    return out


#: keywords that tie pixel positions to the sky (or give the old size): wrong once a picture is cropped
_WCS_RE = re.compile(r"^(CRPIX\d|CRVAL\d|CDELT\d|CRDELT\d|CROTA\d|CTYPE\d|CUNIT\d|CD\d_\d|PC\d_\d|P[VS]\d_\d+|"
                     r"(A|B|AP|BP)_(ORDER|DMAX|\d_\d)|WCSAXES|LONPOLE|LATPOLE|PLTSOLVD|IMAGEW|IMAGEH)$")


def _no_wcs(kws: list) -> list:
    return [k for k in kws if not _WCS_RE.match(k.name.upper())]


def _view(arr: np.ndarray, box: tuple | None) -> np.ndarray:
    """The box of a (C, H, W) array, without copying."""
    return arr if box is None else arr[:, box[1]:box[1] + box[3], box[0]:box[0] + box[2]]


def trim_box(blank: np.ndarray, covered: Callable | None = None, cell: int = 4) -> tuple | None:
    """The largest rectangle (x, y, w, h) of a picture without blank edge pixels.  blank: (H, W) bool,
    pixels that are 0 in every channel; only areas of them that reach the border count.  covered(X, Y)
    -> bool array says which positions enough subs cover.  None if nothing is left."""
    from scipy import ndimage
    H, W = blank.shape
    lab, n = ndimage.label(blank)
    if n:
        edge = np.unique(np.concatenate([lab[0], lab[-1], lab[:, 0], lab[:, -1]]))
        blank = np.isin(lab, edge[edge > 0])
    del lab
    cell = max(1, min(cell, H, W))
    ys, xs = np.arange(0, H, cell), np.arange(0, W, cell)
    ok = ~np.maximum.reduceat(np.maximum.reduceat(blank, ys, axis=0), xs, axis=1)
    if covered is not None:       # a cell is good when its four corners are
        X, Y = np.meshgrid(np.append(xs, W - 1), np.append(ys, H - 1))
        c = covered(X, Y)
        ok &= c[:-1, :-1] & c[1:, :-1] & c[:-1, 1:] & c[1:, 1:]
    xe, ye = np.append(xs, W), np.append(ys, H)
    best, area = None, 0
    height = [0] * len(xs)                       # rows of good cells ending here, per column
    for j, row in enumerate(ok.tolist()):
        height = [h + 1 if v else 0 for h, v in zip(height, row)]
        stack: list = []                          # (start column, height), heights increasing
        for i, h in enumerate(height + [0]):
            start = i
            while stack and stack[-1][1] >= h:
                start, hh = stack.pop()
                a = int(xe[i] - xe[start]) * int(ye[j + 1] - ye[j + 1 - hh])
                if a > area:
                    best, area = (start, j + 1 - hh, i, j + 1), a
            stack.append((start, h))
    if best is None:
        return None
    x0, y0, x1, y1 = int(xe[best[0]]), int(ye[best[1]]), int(xe[best[2]]), int(ye[best[3]])
    for _ in range(cell - 1):                     # give back the pixels the cells rounded away
        if x0 > 0 and not blank[y0:y1, x0 - 1].any():
            x0 -= 1
        if x1 < W and not blank[y0:y1, x1].any():
            x1 += 1
        if y0 > 0 and not blank[y0 - 1, x0:x1].any():
            y0 -= 1
        if y1 < H and not blank[y1, x0:x1].any():
            y1 += 1
    return x0, y0, x1 - x0, y1 - y0


def _layout(frames: list[dict], opts: ExportOptions, ctx: dict | None) -> dict:
    """What this export really writes, and in plain words what it leaves out.

    ctx (all optional): subs [{path, name}] every usable sub of the set; lined_by_us: they are read
    lined up by our transforms; unlined_reason: why there are no lined-up pictures of this set at all;
    clean_from_reference: the reference is already our own master; user_master: the scan compared with a
    master file of the user's; flip: row flip used for stacking."""
    ctx = ctx or {}
    met = [f for f in frames if _accepted(f)]
    subs = ctx.get("subs")
    subs = list(met) if subs is None else list(subs)
    lined = ctx.get("lined_by_us")
    lined = register.active() if lined is None else bool(lined)
    why = ctx.get("unlined_reason")
    notes: list[str] = []
    base_lin = base_st = False
    if met and opts.base_composite:
        strx = bool(opts.base_path) and base_is_stretched(opts.base_path, opts.base_image)
        base_lin = opts.linear and not strx
        base_st = opts.stretched and (opts.base_stretched_copy or strx)
    reg: list[dict] = []
    reg_lin = reg_st = False
    if met and (opts.registered_subs or opts.registered_all):
        if why:
            notes.append("Lined-up subs not written: " + why)
        else:
            if opts.registered_all:
                reg = subs
            else:
                usable = {Path(x["path"]).name for x in subs}
                reg = [f for f in met if Path(f["path"]).name in usable]
                out = [Path(f["path"]).name for f in met if Path(f["path"]).name not in usable]
                if out:
                    notes.append(f"No lined-up copy of {', '.join(out[:3])}"
                                 + (f" and {len(out) - 3} more" if len(out) > 3 else "")
                                 + ": it does not line up with the other subs.")
            reg_lin, reg_st = opts.linear and lined, opts.stretched
            if opts.linear and not lined:
                notes.append("Linear lined-up subs not written: your subs were already lined up, so they would "
                             "only be copies." + ("" if opts.stretched else " Tick Stretched for stretched copies."))
            if not (reg_lin or reg_st):
                reg = []
    clean = None
    if met and opts.clean_master:
        if ctx.get("clean_from_reference"):
            clean = "reference"
        elif why:
            notes.append("Clean master not written: " + why)
        elif len(subs) < 3:
            notes.append(f"Clean master not written: it takes at least 3 usable subs to leave the meteors out, "
                         f"and there {'is' if len(subs) == 1 else 'are'} {len(subs)}.")
        else:
            clean = "stack"
    return {"meteor": met, "subs": subs, "lined": lined, "reg": reg, "reg_lin": reg_lin and bool(reg),
            "reg_st": reg_st and bool(reg), "clean": clean, "base_lin": base_lin, "base_st": base_st, "notes": notes}


def plan_outputs(frames: list[dict], opts: ExportOptions, out_dir: Path, ctx: dict | None = None) -> list[tuple[str, Path]]:
    """Every file an export would write: [(kind, path)]. Frames without accepted streaks are ignored
    (except for "all lined-up subs", which come from ctx)."""
    L = _layout(frames, opts, ctx)
    fr = L["meteor"]
    lin, st = out_dir / "linear", out_dir / "stretched"
    lext, sext = LINEAR_EXT[opts.linear_format], STRETCH_EXT[opts.stretched_format]
    sidecar = opts.linear_format in ("fits", "tiff")
    out: list[tuple[str, Path]] = []

    def lin_file(kind: str, name: str, folder: Path = lin):
        p = folder / (name + lext)
        out.append((kind, p))
        if sidecar:
            out.append((kind + "_json", p.with_name(p.name + ".meteors.json")))

    if L["clean"]:
        if opts.linear:
            lin_file("clean_master", "clean_master")
        if opts.stretched:
            out.append(("clean_master_stretched", st / ("clean_master" + sext)))
    if opts.layers:
        for f in fr:
            if opts.linear:
                lin_file("layer", _stem(f) + "_meteor")
            if opts.stretched:
                out.append(("layer_stretched", st / (_stem(f) + "_meteor" + sext)))
    if opts.meteors_composite and fr:
        if opts.linear:
            lin_file("meteors_combined", "meteors_combined")
        if opts.stretched:
            out.append(("meteors_combined_stretched", st / ("meteors_combined" + sext)))
    if L["base_lin"]:
        lin_file("base_plus_meteors", "base_plus_meteors")
    if L["base_st"]:
        out.append(("base_plus_meteors_stretched", st / ("base_plus_meteors" + sext)))
    for f in L["reg"]:
        if L["reg_lin"]:
            lin_file("registered", _stem(f) + "_registered", lin / "registered")
        if L["reg_st"]:
            out.append(("registered_stretched", st / "registered" / (_stem(f) + "_registered" + sext)))
    if opts.mask and fr:
        lin_file("mask", "meteors_mask")
    ex = out_dir / "extras"
    if opts.sheet and fr:
        out.append(("sheet", ex / "meteor_sheet.jpg"))
    if opts.csv and fr:
        out.append(("csv", ex / "meteors.csv"))
    if opts.recipe and fr:
        out.append(("recipe", ex / "pixelmath_recipe.txt"))
    return out


# --------------------------------------------------------------------------
# space estimate
# --------------------------------------------------------------------------
def free_bytes(path: str | Path) -> int:
    if FREE_BYTES_OVERRIDE is not None:
        return int(FREE_BYTES_OVERRIDE)
    env = os.environ.get("XISF_METEOR_FAKE_FREE")
    if env:
        return int(float(env))
    p = Path(path).expanduser()
    while not p.exists() and p != p.parent:
        p = p.parent
    return shutil.disk_usage(p).free


def _capsule_area(s: dict, opts: ExportOptions, shape: tuple[int, int]) -> float:
    """Pixels inside one soft capsule (support of the mask, feather included)."""
    L = float(np.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"])) + 2 * opts.extend
    r = max(float(s.get("width") or 4.0), 3.0) * 1.5 + opts.pad + 1.5 * opts.feather
    return min(L * 2 * r + np.pi * r * r, shape[0] * shape[1])


# Bytes per value (lossless compression) or per pixel (pictures), measured on 15 s subs of a
# 20 MP camera; on the generous side.
_ZIP_FLOAT, _ZIP_FULL, _ZIP_16 = 0.6, 0.85, 0.7
_PIC_BPP = {"jpeg": 1.05, "png16": 5.8, "tiff16": 6.0}          # a full picture with its noise, RGB
_PIC_BPP_BLACK = {"jpeg": 0.02, "png16": 0.035, "tiff16": 6.0}       # meteors on black, outside the trails


def estimate_export(frames: list[dict], options, out_dir: str | Path | None = None,
                    shape: tuple[int, int, int] | None = None, ctx: dict | None = None) -> dict:
    """Disk space an export would need: {bytes_estimate, free_bytes, ok, warn, breakdown, files, notes}.

    Compressed layers are estimated from the share of masked pixels (about 0.6 of the raw
    float bytes of those pixels, plus ~0.5 MB for the all-zero rows); uncompressed files
    are the full raw size.  `ok` is False when the estimate exceeds free space minus 2 GB;
    `warn` when it exceeds 80% of free space."""
    opts = ExportOptions.from_dict(options)
    out_dir = Path(out_dir).expanduser() if out_dir else Path(frames[0]["path"]).parent if frames else Path(".")
    L = _layout(frames, opts, ctx)
    fr = L["meteor"]
    if not fr:
        return {"bytes_estimate": 0, "free_bytes": free_bytes(out_dir), "ok": True, "warn": False,
                "base_st": False, "breakdown": [], "files": 0, "frames": 0, "notes": [], "message": "No accepted streaks to export"}
    if shape is None:
        im = open_image(fr[0]["path"]).images[0]
        shape = (im.channels, im.height, im.width)
    C, H, W = shape
    px = H * W
    boxes = None
    if opts.crop:
        own = (ctx or {}).get("base_own")
        if "base_own" not in (ctx or {}) and opts.base_path:       # not lined up yet: go by the size
            size = _base_info(opts.base_path, opts.base_image)[1]
            own = size if size and size != (H, W) else None
        boxes = _crop_boxes(opts, (H, W), own)

    def area(key: str) -> int:
        b = boxes and boxes[key]
        return b[2] * b[3] if b else px

    def trails(key: str) -> list[float]:
        b = boxes and boxes[key]
        return [sum(_capsule_area(s, opts, (H, W)) * _inside_share(s, b) for s in _accepted(f)) for f in fr]

    px_st, px_lin = area("st"), area("lin")
    OVER = 512 * 1024
    areas_st, areas_lin = trails("st"), trails("lin")
    union_st, union_lin = min(sum(areas_st), px_st), min(sum(areas_lin), px_lin)

    def lin_size(area_px: float, channels: int, compressed: bool) -> float:
        if not compressed:
            return channels * px_lin * 4 + 8192
        return area_px * channels * 4 * _ZIP_FLOAT + OVER

    def full_lin(bits: int = 32, n_px: int | None = None) -> float:
        z = (_ZIP_FULL if bits == 32 else _ZIP_16) if opts.compress_composites else 1.0
        return C * (px_lin if n_px is None else n_px) * 4 * bits / 32 * z + 8192

    sfmt = opts.stretched_format
    grey = 0.45 if C == 1 else 1.0

    def pic_full(n_px: int | None = None) -> float:
        z = 0.95 if sfmt == "tiff16" and opts.compress_composites else 1.0
        return (px_st if n_px is None else n_px) * _PIC_BPP[sfmt] * grey * z

    def pic_black(area_px: float) -> float:
        if sfmt == "tiff16" and not opts.compress_composites:
            return pic_full()
        bg = 0.01 if sfmt == "tiff16" else _PIC_BPP_BLACK[sfmt]
        return px_st * bg * grey + area_px * _PIC_BPP[sfmt] * grey

    items: list[tuple[str, float]] = []
    n_lin = 0

    def add(name: str, size: float, count: int = 1, linear: bool = False):
        nonlocal n_lin
        if count:
            items.append((name, size))
            n_lin += count if linear else 0

    n = len(fr)
    if L["clean"]:
        if opts.linear:
            add("Clean master (linear)", full_lin(), 1, True)
        if opts.stretched:
            add("Clean master (stretched)", pic_full())
    if opts.layers:
        if opts.linear:
            add(f"{n} meteor layer(s) (linear)", sum(lin_size(a, C, opts.compress_layers) for a in areas_lin), n, True)
        if opts.stretched:
            add(f"{n} meteor layer(s) (stretched)", sum(pic_black(a) for a in areas_st))
    if opts.meteors_composite:
        if opts.linear:
            add("Meteors combined (linear)", lin_size(union_lin, C, opts.compress_composites), 1, True)
        if opts.stretched:
            add("Meteors combined (stretched)", pic_black(union_st))
    if L["base_lin"]:
        add("Base + meteors (linear)", full_lin(32, area("base_lin")), 1, True)
    if L["base_st"]:
        add("Base + meteors (stretched)", pic_full(area("base_st")))
    nr = len(L["reg"])
    if L["reg_lin"]:
        add(f"{nr} lined-up sub(s) (linear, {opts.registered_bits}-bit)", nr * full_lin(opts.registered_bits), nr, True)
    if L["reg_st"]:
        add(f"{nr} lined-up sub(s) (stretched)", nr * pic_full())
    if opts.mask:
        add("Mask", lin_size(union_lin, 1, opts.compress_composites), 1, True)
    if opts.sheet:
        add("Meteor sheet", min(0.1e6 + 0.08e6 * sum(len(_accepted(f)) for f in fr), 40e6))
    if opts.csv or opts.recipe:
        add("CSV list / recipe", 0.02e6)
    if opts.linear_format in ("fits", "tiff") and n_lin:
        add("Notes files beside the linear files (.json)", 0.01e6 * n_lin)
    total = int(sum(b for _, b in items))
    free = free_bytes(out_dir)
    notes = list(L["notes"])
    if boxes:
        notes += _crop_notes(boxes, fr, L, opts, (ctx or {}).get("base_M"))
    if L["clean"] == "stack":
        ctx_flip = bool((ctx or {}).get("flip")) or None
        try:
            cached = own_master_path([x["path"] for x in L["subs"]], ctx_flip).exists()
        except OSError:
            cached = False
        if not cached:
            notes.append(f"The clean master is stacked from your {len(L['subs'])} subs first: this takes a while "
                         "(a few seconds per sub).")
    return {"bytes_estimate": total, "free_bytes": int(free), "ok": total <= free - SPACE_MARGIN,
            "warn": total > WARN_FRACTION * free, "margin_bytes": SPACE_MARGIN, "base_st": bool(L["base_st"]),
            "breakdown": [{"name": n, "bytes": int(b)} for n, b in items],
            "files": len(plan_outputs(frames, opts, out_dir, ctx)), "frames": len(fr), "notes": notes}


# --------------------------------------------------------------------------
# writers
# --------------------------------------------------------------------------
def _kw_with_count(kws: list[FITSKeyword], n: int, extra: dict[str, str] | None = None) -> list[FITSKeyword]:
    out = [k for k in kws if k.name not in ("METEORS", "CREATOR")]
    out.append(FITSKeyword("METEORS", str(n), "Meteor streaks in this file"))
    out.append(FITSKeyword("CREATOR", "'AMI Meteor Studio'", "Software that wrote this file"))
    return out


def _write_linear(path: Path, arr: np.ndarray, fmt: str, compress: bool, keywords: list[FITSKeyword],
                  info: dict, description: str, n_streaks: int, bits: int = 32, history: list[str] | None = None,
                  box: tuple | None = None, size: tuple | None = None, M=None):
    """Write a float32 (C,H,W) array. `info` holds layer/streaks/colour for metadata.  bits=16 stores
    0..1 as unsigned integers.  `history` replaces the FITS note meant for meteor layers.
    `box` (x, y, w, h): write only this part of `arr`, a picture of size `size` (H, W); the streaks are
    then given in the cropped picture's pixels (M: they are first moved onto a base picture)."""
    cropped = None
    if box is not None:
        cropped = {"x": box[0], "y": box[1], "w": box[2], "h": box[3], "full_width": size[1], "full_height": size[0]}
        arr = _view(arr, box)
        keywords = _no_wcs(keywords)
        info = {**info, "crop": cropped}
        if "streaks" in info:
            info["streaks"] = _moved_streaks(info["streaks"], box, M)
        if "keywords" in info:
            info["keywords"] = [k for k in info["keywords"] if not _WCS_RE.match(k[0].upper())]
        said = f"Cropped: x={box[0]} y={box[1]} {box[2]}x{box[3]} of {size[1]}x{size[0]} px."
        description = f"{description} {said} It only fits a picture cropped to the same box."
        if history:
            history = [*history, said]
    # the FITS and TIFF writers take a view of the box as it is; a copy here would be a second one in memory
    arr = np.asarray(arr, np.float32) if box is not None and fmt != "xisf" else np.ascontiguousarray(arr, np.float32)
    path.parent.mkdir(parents=True, exist_ok=True)
    kws = _kw_with_count(keywords, n_streaks)
    streaks_json = json.dumps(info.get("streaks", []))
    colour_json = json.dumps(info.get("colour", {}))
    if fmt == "xisf":
        data = np.rint(np.clip(arr, 0.0, 1.0) * np.float32(65535.0)).astype(np.uint16) if bits == 16 else arr
        img = XISFImage.from_array(data, keywords=kws)
        props = {"Meteor:Layer": description, "Meteor:Streaks": streaks_json,
                 "Meteor:Count": str(n_streaks), "Meteor:Colour": colour_json}
        if cropped:
            props["Meteor:Crop"] = json.dumps(cropped)
        XISFFile.blank([img]).save(path, images=[img], extra_properties=props,
                                   compression="zlib+sh" if compress else None)
        return
    if fmt == "fits":
        hist = history or [description, f"Colour mode: {info.get('colour', {}).get('mode', 'none')}",
                           "Linear data: add onto a registered master (PixelMath $T + layer). See the .meteors.json sidecar."]
        write_fits(path, arr, kws, hist, compress=compress, bitpix=16 if bits == 16 else -32)
    else:
        write_tiff(path, arr, bits, description + " See the .meteors.json sidecar.", compress=compress)
    side = path.with_name(path.name + ".meteors.json")
    tmp = side.with_name(side.name + ".tmp")
    tmp.write_text(json.dumps({"file": path.name, "layer": description, "count": n_streaks, **info}, indent=1))
    tmp.replace(side)


def _write_stretched(path: Path, arr: np.ndarray, fmt: str, quality: int, compress: bool,
                     description: str | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp" + path.suffix)   # keep the extension for Pillow
    if fmt == "jpeg":
        write_jpeg(tmp, arr, quality, description)
    elif fmt == "png16":
        write_png16(tmp, arr, description)
    else:
        write_tiff(tmp, arr, 16, description or "Stretched picture (arcsinh), not for further processing",
                   compress=compress)
    tmp.replace(path)


def _fsize(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


# --------------------------------------------------------------------------
# extras
# --------------------------------------------------------------------------
def _font(size: int = 13):
    from PIL import ImageFont
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _make_sheet(path: Path, thumbs: list[dict], cell: int = 360, cols: int = 4):
    from PIL import Image, ImageDraw
    n = len(thumbs)
    cols = max(1, min(cols, n))
    rows = -(-n // cols)
    lab, gap = 34, 6
    W = cols * cell + (cols + 1) * gap
    H = rows * (cell + lab) + (rows + 1) * gap + 28
    sheet = Image.new("RGB", (W, H), (12, 14, 18))
    d = ImageDraw.Draw(sheet)
    f, fs = _font(13), _font(11)
    d.text((gap + 2, 6), f"Meteor sheet: {n} meteor(s)", fill=(220, 224, 230), font=f)
    for i, t in enumerate(thumbs):
        r, c = divmod(i, cols)
        x, y = gap + c * (cell + gap), 28 + gap + r * (cell + lab + gap)
        sheet.paste(t["img"], (x, y))
        d.text((x + 3, y + cell + 3), f"{t['name']}  #{t['id']}", fill=(235, 238, 242), font=f)
        d.text((x + 3, y + cell + 19), t["time"] or "no DATE-OBS", fill=(140, 150, 165), font=fs)
    tmp = path.with_name(path.name + ".tmp.jpg")
    sheet.save(tmp, "JPEG", quality=90)
    tmp.replace(path)


def _thumb(base: np.ndarray, layer: np.ndarray, s: dict, black, stretch: float, cell: int, gains=None):
    """Stretched square crop of (base + layer) around one streak, resized to cell x cell."""
    from PIL import Image
    _, H, W = base.shape
    xs, ys = (s["x1"], s["x2"]), (s["y1"], s["y2"])
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    half = max(max(xs) - min(xs), max(ys) - min(ys)) / 2 + 60
    half = max(min(half, min(H, W) / 2), 90)
    x0, y0 = int(np.clip(cx - half, 0, W - 2 * half)), int(np.clip(cy - half, 0, H - 2 * half))
    x1, y1 = int(min(x0 + 2 * half, W)), int(min(y0 + 2 * half, H))
    crop = base[:, y0:y1, x0:x1] + layer[:, y0:y1, x0:x1]
    out = arcsinh_stretch(crop, black, stretch, gains=gains)
    if out.shape[0] == 1:
        out = np.repeat(out, 3, 0)
    img = Image.fromarray(np.rint(np.clip(out, 0, 1) * 255).astype(np.uint8).transpose(1, 2, 0), "RGB")
    return img.resize((cell, cell), Image.LANCZOS)


CSV_COLUMNS = ["frame", "time", "id", "x1", "y1", "x2", "y2", "length", "angle", "width", "snr", "line_snr",
               "coverage", "mean_signal", "flux", "r", "g", "b", "r_bal", "g_bal", "b_bal", "clipped_fraction", "colour_mode", "gain",
               "saturation", "smooth", "core_tint", "radiant_deg", "score", "flag", "note", "source"]


def _recipe(opts: ExportOptions, summary: dict, files: dict[str, str], stretch: dict) -> str:
    lext = LINEAR_EXT[opts.linear_format]
    comp = f"meteors_combined{lext}"
    L = [
        "PixelMath recipe: rebuild the base + meteors composite in PixInsight",
        "=" * 66,
        f"Created by AMI Meteor Studio, {time.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "Files (relative to this export folder)",
        f"  meteors only, linear : linear/{comp}" + ("" if opts.meteors_composite and opts.linear else "   (NOT written in this export)"),
        *([f"  clean master         : linear/clean_master{lext}   (your subs without the meteors)"]
          if "clean_master" in files else []),
        f"  base                 : {summary.get('base') or '(median reference of the set, not a file)'}",
        f"  combined mask        : linear/meteors_mask{lext}" + ("" if opts.mask else "   (NOT written in this export)"),
        f"  per-frame layers     : linear/<frame>_meteor{lext}" + ("" if opts.layers and opts.linear else "   (NOT written in this export)"),
        "",
        f"Layers combine with '{opts.combine}' over {summary.get('frames', 0)} frame(s), {summary.get('meteors', 0)} meteor(s).",
        f"Colour mode: {opts.colour_mode}" + ("  (per-meteor overrides are in the .meteors.json / Meteor:Streaks data)"
                                               if opts.colour_mode != 'none' else ""),
        "",
        *([f"NOTE: the Substitute Background was lined up to the frames by its stars ({summary['align_note']}).",
           "Base + meteors in this export is in the picture's own geometry; the recipe below applies to frame geometry.", ""]
          if summary.get("align_note") else []),
        *([f"NOTE: the linear files in this export are CROPPED to {summary['cropped']}. They do not fit a full-size",
           "master: crop your master to the same box first (PixInsight: DynamicCrop or Crop), or export again",
           "with 'Crop the linear files too' off.", ""] if summary.get("cropped") else []),
        "1. Base + meteors (linear)",
        "   Open the base image and meteors_combined (same registration and size), then run PixelMath on the base",
        "   with 'Create new image' ticked, Rescale OFF, Truncate OFF (or Rescale result off and truncation to",
        "   0..1 off if the sum goes above 1):",
        "",
        "       $T + meteors_combined",
        "",
        "   (the view id is the file name without its extension; rename it if PixInsight changed it)",
        "   The meteor layers are zero everywhere except inside the trails, so this changes nothing else.",
        "",
        "2. Only inside the meteors (use on a processed or different master)",
        "   Option A: activate linear/meteors_mask as the mask of your master, then apply the same expression",
        "       $T + meteors_combined",
        "   Option B: blend a second version of the image into the trails only:",
        "       $T*(1 - meteors_mask) + other_version*meteors_mask",
        "   The mask is greyscale 0..1: 1 at the trail, a soft edge, 0 elsewhere.",
        "   Add linear meteors only to LINEAR data. If your master is already stretched, stretch the sum, not the layer.",
        "",
        *(["   Clean master: linear/clean_master" + lext + " is the sky without any meteor. To rebuild the picture from it,",
           "   open it with meteors_combined and use the same expression: $T + meteors_combined", ""]
          if "clean_master" in files else []),
        "3. Reproduce the stretched pictures (stretched/*)",
        "   One arcsinh stretch was used for every stretched file in this export:",
        f"       black point per channel : {', '.join(f'{b:.6g}' for b in stretch['black'])}",
        f"       stretch factor          : {stretch['stretch']:.6g}   ({stretch.get('source', 'auto')})",
        (f"       white balance gains     : {', '.join(f'{g:.5f}' for g in stretch['gains'])}   "
         f"(neutral background / white stars, from {stretch.get('neutral_source', 'the base')})"
         if stretch.get("gains") else "       white balance gains     : none (neutral balance off)"),
        "   Formula applied to the linear (base + meteors), pixel by pixel:",
        "       x = max(v - black, 0) * gain / (1 - mean(black));  L = mean over channels of x",
        "       (gain = 1 when no white balance gains are listed above; the meteors-only picture has black 0)",
        "       out = x * asinh(stretch * L) / (asinh(stretch) * L);  then divide the pixel by max(its largest channel, 1)",
        "   This matches PixInsight ArcsinhStretch (Stretch Factor = the value above, black point = the values above",
        "   as a clipped black) closely, not bit for bit.",
        "",
    ]
    if summary.get("finish"):
        L += ["4. Finishing touches (only stretched/base_plus_meteors, applied after step 3, before any crop)",
              f"       {finish_mod.describe(summary['finish'])}",
              "   The curve works on brightness (hue kept); saturation is held back in the dark sky.",
              ""]
    if files:
        L.append("Files written")
        L += [f"  {k}: {v}" for k, v in files.items()]
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------
# main entry
# --------------------------------------------------------------------------
def _is_cancelled(cancel) -> bool:
    if cancel is None:
        return False
    return bool(cancel.is_set() if hasattr(cancel, "is_set") else cancel())


def _levels(arr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(sky, bright-star level) per channel, over the pixels that have data."""
    s = arr[:, ::4, ::4]
    v = s[:, (s > 0).any(0)]
    if not v.size:
        return np.zeros(arr.shape[0], np.float32), np.ones(arr.shape[0], np.float32)
    lo, hi = np.percentile(v, (50, 99.5), axis=1)
    return lo.astype(np.float32), hi.astype(np.float32)


def _to_levels(arr: np.ndarray, own: tuple, want: tuple) -> np.ndarray:
    """`arr` (levels `own`) brought to the brightness of another picture (levels `want`), so one
    black point and stretch suit both. Pixels without data stay 0."""
    gain = (want[1] - want[0]) / np.maximum(own[1] - own[0], 1e-9)
    gain = np.clip(gain, 0.05, 20.0).astype(np.float32)[:, None, None]
    out = (arr - own[0][:, None, None]) * gain + want[0][:, None, None]
    out[:, ~(arr > 0).any(0)] = 0
    return np.clip(out, 0.0, 1.0, out=out)


def _open_sub(path, flip: bool = False) -> tuple:
    """(image, pixels) of a sub.  The image is parted from its document: the two refer to each other, so
    the pixels of every sub read would otherwise stay in memory until a garbage collection."""
    doc = open_image(path, True if flip else None)
    im = doc.images[0]
    data = im.normalized()
    doc.images.clear()
    return im, data


def _frame_time(frame: dict, kws: list[FITSKeyword]) -> str:
    if frame.get("time"):
        return str(frame["time"])
    for k in kws:
        if k.name.upper() in ("DATE-OBS", "DATE_OBS"):
            return str(k.value).strip().strip("'").strip()
    return ""


def meteor_sub_layer(data: np.ndarray, reference_f: np.ndarray, m: dict | None, streaks: list[dict],
                     opts: "ExportOptions", colour_ref: np.ndarray | None, colour_on: bool,
                     calib: list | None = None) -> tuple:
    """One sub's meteor layer as the export writes it: sub minus (fitted) reference inside the trails, then the
    colour settings.  m: the scan's master fit of this sub.  Returns (layer, colour info, gains log entry).
    calib: a list that keeps this sub's colour calibration between calls (it depends only on the pixels)."""
    C, H, W = data.shape
    lines = [_line(s) for s in streaks]
    ref_f = reference_f
    if m and m.get("scale") and len(m["scale"]) == C:
        a = np.asarray(m["scale"], np.float32)[:, None, None]
        b = np.asarray(m.get("offset") or [0.0] * C, np.float32)[:, None, None]
        ref_f = np.where(reference_f != 0, a * reference_f + b, 0).astype(np.float32)
    layer = meteor_layer(data, ref_f, lines, opts.pad, opts.extend, opts.feather)
    ref_f = None
    gains = log = None
    cmeta: dict[str, Any] = {"mode": opts.colour_mode}
    need_cal = colour_on and any((s.get("colour_mode") or opts.colour_mode) != "none" for s in streaks)
    if need_cal:
        try:
            if calib:
                g = calib[0]
            else:
                g = colour_gains(data, colour_ref)
                if calib is not None:
                    calib.append(g)
        except Exception as e:
            g = None
            log = f"failed: {type(e).__name__}: {e}"
        if g is None:
            log = log or "not enough stars to calibrate: colour calibration skipped"
        else:
            gains = g["gains"]
            cmeta.update(gains=[round(x, 5) for x in gains], stars=g["stars"], rms=round(g["rms"], 5))
            log = cmeta["gains"]
        layer = apply_adjustments(layer, streaks, frame=data, gains=gains, global_mode=opts.colour_mode,
                                  pad=opts.pad, extend=opts.extend, feather=opts.feather)
    return layer, cmeta, log


def shared_stretch(sb: np.ndarray, opts: "ExportOptions", C: int) -> dict:
    """The one stretch of an export, judged on `sb` (the base picture or the reference)."""
    neu = neutralize_params(sb) if opts.neutral else None
    auto = auto_stretch_params(sb, neutral=neu)
    black = opts.black
    if black is None:
        black = auto["black"]
    elif np.isscalar(black):
        black = [float(black)] * C
    black = [float(b) for b in black]
    if len(black) == 1 and C > 1:
        black = black * C
    s = float(opts.stretch) if opts.stretch else auto["stretch"]
    return {"black": black, "stretch": s, "neutral": bool(neu),
            "gains": neu["gains"] if neu else None,
            "neutral_source": f"{neu['stars']} stars" if neu and neu["source"] == "stars" else "the sky only",
            "sky": neu["sky"] if neu else None}


def screen_blend(st: np.ndarray, pic: np.ndarray) -> np.ndarray:
    """1 - (1 - st) * (1 - pic), worked out in `st`; `pic` is inverted in place."""
    np.subtract(1.0, st, out=st)
    np.subtract(1.0, pic, out=pic)
    st *= pic
    np.subtract(1.0, st, out=st)
    return st


def run_export(frames: list[dict], reference: np.ndarray | tuple | None, out_dir: str | Path,
               options: Any, session=None, progress: Callable[[float, str], None] | None = None,
               cancel=None, fits: dict | None = None, ref_for: Callable[[dict], np.ndarray] | None = None,
               stretch_ref: Callable[[], np.ndarray] | None = None, shape: tuple | None = None,
               ref_id=None, ref_label: str = "", ctx: dict | None = None, flip: bool = False,
               sink: Callable[[np.ndarray], None] | None = None) -> dict:
    """Write the selected outputs. frames = [{path, name, streaks, time}]; only accepted streaks
    are exported.  `reference` is the (C,H,W) array used for differencing (median or master);
    a tuple (array, info) is accepted too.  `fits` ({frame name: scan 'match' dict}) is for a
    master reference: each frame is differenced against a_c * master_c + b_c with the
    per-channel scale/offset the scan fitted.  Rolling median: `reference` is None and `ref_for(frame)`
    gives each frame's own reference (built one at a time), `stretch_ref()` the array the shared stretch
    is judged on when there is no base file, `shape` the (C, H, W) of the frames.  A base picture of any
    size / crop / rotation of the same sky is lined up to the frames by its stars (align.py; `ref_id` is a
    hashable identity of the reference, used to cache the match).  ref_label names the reference in the
    descriptions when it is not a median (our own stacked master).  `ctx` (see _layout) says what is
    known about the whole set: needed for a clean master and lined-up subs.  `flip`: the scan read
    FITS/TIFF subs flipped vertically.  Returns the summary dict.

    `sink`: write nothing at all; hand the finished stretched Base + meteors (C, H, W), before the
    crop, to sink() instead ("Create Composite").  Of the options only those that change that picture
    count."""
    t0 = time.time()
    opts = ExportOptions.from_dict(options)
    if sink is not None:
        opts = dataclasses.replace(opts, base_composite=True, stretched=True, base_stretched_copy=True,
                                   linear=False, crop=None, layers=False, meteors_composite=False,
                                   clean_master=False, registered_subs=False, registered_all=False,
                                   mask=False, recipe=False, sheet=False, csv=False)
    if isinstance(reference, tuple):
        reference = reference[0]
    if ref_for is not None:
        if shape is None or len(shape) != 3:
            raise ExportError("No reference: scan the subs folder first (Batch tab)")
        shape = tuple(shape)
    elif reference is None or np.ndim(reference) != 3:
        raise ExportError("No reference: scan the subs folder first (Batch tab)")
    else:
        shape = tuple(reference.shape)
    out_dir = Path(out_dir).expanduser()
    if sink is None and not out_dir.is_absolute():
        raise ExportError(f"Give the output folder as a full path, e.g. {paths.EXAMPLE_ABS_DIR}")
    frames = [f for f in frames if _accepted(f)]
    if not frames:
        raise ExportError("No accepted streaks to export")
    pictures = (opts.layers or opts.meteors_composite or opts.base_composite or opts.clean_master
                or opts.registered_subs or opts.registered_all)
    if not (pictures or opts.mask or opts.sheet or opts.csv or opts.recipe):
        raise ExportError("Nothing selected to export")
    if pictures and not (opts.linear or opts.stretched):
        raise ExportError("Choose linear, stretched or both under 'Write as'")
    C, H, W = shape
    if ref_for is not None:
        ctx = dict(ctx or {})
        if "unlined_reason" not in ctx and not ctx.get("subs"):
            ctx["unlined_reason"] = ROLLING_REASON

    # --- protect sources, honour overwrite -------------------------------------------------
    lay = _layout(frames, opts, ctx)
    sources = {Path(f["path"]).resolve() for f in frames + lay["subs"]}
    base_path = Path(opts.base_path).expanduser() if opts.base_path else None
    if base_path is not None:
        if not base_path.is_file():
            raise ExportError(f"Base image not found: {base_path}")
        sources.add(base_path.resolve())
    plan = [] if sink is not None else plan_outputs(frames, opts, out_dir, ctx)
    if not plan and sink is None:
        raise ExportError("Nothing would be written. " + " ".join(lay["notes"] or
                          ["Choose linear, stretched or both under 'Write as'."]))
    for kind, p in plan:
        if p.resolve() in sources:
            raise ExportError(f"Refusing to write over a source file: {p}", "source")
    clash = [p for _, p in plan if p.exists()]
    if clash and not opts.overwrite:
        names = ", ".join(p.name for p in clash[:4]) + (f" and {len(clash) - 4} more" if len(clash) > 4 else "")
        raise ExportError(f"{names} already exists in {out_dir} (tick 'Replace existing')", "exists")
    if opts.check_space and sink is None:
        est = estimate_export(frames, opts, out_dir, (C, H, W), ctx)
        if not est["ok"]:
            raise ExportError(
                f"Not enough free space: about {est['bytes_estimate'] / 1e9:.2f} GB needed, "
                f"{est['free_bytes'] / 1e9:.2f} GB free (keeping a {SPACE_MARGIN / 1e9:.0f} GB margin)", "space")
    if sink is None:
        out_dir.mkdir(parents=True, exist_ok=True)

    def prog(f: float, msg: str):
        if progress:
            progress(min(max(f, 0.0), 1.0), msg)

    # --- base, stretch ------------------------------------------------------------------------
    base_arr = reference            # rolling median without a base file: None, each frame uses its own reference
    base_kws: list[FITSKeyword] | None = None
    pic: np.ndarray | None = None   # a base picture that keeps its own geometry (warped or stretched)
    al: align_mod.AlignResult | None = None
    notes: list[str] = list(lay["notes"])
    own_geom = False    # the base is such a picture; it is let go after the matching and read again at the end

    def read_pic():
        p = read_base_picture(base_path, opts.base_image)[0]
        return p if p.shape[0] == C else np.repeat(p, C, 0)     # a grey picture: the same grey in every channel

    if base_path is not None:
        prog(0.0, f"Reading base {base_path.name}")
        try:
            pic, bmeta = read_base_picture(base_path, opts.base_image)
        except Exception as e:
            raise ExportError(f"Cannot read the substitute background {base_path.name}: {type(e).__name__}: {e}")
        base_kws = list(bmeta.get("keywords") or [])
        if pic.shape[0] not in (1, C):
            raise ExportError(f"The substitute background has {pic.shape[0]} channel(s) but your frames have {C}")
        prog(0.01, "Matching stars")
        try:
            akey = (str(base_path.resolve()), base_path.stat().st_mtime, opts.base_image, ref_id) if ref_id is not None else None
        except OSError:
            akey = None
        ref_img = reference if reference is not None else stretch_ref()
        al = align_mod.align_to_base(ref_img, pic, bmeta, akey)
        ref_img = None
        if not al.ok:
            if opts.base_composite:
                raise ExportError(align_mod.FAIL_TEXT, "align")
            notes.append("The substitute background could not be lined up with the frames, so the stretch is judged on "
                         "the frames' reference instead. " + align_mod.FAIL_TEXT)
            pic, al, base_kws = None, None, None
        else:
            if pic.shape[0] != C:                          # a grey picture: the same grey in every channel
                pic = np.repeat(pic, C, 0)
            if al.stretched or not al.aligned:
                base_arr, base_kws = reference, None       # stretch and colour are judged on the frames' reference
            else:
                base_arr, pic = pic, None                  # same geometry, linear: exactly as before
        if al is None:
            base_arr = reference
    elif ref_for is not None and opts.base_composite:
        raise ExportError("Base + meteors in a rolling median scan needs a substitute background (your master, or a chosen sub)")
    if pic is not None:
        own_geom, pic = True, None
    gc.collect()        # an XISF / TIFF base read above is only freed by this
    if own_geom and al.stretched:
        if not opts.stretched and opts.base_composite:
            raise ExportError("This substitute background is a stretched picture, so Base + meteors can only be written stretched: tick Stretched.")
        if opts.base_composite and opts.linear:
            notes.append("The substitute background is a stretched picture: base_plus_meteors was written as a stretched picture only "
                         "(the meteors are screen-blended onto it); no linear base_plus_meteors.")
    base_label = str(base_path) if base_path is not None else ""
    need_stretch = (opts.stretched and (opts.meteors_composite or opts.base_composite or opts.layers
                                        or lay["clean"] or lay["reg"])) or opts.sheet or opts.recipe
    stretch: dict = {}
    if need_stretch:
        sb = base_arr if base_arr is not None else stretch_ref()
        stretch = shared_stretch(sb, opts, C)
        del sb
        stretch["source"] = "user" if (opts.black is not None or opts.stretch) else \
            "auto from " + ("the base image" if base_arr is not reference else "the reference")
    colour_on = opts.colour_mode != "none" or any(s.get("colour_mode") not in (None, "", "none")
                                                  for f in frames for s in _accepted(f))
    colour_ref = base_arr

    # --- crop: applied only as each file is written, everything is worked out on the full picture ----
    warped = al is not None and not al.aligned        # a base picture with its own size or framing
    boxes = _crop_boxes(opts, (H, W), tuple(al.base_shape[-2:]) if warped else None) if opts.crop else None
    box_pic = boxes and boxes["st"]               # stretched pictures
    box_lin = boxes and boxes["base_lin"]
    box_st = boxes and boxes["base_st"]
    if boxes:
        notes += _crop_notes(boxes, frames, lay, opts, al.M() if warped else None)
    cut = {"box": boxes and boxes["lin"], "size": (H, W)}       # linear files

    # --- loop ---------------------------------------------------------------------------------
    files: list[dict] = []
    skipped: list[dict] = []
    gains_log: dict[str, Any] = {}
    all_streaks: list[dict] = []
    colour_all: list[dict] = []
    rows: list[dict] = []
    thumbs: list[dict] = []
    combo = mask_all = None
    finished: dict | None = None            # the finishing touches, once they are on a written picture
    template_kws: list[FITSKeyword] | None = None
    n_ok = 0
    lext, sext = LINEAR_EXT[opts.linear_format], STRETCH_EXT[opts.stretched_format]
    by_name = {Path(f["path"]).name for f in frames}
    reg_names = {Path(f["path"]).name for f in lay["reg"]}
    rest = [f for f in lay["reg"] if Path(f["path"]).name not in by_name]      # lined-up subs without meteors
    n = len(frames)
    n_all = n + len(rest)
    cancelled = False

    def note(kind: str, p: Path):
        files.append({"kind": kind, "path": str(p), "bytes": _fsize(p)})
        side = p.with_name(p.name + ".meteors.json")
        if side.exists():
            files.append({"kind": kind + "_json", "path": str(side), "bytes": _fsize(side)})

    def check_cancel():
        if _is_cancelled(cancel):
            raise ExportCancelled

    def stretched_file(kind: str, p: Path, arr: np.ndarray, black):
        # stretched in full, then cut: blocks of the same size as without a crop, so no extra memory
        st = _view(arcsinh_stretch(arr, black, stretch["stretch"], gains=stretch.get("gains")), box_pic)
        _write_stretched(p, st, opts.stretched_format, opts.jpeg_quality, opts.compress_composites)
        note(kind, p)

    # Stacked and lined-up pictures have the subs' brightness.  A master or base of the user's can be on
    # another scale: the stretch judged on it would leave them black or washed out, so match them to it.
    judged = base_arr if stretch and (base_arr is not reference or (ctx or {}).get("user_master")) else None
    want = _levels(judged) if judged is not None else None
    own_levels: list = []

    def sub_picture(kind: str, p: Path, arr: np.ndarray):
        """The shared stretch of a clean master or lined-up sub."""
        if want is not None:
            if not own_levels:       # one match for the whole set: subs keep their differences
                own_levels.append(_levels(arr))
            arr = _to_levels(arr, own_levels[0], want)
        stretched_file(kind, p, arr, stretch["black"])

    def write_registered(name: str, data: np.ndarray, kws: list, streaks: list, tstr: str):
        stem = Path(name).stem
        if lay["reg_lin"]:
            p = out_dir / "linear" / "registered" / (stem + "_registered" + lext)
            done = "Lined up by its stars by AMI Meteor Studio"
            desc = f"{name}: the full sub, background kept. {done}."
            keep = [*kws, FITSKeyword("HISTORY", "", done)]
            _write_linear(p, data, opts.linear_format, opts.compress_composites, keep,
                          {"frame": name, "time": tstr, "streaks": streaks,
                           "keywords": [[k.name, str(k.value), k.comment or ""] for k in kws]},
                          desc, len(streaks), bits=opts.registered_bits, history=[desc], **cut)
            note("registered", p)
        if lay["reg_st"]:
            p = out_dir / "stretched" / "registered" / (stem + "_registered" + sext)
            sub_picture("registered_stretched", p, data)

    def clean_master(lo: float, hi: float):
        subs = [Path(x["path"]) for x in lay["subs"]]
        kws: list = []
        try:
            kws = list(open_image(subs[0]).images[0].keywords)
        except Exception:
            pass
        if lay["clean"] == "reference":
            clean = np.asarray(reference, np.float32)
        else:
            def cb(f, m):
                check_cancel()
                prog(lo + (hi - lo) * f, "Clean master: " + m.replace("Making our master: ", ""))
            try:
                clean = own_master(subs, cb, flip=bool((ctx or {}).get("flip")) or None)
            except ExportCancelled:
                raise
            except (ValueError, OSError) as e:
                notes.append(f"Clean master not written: {e}")
                return
        check_cancel()
        prog(hi, "Writing the clean master")
        desc = f"The sky without meteors: {len(subs)} subs stacked, meteors, planes and satellites left out."
        if opts.linear:
            p = out_dir / "linear" / ("clean_master" + lext)
            _write_linear(p, clean, opts.linear_format, opts.compress_composites, kws,
                          {"subs": len(subs)}, desc, 0, history=[desc], **cut)
            note("clean_master", p)
        if opts.stretched:
            sub_picture("clean_master_stretched", out_dir / "stretched" / ("clean_master" + sext), clean)

    try:
        lo = 0.02
        if lay["clean"]:                 # first: stacking needs the most memory, before the composites exist
            prog(0.02, "Clean master")
            hi = 0.3 if lay["clean"] == "stack" else 0.05
            clean_master(0.02, hi)
            lo = hi + 0.01
        combo = np.zeros(shape, np.float32) if (opts.meteors_composite or opts.base_composite) else None
        mask_all = np.zeros((H, W), np.float32) if opts.mask else None
        for i, fr in enumerate(frames):
            if _is_cancelled(cancel):
                raise ExportCancelled
            name = Path(fr["path"]).name
            prog(lo + (0.85 - lo) * i / n_all, f"Frame {i + 1}/{n_all}: {name}")
            streaks = _accepted(fr)
            try:
                im, data = _open_sub(fr["path"], flip)
            except Exception as e:
                skipped.append({"frame": name, "reason": f"cannot read: {type(e).__name__}: {e}"})
                continue
            if tuple(data.shape) != shape:
                skipped.append({"frame": name, "reason": f"size {tuple(data.shape)} does not match the reference {shape}"})
                continue
            reference_f = reference
            if ref_for is not None:
                try:
                    reference_f = ref_for(fr)
                except Exception as e:
                    skipped.append({"frame": name, "reason": f"no reference: {getattr(e, 'detail', e)}"})
                    continue
            colour_ref = base_arr if base_arr is not None else reference_f
            kws = list(im.keywords)
            if name in reg_names:           # from the pixels just read: each sub is read and lined up once
                write_registered(name, data, kws, streaks, _frame_time(fr, kws))
            template_kws = template_kws or kws
            lines = [_line(s) for s in streaks]
            m = (fits or {}).get(name) or (fits or {}).get(str(fr["path"]))
            layer, cmeta, log = meteor_sub_layer(data, reference_f, m, streaks, opts, colour_ref, colour_on)
            if log is not None:
                gains_log[name] = log
            settings = [{"id": s.get("id"), **describe_settings(s, opts.colour_mode)} for s in streaks]
            cmeta["streaks"] = settings
            colour_all += [{"frame": name, **x} for x in settings]
            tstr = _frame_time(fr, kws)
            # combos
            if combo is not None:
                if opts.combine == "sum":
                    combo += layer
                else:
                    np.maximum(combo, layer, out=combo)
            if mask_all is not None:
                np.maximum(mask_all, soft_mask((H, W), lines, opts.pad, opts.extend, opts.feather), out=mask_all)
            # per-streak records
            for s in streaks:
                meas = measure_colour(layer, s, data) if layer.any() else {"rgb": None, "flux": 0.0, "clipped_fraction": 0.0}
                rgb = meas["rgb"] or [None] * 3
                row = {"frame": name, "time": tstr, **{k: s.get(k) for k in CSV_COLUMNS if k in s},
                       "flux": round(meas["flux"], 6), "clipped_fraction": round(meas["clipped_fraction"], 4)}
                for ch, v in zip("rgb", rgb if len(rgb) == 3 else [None] * 3):
                    row[ch] = None if v is None else round(v, 4)
                bal = stretch.get("gains") if stretch else None
                if bal and meas["rgb"] and len(bal) == 3:
                    bv = np.asarray(meas["rgb"]) * np.asarray(bal)
                    bv = bv / bv.sum() if bv.sum() > 0 else bv
                    for ch, v in zip("rgb", bv):
                        row[ch + "_bal"] = round(float(v), 4)
                row["colour_mode"] = s.get("colour_mode") or opts.colour_mode
                rows.append(row)
                if opts.sheet:
                    thumbs.append({"img": _thumb(base_arr if base_arr is not None else reference_f, layer, s, stretch["black"], stretch["stretch"], 360, stretch.get("gains")),
                                   "name": name, "time": tstr, "id": s.get("id", "?")})
            all_streaks += [{**s, "frame": name} for s in streaks]
            n_ok += 1
            data = im = reference_f = colour_ref = None        # done with the sub: free it before writing
            if opts.layers and opts.linear:
                p = out_dir / "linear" / (_stem(fr) + "_meteor" + lext)
                desc = (f"{name} minus the reference ({ref_label or ('master' if base_path else 'median of its neighbours' if ref_for is not None else 'per-pixel median')}), inside the accepted "
                        f"trails only (zero elsewhere). Add onto a registered linear master (PixelMath $T + layer).")
                _write_linear(p, layer, opts.linear_format, opts.compress_layers, kws,
                              {"frame": name, "time": tstr, "streaks": streaks, "colour": cmeta,
                               "pad": opts.pad, "extend": opts.extend, "feather": opts.feather},
                              desc, len(streaks), **cut)
                note("layer", p)
            if opts.layers and opts.stretched:       # as meteors_combined: black 0
                stretched_file("layer_stretched", out_dir / "stretched" / (_stem(fr) + "_meteor" + sext), layer, 0.0)
            layer = None
        for j, fr in enumerate(rest):
            check_cancel()
            name = Path(fr["path"]).name
            prog(lo + (0.85 - lo) * (n + j) / n_all, f"Frame {n + j + 1}/{n_all}: {name}")
            try:
                im, data = _open_sub(fr["path"], flip)
            except Exception as e:
                skipped.append({"frame": name, "reason": f"cannot read: {type(e).__name__}: {e}"})
                continue
            if tuple(data.shape) != shape:
                skipped.append({"frame": name, "reason": f"size {tuple(data.shape)} does not match the reference {shape}"})
                continue
            kws = list(im.keywords)
            write_registered(name, data, kws, [], _frame_time(fr, kws))
            del data, im
        if n_ok == 0:
            raise ExportError("No frame could be exported: " + "; ".join(f"{s['frame']}: {s['reason']}" for s in skipped[:3]))

        # --- composites ---------------------------------------------------------------------------
        tpl = template_kws or []
        info = {"streaks": all_streaks, "colour": {"mode": opts.colour_mode, "streaks": colour_all},
                "combine": opts.combine, "frames": n_ok, "base": base_label}
        lc = opts.compress_composites
        if opts.meteors_composite and combo is not None:
            if opts.linear:
                prog(0.87, "Writing meteors composite")
                p = out_dir / "linear" / ("meteors_combined" + lext)
                _write_linear(p, combo, opts.linear_format, lc, tpl, info,
                              f"{opts.combine} of the meteor-only layers of {n_ok} frames. Add onto a registered linear "
                              f"master (PixelMath $T + layer).", len(all_streaks), **cut)
                note("meteors_combined", p)
            if opts.stretched:
                prog(0.89, "Stretching meteors composite")
                if _is_cancelled(cancel):
                    raise ExportCancelled
                # meteors have no sky: black 0, same stretch strength as everything else
                st = _view(arcsinh_stretch(combo, 0.0, stretch["stretch"], gains=stretch.get("gains")), box_pic)
                p = out_dir / "stretched" / ("meteors_combined" + STRETCH_EXT[opts.stretched_format])
                _write_stretched(p, st, opts.stretched_format, opts.jpeg_quality, lc)
                note("meteors_combined_stretched", p)
                del st
        if opts.base_composite and combo is not None:
            if _is_cancelled(cancel):
                raise ExportCancelled
            prog(0.91, "Adding meteors onto the base")
            dpath = f"Base ({base_path.name if base_path else ref_label or 'median reference'}) plus the {opts.combine} of {n_ok} meteor layers"
            st = None
            if not own_geom:
                total = base_arr + combo
                combo = None
                if opts.linear:
                    p = out_dir / "linear" / ("base_plus_meteors" + lext)
                    _write_linear(p, total, opts.linear_format, lc, base_kws or tpl, info, dpath + " (linear).", len(all_streaks),
                                  box=box_lin, size=(H, W))
                    note("base_plus_meteors", p)
            else:
                # the base keeps its own geometry: warp the meteors into it
                pic = read_pic()
                if al.aligned:
                    total, combo = combo, None
                else:
                    prog(0.92, "Lining the meteors up with the Substitute Background")
                    total = align_mod.warp_to_base(combo, al.M(), tuple(pic.shape[-2:]), channels=C)
                    combo = None
                if al.stretched:       # stretch the meteors on their own, then screen-blend onto the picture
                    prog(0.93, "Blending the meteors onto the Substitute Background")
                    st = arcsinh_stretch(total, 0.0, stretch["stretch"], gains=stretch.get("gains"))
                    del total
                    total = screen_blend(st, pic)
                    st = total
                else:
                    total += pic
                    if opts.linear:
                        p = out_dir / "linear" / ("base_plus_meteors" + lext)
                        _write_linear(p, total, opts.linear_format, lc, tpl, info,
                                      dpath + f" (linear), in the Substitute Background's own size and framing. ALIGN: {al.summary()}",
                                      len(all_streaks), box=box_lin, size=total.shape[-2:],
                                      M=None if al.aligned else al.M())
                        note("base_plus_meteors", p)
                pic = None
            if lay["base_st"]:
                prog(0.94, "Stretching base + meteors")
                if st is None:
                    st = arcsinh_stretch(total, stretch["black"], stretch["stretch"], gains=stretch.get("gains"))
                if opts.finish:    # on the whole picture, in place, so a crop does not change the look
                    finish_mod.apply(st, opts.finish)
                    finished = opts.finish
                st = _view(st, box_st)
                total = None
                if sink is not None:
                    sink(st)
                else:
                    p = out_dir / "stretched" / ("base_plus_meteors" + STRETCH_EXT[opts.stretched_format])
                    _write_stretched(p, st, opts.stretched_format, opts.jpeg_quality, lc)
                    note("base_plus_meteors_stretched", p)
            del st, total
        if mask_all is not None:
            prog(0.96, "Writing combined mask")
            p = out_dir / "linear" / ("meteors_mask" + lext)
            _write_linear(p, mask_all[None], opts.linear_format, lc, tpl, info,
                          "Combined soft mask of all exported meteors (1 = trail, 0 = sky).", len(all_streaks), **cut)
            note("mask", p)
        del combo, mask_all

        # --- extras -------------------------------------------------------------------------------
        ex = out_dir / "extras"
        if opts.csv or opts.sheet or opts.recipe:
            ex.mkdir(parents=True, exist_ok=True)
        if opts.csv:
            p = ex / "meteors.csv"
            tmp = p.with_name(p.name + ".tmp")
            with open(tmp, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, CSV_COLUMNS, extrasaction="ignore")
                w.writeheader()
                for r in rows:
                    w.writerow({k: ("" if v is None else v) for k, v in r.items()})
            tmp.replace(p)
            note("csv", p)
        if opts.sheet and thumbs:
            p = ex / "meteor_sheet.jpg"
            _make_sheet(p, thumbs)
            note("sheet", p)
        summary_partial = {"frames": n_ok, "meteors": len(all_streaks), "base": base_label or (f"({ref_label}, not a file)" if ref_label else ""),
                           "align_note": (al.summary() if al is not None and (al.stretched or not al.aligned) else "")}
        if finished:
            summary_partial["finish"] = finished
        boxed = cut["box"] or (box_lin if lay["base_lin"] else None)
        if boxed and (opts.linear or opts.mask):
            summary_partial["cropped"] = f"x={boxed[0]} y={boxed[1]}, {boxed[2]} x {boxed[3]} px"
        if opts.recipe:
            p = ex / "pixelmath_recipe.txt"
            written = {f["kind"]: Path(f["path"]).name for f in files if not f["kind"].endswith("_json")
                       and not f["kind"].startswith(("layer", "registered"))}
            p.write_text(_recipe(opts, summary_partial, written, stretch or {"black": [0.0], "stretch": 0.0}), encoding="utf-8")
            note("recipe", p)
    except ExportCancelled:
        cancelled = True

    total_bytes = sum(f["bytes"] for f in files)
    summary = {"out_dir": str(out_dir), "files": files, "n_files": len(files), "bytes": total_bytes,
               "seconds": round(time.time() - t0, 1), "skipped": skipped, "cancelled": cancelled,
               "frames": n_ok, "meteors": len(all_streaks), "stretch": stretch or None,
               "colour": {"mode": opts.colour_mode, "gains": gains_log},
               "neutral": ({"gains": stretch["gains"], "black": stretch["black"], "sky": stretch.get("sky"),
                            "source": stretch.get("neutral_source")} if stretch.get("gains") else None),
               "fitted_reference": bool(fits),
               "formats": {"linear": opts.linear_format, "stretched": opts.stretched_format},
               "outputs": [k for k, on in (("layers", opts.layers), ("meteors_composite", opts.meteors_composite),
                                           ("base_composite", opts.base_composite), ("mask", opts.mask),
                                           ("clean_master", opts.clean_master), ("registered_subs", opts.registered_subs),
                                           ("registered_all", opts.registered_all),
                                           ("sheet", opts.sheet), ("csv", opts.csv), ("recipe", opts.recipe)) if on],
               "base": base_label, "options": opts.to_dict(),
               "align": ({"ok": al.ok, "aligned": al.aligned, "inliers": al.inliers, "rms": round(al.rms, 3),
                          "scale": round(al.scale, 4), "rotation": round(al.rotation, 3), "flipped": al.flipped,
                          "affine": al.affine, "stretched": al.stretched, "sky": round(al.sky, 4),
                          "summary": al.summary()} if al is not None else None),
               "finish": finished, "notes": notes}
    if session is not None:
        try:
            session.log_export({"kind": "export", "out_dir": str(out_dir), "outputs": summary["outputs"],
                                "formats": summary["formats"], "colour_mode": opts.colour_mode,
                                "stretch": summary["stretch"], "neutral": summary["neutral"],
                                "fitted_reference": bool(fits), "combine": opts.combine, "base": base_label,
                                "files": [f["path"] for f in files], "bytes": total_bytes,
                                "frames": n_ok, "meteors": len(all_streaks), "cancelled": cancelled,
                                "pad": opts.pad, "extend": opts.extend, "feather": opts.feather,
                                **({"finish": finished} if finished else {})})
        except Exception as e:  # the export itself succeeded
            summary["log_error"] = str(e)
    prog(1.0, "Cancelled" if cancelled else "Done")
    return summary
