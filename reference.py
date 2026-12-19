"""Median reference frame for a set of registered subs.

Subtracting the per-pixel median of the set from each sub cancels stars,
nebulosity and gradients, so only things that changed between frames
(meteors, satellites, planes) are left.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Callable

import numpy as np

try:
    from formats import open_image
except ImportError:  # pragma: no cover
    from xisf import open_xisf as open_image

from paths import cache_dir


def _key(paths: list[Path], flip: bool | None = None) -> str:
    h = hashlib.sha1()
    if flip:
        h.update(b"flip\n")                      # FITS/TIFF rows flipped: different pixels
    for p in sorted(paths):
        st = p.stat()
        h.update(f"{p.resolve()}|{st.st_size}|{int(st.st_mtime)}\n".encode())
    return h.hexdigest()[:16]


def _source(path: Path, flip: bool | None = None):
    """(C, H, W, getter(y0, y1) -> (C, rows, W)) for the first image of a file."""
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
