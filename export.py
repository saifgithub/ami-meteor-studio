"""Export pipeline: meteor layers, composites, stretched pictures and extras.

    run_export(frames, reference, out_dir, options, session=None, progress=None, cancel=None) -> summary
    estimate_export(frames, options, out_dir=None, shape=None) -> {bytes_estimate, free_bytes, ok, ...}

Folder layout under `out_dir`:

    linear/     <frame>_meteor.<ext> per-frame layers, meteors_combined.<ext>,
                base_plus_meteors.<ext>, meteors_mask.<ext>   (xisf | fits | tiff, float32)
    stretched/  meteors_combined.<ext>, base_plus_meteors.<ext>   (jpeg | png16 | tiff16)
    extras/     meteor_sheet.jpg, meteors.csv, pixelmath_recipe.txt

Rules
  * One frame at a time; composites are running maxima (or sums) in float32.
  * Linear files are never stretched.  Every stretched file uses ONE arcsinh stretch
    (colour.arcsinh_stretch) for the whole export.
  * Nothing is overwritten unless `overwrite` is set, and a source frame (or the base
    image) is never written to, whatever the flags.
"""
from __future__ import annotations

import csv
import dataclasses
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import paths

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
        return o

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def _accepted(frame: dict) -> list[dict]:
    return [dict(s) for s in frame.get("streaks", []) if s.get("accepted", True)]


def _stem(frame: dict) -> str:
    return Path(frame.get("name") or frame["path"]).stem


def plan_outputs(frames: list[dict], opts: ExportOptions, out_dir: Path) -> list[tuple[str, Path]]:
    """Every file an export would write: [(kind, path)]. Frames without accepted streaks are ignored."""
    fr = [f for f in frames if _accepted(f)]
    lin, st = out_dir / "linear", out_dir / "stretched"
    lext, sext = LINEAR_EXT[opts.linear_format], STRETCH_EXT[opts.stretched_format]
    sidecar = opts.linear_format in ("fits", "tiff")
    out: list[tuple[str, Path]] = []

    def lin_file(kind: str, name: str):
        p = lin / (name + lext)
        out.append((kind, p))
        if sidecar:
            out.append((kind + "_json", p.with_name(p.name + ".meteors.json")))

    if opts.layers:
        for f in fr:
            lin_file("layer", _stem(f) + "_meteor")
    if opts.meteors_composite and fr:
        if opts.linear:
            lin_file("meteors_combined", "meteors_combined")
        if opts.stretched:
            out.append(("meteors_combined_stretched", st / ("meteors_combined" + sext)))
    if opts.base_composite and fr:
        if opts.linear:
            lin_file("base_plus_meteors", "base_plus_meteors")
        if opts.stretched:
            out.append(("base_plus_meteors_stretched", st / ("base_plus_meteors" + sext)))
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


