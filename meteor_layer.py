"""Meteor-only layers: each frame minus the median reference, kept only
inside the accepted trails and zero elsewhere, ready to add (or max-combine)
onto a clean master."""
from __future__ import annotations

import numpy as np
from scipy import ndimage as ndi

from detect import Streak


def soft_mask(shape, streaks: list[Streak], pad: float = 8.0, extend: float = 15.0,
              feather: float = 3.0) -> np.ndarray:
    """(H, W) float mask in [0, 1]: a capsule around each accepted streak,
    widened by `pad`, lengthened by `extend` at both ends (endpoint error and
    faint tails), with a Gaussian edge of `feather` px."""
    H, W = shape
    m = np.zeros((H, W), np.float32)
    for s in streaks:
        if not s.accepted:
            continue
        a, b = np.array([s.x1, s.y1], float), np.array([s.x2, s.y2], float)
        d = b - a
        L = float(np.hypot(*d)) or 1.0
        u = d / L
        a, b = a - u * extend, b + u * extend
        d = b - a
        r = max(s.width, 3.0) * 1.5 + pad
        g = r + 3 * feather
        x0, x1 = int(max(min(a[0], b[0]) - g, 0)), int(min(max(a[0], b[0]) + g + 1, W))
        y0, y1 = int(max(min(a[1], b[1]) - g, 0)), int(min(max(a[1], b[1]) + g + 1, H))
        if x1 <= x0 or y1 <= y0:
            continue
        yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
        t = np.clip(((xx - a[0]) * d[0] + (yy - a[1]) * d[1]) / (d @ d), 0, 1)
        dist = np.hypot(xx - (a[0] + t * d[0]), yy - (a[1] + t * d[1]))
        if feather > 0:
            v = np.clip(0.5 - (dist - r) / (2.5 * feather), 0, 1)   # linear ramp over ~2.5*feather px
        else:
            v = (dist <= r).astype(np.float32)
        m[y0:y1, x0:x1] = np.maximum(m[y0:y1, x0:x1], v)
    return m


def meteor_layer(data: np.ndarray, reference: np.ndarray, streaks: list[Streak],
                 pad: float = 8.0, extend: float = 15.0, feather: float = 3.0,
                 gate: tuple[float, float] | None = (1.0, 3.0)) -> np.ndarray:
    """(C, H, W) float32: frame minus reference inside the trail mask, 0 elsewhere.
    `gate` (lo, hi) in sigmas of the smoothed difference fades out pixels that
    are only sky noise; None keeps everything inside the mask.
    `reference` is the per-channel median of the set (C, H, W) or luminance (H, W)."""
    data = np.asarray(data, np.float32)
    C, H, W = data.shape
    mask = soft_mask((H, W), streaks, pad, extend, feather)
    out = np.zeros((C, H, W), np.float32)
    if not mask.any():
        return out
    ys, xs = np.nonzero(mask)
    sl = (slice(max(ys.min() - 64, 0), ys.max() + 65), slice(max(xs.min() - 64, 0), xs.max() + 65))
    msub = mask[sl]
    ring = (ndi.binary_dilation(msub > 0, iterations=24) & ~(msub > 0))
    valid = np.ones(msub.shape, bool)
    diffs = []
    for c in range(C):
        ref = reference[c] if reference.ndim == 3 else reference
        d = data[c][sl] - ref[sl]
        valid &= (data[c][sl] != 0) & (ref[sl] != 0)       # registration borders
        bgpix = d[ring]
        d -= float(np.median(bgpix)) if bgpix.size else 0.0  # residual sky offset
        diffs.append(d)
    diffs = np.stack(diffs)
    # Gate by the smoothed trail signal so single-frame sky noise inside the
    # capsule is not carried onto a (much smoother) stacked master.
    sm = ndi.gaussian_filter(diffs.mean(0), 1.5)
    r = sm[ring & valid]
    sig = float(np.median(np.abs(r - np.median(r)))) * 1.4826 if r.size else 0.0
    if gate and sig > 0:
        w = np.clip((sm - gate[0] * sig) / ((gate[1] - gate[0]) * sig), 0, 1)
        w = ndi.gaussian_filter(w, 1.0)
    else:
        w = 1.0
    out[(slice(None),) + sl] = np.clip(diffs, 0, None) * (msub * w * valid)[None]
    return out
