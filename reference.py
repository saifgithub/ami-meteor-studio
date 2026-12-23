"""Median reference frame for a set of registered subs.

Subtracting the per-pixel median of the set from each sub cancels stars,
nebulosity and gradients, so only things that changed between frames
(meteors, satellites, planes) are left.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Callable

import numpy as np

try:
    from formats import open_image
except ImportError:  # pragma: no cover
    from xisf import open_xisf as open_image

import raw
import register
from paths import cache_dir

# own master
OWN_VERSION = "own-1"
OWN_MEDIAN_MAX = 8          # up to this many subs: plain per-pixel median (all held in memory)
OWN_K_HIGH = 2.5            # sigmas: what is brighter than this is left out (meteors, planes, satellites)
OWN_K_LOW = 3.5


def _key(paths: list[Path], flip: bool | None = None) -> str:
    h = hashlib.sha1()
    if flip:
        h.update(b"flip\n")                      # FITS/TIFF rows flipped: different pixels
    for p in sorted(paths):
        st = p.stat()
        ver = f"|{raw.VERSION}" if raw.is_raw(p) else ""
        h.update(f"{p.resolve()}|{st.st_size}|{int(st.st_mtime)}{ver}\n".encode())
    return h.hexdigest()[:16]


def _source(path: Path, flip: bool | None = None):
    """(C, H, W, getter(y0, y1) -> (C, rows, W)) for the first image of a file."""
    if raw.is_raw(path) and register.get(path) is None:   # decode once to disk: many at once would not fit in memory
        m = raw.mapped(path)
        return (*m.shape, lambda a, b: m[:, a:b].astype(np.float32) * np.float32(1.0 / 65535.0))
    im = open_image(path, flip).images[0]
    mm = im.memmap()
    if mm is None:  # compressed or unusual layout: load it whole
        d = im.normalized()
        return im.channels, im.height, im.width, lambda a, b: d[:, a:b]
    return im.channels, im.height, im.width, lambda a, b: np.asarray(mm[:, a:b], dtype=np.float32)


def build_reference(paths: list[Path], progress: Callable[[float, str], None] | None = None,
                    use_cache: bool = True, step: int = 128, flip: bool | None = None) -> np.ndarray:
    """Per-pixel, per-channel median of all frames: (C, H, W) float32. Cached on disk."""
    paths = [Path(p) for p in paths]
    if len(paths) < 3:
        raise ValueError("Need at least 3 frames to build a reference")
    cache = cache_dir() / f"refc_{_key(paths, flip)}.npy"
    if use_cache and cache.exists():
        if progress:
            progress(1.0, "Loaded cached reference")
        return np.load(cache)
    srcs = [_source(p, flip) for p in paths]
    C, H, W = srcs[0][:3]
    bad = [p.name for p, s in zip(paths, srcs) if tuple(s[:3]) != (C, H, W)]
    if bad:
        raise ValueError(f"Frames differ in size (are they registered?): {', '.join(bad[:5])}")
    ref = np.empty((C, H, W), np.float32)
    for y in range(0, H, step):
        stack = np.stack([s[3](y, y + step) for s in srcs])   # (N, C, rows, W)
        ref[:, y:y + step] = np.median(stack, axis=0)
        if progress:
            progress(min(1.0, (y + step) / H), f"Building median reference ({len(paths)} frames)")
    if use_cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp.npy")
        np.save(tmp, ref)
        tmp.replace(cache)
    return ref


def neighbour_indices(i: int, n_files: int, count: int = 8) -> list[int]:
    """Indices of the `count` frames nearest to frame i in sequence order, i itself excluded:
    count//2 before and after; at the ends of the sequence the missing ones come from the other side."""
    half = count // 2
    lo, hi = max(0, i - half), min(n_files - 1, i + half)
    if i - lo < half:
        hi = min(n_files - 1, hi + (half - (i - lo)))
    if hi - i < half:
        lo = max(0, lo - (half - (hi - i)))
    return [j for j in range(lo, hi + 1) if j != i]


