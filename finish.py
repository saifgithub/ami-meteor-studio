"""Finishing touches for a finished (stretched, 0..1) picture: one brightness curve, then saturation.

    settings = normalize({"on": True, "saturation": 1.3, "curve": [[0, 0], [.5, .55], [1, 1]]})
    apply(picture, settings)          # (C, H, W) float32, changed in place; None = nothing is touched

The page does the same sums on its preview (FIN in static/index.html): change both together.

Curve: a monotone cubic (Fritsch-Carlson) through the points, flat outside the first and last one.  It is
applied to brightness and every channel is scaled alike, so colours keep their hue.  A raised black point
(a first point above 0) is added to the channels as grey.  A pixel that would exceed 1 is scaled down as
a whole.

Saturation: distance from the luminance times the factor.  A boost is held back in the darkest sky, rising
smoothly with brightness, so that noise is not coloured.  A grey picture is left as it is.
"""
from __future__ import annotations

import numpy as np

LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)    # as colour.LUMA
STRAIGHT = ((0.0, 0.0), (1.0, 1.0))
MAX_POINTS = 24
LUT_N = 4096                  # steps of the curve's table (values in between are interpolated)
SKY_WEIGHT = 0.15             # share of a saturation boost that the sky itself gets
SKY_RAMP = 0.35               # a boost is complete at sky + this much of the way to white
BLOCK = 128                   # rows worked on at a time


def normalize(f: dict | None) -> dict | None:
    """Clean settings {on, saturation, curve}, or None when they change nothing (or are switched off).
    ValueError if they cannot be read."""
    if not f:
        return None
    try:
        if not f.get("on", True):
            return None
        sat = float(f.get("saturation", 1.0))
        pts = [(float(x), float(y)) for x, y in (f.get("curve") or STRAIGHT)]
    except (TypeError, ValueError, AttributeError):
        raise ValueError("The finishing touches are not valid: press Reset in that section")
    if not np.isfinite([sat, *np.ravel(pts)]).all():
        raise ValueError("The finishing touches are not valid: press Reset in that section")
    sat = round(min(max(sat, 0.0), 2.0), 3)
    curve: list[list[float]] = []
    for x, y in sorted((min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)) for x, y in pts):
        if curve and x - curve[-1][0] < 1e-4:
            continue
        y = max(y, curve[-1][1]) if curve else y             # never falling
        curve.append([round(x, 5), round(y, 5)])
    if len(curve) < 2 or len(curve) > MAX_POINTS:
        curve = [list(p) for p in STRAIGHT]
    if sat == 1.0 and is_straight(curve):
        return None
    return {"on": True, "saturation": sat, "curve": curve}


def is_straight(curve) -> bool:
    return (curve[0][0] <= 0 and curve[-1][0] >= 1 and all(abs(x - y) < 1e-9 for x, y in curve))


def describe(f: dict) -> str:
    pts = " ".join(f"({x:g}, {y:g})" for x, y in f["curve"])
    return (f"saturation {f['saturation']:g}; brightness curve " +
            ("straight (none)" if is_straight(f["curve"]) else f"through {pts}"))


def curve_values(curve, x: np.ndarray) -> np.ndarray:
    """The curve at x (float64)."""
    px, py = np.array(curve, np.float64).T
    h = np.diff(px)
    d = np.diff(py) / h
    m = np.concatenate([d[:1], (d[:-1] + d[1:]) / 2, d[-1:]])
    for k in range(len(d)):                     # Fritsch-Carlson: slopes that cannot overshoot
        if d[k] <= 0:
            m[k] = m[k + 1] = 0.0
            continue
        a, b = m[k] / d[k], m[k + 1] / d[k]
        r = a * a + b * b
        if r > 9:
            t = 3 / np.sqrt(r)
            m[k], m[k + 1] = t * a * d[k], t * b * d[k]
    x = np.clip(np.asarray(x, np.float64), px[0], px[-1])
    i = np.clip(np.searchsorted(px, x, side="right") - 1, 0, len(d) - 1)
    t = (x - px[i]) / h[i]
    t2, t3 = t * t, t * t * t
    y = ((2 * t3 - 3 * t2 + 1) * py[i] + (t3 - 2 * t2 + t) * h[i] * m[i]
         + (-2 * t3 + 3 * t2) * py[i + 1] + (t3 - t2) * h[i] * m[i + 1])
    return np.clip(y, 0.0, 1.0)