def estimate_export(frames: list[dict], options, out_dir: str | Path | None = None,
                    shape: tuple[int, int, int] | None = None) -> dict:
    """Disk space an export would need: {bytes_estimate, free_bytes, ok, warn, breakdown, files}.

    Compressed layers are estimated from the share of masked pixels (about 0.6 of the raw
    float bytes of those pixels, plus ~0.5 MB for the all-zero rows); uncompressed files
    are the full raw size.  `ok` is False when the estimate exceeds free space minus 2 GB;
    `warn` when it exceeds 80% of free space."""
    opts = ExportOptions.from_dict(options)
    out_dir = Path(out_dir).expanduser() if out_dir else Path(frames[0]["path"]).parent if frames else Path(".")
    fr = [f for f in frames if _accepted(f)]
    if not fr:
        return {"bytes_estimate": 0, "free_bytes": free_bytes(out_dir), "ok": True, "warn": False,
                "breakdown": [], "files": 0, "frames": 0, "message": "No accepted streaks to export"}
    if shape is None:
        im = open_image(fr[0]["path"]).images[0]
        shape = (im.channels, im.height, im.width)
    C, H, W = shape
    raw = C * H * W * 4
    OVER = 512 * 1024
    areas = [sum(_capsule_area(s, opts, (H, W)) for s in _accepted(f)) for f in fr]
    union = min(sum(areas), H * W)

    def lin_size(area_px: float, channels: int, compressed: bool) -> float:
        if not compressed:
            return channels * H * W * 4 + 8192
        return area_px * channels * 4 * 0.6 + OVER

    items: list[tuple[str, float]] = []
    n_lin = 0
    if opts.layers:
        items.append((f"{len(fr)} meteor layers" + (" (compressed)" if opts.compress_layers else ""),
                      sum(lin_size(a, C, opts.compress_layers) for a in areas)))
        n_lin += len(fr)
    if opts.linear and opts.meteors_composite:
        items.append(("meteors composite (linear)", lin_size(union, C, opts.compress_composites)))
        n_lin += 1
    if opts.linear and opts.base_composite:
        items.append(("base + meteors (linear)", raw * (0.9 if opts.compress_composites else 1.0) + 8192))
        n_lin += 1
    if opts.mask:
        items.append(("combined mask", lin_size(union, 1, opts.compress_composites)))
        n_lin += 1
    n_st = int(opts.stretched and opts.meteors_composite) + int(opts.stretched and opts.base_composite)
    if n_st:
        px = H * W
        per = {"jpeg": px * 3 * 0.9, "png16": px * C * 2 * 0.85,
               "tiff16": px * C * 2 * (0.75 if opts.compress_composites else 1.0)}[opts.stretched_format]
        items.append((f"{n_st} stretched picture(s) ({opts.stretched_format})", n_st * per))
    if opts.sheet:
        items.append(("meteor sheet", min(1.5e6 + 0.15e6 * sum(len(_accepted(f)) for f in fr), 40e6)))
    if opts.csv or opts.recipe:
        items.append(("csv + recipe", 0.1e6))
    if opts.linear_format in ("fits", "tiff"):
        items.append(("json sidecars", 0.01e6 * n_lin))
    total = int(sum(b for _, b in items))
    free = free_bytes(out_dir)
    return {"bytes_estimate": total, "free_bytes": int(free), "ok": total <= free - SPACE_MARGIN,
            "warn": total > WARN_FRACTION * free, "margin_bytes": SPACE_MARGIN,
            "breakdown": [{"name": n, "bytes": int(b)} for n, b in items],
            "files": len(plan_outputs(fr, opts, out_dir)), "frames": len(fr)}


# --------------------------------------------------------------------------
# writers
# --------------------------------------------------------------------------
def _kw_with_count(kws: list[FITSKeyword], n: int, extra: dict[str, str] | None = None) -> list[FITSKeyword]:
    out = [k for k in kws if k.name not in ("METEORS", "CREATOR")]
    out.append(FITSKeyword("METEORS", str(n), "Meteor streaks in this file"))
    out.append(FITSKeyword("CREATOR", "'AMI Meteor Studio'", "Software that wrote this file"))
    return out


def _write_linear(path: Path, arr: np.ndarray, fmt: str, compress: bool, keywords: list[FITSKeyword],
                  info: dict, description: str, n_streaks: int):
    """Write a float32 (C,H,W) array. `info` holds layer/streaks/colour for metadata."""
    arr = np.ascontiguousarray(arr, np.float32)
    path.parent.mkdir(parents=True, exist_ok=True)
    kws = _kw_with_count(keywords, n_streaks)
    streaks_json = json.dumps(info.get("streaks", []))
    colour_json = json.dumps(info.get("colour", {}))
    if fmt == "xisf":
        img = XISFImage.from_array(arr, keywords=kws)
        props = {"Meteor:Layer": description, "Meteor:Streaks": streaks_json,
                 "Meteor:Count": str(n_streaks), "Meteor:Colour": colour_json}
        XISFFile.blank([img]).save(path, images=[img], extra_properties=props,
                                   compression="zlib+sh" if compress else None)
        return
    if fmt == "fits":
        hist = [description, f"Colour mode: {info.get('colour', {}).get('mode', 'none')}",
                "Linear data: add onto a registered master (PixelMath $T + layer). See the .meteors.json sidecar."]
        write_fits(path, arr, kws, hist, compress=compress)
    else:
        write_tiff(path, arr, 32, description + " See the .meteors.json sidecar.", compress=compress)
    side = path.with_name(path.name + ".meteors.json")
    tmp = side.with_name(side.name + ".tmp")
    tmp.write_text(json.dumps({"file": path.name, "layer": description, "count": n_streaks, **info}, indent=1))
    tmp.replace(side)


