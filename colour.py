"""Meteor colour tools: display stretch, measurement, calibration and per-meteor
linear adjustments (see docs/meteor-colour-design.md).

All images are float32 (C, H, W), linear, C = 3 (RGB) or 1.  Per-meteor work
runs on bounding-box crops around each streak, never on full frames.

Per-meteor operations (calibration gains, chroma smoothing, brightness,
saturation) are linear: weighted averages or linear mixes of the data.  Only
`arcsinh_stretch` is non-linear, and it is for display / stretched export only.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

import numpy as np
from scipy import ndimage as ndi
from scipy.signal import fftconvolve

from meteor_layer import soft_mask

#: Rec.709 luma weights, used to normalise calibration gains.
LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)
#: A pixel counts as clipped when any channel of the source frame reaches this.
CLIP_LEVEL = 0.98


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
@dataclass
class _Line:
    """Minimal stand-in for detect.Streak, as used by meteor_layer.soft_mask."""
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    accepted: bool = True


def _get(streak: Any, key: str, default: Any = None) -> Any:
    """Read a field from a dict or a Streak-like object."""
    if isinstance(streak, Mapping):
        v = streak.get(key, default)
    else:
        v = getattr(streak, key, default)
    return default if v is None else v


def _line(streak: Any) -> _Line:
    return _Line(float(_get(streak, "x1")), float(_get(streak, "y1")),
                 float(_get(streak, "x2")), float(_get(streak, "y2")),
                 float(_get(streak, "width", 3.0)), bool(_get(streak, "accepted", True)))


def _crop_box(s: _Line, shape: tuple[int, int], radius: float,
              extend: float = 0.0) -> tuple[slice, slice] | None:
    """Bounding box (ys, xs) of the capsule of `radius`, ends lengthened by `extend`."""
    H, W = shape
    d = np.array([s.x2 - s.x1, s.y2 - s.y1], float)
    L = float(np.hypot(*d)) or 1.0
    u = d / L * extend
    xs = (s.x1 - u[0], s.x2 + u[0])
    ys = (s.y1 - u[1], s.y2 + u[1])
    x0, x1 = int(max(min(xs) - radius, 0)), int(min(max(xs) + radius + 1, W))
    y0, y1 = int(max(min(ys) - radius, 0)), int(min(max(ys) + radius + 1, H))
    if x1 <= x0 or y1 <= y0:
        return None
    return slice(y0, y1), slice(x0, x1)


def _shifted(s: _Line, box: tuple[slice, slice]) -> _Line:
    ox, oy = box[1].start, box[0].start
    return _Line(s.x1 - ox, s.y1 - oy, s.x2 - ox, s.y2 - oy, s.width, s.accepted)


def _luma(x: np.ndarray) -> np.ndarray:
    """Luminance of a (C, ...) array: Rec.709 weights for RGB, else channel mean."""
    return np.tensordot(LUMA, x, 1) if x.shape[0] == 3 else x.mean(0)


def _clipped(frame_crop: np.ndarray | None) -> np.ndarray | None:
    return None if frame_crop is None else (frame_crop >= CLIP_LEVEL).any(0)


def _axes(s: _Line, xx: np.ndarray, yy: np.ndarray) -> tuple[np.ndarray, np.ndarray, float]:
    """(t, v, length): t = 0..1 head->tail, v = signed distance across, for pixel coords."""
    d = np.array([s.x2 - s.x1, s.y2 - s.y1], np.float32)
    L = float(np.hypot(*d)) or 1.0
    u = d / L
    along = (xx - s.x1) * u[0] + (yy - s.y1) * u[1]
    across = -(xx - s.x1) * u[1] + (yy - s.y1) * u[0]
    return along / L, across, L


# --------------------------------------------------------------------------
# display stretch
# --------------------------------------------------------------------------
def arcsinh_stretch(data: np.ndarray, black: float | np.ndarray, stretch: float,
                    white: float = 1.0, chunk_rows: int = 256,
                    gains: np.ndarray | list | None = None) -> np.ndarray:
    """Colour-preserving arcsinh stretch (like PixInsight ArcsinhStretch).

    Subtract `black` (scalar or per channel), normalise by `white - black`, then
    scale every channel of a pixel by asinh(stretch*L) / (asinh(stretch)*L), L the
    pixel luminance (channel mean), so colour ratios are unchanged.  A pixel whose
    brightest channel then exceeds 1 is scaled down as a whole (hue kept) rather
    than clipped per channel.  Returns float32 in [0, 1].  Processed in row chunks.
    `gains` (per channel, optional): multiplied in after the black subtraction and before
    the arcsinh (white balance), so colour ratios change once, then are preserved."""
    data = np.asarray(data, np.float32)
    C, H, W = data.shape
    b = np.broadcast_to(np.asarray(black, np.float32).reshape(-1, 1, 1), (C, 1, 1))
    g = None if gains is None else np.broadcast_to(np.asarray(gains, np.float32).reshape(-1, 1, 1), (C, 1, 1))
    span = max(float(white) - float(b.mean()), 1e-12)
    s = max(float(stretch), 1e-6)
    norm = 1.0 / np.arcsinh(np.float32(s))
    out = np.empty((C, H, W), np.float32)
    for y in range(0, H, chunk_rows):
        x = data[:, y:y + chunk_rows] - b
        np.maximum(x, 0, out=x)
        if g is not None:
            x *= g
        x /= span
        L = x.mean(0)
        with np.errstate(divide="ignore", invalid="ignore"):
            k = np.arcsinh(s * L) * norm / L
        k = np.where(L > 1e-12, k, s * norm)          # limit L -> 0
        x *= k
        peak = x.max(0)
        x /= np.maximum(peak, 1.0)
        out[:, y:y + chunk_rows] = x
    return out


def _sky(data: np.ndarray, sub: int = 8) -> tuple[np.ndarray, np.ndarray]:
    """Per-channel (median, sigma from MAD) of non-zero pixels, subsampled."""
    s = data[:, ::sub, ::sub]
    med, sig = [], []
    for c in range(s.shape[0]):
        v = s[c][s[c] > 0]
        if v.size == 0:
            med.append(0.0)
            sig.append(0.0)
            continue
        m = float(np.median(v))
        med.append(m)
        sig.append(1.4826 * float(np.median(np.abs(v - m))))
    return np.array(med, np.float32), np.array(sig, np.float32)


def solve_stretch(sky_above_black: float, target: float = 0.2) -> float:
    """Arcsinh factor s such that asinh(s x)/asinh(s) = target for x = sky level above black
    (0..1 units).  The ratio rises monotonically with s, so bisect (geometrically)."""
    x = max(float(sky_above_black), 1e-9)
    lo, hi = 1e-3, 1e9
    for _ in range(100):
        mid = np.sqrt(lo * hi)
        if np.arcsinh(mid * x) / np.arcsinh(mid) < target:
            lo = mid
        else:
            hi = mid
    return float(np.sqrt(lo * hi))


def sky_after_stretch(sky_above_black: float, stretch: float) -> float:
    """Inverse of solve_stretch: where the sky ends up (0..1) for a given factor."""
    return float(np.arcsinh(stretch * max(float(sky_above_black), 1e-9)) / np.arcsinh(stretch))


def sample_patch(data: np.ndarray, x: int, y: int, r: int = 12, clip: float = 3.0) -> dict:
    """Per-channel (median, robust sigma) of the (2r+1)^2 patch centred on (x, y).

    Zero pixels (registration borders) are ignored; stars/outliers are rejected by iterative
    sigma clipping around the median (MAD-based sigma)."""
    C, H, W = data.shape
    x0, x1 = max(0, x - r), min(W, x + r + 1)
    y0, y1 = max(0, y - r), min(H, y + r + 1)
    if x1 <= x0 or y1 <= y0:
        raise ValueError("Patch is outside the image")
    med, sig, used = [], [], []
    for c in range(C):
        v = np.asarray(data[c, y0:y1, x0:x1], np.float64).ravel()
        v = v[(v > 0) & np.isfinite(v)]
        if v.size < 25:
            raise ValueError("Patch has too few valid pixels (outside the registered area?)")
        for _ in range(8):
            m = float(np.median(v))
            sg = 1.4826 * float(np.median(np.abs(v - m)))
            keep = np.abs(v - m) <= clip * max(sg, 1e-12)
            if keep.all() or keep.sum() < 25:
                break
            v = v[keep]
        med.append(float(np.median(v)))
        sig.append(1.4826 * float(np.median(np.abs(v - med[-1]))))
        used.append(int(v.size))
    return {"median": med, "sigma": sig, "n": used, "box": [x0, y0, x1, y1]}


def auto_stretch_params(data: np.ndarray, target: float = 0.2,
                        black_sigmas: float = 2.5, neutral: dict | None = None) -> dict:
    """Automatic settings from a master / background-rich image.

    black: per channel, `black_sigmas` robust sigmas (MAD) below the sky median.
    stretch: solved so the sky median (above black) maps to `target` after the stretch.
    `neutral` (from neutralize_params): use its black and gains; the sky level above black
    is then measured after the gains."""
    med, sig = _sky(np.asarray(data, np.float32))
    if neutral is not None:
        black = np.asarray(neutral["black"], np.float32)
        x = float(np.mean((med - black) * np.asarray(neutral["gains"], np.float32)))
    else:
        black = np.maximum(med - black_sigmas * sig, 0.0)
        x = float(np.mean(med - black))                    # sky level above black
    out = {"black": [float(v) for v in black], "stretch": solve_stretch(x, target)}
    if neutral is not None:
        out["gains"] = [float(v) for v in neutral["gains"]]
    return out


def _star_colours(data: np.ndarray, max_stars: int = 400) -> np.ndarray | None:
    """Per-star colour fractions (N, C) and flux weights of bright, unsaturated, isolated
    stars of `data`, from background-subtracted aperture photometry (the same star finder
    and apertures as colour_gains).  Returns (N, C+1): fractions then the total flux, or None."""
    C, H, W = data.shape
    lum = data.mean(0)
    sm = ndi.gaussian_filter(lum, 1.5)
    resid = sm - _background(sm)
    valid = ndi.minimum_filter(lum, size=25) > 0
    sig = 1.4826 * float(np.median(np.abs(resid[::4, ::4])))
    peak = (resid == ndi.maximum_filter(resid, size=25)) & (resid > 12 * sig) & valid
    cand = np.argwhere(peak)
    r_ = 14
    cand = cand[(cand[:, 0] >= r_) & (cand[:, 0] < H - r_) & (cand[:, 1] >= r_) & (cand[:, 1] < W - r_)]
    if len(cand) == 0:
        return None
    cand = cand[data[:, cand[:, 0], cand[:, 1]].max(0) < 0.85]
    if len(cand) < 8:
        return None
    order = np.argsort(-resid[cand[:, 0], cand[:, 1]])
    cand = cand[order][:max_stars * 2]
    offs = np.arange(-r_, r_ + 1)
    py = cand[:, 0, None, None] + offs[None, :, None]
    px = cand[:, 1, None, None] + offs[None, None, :]
    yy, xx = np.mgrid[-r_:r_ + 1, -r_:r_ + 1]
    rr = np.hypot(yy, xx)
    ap, ann = rr <= 4.5, (rr >= 9) & (rr <= 13)
    p = data[:, py, px]
    bg = np.median(p[..., ann], axis=-1)
    flux = (p[..., ap] - bg[..., None]).sum(-1)
    scat = 1.4826 * np.median(np.abs(p[..., ann] - bg[..., None]), axis=-1)
    spill = np.abs(p[..., ann].max(-1) - bg) > 8 * np.maximum(scat, 1e-9) + 0.15 * np.maximum(flux, 0) / ap.sum()
    good = ~spill.any(0) & (flux > 0).all(0)
    flux = flux[:, good][:, :max_stars]
    if flux.shape[1] < 8:
        return None
    tot = flux.sum(0)
    return np.concatenate([(flux / tot).T, tot[:, None]], axis=1)


def neutralize_params(data: np.ndarray, black_sigmas: float = 2.5, max_stars: int = 400) -> dict:
    """Base white balance for stretched pictures of `data` (C, H, W, a master or median).

    gains: per channel, so the flux-weighted average colour of bright unsaturated stars is
    white (equal channels), normalised so their Rec.709-weighted mean is 1.  black: per
    channel, chosen so that (sky median - black) * gain is the same in every channel, i.e. the
    sky background is neutral; the common headroom is `black_sigmas` mean sky sigmas (after
    the gains), like auto_stretch_params.  Apply as: max(v - black, 0) * gain, then arcsinh.
    Returns {'black', 'gains', 'stars', 'sky', 'headroom', 'source'}; with too few stars the
    gains are 1 (source 'sky only')."""
    data = np.asarray(data, np.float32)
    C = data.shape[0]
    med, sig = _sky(data)
    gains = np.ones(C, np.float64)
    n_st, source, rms = 0, "sky only", None
    sc = _star_colours(data, max_stars) if C == 3 else None
    if sc is not None:
        frac, w = sc[:, :C], sc[:, C]
        sel = np.ones(len(frac), bool)
        f = np.median(frac, axis=0)
        for _ in range(5):                                   # sigma-clip, flux-weighted mean
            dev = np.log(frac / f)
            s_ = 1.4826 * np.median(np.abs(dev[sel] - np.median(dev[sel], axis=0))) + 1e-6
            sel = (np.abs(dev) < 3 * s_).all(1)
            if sel.sum() < 6:
                sel = np.ones(len(frac), bool)
                break
            f = (frac[sel] * w[sel, None]).sum(0) / w[sel].sum()
        g = 1.0 / np.maximum(f, 1e-6)
        gains = g / float(LUMA @ g)
        n_st, source = int(sel.sum()), "stars"
        rms = float(np.sqrt(np.mean((np.log(frac[sel] * gains) - np.log(frac[sel] * gains).mean(1, keepdims=True)) ** 2)))
    head = float(black_sigmas * np.mean(sig * gains))
    head = max(head, 1e-9)
    black = np.maximum(med - head / gains, 0.0)
    out = {"black": [float(v) for v in black], "gains": [float(v) for v in gains], "stars": n_st,
           "sky": [float(v) for v in med], "headroom": head, "source": source}
    if rms is not None:
        out["star_scatter"] = rms
    return out


# --------------------------------------------------------------------------
# histogram
# --------------------------------------------------------------------------
def histogram(data: np.ndarray, bins: int = 256, log: bool = False,
              region: tuple[int, int, int, int] | None = None, subsample: int = 4,
              value_range: tuple[float, float] = (0.0, 1.0)) -> dict:
    """Per-channel histogram of a (C, H, W) image (or `region` = (x0, y0, x1, y1)).

    Returns {'channels', 'r','g','b' (or 'k'), 'lum', 'edges', 'median', 'mad',
    'clipped_low', 'clipped_high'}.  Counts are log10(1 + n) when `log`.  `mad` is the
    raw median absolute deviation; clipped fractions are ==0 and >=0.999 (zeros
    include registration borders).  `subsample` is the pixel stride."""
    C = data.shape[0]
    if region is not None:
        x0, y0, x1, y1 = region
        data = data[:, y0:y1, x0:x1]
    sub = np.asarray(data[:, ::subsample, ::subsample], np.float32)
    names = ["r", "g", "b"] if C == 3 else ["k"]
    edges = np.linspace(*value_range, bins + 1)
    out: dict[str, Any] = {"channels": names, "edges": edges.tolist()}
    med, mad, lo, hi = [], [], [], []
    for c in range(C):
        v = sub[c].ravel()
        n = np.histogram(np.clip(v, *value_range), bins=edges)[0].astype(np.float64)
        out[names[c]] = (np.log10(1 + n) if log else n).tolist()
        m = float(np.median(v)) if v.size else 0.0
        med.append(m)
        mad.append(float(np.median(np.abs(v - m))) if v.size else 0.0)
        lo.append(float(np.mean(v == 0)) if v.size else 0.0)
        hi.append(float(np.mean(v >= 0.999)) if v.size else 0.0)
    n = np.histogram(np.clip(sub.mean(0).ravel(), *value_range), bins=edges)[0].astype(np.float64)
    out["lum"] = (np.log10(1 + n) if log else n).tolist()
    out.update(median=med, mad=mad, clipped_low=lo, clipped_high=hi)
    return out


# --------------------------------------------------------------------------
# colour measurement
# --------------------------------------------------------------------------
def measure_colour(layer: np.ndarray, streak: Any, frame: np.ndarray | None = None,
                   sections: int = 8, width_factor: float = 2.0) -> dict:
    """Colour of one meteor from its background-subtracted `layer`.

    Sums each channel across the trail width (|across| <= width_factor*width/2) and
    along the whole trail, skipping pixels where `frame` is clipped.  'rgb' sums to 1
    (None if there is no signal).  'profile' has `sections` entries head (x1,y1) to
    tail (x2,y2): {'t','rgb','flux'}.  'flux' is the summed signal over all channels,
    'clipped_fraction' the fraction of the trail's flux-bearing pixels that were clipped."""
    s = _line(streak)
    C = layer.shape[0]
    hw = max(width_factor * s.width / 2.0, 2.0)
    box = _crop_box(s, layer.shape[1:], hw + 2)
    empty = {"rgb": None, "profile": [{"t": (i + .5) / sections, "rgb": None, "flux": 0.0}
                                      for i in range(sections)],
             "clipped_fraction": 0.0, "flux": 0.0}
    if box is None:
        return empty
    crop = np.asarray(layer[(slice(None),) + box], np.float32)
    clip = _clipped(None if frame is None else frame[(slice(None),) + box])
    yy, xx = np.mgrid[box[0], box[1]].astype(np.float32)
    t, v, _ = _axes(s, xx, yy)
    inside = (np.abs(v) <= hw) & (t >= 0) & (t <= 1)
    bearing = inside & (crop.sum(0) > 0)
    nb = int(bearing.sum())
    clipped_frac = float((bearing & clip).sum() / nb) if (clip is not None and nb) else 0.0
    good = inside if clip is None else inside & ~clip
    sec = np.minimum((t * sections).astype(int), sections - 1)
    idx = sec[good]
    sums = np.stack([np.bincount(idx, crop[c][good], sections) for c in range(C)])  # (C, sections)

    def norm(v3: np.ndarray) -> list[float] | None:
        tot = float(v3.sum())
        return [float(x) / tot for x in v3] if tot > 0 else None

    total = sums.sum(1)
    return {"rgb": norm(total),
            "profile": [{"t": (i + .5) / sections, "rgb": norm(sums[:, i]),
                         "flux": float(sums[:, i].sum())} for i in range(sections)],
            "clipped_fraction": clipped_frac, "flux": float(total.sum())}