def build_rolling_reference(paths: list[Path], flip: bool | None = None, step: int = 64,
                            shape: tuple | None = None) -> np.ndarray:
    """Per-pixel median of a few neighbour frames, built in horizontal strips so only a strip of
    each neighbour is in memory (uncompressed XISF is memory-mapped). Not cached. (C, H, W) float32."""
    paths = [Path(p) for p in paths]
    if len(paths) < 3:
        raise ValueError("Need at least 3 neighbouring frames for a rolling median")
    srcs = [_source(p, flip) for p in paths]
    C, H, W = srcs[0][:3]
    bad = [p.name for p, s in zip(paths, srcs) if tuple(s[:3]) != (C, H, W)]
    if bad or (shape is not None and tuple(shape) != (C, H, W)):
        raise ValueError(f"Frames differ in size (are they registered?): {', '.join(bad[:5]) or paths[0].name}")
    ref = np.empty((C, H, W), np.float32)
    for y in range(0, H, step):
        stack = np.stack([s[3](y, y + step) for s in srcs])   # (N, C, rows, W)
        ref[:, y:y + step] = np.median(stack, axis=0)
        del stack
    return ref


# --------------------------------------------------------------------------------------
# our own stacked master
# --------------------------------------------------------------------------------------
def own_master_path(paths: list[Path], flip: bool | None = None) -> Path:
    paths = [Path(p) for p in paths]
    h = hashlib.sha1(f"{OWN_VERSION}|{_key(paths, flip)}".encode())
    for p in sorted(paths):
        e = register.get(p)
        if e:
            h.update(json.dumps(e, sort_keys=True).encode())
    return cache_dir() / f"refc_own_{h.hexdigest()[:16]}.npy"


