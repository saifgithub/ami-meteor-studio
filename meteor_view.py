"""The "Select Meteors" window's "Real look": the meteors blended onto the picture as the export writes them,
at preview size.

Each sub is read once, in the background.  What is kept of it is only the pixels of its meteor layer that
are not zero (export.meteor_sub_layer, in the picture's own pixels).  A click then recomposes the preview
from these: the few preview blocks a meteor touches are blended and stretched at full size and averaged
down, so the preview is the exported picture made smaller.  The rest of the picture is made once.
"""
from __future__ import annotations

import gc
import itertools
import json
import threading
from collections import OrderedDict
from pathlib import Path

import numpy as np

import align as align_mod
import export as export_mod
import register
from colour import arcsinh_stretch
from formats import read_base_picture

CACHE_BYTES = 400 * 1024 ** 2
ALL_SETS_UP_TO = 3          # subs with up to this many meteors: every choice of them is made at once
_STREAK_KEYS = ("x1", "y1", "x2", "y2", "width", "colour_mode", "gain", "saturation", "smooth", "core_tint")


class PatchCache:
    def __init__(self, limit: int = CACHE_BYTES):
        self.limit, self.bytes = limit, 0
        self.items: OrderedDict = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            p = self.items.get(key)
            if p is not None:
                self.items.move_to_end(key)
            return p

    def put(self, key, patch):
        with self.lock:
            if key in self.items:
                return
            self.items[key] = patch
            self.bytes += patch[0].nbytes + patch[1].nbytes
            while self.bytes > self.limit and len(self.items) > 1:
                _, old = self.items.popitem(last=False)
                self.bytes -= old[0].nbytes + old[1].nbytes


CACHE = PatchCache()


def streaks_key(streaks: list[dict]) -> str:
    return json.dumps([[s.get(k) for k in _STREAK_KEYS] for s in streaks])