def _write_stretched(path: Path, arr: np.ndarray, fmt: str, quality: int, compress: bool):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp" + path.suffix)   # keep the extension for Pillow
    if fmt == "jpeg":
        write_jpeg(tmp, arr, quality)
    elif fmt == "png16":
        write_png16(tmp, arr)
    else:
        write_tiff(tmp, arr, 16, "Stretched picture (arcsinh), not for further processing", compress=compress)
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
        f"  base                 : {summary.get('base') or '(median reference of the set, not a file)'}",
        f"  combined mask        : linear/meteors_mask{lext}" + ("" if opts.mask else "   (NOT written in this export)"),
        f"  per-frame layers     : linear/<frame>_meteor{lext}" + ("" if opts.layers else "   (NOT written in this export)"),
        "",
        f"Layers combine with '{opts.combine}' over {summary.get('frames', 0)} frame(s), {summary.get('meteors', 0)} meteor(s).",
        f"Colour mode: {opts.colour_mode}" + ("  (per-meteor overrides are in the .meteors.json / Meteor:Streaks data)"
                                               if opts.colour_mode != 'none' else ""),
        "",
        *([f"NOTE: the base picture was lined up to the frames by its stars ({summary['align_note']}).",
           "Base + meteors in this export is in the picture's own geometry; the recipe below applies to frame geometry.", ""]
          if summary.get("align_note") else []),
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


def _frame_time(frame: dict, kws: list[FITSKeyword]) -> str:
    if frame.get("time"):
        return str(frame["time"])
    for k in kws:
        if k.name.upper() in ("DATE-OBS", "DATE_OBS"):
            return str(k.value).strip().strip("'").strip()
    return ""