def table(curve) -> np.ndarray:
    y = curve_values(curve, np.linspace(0.0, 1.0, LUT_N + 1))
    return np.append(y, y[-1]).astype(np.float32)


def _lookup(lut: np.ndarray, v: np.ndarray) -> np.ndarray:
    x = np.clip(v, 0.0, 1.0) * np.float32(LUT_N)
    i = x.astype(np.int32)
    x -= i
    a = lut[i]
    x *= lut[i + 1] - a
    x += a
    return x


def _luma(a: np.ndarray) -> np.ndarray:
    if a.shape[0] != 3:
        return a[0]
    out = a[0] * LUMA[0]
    out += a[1] * LUMA[1]
    out += a[2] * LUMA[2]
    return out


def sky_level(picture: np.ndarray) -> float:
    """The brightness of the sky: the median over the pixels that hold anything."""
    step = max(1, max(picture.shape[-2:]) // 700)
    y = _luma(np.asarray(picture[:, ::step, ::step], np.float32))
    y = y[y > 1 / 255]
    return float(min(max(np.median(y), 0.02), 0.6)) if y.size else 0.2


def apply(picture: np.ndarray, f: dict | None, sky: float | None = None) -> np.ndarray:
    """Curve, then saturation, on a (C, H, W) float32 picture in 0..1, in place (a block at a time).
    f: from normalize().  Judge it on the whole picture: cut a crop afterwards."""
    if not f:
        return picture
    C = picture.shape[0]
    colour = C == 3
    lut = None if is_straight(f["curve"]) else table(f["curve"])
    boost = np.float32(f["saturation"] - 1.0) if colour else np.float32(0)
    if lut is None and not boost:
        return picture
    if boost > 0:
        sky = sky_level(picture) if sky is None else sky
        lo = float(curve_values(f["curve"], [sky])[0])
        lo = min(max(lo, 0.02), 0.6)
        width = np.float32(SKY_RAMP * (1.0 - lo))
    for y0 in range(0, picture.shape[1], BLOCK):
        a = picture[:, y0:y0 + BLOCK]                        # a view
        if lut is not None:
            lum = _luma(a) if colour else a[0].copy()
            v = _lookup(lut, lum)
            v -= lut[0]
            np.maximum(lum, 1e-6, out=lum)
            v /= lum                                         # one factor for every channel
            a *= v
            a += lut[0]
            peak = a.max(0)
            np.maximum(peak, 1.0, out=peak)
            a /= peak
            del lum, v, peak
        if boost:
            lum = _luma(a)
            if boost > 0:
                t = np.clip((lum - np.float32(lo)) / width, 0.0, 1.0)
                k = t * t * (3 - 2 * t)
                del t
                k *= np.float32(1 - SKY_WEIGHT) * boost
                k += np.float32(SKY_WEIGHT) * boost + 1
                # no further than the first channel to reach 0 or 1, so the hue stays
                up = a.max(0) - lum
                np.minimum(k, np.where(up > 1e-6, (1 - lum) / np.maximum(up, 1e-6), 9), out=k)
                down = lum - a.min(0)
                np.minimum(k, np.where(down > 1e-6, lum / np.maximum(down, 1e-6), 9), out=k)
                np.maximum(k, 1.0, out=k)
                del up, down
            else:
                k = 1 + boost
            a -= lum
            a *= k
            a += lum
            np.clip(a, 0.0, 1.0, out=a)
    return picture


def histogram(picture: np.ndarray, bins: int = 256) -> dict:
    """Brightness histogram of a finished picture (log counts, 0..1) for the curve box."""
    y = _luma(np.asarray(picture, np.float32))
    n = np.log1p(np.histogram(np.clip(y, 0, 1), bins=bins, range=(0, 1))[0].astype(np.float64))
    return {"hist": [round(float(v), 3) for v in n / max(n.max(), 1e-9)], "sky": sky_level(picture)}