class Look:
    """One state of the picture: base, stretch and options.  `get_ref(path)` gives a sub's reference."""

    def __init__(self, options: dict, reference, stretch_ref, ref_id, fits: dict | None, flip: bool,
                 get_ref, small_max: int):
        self.opts = o = export_mod.ExportOptions.from_dict({**options, "crop": None})
        self.fits, self.flip, self.get_ref = fits or {}, flip, get_ref
        self.note = ""
        # --- the base, as run_export chooses it
        frame_ref = reference if reference is not None else stretch_ref
        C, H, W = frame_ref.shape
        self.shape = (C, H, W)
        base_arr, pic, al, base_key = reference, None, None, None
        if o.base_path:
            p = Path(o.base_path).expanduser()
            pic, meta = read_base_picture(p, o.base_image)
            if pic.shape[0] in (1, C):
                base_key = (str(p.resolve()), p.stat().st_mtime, o.base_image)
                al = align_mod.align_to_base(frame_ref, pic, meta, (*base_key, ref_id))
            if al is None or not al.ok:
                pic, al, base_key = None, None, None
                self.note = "Your substitute background could not be lined up, so this shows the picture from your scan."
            else:
                if pic.shape[0] != C:
                    pic = np.repeat(pic, C, 0)
                if not (al.stretched or not al.aligned):
                    base_arr, pic = pic, None
        own = pic is not None
        self.screen = own and al.stretched
        self.M = al.M() if own and not al.aligned else None
        sb = base_arr if base_arr is not None else stretch_ref
        self.stretch = export_mod.shared_stretch(sb, o, C)
        self.colour_ref = base_arr                       # None (rolling median): each sub's own reference
        self.under = pic if own else sb
        self.H, self.W = self.under.shape[-2:]
        self.step = max(1, -(-max(self.H, self.W) // small_max))
        self.ref_key = (ref_id, base_key)
        self.small = self._small()
        self.buf = np.zeros((C, self.H, self.W), np.float32)
        self.lock = threading.Lock()
        gc.collect()

    # ------------------------------------------------------------ the picture without meteors
    def _stretched(self, a: np.ndarray, black) -> np.ndarray:
        st = self.stretch
        return arcsinh_stretch(a, black, st["stretch"], gains=st.get("gains"), chunk_rows=8192)

    def _small(self) -> np.ndarray:
        C, k = self.shape[0], self.step
        h, w = self.H // k, self.W // k
        out = np.empty((C, h, w), np.float32)
        for y in range(0, h, 64):
            n = min(64, h - y)
            a = self.under[:, y * k:(y + n) * k, :w * k]
            if not self.screen:
                a = arcsinh_stretch(a, self.stretch["black"], self.stretch["stretch"], gains=self.stretch.get("gains"))
            out[:, y:y + n] = a.reshape(C, n, k, w, k).mean(axis=(2, 4))
        return out

    # ------------------------------------------------------------ one sub
    def sub_key(self, frame: dict) -> tuple:
        o, path = self.opts, Path(frame["path"])
        st = path.stat()
        entry = register.get(path) if register.active() else None
        m = self.fits.get(frame["name"])
        return (str(path), st.st_mtime_ns, st.st_size, json.dumps(entry, sort_keys=True, default=str),
                self.flip, self.ref_key, json.dumps(m and [m.get("scale"), m.get("offset")]), o.colour_mode,
                o.pad, o.extend, o.feather, None if self.M is None else tuple(np.ravel(self.M).tolist()))

    def subsets(self, streaks: list[dict], wanted: list[dict]) -> list[list[dict]]:
        if len(streaks) <= ALL_SETS_UP_TO:
            return [list(c) for n in range(len(streaks), 0, -1) for c in itertools.combinations(streaks, n)]
        return [s for s in (streaks, wanted) if s]

    def extract(self, frame: dict, streaks: list[dict], wanted: list[dict]) -> str | None:
        """Make the patches of one sub that are not there yet.  Returns why it cannot be done, or None."""
        key = self.sub_key(frame)
        todo = [s for s in self.subsets(streaks, wanted) if CACHE.get((key, streaks_key(s))) is None]
        if not todo:
            return None
        _, data = export_mod._open_sub(frame["path"], self.flip)
        if tuple(data.shape) != self.shape:
            return f"size {tuple(data.shape)} does not match the reference {self.shape}"
        reference_f = self.get_ref(frame["path"])
        colour_ref = self.colour_ref if self.colour_ref is not None else reference_f
        m = self.fits.get(frame["name"])
        calib: list = []
        for s in todo:
            layer = export_mod.meteor_sub_layer(data, reference_f, m, s, self.opts, colour_ref, True, calib)[0]
            CACHE.put((key, streaks_key(s)), self._patch(layer))
        return None

    def _patch(self, layer: np.ndarray) -> tuple:
        """(flat pixel numbers in the picture, values (C, N)) of a layer's non-zero pixels."""
        nz = (layer != 0).any(0)
        rows, cols = np.flatnonzero(nz.any(1)), np.flatnonzero(nz.any(0))
        if not rows.size:
            return np.zeros(0, np.int64), np.zeros((self.shape[0], 0), np.float32)
        y0, y1, x0, x1 = rows[0], rows[-1] + 1, cols[0], cols[-1] + 1
        ox = oy = 0
        if self.M is None:
            part = layer[:, y0:y1, x0:x1]
            oy, ox = y0, x0
        else:      # warp just this piece, as the export warps the whole picture
            M = np.asarray(self.M, np.float64)
            pad = 8
            y0, x0 = max(y0 - pad, 0), max(x0 - pad, 0)
            y1, x1 = min(y1 + pad, layer.shape[1]), min(x1 + pad, layer.shape[2])
            A, t = M[:, :2], M[:, 2] + M[:, :2] @ np.array([x0, y0], float)
            corners = np.array([[0, 0], [x1 - x0, 0], [0, y1 - y0], [x1 - x0, y1 - y0]], float) @ A.T + t
            ox, oy = (max(int(np.floor(v)) - 2, 0) for v in corners.min(0))
            ex, ey = (int(np.ceil(v)) + 3 for v in corners.max(0))
            ex, ey = min(ex, self.W), min(ey, self.H)
            if ex <= ox or ey <= oy:
                return np.zeros(0, np.int64), np.zeros((self.shape[0], 0), np.float32)
            part = align_mod.warp_to_base(layer[:, y0:y1, x0:x1], np.column_stack([A, t - (ox, oy)]),
                                          (ey - oy, ex - ox), channels=self.shape[0])
        yy, xx = np.nonzero((part != 0).any(0))
        return (yy + oy).astype(np.int64) * self.W + (xx + ox), np.ascontiguousarray(part[:, yy, xx], np.float32)

    def patch(self, frame: dict, streaks: list[dict]):
        return CACHE.get((self.sub_key(frame), streaks_key(streaks)))

    def rough(self, frame: dict, streaks: list[dict], wanted: list[dict]):
        """A crowded sub whose choice is not made yet: the pixels of its full layer that lie along the
        wanted meteors.  Shown for the second or two until the sub has been read again."""
        full = self.patch(frame, streaks)
        if full is None:
            return None
        idx, vals = full
        y, x = np.divmod(idx, self.W)
        keep = np.zeros(idx.size, bool)
        o = self.opts
        for s in wanted:
            a, b = np.array([s["x1"], s["y1"]], float), np.array([s["x2"], s["y2"]], float)
            scale = 1.0
            if self.M is not None:
                M = np.asarray(self.M, float)
                a, b = M[:, :2] @ a + M[:, 2], M[:, :2] @ b + M[:, 2]
                scale = float(np.sqrt(abs(np.linalg.det(M[:, :2]))))
            d = b - a
            L = float(np.hypot(*d)) or 1.0
            u = d / L
            ext, r = o.extend * scale, (max(float(s.get("width") or 4.0), 3.0) * 1.5 + o.pad + 3 * o.feather) * scale
            t = np.clip((x - a[0]) * u[0] + (y - a[1]) * u[1], -ext, L + ext)
            keep |= np.hypot(x - a[0] - t * u[0], y - a[1] - t * u[1]) <= r
        return idx[keep], vals[:, keep]

    # ------------------------------------------------------------ put together
    def compose(self, patches: list[tuple]) -> np.ndarray:
        """The stretched preview (C, h, w) with these patches blended in."""
        C, k = self.shape[0], self.step
        h, w = self.small.shape[1:]
        out = self.small.copy()
        with self.lock:
            buf = self.buf.reshape(C, -1)
            touched = np.zeros((h, w), bool)
            try:
                for idx, vals in patches:
                    for c in range(C):
                        if self.opts.combine == "sum":
                            buf[c, idx] += vals[c]
                        else:
                            buf[c, idx] = np.maximum(buf[c, idx], vals[c])
                    y, x = np.divmod(idx, self.W)
                    ok = (y < h * k) & (x < w * k)
                    touched[y[ok] // k, x[ok] // k] = True
                by, bx = np.nonzero(touched)
                if by.size:
                    d = np.arange(k)
                    flat = ((by[:, None] * k + d)[:, :, None] * self.W + (bx[:, None] * k + d)[:, None, :]) \
                        .reshape(by.size, k * k)
                    combo = buf[:, flat]
                    under = self.under.reshape(C, -1)[:, flat]
                    if self.screen:       # meteors stretched on their own, screen-blended onto the picture
                        st = export_mod.screen_blend(self._stretched(combo, 0.0), under)
                    else:
                        combo += under
                        st = self._stretched(combo, self.stretch["black"])
                    out[:, by, bx] = st.mean(axis=2)
            finally:
                for idx, _ in patches:
                    buf[:, idx] = 0
        return out