def _trim_factor(n: int) -> float:
    """What the standard deviation of n normal samples without their smallest and largest has to be
    multiplied by to give the true sigma."""
    x = np.sort(np.random.default_rng(0).standard_normal((max(2000, 400000 // n), n)), axis=1)[:, 1:-1]
    return float(1.0 / np.sqrt(x.var(axis=1).mean()))


def _load_sub(path: Path, flip: bool | None):
    """(data, valid pixels (H, W), sky level per channel); pixels with no source are 0 in all channels."""
    data = register.read_pixels(path, flip)
    valid = data[0] != 0
    for c in data[1:]:
        valid |= c != 0
    v = valid[::8, ::8]
    sky = np.array([np.median(c[::8, ::8][v]) if v.any() else 0.0 for c in data], np.float32)
    return data, valid, sky


def own_master(paths: list[Path], progress: Callable[[float, str], None] | None = None,
               flip: bool | None = None, use_cache: bool = True) -> np.ndarray:
    """A meteor-free stack of lined-up (or already registered) subs: (C, H, W) float32, linear, at the
    subs' median sky level. No calibration, weighting or gradient removal.

    Each sub's sky level is taken off first. Up to OWN_MEDIAN_MAX subs: per-pixel median. More: two
    passes in constant memory, the first finds mean and spread per pixel without the lowest and
    highest value, the second averages what lies within a few sigma of that. So a trail that is in
    one sub leaves nothing behind. Pixels no sub covers stay 0. Cached on disk."""
    paths = [Path(p) for p in paths]
    n = len(paths)
    if n < 3:
        raise ValueError("Need at least 3 subs to make a master")
    progress = progress or (lambda f, m: None)
    cache = own_master_path(paths, flip)
    if use_cache and cache.exists():
        progress(1.0, "Loaded our saved master")
        return np.load(cache)
    shape = None

    def load(p):
        nonlocal shape
        d = _load_sub(p, flip)
        if shape is None:
            shape = d[0].shape
        elif d[0].shape != shape:
            raise ValueError(f"Frames differ in size (are they registered?): {p.name}")
        return d

    skies = []
    if n <= OWN_MEDIAN_MAX:
        subs = []
        for i, p in enumerate(paths):
            progress(0.8 * i / n, f"Making our master: reading sub {i + 1}/{n}")
            data, valid, sky = load(p)
            skies.append(sky)
            subs.append((data - sky[:, None, None], valid))
        C, H, W = shape
        out = np.zeros(shape, np.float32)
        for y in range(0, H, 128):
            progress(0.8 + 0.2 * y / H, "Making our master: median")
            ok = np.stack([v[y:y + 128] for _, v in subs])                 # (N, rows, W)
            count = ok.sum(0)
            for c in range(C):
                stack = np.stack([d[c, y:y + 128] for d, _ in subs])
                med = np.median(stack, axis=0)
                part = (count > 0) & (count < n)                           # edges: only the subs that cover them
                if part.any():
                    s = np.where(ok[:, part], stack[:, part], np.nan)
                    few = count[part] <= 2                                 # two values: the lower has no meteor
                    med[part] = np.where(few, np.nanmin(s, axis=0), np.nanmedian(s, axis=0))
                med[count == 0] = np.nan
                out[c, y:y + 128] = med
        del subs
    else:
        total = squares = low = high = count = None
        for i, p in enumerate(paths):
            progress(0.5 * i / n, f"Making our master: pass 1 of 2, sub {i + 1}/{n}")
            data, valid, sky = load(p)
            skies.append(sky)
            if total is None:
                total, squares = np.zeros(shape, np.float32), np.zeros(shape, np.float32)
                low, high = np.full(shape, np.inf, np.float32), np.full(shape, -np.inf, np.float32)
                count = np.zeros(shape[1:], np.uint16)
            count += valid
            for c in range(shape[0]):
                d = data[c] - sky[c]
                d[~valid] = 0
                total[c] += d
                squares[c] += d * d
                np.minimum(low[c], np.where(valid, d, np.inf), out=low[c])
                np.maximum(high[c], np.where(valid, d, -np.inf), out=high[c])
            del data
        factors = np.ones(n + 1, np.float32)
        for k in range(4, n + 1):
            factors[k] = _trim_factor(k)
        three = count >= 3
        fallback = np.empty(shape, np.float32)       # used where nothing survives the clipping
        for c in range(shape[0]):
            k = np.maximum(count, 3).astype(np.float32) - 2
            mn, mx = np.where(three, low[c], 0), np.where(three, high[c], 0)
            mean = (total[c] - mn - mx) / k
            sig = np.sqrt(np.maximum((squares[c] - mn * mn - mx * mx) / k - mean * mean, 0)) * factors[count]
            full = sig[::5, ::5][count[::5, ::5] >= max(4, n // 2)]
            floor = float(np.median(full)) if full.size else 0.0
            np.maximum(sig, floor, out=sig)
            fallback[c] = np.where(three, mean, low[c])          # one or two subs: the lower value
            total[c] = np.where(three, mean - OWN_K_LOW * sig, -np.inf)      # now the lowest value kept
            squares[c] = np.where(three, mean + OWN_K_HIGH * sig, -np.inf)   # now the highest value kept
        lo, hi = total, squares
        del low, high
        out = np.zeros(shape, np.float32)
        kept = np.zeros(shape, np.uint16)
        for i, p in enumerate(paths):
            progress(0.5 + 0.48 * i / n, f"Making our master: pass 2 of 2, sub {i + 1}/{n}")
            data, valid, _ = load(p)
            for c in range(shape[0]):
                d = data[c] - skies[i][c]
                m = valid & (d >= lo[c]) & (d <= hi[c])
                out[c] += np.where(m, d, 0)
                kept[c] += m
            del data
        for c in range(shape[0]):
            out[c] /= np.maximum(kept[c], 1)
            none = kept[c] == 0
            out[c][none] = np.where(count[none] > 0, fallback[c][none], np.nan)
    level = np.median(np.stack(skies), axis=0)
    for c in range(out.shape[0]):
        covered = np.isfinite(out[c])
        out[c] = np.where(covered, np.maximum(out[c] + level[c], 1e-7), 0)
    if use_cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp.npy")
        np.save(tmp, out)
        tmp.replace(cache)
    progress(1.0, "Master ready")
    return out
