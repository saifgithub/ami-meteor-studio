"""Median reference frame for a set of registered subs.

Subtracting the per-pixel median of the set from each sub cancels stars,
nebulosity and gradients, so only things that changed between frames
(meteors, satellites, planes) are left.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import Callable

import numpy as np

try:
    from formats import open_image
except ImportError:  # pragma: no cover
    from xisf import open_xisf as open_image

import estimate
import raw
import register
from paths import APP_VERSION, cache_dir

# own master
OWN_VERSION = "own-1"
OWN_MEDIAN_MAX = 8          # up to this many subs: plain per-pixel median (all held in memory)
OWN_K_HIGH = 2.5            # sigmas: what is brighter than this is left out (meteors, planes, satellites)
OWN_K_LOW = 3.5
HOLD_LIMIT = 2_000_000_000  # median reference: subs that cannot be read a strip at a time are held up to this much
CHECKPOINT_EVERY = 180.0    # seconds between saves of a half-made master
CHECKPOINTS_KEPT = 2        # half-made masters kept (other sets or settings)


def _key(paths: list[Path], flip: bool | None = None) -> str:
    h = hashlib.sha1()
    if flip:
        h.update(b"flip\n")                      # FITS/TIFF rows flipped: different pixels
    for p in sorted(paths):
        st = p.stat()
        ver = f"|{raw.VERSION}" if raw.is_raw(p) else ""
        h.update(f"{p.resolve()}|{st.st_size}|{int(st.st_mtime)}{ver}\n".encode())
    return h.hexdigest()[:16]


def _source(path: Path, flip: bool | None = None, spill: Path | None = None):
    """(C, H, W, getter(y0, y1) -> (C, rows, W)) for the first image of a file.  A file that can only
    be read whole (compressed, TIFF, FITS, lined up) is held in memory, or, when `spill` is given,
    put down there as a plain copy and read from that a strip at a time: the same pixels."""
    if raw.is_raw(path) and register.get(path) is None:   # decode once to disk: many at once would not fit in memory
        m = raw.mapped(path)
        return (*m.shape, lambda a, b: m[:, a:b].astype(np.float32) * np.float32(1.0 / 65535.0))
    doc = open_image(path, flip)
    im = doc.images[0]
    doc.images.clear()              # document and image refer to each other: part them, to free the pixels
    C, H, W = im.channels, im.height, im.width
    mm = im.memmap()
    if mm is not None:
        return C, H, W, lambda a, b: np.asarray(mm[:, a:b], dtype=np.float32)
    if spill is not None:
        data = im.data
        need = data.nbytes
        spill.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(spill.parent).free > need + 10 ** 9:
            np.save(spill, data)
            del data
            copy = np.load(spill, mmap_mode="r")
            dtype, bounds = copy.dtype, im.bounds
            del im

            def rows(a, b):                     # as XISFImage.normalized
                d = np.asarray(copy[:, a:b])
                if np.issubdtype(dtype, np.integer):
                    return d.astype(np.float32) / np.iinfo(dtype).max
                if bounds and bounds != (0.0, 1.0):
                    lo, hi = bounds
                    return ((d - lo) / (hi - lo)).astype(np.float32)
                return d.astype(np.float32, copy=False)

            return C, H, W, rows
    d = im.normalized()
    return C, H, W, lambda a, b: d[:, a:b]


def build_reference(paths: list[Path], progress: Callable[[float, str], None] | None = None,
                    use_cache: bool = True, step: int = 128, flip: bool | None = None) -> np.ndarray:
    """Per-pixel, per-channel median of all frames: (C, H, W) float32. Cached on disk."""
    paths = [Path(p) for p in paths]
    n = len(paths)
    if n < 3:
        raise ValueError("Need at least 3 frames to build a reference")
    cache = cache_dir() / f"refc_{_key(paths, flip)}.npy"
    if use_cache and cache.exists():
        if progress:
            progress(1.0, "Loaded cached reference")
        return np.load(cache)
    spills = [cache_dir() / raw.TMP_DIR / f"ref_{os.getpid()}_{i}.npy" for i in range(n)]
    srcs = []
    try:
        for i, p in enumerate(paths):
            estimate.tick("median", 0.6 * i, n)
            if progress:
                progress(0.6 * i / n, f"Building median reference: reading sub {i + 1}/{n}")
            if not srcs:       # the size of the set, from the first
                head = open_image(p, flip)
                im = head.images[0]
                big = n * im.channels * im.height * im.width * 4 > HOLD_LIMIT
                head.images.clear()
            srcs.append(_source(p, flip, spills[i] if big else None))
        C, H, W = srcs[0][:3]
        bad = [p.name for p, s in zip(paths, srcs) if tuple(s[:3]) != (C, H, W)]
        if bad:
            raise ValueError(f"Frames differ in size (are they registered?): {', '.join(bad[:5])}")
        ref = np.empty((C, H, W), np.float32)
        for y in range(0, H, step):
            stack = np.stack([s[3](y, y + step) for s in srcs])   # (N, C, rows, W)
            ref[:, y:y + step] = np.median(stack, axis=0)
            frac = min(1.0, (y + step) / H)
            estimate.tick("median", n * (0.6 + 0.4 * frac), n)
            if progress:
                progress(0.6 + 0.4 * frac, f"Building median reference ({n} frames)")
    finally:
        srcs = None
        for f in spills:
            try:
                f.unlink()
            except OSError:
                pass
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
def own_master_path(paths: list[Path], flip: bool | None = None, entries: dict | None = None) -> Path:
    """Where our master of these subs is kept. `entries`: their line-up, when it is not the one in use."""
    paths = [Path(p) for p in paths]
    h = hashlib.sha1(f"{OWN_VERSION}|{_key(paths, flip)}".encode())
    for p in sorted(paths):
        e = register.get(p) if entries is None else entries.get(str(p.resolve()))
        if e:
            h.update(json.dumps(e, sort_keys=True).encode())
    return cache_dir() / f"refc_own_{h.hexdigest()[:16]}.npy"


def _trim_factors(counts) -> dict:
    """{n: what the standard deviation of n normal samples without their smallest and largest has to be
    multiplied by to give the true sigma}, for every n of `counts`.  Found by trial with fixed random
    numbers: the first max(2000, 400000 // n) rows of n of one stream, drawn only once."""
    counts = sorted({int(n) for n in counts})
    if not counts:
        return {}
    z = np.random.default_rng(0).standard_normal(max(max(2000, 400000 // n) * n for n in counts))
    out = {}
    for n in counts:
        rows = max(2000, 400000 // n)
        x = z[:rows * n].reshape(rows, n)
        lo, hi = x.min(axis=1), x.max(axis=1)
        mean = (x.sum(axis=1) - lo - hi) / (n - 2)
        var = (np.einsum("ij,ij->i", x, x) - lo * lo - hi * hi) / (n - 2) - mean * mean
        out[n] = float(1.0 / np.sqrt(var.mean()))
    return out


def _checkpoint_path(master: Path) -> Path:
    return master.with_name("ckpt_own_" + master.stem[len("refc_own_"):] + ".npz")


def _checkpoint_meta(z) -> dict:
    meta = json.loads(bytes(z["meta"]).decode())
    if meta["app"] != APP_VERSION or meta["phase"] not in (1, 2):
        raise ValueError("another version")
    return meta


def checkpoint_info(master: Path) -> dict | None:
    """{n, phase, i} of a half-made master, without reading its pictures."""
    try:
        with np.load(_checkpoint_path(master)) as z:
            return _checkpoint_meta(z)
    except Exception:  # noqa: BLE001
        return None


def _load_checkpoint(ck: Path, n: int, shape_of) -> dict | None:
    """The saved sums, or None: missing, damaged (every part is checked as it is read) or not of this set."""
    if not ck.is_file():
        return None
    try:
        with np.load(ck) as z:
            meta = _checkpoint_meta(z)
            names = ("total", "squares", "low", "high") if meta["phase"] == 1 else ("lo", "hi", "fallback", "out", "kept")
            state = {k: z[k] for k in names + ("count", "skies")}
        shape = state[names[0]].shape
        if meta["n"] != n or not (0 if meta["phase"] == 2 else 1) <= meta["i"] <= n or shape[1:] != shape_of or state["count"].shape != shape_of \
                or any(state[k].shape != shape for k in names) or (meta["phase"] == 1 and len(state["skies"]) != meta["i"]) \
                or (meta["phase"] == 2 and len(state["skies"]) != n):
            raise ValueError("does not fit")
        return {**state, **meta}
    except Exception:  # noqa: BLE001
        try:
            ck.unlink()
        except OSError:
            pass
        return None


def _save_checkpoint(ck: Path, n: int, phase: int, i: int, arrays: dict):
    """Write the running sums (whole or not at all). Skipped when the disk is short."""
    if i <= 0 and phase == 1:
        return
    tmp = ck.with_name(ck.stem + ".tmp.npz")
    try:
        ck.parent.mkdir(parents=True, exist_ok=True)
        others = sorted((f for f in ck.parent.glob("ckpt_own_*.npz") if f != ck), key=lambda f: -f.stat().st_mtime)
        for f in others[CHECKPOINTS_KEPT - 1:]:
            f.unlink()
        have = ck.stat().st_size if ck.exists() else 0      # the old one stays until the new one is complete
        if shutil.disk_usage(ck.parent).free < sum(a.nbytes for a in arrays.values()) + 10 ** 9:
            if not have:
                return
            raise OSError("disk full")
        meta = json.dumps({"app": APP_VERSION, "n": n, "phase": phase, "i": i}).encode()
        with open(tmp, "wb") as f:
            np.savez(f, meta=np.frombuffer(meta, np.uint8), **arrays)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(ck)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _drop_checkpoint(master: Path):
    for f in (_checkpoint_path(master), _checkpoint_path(master).with_name(_checkpoint_path(master).stem + ".tmp.npz")):
        try:
            f.unlink()
        except OSError:
            pass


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
        _drop_checkpoint(cache)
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
            estimate.tick("small", i, n)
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
        ck = _checkpoint_path(cache)
        state = None
        if use_cache and ck.is_file():
            head = load(paths[0])[0]                  # the size the saved sums must have
            state = _load_checkpoint(ck, n, head.shape[1:])
            del head
        start1 = start2 = 0
        total = squares = low = high = count = None
        lo = hi = fallback = out = kept = None
        if state is not None:
            skies = list(state["skies"])
            count = state["count"]
            if state["phase"] == 1:
                total, squares, low, high = (state[k] for k in ("total", "squares", "low", "high"))
                start1 = state["i"]
            else:
                lo, hi, fallback, out, kept = (state[k] for k in ("lo", "hi", "fallback", "out", "kept"))
                start1, start2 = n, state["i"]
            shape = (total if total is not None else lo).shape
            estimate.carry(f"Carrying on from sub {state['i'] + 1 if state['i'] < n else n} of {n} "
                           f"(pass {state['phase']} of 2)")
            state = None
        saved_at = time.time()

        def report(f, message, phase, i):
            """The progress report before sub i: a chance to stop, and to save what is done."""
            nonlocal saved_at
            try:
                progress(f, message)
                stop = None
            except InterruptedError as e:
                stop = e
            if use_cache and (stop is not None or time.time() - saved_at >= CHECKPOINT_EVERY):
                if phase == 1 and total is not None:
                    _save_checkpoint(ck, n, 1, i, {"total": total, "squares": squares, "low": low, "high": high,
                                                   "count": count, "skies": np.stack(skies)})
                elif phase == 2 and lo is not None:
                    _save_checkpoint(ck, n, 2, i, {"lo": lo, "hi": hi, "fallback": fallback, "out": out,
                                                   "kept": kept, "count": count, "skies": np.stack(skies)})
                saved_at = time.time()
            if stop is not None:
                raise stop

        if start1 < n:
            for i, p in enumerate(paths[start1:], start1):
                estimate.tick("pass1", i - start1, n - start1)
                report(0.5 * i / n, f"Making our master: pass 1 of 2, sub {i + 1}/{n}", 1, i)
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
            estimate.tick("pass1", n - start1, n - start1)
        if lo is None:
            factors = np.ones(n + 1, np.float32)
            for k, v in _trim_factors(k for k in np.flatnonzero(np.bincount(count.ravel())) if k >= 4).items():
                factors[k] = v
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
            total = squares = low = high = None
            out = np.zeros(shape, np.float32)
            kept = np.zeros(shape, np.uint16)
        for i, p in enumerate(paths[start2:], start2):
            estimate.tick("pass2", i - start2, n - start2)
            report(0.5 + 0.48 * i / n, f"Making our master: pass 2 of 2, sub {i + 1}/{n}", 2, i)
            data, valid, _ = load(p)
            for c in range(shape[0]):
                d = data[c] - skies[i][c]
                m = valid & (d >= lo[c]) & (d <= hi[c])
                out[c] += np.where(m, d, 0)
                kept[c] += m
            del data
        estimate.tick("pass2", n - start2, n - start2)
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
        _drop_checkpoint(cache)
    progress(1.0, "Master ready")
    return out