def run_export(frames: list[dict], reference: np.ndarray | tuple | None, out_dir: str | Path,
               options: Any, session=None, progress: Callable[[float, str], None] | None = None,
               cancel=None, fits: dict | None = None, ref_for: Callable[[dict], np.ndarray] | None = None,
               stretch_ref: Callable[[], np.ndarray] | None = None, shape: tuple | None = None,
               ref_id=None, ref_label: str = "") -> dict:
    """Write the selected outputs. frames = [{path, name, streaks, time}]; only accepted streaks
    are exported.  `reference` is the (C,H,W) array used for differencing (median or master);
    a tuple (array, info) is accepted too.  `fits` ({frame name: scan 'match' dict}) is for a
    master reference: each frame is differenced against a_c * master_c + b_c with the
    per-channel scale/offset the scan fitted.  Rolling median: `reference` is None and `ref_for(frame)`
    gives each frame's own reference (built one at a time), `stretch_ref()` the array the shared stretch
    is judged on when there is no base file, `shape` the (C, H, W) of the frames.  A base picture of any
    size / crop / rotation of the same sky is lined up to the frames by its stars (align.py; `ref_id` is a
    hashable identity of the reference, used to cache the match).  ref_label names the reference in the
    descriptions when it is not a median (our own stacked master).  Returns the summary dict."""
    t0 = time.time()
    opts = ExportOptions.from_dict(options)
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
    if not out_dir.is_absolute():
        raise ExportError(f"Give the output folder as a full path, e.g. {paths.EXAMPLE_ABS_DIR}")
    frames = [f for f in frames if _accepted(f)]
    if not frames:
        raise ExportError("No accepted streaks to export")
    if not (opts.layers or opts.meteors_composite or opts.base_composite or opts.mask or opts.sheet
            or opts.csv or opts.recipe):
        raise ExportError("Nothing selected to export")
    if (opts.meteors_composite or opts.base_composite) and not (opts.linear or opts.stretched):
        raise ExportError("Choose linear, stretched or both for the composites")
    C, H, W = shape

    # --- protect sources, honour overwrite -------------------------------------------------
    sources = {Path(f["path"]).resolve() for f in frames}
    base_path = Path(opts.base_path).expanduser() if opts.base_path else None
    if base_path is not None:
        if not base_path.is_file():
            raise ExportError(f"Base image not found: {base_path}")
        sources.add(base_path.resolve())
    plan = plan_outputs(frames, opts, out_dir)
    for kind, p in plan:
        if p.resolve() in sources:
            raise ExportError(f"Refusing to write over a source file: {p}", "source")
    clash = [p for _, p in plan if p.exists()]
    if clash and not opts.overwrite:
        names = ", ".join(p.name for p in clash[:4]) + (f" and {len(clash) - 4} more" if len(clash) > 4 else "")
        raise ExportError(f"{names} already exists in {out_dir} (tick 'Replace existing')", "exists")
    if opts.check_space:
        est = estimate_export(frames, opts, out_dir, (C, H, W))
        if not est["ok"]:
            raise ExportError(
                f"Not enough free space: about {est['bytes_estimate'] / 1e9:.2f} GB needed, "
                f"{est['free_bytes'] / 1e9:.2f} GB free (keeping a {SPACE_MARGIN / 1e9:.0f} GB margin)", "space")
    out_dir.mkdir(parents=True, exist_ok=True)

    def prog(f: float, msg: str):
        if progress:
            progress(min(max(f, 0.0), 1.0), msg)

    # --- base, stretch ------------------------------------------------------------------------
    base_arr = reference            # rolling median without a base file: None, each frame uses its own reference
    base_kws: list[FITSKeyword] | None = None
    pic: np.ndarray | None = None   # a base picture that keeps its own geometry (warped or stretched)
    al: align_mod.AlignResult | None = None
    notes: list[str] = []
    if base_path is not None:
        prog(0.0, f"Reading base {base_path.name}")
        try:
            pic, bmeta = read_base_picture(base_path, opts.base_image)
        except Exception as e:
            raise ExportError(f"Cannot read the base picture {base_path.name}: {type(e).__name__}: {e}")
        base_kws = list(bmeta.get("keywords") or [])
        if pic.shape[0] not in (1, C):
            raise ExportError(f"The base picture has {pic.shape[0]} channel(s) but your frames have {C}")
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
            notes.append("The base picture could not be lined up with the frames, so the stretch is judged on "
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
        raise ExportError("Base + meteors in a rolling median scan needs a base file (your master, or a chosen sub)")
    if pic is not None and al is not None and al.stretched:
        if not opts.stretched and opts.base_composite:
            raise ExportError("This base is a stretched picture, so Base + meteors can only be written stretched: tick Stretched.")
        if opts.base_composite and opts.linear:
            notes.append("The base is a stretched picture: base_plus_meteors was written as a stretched picture only "
                         "(the meteors are screen-blended onto it); no linear base_plus_meteors.")
    base_label = str(base_path) if base_path is not None else ""
    need_stretch = (opts.stretched and (opts.meteors_composite or opts.base_composite)) or opts.sheet or opts.recipe
    stretch: dict = {}
    if need_stretch:
        sb = base_arr if base_arr is not None else stretch_ref()
        neu = neutralize_params(sb) if opts.neutral else None
        auto = auto_stretch_params(sb, neutral=neu)
        del sb
        black = opts.black
        if black is None:
            black = auto["black"]
        elif np.isscalar(black):
            black = [float(black)] * C
        black = [float(b) for b in black]
        if len(black) == 1 and C > 1:
            black = black * C
        s = float(opts.stretch) if opts.stretch else auto["stretch"]
        stretch = {"black": black, "stretch": s, "neutral": bool(neu),
                   "gains": neu["gains"] if neu else None,
                   "neutral_source": f"{neu['stars']} stars" if neu and neu["source"] == "stars" else "the sky only",
                   "sky": neu["sky"] if neu else None,
                   "source": "user" if (opts.black is not None or opts.stretch) else
                             "auto from " + ("the base image" if base_arr is not reference else "the reference")}
    colour_on = opts.colour_mode != "none" or any(s.get("colour_mode") not in (None, "", "none")
                                                  for f in frames for s in _accepted(f))
    colour_ref = base_arr

    # --- loop ---------------------------------------------------------------------------------
    files: list[dict] = []
    skipped: list[dict] = []
    gains_log: dict[str, Any] = {}
    all_streaks: list[dict] = []
    colour_all: list[dict] = []
    rows: list[dict] = []
    thumbs: list[dict] = []
    combo = np.zeros(shape, np.float32) if (opts.meteors_composite or opts.base_composite) else None
    mask_all = np.zeros((H, W), np.float32) if opts.mask else None
    template_kws: list[FITSKeyword] | None = None
    n_ok = 0
    lext = LINEAR_EXT[opts.linear_format]
    n = len(frames)
    cancelled = False

    def note(kind: str, p: Path):
        files.append({"kind": kind, "path": str(p), "bytes": _fsize(p)})
        side = p.with_name(p.name + ".meteors.json")
        if side.exists():
            files.append({"kind": kind + "_json", "path": str(side), "bytes": _fsize(side)})

    try:
        for i, fr in enumerate(frames):
            if _is_cancelled(cancel):
                raise ExportCancelled
            name = Path(fr["path"]).name
            prog(0.02 + 0.83 * i / n, f"Frame {i + 1}/{n}: {name}")
            streaks = _accepted(fr)
            try:
                im = open_image(fr["path"]).images[0]
                data = im.normalized()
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
            template_kws = template_kws or kws
            lines = [_line(s) for s in streaks]
            ref_f = reference_f
            m = (fits or {}).get(name) or (fits or {}).get(str(fr["path"]))
            if m and m.get("scale") and len(m["scale"]) == C:
                a = np.asarray(m["scale"], np.float32)[:, None, None]
                b = np.asarray(m.get("offset") or [0.0] * C, np.float32)[:, None, None]
                ref_f = np.where(reference_f != 0, a * reference_f + b, 0).astype(np.float32)
            layer = meteor_layer(data, ref_f, lines, opts.pad, opts.extend, opts.feather)
            ref_f = None
            gains = None
            cmeta: dict[str, Any] = {"mode": opts.colour_mode}
            need_cal = colour_on and any((s.get("colour_mode") or opts.colour_mode) != "none" for s in streaks)
            if need_cal:
                try:
                    g = colour_gains(data, colour_ref)
                except Exception as e:
                    g = None
                    gains_log[name] = f"failed: {type(e).__name__}: {e}"
                if g is None:
                    gains_log.setdefault(name, "not enough stars to calibrate: colour calibration skipped")
                else:
                    gains = g["gains"]
                    cmeta.update(gains=[round(x, 5) for x in gains], stars=g["stars"], rms=round(g["rms"], 5))
                    gains_log[name] = cmeta["gains"]
                layer = apply_adjustments(layer, streaks, frame=data, gains=gains, global_mode=opts.colour_mode,
                                          pad=opts.pad, extend=opts.extend, feather=opts.feather)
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
            if opts.layers:
                p = out_dir / "linear" / (_stem(fr) + "_meteor" + lext)
                desc = (f"{name} minus the reference ({ref_label or ('master' if base_path else 'median of its neighbours' if ref_for is not None else 'per-pixel median')}), inside the accepted "
                        f"trails only (zero elsewhere). Add onto a registered linear master (PixelMath $T + layer).")
                _write_linear(p, layer, opts.linear_format, opts.compress_layers, kws,
                              {"frame": name, "time": tstr, "streaks": streaks, "colour": cmeta,
                               "pad": opts.pad, "extend": opts.extend, "feather": opts.feather},
                              desc, len(streaks))
                note("layer", p)
            del data, layer, reference_f, colour_ref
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
                              f"master (PixelMath $T + layer).", len(all_streaks))
                note("meteors_combined", p)
            if opts.stretched:
                prog(0.89, "Stretching meteors composite")
                if _is_cancelled(cancel):
                    raise ExportCancelled
                # meteors have no sky: black 0, same stretch strength as everything else
                st = arcsinh_stretch(combo, 0.0, stretch["stretch"], gains=stretch.get("gains"))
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
            if pic is None:
                total = base_arr + combo
                if opts.linear:
                    p = out_dir / "linear" / ("base_plus_meteors" + lext)
                    _write_linear(p, total, opts.linear_format, lc, base_kws or tpl, info, dpath + " (linear).", len(all_streaks))
                    note("base_plus_meteors", p)
            else:
                # the base keeps its own geometry: warp the meteors into it
                if al.aligned:
                    total, combo = combo, None
                else:
                    prog(0.92, "Lining the meteors up with the base picture")
                    total = align_mod.warp_to_base(combo, al.M(), tuple(pic.shape[-2:]), channels=C)
                    combo = None
                if al.stretched:       # stretch the meteors on their own, then screen-blend onto the picture
                    prog(0.93, "Blending the meteors onto the base picture")
                    st = arcsinh_stretch(total, 0.0, stretch["stretch"], gains=stretch.get("gains"))
                    del total
                    np.subtract(1.0, st, out=st)
                    np.subtract(1.0, pic, out=pic)
                    st *= pic
                    np.subtract(1.0, st, out=st)
                    total = st
                else:
                    total += pic
                    if opts.linear:
                        p = out_dir / "linear" / ("base_plus_meteors" + lext)
                        _write_linear(p, total, opts.linear_format, lc, tpl, info,
                                      dpath + f" (linear), in the base picture's own geometry. ALIGN: {al.summary()}",
                                      len(all_streaks))
                        note("base_plus_meteors", p)
                pic = None
            if opts.stretched:
                prog(0.94, "Stretching base + meteors")
                if st is None:
                    st = arcsinh_stretch(total, stretch["black"], stretch["stretch"], gains=stretch.get("gains"))
                p = out_dir / "stretched" / ("base_plus_meteors" + STRETCH_EXT[opts.stretched_format])
                _write_stretched(p, st, opts.stretched_format, opts.jpeg_quality, lc)
                note("base_plus_meteors_stretched", p)
            del st, total
        if mask_all is not None:
            prog(0.96, "Writing combined mask")
            p = out_dir / "linear" / ("meteors_mask" + lext)
            _write_linear(p, mask_all[None], opts.linear_format, lc, tpl, info,
                          "Combined soft mask of all exported meteors (1 = trail, 0 = sky).", len(all_streaks))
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
        if opts.recipe:
            p = ex / "pixelmath_recipe.txt"
            written = {f["kind"]: Path(f["path"]).name for f in files if not f["kind"].endswith("_json")
                       and f["kind"] != "layer"}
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
                                           ("sheet", opts.sheet), ("csv", opts.csv), ("recipe", opts.recipe)) if on],
               "base": base_label, "options": opts.to_dict(),
               "align": ({"ok": al.ok, "aligned": al.aligned, "inliers": al.inliers, "rms": round(al.rms, 3),
                          "scale": round(al.scale, 4), "rotation": round(al.rotation, 3), "flipped": al.flipped,
                          "affine": al.affine, "stretched": al.stretched, "sky": round(al.sky, 4),
                          "summary": al.summary()} if al is not None else None),
               "notes": notes}
    if session is not None:
        try:
            session.log_export({"kind": "export", "out_dir": str(out_dir), "outputs": summary["outputs"],
                                "formats": summary["formats"], "colour_mode": opts.colour_mode,
                                "stretch": summary["stretch"], "neutral": summary["neutral"],
                                "fitted_reference": bool(fits), "combine": opts.combine, "base": base_label,
                                "files": [f["path"] for f in files], "bytes": total_bytes,
                                "frames": n_ok, "meteors": len(all_streaks), "cancelled": cancelled,
                                "pad": opts.pad, "extend": opts.extend, "feather": opts.feather})
        except Exception as e:  # the export itself succeeded
            summary["log_error"] = str(e)
    prog(1.0, "Cancelled" if cancelled else "Done")
    return summary