# --------------------------------------------------------------------------
# colour calibration against the master
# --------------------------------------------------------------------------
def _background(lum: np.ndarray, block: int = 64) -> np.ndarray:
    """Smooth background map: block medians, upsampled bilinearly."""
    H, W = lum.shape
    h, w = H // block, W // block
    blocks = lum[:h * block, :w * block].reshape(h, block, w, block)[:, ::4, :, ::4]
    med = np.median(blocks.transpose(0, 2, 1, 3).reshape(h, w, -1), axis=2)
    return ndi.zoom(med, (H / h, W / w), order=1, mode="nearest")[:H, :W].astype(np.float32)


def colour_gains(frame: np.ndarray, master: np.ndarray, max_stars: int = 400) -> dict | None:
    """Per-channel gains mapping `frame` star colours onto `master` (same pixels).

    Bright, unsaturated, isolated stars are found on the master; each channel gets
    local-background-subtracted aperture photometry in both images; the gain is a
    robust (sigma-clipped, flux-weighted) fit of master/frame flux ratios.  Gains are
    normalised so their Rec.709-weighted mean is 1 (colour only, not brightness).
    Returns {'gains', 'stars', 'rms'} or None (mono, shape mismatch, too few stars)."""
    if frame.shape != master.shape or frame.shape[0] != 3:
        return None
    _, H, W = master.shape
    lum = master.mean(0)
    sm = ndi.gaussian_filter(lum, 1.5)
    resid = sm - _background(sm)
    valid = ndi.minimum_filter(lum, size=25) > 0                  # away from borders
    sig = 1.4826 * float(np.median(np.abs(resid[::4, ::4])))
    peak = (resid == ndi.maximum_filter(resid, size=25)) & (resid > 12 * sig) & valid
    fl = frame.mean(0)
    cand = np.argwhere(peak)
    r_ = 14
    cand = cand[(cand[:, 0] >= r_) & (cand[:, 0] < H - r_) & (cand[:, 1] >= r_) & (cand[:, 1] < W - r_)]
    if len(cand) == 0:
        return None
    # unsaturated in both images
    cy, cx = cand[:, 0], cand[:, 1]
    ok = (master[:, cy, cx].max(0) < 0.85) & (frame[:, cy, cx].max(0) < 0.85)
    cand = cand[ok]
    if len(cand) < 8:
        return None
    order = np.argsort(-resid[cand[:, 0], cand[:, 1]])
    cand = cand[order][:max_stars * 2]
    offs = np.arange(-r_, r_ + 1)
    py = cand[:, 0, None, None] + offs[None, :, None]
    px = cand[:, 1, None, None] + offs[None, None, :]
    yy, xx = np.mgrid[-r_:r_ + 1, -r_:r_ + 1]
    rr = np.hypot(yy, xx)
    ap, ann = rr <= 4.5, (rr >= 9) & (rr <= 13)

    def photometry(img: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        p = img[:, py, px]                                        # (C, N, P, P)
        bg = np.median(p[..., ann], axis=-1)                      # (C, N)
        flux = (p[..., ap] - bg[..., None]).sum(-1)
        # isolation: annulus must be clean (scatter near the noise level)
        scat = 1.4826 * np.median(np.abs(p[..., ann] - bg[..., None]), axis=-1)
        spill = np.abs(p[..., ann].max(-1) - bg) > 8 * np.maximum(scat, 1e-9) + 0.15 * np.maximum(flux, 0) / ap.sum()
        return flux, spill.any(0)

    fm, spill_m = photometry(master)
    ff, spill_f = photometry(frame)
    good = ~spill_m & ~spill_f & (fm > 0).all(0) & (ff > 0).all(0)
    fm, ff = fm[:, good], ff[:, good]
    if fm.shape[1] < 8:
        return None
    n = min(fm.shape[1], max_stars)
    fm, ff = fm[:, :n], ff[:, :n]
    ratio = fm / ff                                               # (3, N)
    w = fm.mean(0)
    sel = np.ones(n, bool)
    g = np.median(ratio, axis=1)
    for _ in range(5):                                            # sigma-clip, flux-weighted mean
        dev = np.log(ratio / g[:, None])
        s_ = 1.4826 * np.median(np.abs(dev[:, sel] - np.median(dev[:, sel], axis=1, keepdims=True))) + 1e-6
        sel = (np.abs(dev) < 3 * s_).all(0)
        if sel.sum() < 6:
            return None
        g = (ratio[:, sel] * w[sel]).sum(1) / w[sel].sum()
    g = g / float(LUMA @ g)
    rms = _rel_rms(ratio[:, sel], g)
    return {"gains": [float(x) for x in g], "stars": int(sel.sum()), "rms": rms}


def _rel_rms(ratio: np.ndarray, g: np.ndarray) -> float:
    """Residual scatter (relative) of the per-star ratios about the fitted gains,
    after removing each star's own overall scale (transparency / flux error)."""
    r = ratio / g[:, None]
    r = r / (LUMA[:, None] * r).sum(0, keepdims=True)
    return float(np.sqrt(np.mean((r - 1.0) ** 2)))


# --------------------------------------------------------------------------
# per-meteor linear adjustments
# --------------------------------------------------------------------------
def _along_kernel(angle: float, sig_along: float, sig_across: float) -> np.ndarray:
    """Normalised anisotropic Gaussian kernel elongated along `angle` (radians, image coords)."""
    half = int(np.ceil(3 * max(sig_along, sig_across)))
    y, x = np.mgrid[-half:half + 1, -half:half + 1].astype(np.float32)
    u = x * np.cos(angle) + y * np.sin(angle)
    v = -x * np.sin(angle) + y * np.cos(angle)
    k = np.exp(-0.5 * ((u / sig_along) ** 2 + (v / sig_across) ** 2))
    return (k / k.sum()).astype(np.float32)


def _smooth_chroma_crop(crop: np.ndarray, s: _Line, strength: float,
                        exclude: np.ndarray | None = None) -> np.ndarray:
    """Chroma smoothing of a layer crop (pure function).  chroma = channel / L;
    smoothed chroma = G*channel / G*L, i.e. luminance-weighted averaging along the
    trail; recombined as chroma * L so each pixel keeps its own luminance.
    `exclude` (bool) removes pixels (e.g. clipped cores) from the colour estimate."""
    if strength <= 0:
        return crop
    angle = np.arctan2(s.y2 - s.y1, s.x2 - s.x1)
    k = _along_kernel(float(angle), max(6.0 * strength, 1e-3), 1.0)
    pos = np.maximum(crop, 0)
    L = pos.mean(0)
    wL = L if exclude is None else np.where(exclude, 0.0, L)
    den = fftconvolve(wL, k, mode="same")
    floor = 1e-3 * float(den.max()) if den.size else 0.0
    out = np.empty_like(crop)
    for c in range(crop.shape[0]):
        num = fftconvolve(pos[c] if exclude is None else np.where(exclude, 0.0, pos[c]), k, mode="same")
        chroma = np.where(den > floor, num / np.maximum(den, 1e-30), 1.0)
        out[c] = chroma * L
    # where there is no usable colour estimate, keep the original pixels
    return np.where((den > floor)[None], out, crop).astype(np.float32)


def smooth_chroma(layer: np.ndarray, streak: Any, strength: float = 1.0, pad: float = 8.0,
                  extend: float = 15.0, feather: float = 3.0) -> np.ndarray:
    """Smooth colour (not luminance) along one trail, inside that streak's capsule only.

    Along-trail sigma is 6*strength px, across-trail 1 px.  Blended with the capsule
    weight so the edges stay seamless.  Returns a new layer."""
    out = layer.copy()
    s = _line(streak)
    box = _box_for(s, layer.shape[1:], pad, extend, feather, margin=int(np.ceil(18 * strength)) + 2)
    if box is None:
        return out
    m = soft_mask(layer[0, box[0], box[1]].shape, [_shifted(s, box)], pad, extend, feather)
    crop = layer[(slice(None),) + box]
    out[(slice(None),) + box] = crop + m * (_smooth_chroma_crop(crop, _shifted(s, box), strength) - crop)
    return out


def _box_for(s: _Line, shape: tuple[int, int], pad: float, extend: float, feather: float,
             margin: int = 0) -> tuple[slice, slice] | None:
    r = max(s.width, 3.0) * 1.5 + pad + 3 * feather + margin
    return _crop_box(s, shape, r, extend)


def _saturate(rgb: np.ndarray, sat: float) -> np.ndarray:
    """out = L + s*(rgb - L) with L the luminance; s is reduced per pixel if needed
    so no channel goes below zero."""
    L = _luma(rgb)[None]
    if sat <= 1.0:
        return L + sat * (rgb - L)
    low = np.minimum(rgb.min(0, keepdims=True), L)
    with np.errstate(divide="ignore", invalid="ignore"):
        s_max = np.where(L - low > 1e-12, L / (L - low), np.inf)
    s = np.minimum(sat, s_max)
    return L + s * (rgb - L)


def _core_tint(crop: np.ndarray, frame_crop: np.ndarray, s: _Line, rgb_profile: dict) -> np.ndarray:
    """Re-colour pixels where the frame is clipped with the measured unclipped trail
    colour (interpolated along the trail), keeping each pixel's luminance."""
    clip = _clipped(frame_crop)
    if clip is None or not clip.any():
        return crop
    prof = [(p["t"], p["rgb"]) for p in rgb_profile["profile"] if p["rgb"] is not None]
    glob = rgb_profile["rgb"]
    if glob is None:
        return crop
    H, W = clip.shape
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    t, _, _ = _axes(s, xx, yy)
    if len(prof) >= 2:
        ts = np.array([p[0] for p in prof])
        target = np.stack([np.interp(t, ts, [p[1][c] for p in prof]) for c in range(3)])
    else:
        target = np.broadcast_to(np.array(glob, np.float32)[:, None, None], crop.shape)
    L = crop.mean(0)
    tinted = 3.0 * target * L[None]                  # channel mean == L
    w = np.clip(ndi.gaussian_filter(clip.astype(np.float32), 1.0) * 1.5, 0, 1)
    w = np.maximum(w, clip)
    return crop + w[None] * (tinted - crop)


def apply_adjustments(layer: np.ndarray, streaks: list, frame: np.ndarray | None = None,
                      gains: list[float] | None = None, global_mode: str = "auto",
                      pad: float = 8.0, extend: float = 15.0, feather: float = 3.0) -> np.ndarray:
    """Return a new layer with each meteor adjusted inside its own soft capsule.

    Per streak, mode = streak['colour_mode'] or `global_mode`:
      'none'   - pixels untouched;
      'auto'   - `gains` (if given), then chroma smoothing (streak['smooth'], default 1);
      'manual' - auto, then optional core tint (streak['core_tint']), saturation
                 (streak['saturation']) and brightness (streak['gain']), default 1.
    Edits are blended by the capsule weight (soft_mask with pad/extend/feather), so
    edges are seamless.  Output is >= 0, float32 and zero where the input is zero."""
    out = np.asarray(layer, np.float32).copy()
    C = out.shape[0]
    g = None if gains is None or C != 3 else np.asarray(gains, np.float32).reshape(3, 1, 1)
    for st in streaks:
        s = _line(st)
        mode = _get(st, "colour_mode") or global_mode
        if mode == "none" or not s.accepted:
            continue
        smooth = float(_get(st, "smooth", 1.0))
        box = _box_for(s, out.shape[1:], pad, extend, feather, margin=int(np.ceil(18 * max(smooth, 0))) + 2)
        if box is None:
            continue
        sl = (slice(None),) + box
        sc = _shifted(s, box)
        m = soft_mask(out[0, box[0], box[1]].shape, [sc], pad, extend, feather)
        if not m.any():
            continue
        src = out[sl]
        x = src * g if g is not None else src.copy()
        fcrop = None if frame is None else np.asarray(frame[sl], np.float32)
        x = _smooth_chroma_crop(x, sc, smooth)
        if mode == "manual":
            if _get(st, "core_tint", False) and fcrop is not None and C == 3:
                meas = measure_colour(src, _shifted_dict(sc), fcrop)
                x = _core_tint(x, fcrop, sc, meas)
            sat = float(_get(st, "saturation", 1.0))
            if sat != 1.0 and C == 3:
                x = _saturate(x, sat)
            x = x * float(_get(st, "gain", 1.0))
        x = np.maximum(x, 0)
        out[sl] = np.maximum(src + m * (x - src), 0)
    return out


def _shifted_dict(s: _Line) -> dict:
    return {"x1": s.x1, "y1": s.y1, "x2": s.x2, "y2": s.y2, "width": s.width}


def describe_settings(streak: Any, global_mode: str = "auto") -> dict:
    """Short summary of what was applied to one meteor, for export metadata."""
    mode = _get(streak, "colour_mode") or global_mode
    d: dict[str, Any] = {"mode": mode}
    if mode == "none":
        return d
    d.update(calibration="master star-colour gains", smooth=float(_get(streak, "smooth", 1.0)))
    if mode == "manual":
        d.update(gain=float(_get(streak, "gain", 1.0)),
                 saturation=float(_get(streak, "saturation", 1.0)))
        if _get(streak, "core_tint", False):
            d["core_tint"] = "estimated from unclipped trail colour"
    return d
