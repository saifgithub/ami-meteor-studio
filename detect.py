"""Meteor / linear streak detection for astro images.

Method (numpy + scipy only):
  1. Build a "signal" map: for rejection maps the rejected fraction; for
     ordinary frames the background-subtracted, noise-normalised luminance
     (clipped so bright stars do not dominate).
  2. Bin it down (block mean) to raise the SNR of faint trails.
  3. Matched-filter with oriented line kernels at many angles (FFT conv).
     A streak responds strongly at ONE angle; stars and noise respond
     roughly equally at all angles, so we use  max(angle) - median(angle).
  4. Threshold that anisotropy map, label connected regions, fit each with
     PCA and keep long, thin ones.
  5. Merge collinear fragments, refine endpoints on full-resolution data.
  6. Optionally estimate the shower radiant: the point the streaks'
     back-extensions converge on (least squares).
"""
from __future__ import annotations

from dataclasses import dataclass, asdict

import warnings

import numpy as np
from scipy import ndimage as ndi
from scipy.signal import fftconvolve


@dataclass
class Streak:
    id: int
    x1: float
    y1: float
    x2: float
    y2: float
    length: float
    angle: float          # degrees, 0 = +x, image coords (y down)
    width: float
    snr: float            # peak anisotropic response, in noise sigmas
    mean_signal: float    # mean signal along the streak (source units)
    line_snr: float       # integrated SNR of the whole trail
    coverage: float       # fraction of the track that is above background
    source: str
    accepted: bool = True
    manual: bool = False
    note: str = ""

    def to_dict(self):
        return {k: (round(v, 3) if isinstance(v, float) else v) for k, v in asdict(self).items()}


@dataclass
class DetectParams:
    bin: int = 4                # block-binning factor
    kernel_len: int = 25        # line kernel length (binned px)
    angles: int = 48            # orientation count over 180°
    threshold: float = 5.0      # anisotropy threshold (sigma)
    min_length: float = 60.0    # minimum streak length (full-res px)
    min_elongation: float = 6.0 # length / width
    merge_angle: float = 4.0    # degrees
    merge_offset: float = 12.0  # perpendicular distance (full-res px)
    merge_gap: float = 400.0    # end-to-end gap (full-res px)
    star_clip: float = 8.0      # clip normal-image signal at this sigma
    edge_margin: int = 24       # ignore detections hugging the border (px)
    min_line_snr: float = 12.0  # keep candidates above this trail SNR
    accept_snr: float = 25.0    # auto-accept candidates above this
    short_length: float = 120.0 # trails shorter than this need review...
    short_accept_snr: float = 60.0  # ...unless their trail SNR is this high
    trail_pop_min: int = 8      # this many short, aligned candidates = trailing
    min_coverage: float = 0.6   # fraction of track above background


def _block_mean(a: np.ndarray, f: int) -> np.ndarray:
    if f <= 1:
        return a.astype(np.float32)
    h, w = (a.shape[0] // f) * f, (a.shape[1] // f) * f
    return a[:h, :w].reshape(h // f, f, w // f, f).mean(axis=(1, 3), dtype=np.float32)


def _robust_sigma(a: np.ndarray) -> tuple[float, float]:
    s = a.ravel()[:: max(1, a.size // 2_000_000)]
    med = float(np.median(s))
    mad = float(np.median(np.abs(s - med))) * 1.4826
    if mad <= 0:
        mad = float(s.std()) or 1e-6
    return med, mad


def signal_map(data: np.ndarray, kind: str, star_clip: float = 8.0,
               reference: np.ndarray | None = None) -> np.ndarray:
    """data is (C,H,W) or (H,W). Returns float32 (H,W) where streaks are > 0."""
    return signal_maps(data, kind, star_clip, reference)[0]


def signal_maps(data: np.ndarray, kind: str, star_clip: float = 8.0,
                reference: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
    """(detection map, measuring map).

    The detection map masks every short or round bright component as a star.
    That also chops a bright trail whose core noise breaks into short pieces,
    so once a trail is found its length and strength are measured on the
    second map, where pieces within a couple of px count as one component and
    a fragmented trail survives as a whole. Detecting on that map instead
    would also unmask faint satellite trails, which the strict mask keeps out.
    """
    lum = data.mean(axis=0, dtype=np.float32) if data.ndim == 3 else data.astype(np.float32)
    if kind == "rejection":
        return lum, lum
    # Registered frames have an empty (exactly 0) border where the frame was
    # shifted; its edge looks like a perfect line, so exclude it.
    invalid = (data == 0).all(axis=0) if data.ndim == 3 else (data == 0)
    has_border = invalid.mean() > 1e-4
    if reference is not None:
        # Difference imaging: a median of the registered set holds the stars
        # but not a single-frame meteor, so subtracting it cancels the stars.
        ref = reference.mean(axis=0, dtype=np.float32) if reference.ndim == 3 else reference.astype(np.float32)
        ok = ~invalid & (ref != 0)
        k = float(np.median(lum[ok][::50]) / max(np.median(ref[ok][::50]), 1e-12))
        lum = lum - k * ref
        invalid = invalid | (ref == 0)
        has_border = invalid.mean() > 1e-4
    if has_border:
        valid_med = float(np.median(lum[~invalid][:: 50]))
        lum = np.where(invalid, valid_med, lum)
    # Ordinary frame: remove smooth background (gradients, Milky Way) on a
    # coarse grid, then normalise by noise and clip stars.
    small = _block_mean(lum, 8)
    bg = ndi.median_filter(small, size=15)
    bg = ndi.zoom(bg, (lum.shape[0] / bg.shape[0], lum.shape[1] / bg.shape[1]), order=1)
    res = lum - bg[: lum.shape[0], : lum.shape[1]]
    _, sig = _robust_sigma(res)
    z = res / sig
    zm = z.copy()
    z[_star_mask(z)] = 0.0
    zm[_star_mask(zm, link=2)] = 0.0
    if has_border:
        bd = ndi.binary_dilation(invalid, iterations=40)
        z[bd] = 0.0
        zm[bd] = 0.0
    return (np.clip(z, -star_clip, star_clip).astype(np.float32),
            np.clip(zm, -star_clip, star_clip).astype(np.float32))


def _star_mask(z: np.ndarray, k: float = 4.0, max_elong: float = 3.0, grow: int = 3,
               link: int = 0) -> np.ndarray:
    """Mask compact bright sources (stars), keeping elongated ones (trails).

    Components above k-sigma are measured by their second moments; anything
    that is short or round is a star and gets masked (dilated a bit to
    cover the halo). A meteor's component is long and thin, so it stays.
    Pixels within `link` px of each other count as one component: noise breaks
    a faint trail's bright core into short pieces, and judged one by one each
    piece looks like a star and the core gets masked out.
    """
    hot = z > k
    if link > 0:
        lab, n = ndi.label(ndi.binary_dilation(hot, iterations=link), structure=np.ones((3, 3)))
        lab = np.where(hot, lab, 0)
    else:
        lab, n = ndi.label(hot, structure=np.ones((3, 3)))
    if n == 0:
        return hot
    idx = np.arange(1, n + 1)
    yy, xx = np.nonzero(lab)
    ll = lab[yy, xx]
    cnt = np.bincount(ll, minlength=n + 1)[1:].astype(np.float64)
    sx = np.bincount(ll, xx, n + 1)[1:] / cnt
    sy = np.bincount(ll, yy, n + 1)[1:] / cnt
    dx = xx - sx[ll - 1]
    dy = yy - sy[ll - 1]
    cxx = np.bincount(ll, dx * dx, n + 1)[1:] / cnt + 1 / 12
    cyy = np.bincount(ll, dy * dy, n + 1)[1:] / cnt + 1 / 12
    cxy = np.bincount(ll, dx * dy, n + 1)[1:] / cnt
    tr, det = cxx + cyy, cxx * cyy - cxy ** 2
    disc = np.sqrt(np.maximum(tr * tr / 4 - det, 0))
    l1, l2 = tr / 2 + disc, np.maximum(tr / 2 - disc, 1e-6)
    major = 4 * np.sqrt(l1)          # ~ full length for a uniform bar
    elong = np.sqrt(l1 / l2)
    trail = (major >= 25) & (elong >= max_elong)
    star_lab = np.zeros(n + 1, bool)
    star_lab[idx] = ~trail
    m = star_lab[lab]
    return ndi.binary_dilation(m, iterations=grow)


def _line_kernel(length: int, angle: float) -> np.ndarray:
    r = length // 2
    k = np.zeros((2 * r + 1, 2 * r + 1), np.float32)
    t = np.linspace(-r, r, 4 * length)
    xs = np.round(r + t * np.cos(angle)).astype(int)
    ys = np.round(r + t * np.sin(angle)).astype(int)
    k[ys, xs] = 1.0
    return k / k.sum()


def anisotropy(sig_small: np.ndarray, p: DetectParams):
    med, s = _robust_sigma(sig_small)
    z = (sig_small - med) / s
    angs = np.linspace(0, np.pi, p.angles, endpoint=False)
    stack = np.empty((p.angles,) + z.shape, np.float32)
    for i, a in enumerate(angs):
        stack[i] = fftconvolve(z, _line_kernel(p.kernel_len, a), mode="same")
    best = stack.argmax(0)
    resp = stack.max(0) - np.median(stack, axis=0)
    rmed, rs = _robust_sigma(resp)
    return (resp - rmed) / rs, angs[best]


def reference_params() -> DetectParams:
    """Defaults for difference images (sub minus median of the set): stars
    cancel, so faint and short trails can be trusted at a lower SNR."""
    return DetectParams(min_line_snr=8.0, accept_snr=13.0, short_length=100.0,
                        short_accept_snr=13.0)


def detect(data: np.ndarray | None, kind: str = "image", params: DetectParams | None = None,
           source: str = "", reference: np.ndarray | None = None,
           signal: np.ndarray | None = None) -> tuple[list[Streak], dict]:
    """`signal`: optional ready-made (H,W) signal map (as signal_map returns); then `data`
    is not used. Used by scan.py, which builds its own difference image."""
    diff = reference is not None or signal is not None
    p = params or (reference_params() if diff else DetectParams())
    if signal is not None:
        full = meas = signal
    else:
        full, meas = signal_maps(data, kind, p.star_clip, reference)
    H, W = full.shape
    small = _block_mean(full, p.bin)
    score, best_ang = anisotropy(small, p)

    mask = score > p.threshold
    mask = ndi.binary_opening(mask, structure=np.ones((2, 2)))
    labels, n = ndi.label(mask, structure=np.ones((3, 3)))
    raw = []
    for i, sl in enumerate(ndi.find_objects(labels), start=1):
        if sl is None:
            continue
        yy, xx = np.nonzero(labels[sl] == i)
        if yy.size < 4:
            continue
        yy = (yy + sl[0].start + 0.5) * p.bin
        xx = (xx + sl[1].start + 0.5) * p.bin
        w = score[sl][labels[sl] == i]
        seg = _fit_segment(xx, yy, w)
        if seg is None:
            continue
        seg["snr"] = float(w.max())
        raw.append(seg)

    segs = _merge(raw, p)
    def refine(s):
        # significance on the strict map (as accepted before), ends on the measuring map
        a = _refine(full, s, kind, robust=diff)
        if meas is full:
            return a
        b = _refine(meas, a, kind, robust=diff)
        b["line_snr"], b["coverage"] = a["line_snr"], a["coverage"]
        return b

    segs = [refine(s) for s in segs]
    segs = _join_refined(segs, p, refine)
    streaks = []
    for s in segs:
        L = float(np.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"]))
        if L < p.min_length:
            continue
        if L / max(s["width"], 1.0) < p.min_elongation:
            continue
        m = p.edge_margin
        if max(s["x1"], s["x2"]) < m or min(s["x1"], s["x2"]) > W - m:
            continue
        if max(s["y1"], s["y2"]) < m or min(s["y1"], s["y2"]) > H - m:
            continue
        ang = float(np.degrees(np.arctan2(s["y2"] - s["y1"], s["x2"] - s["x1"])))
        streaks.append(Streak(
            id=0, x1=s["x1"], y1=s["y1"], x2=s["x2"], y2=s["y2"], length=L, angle=ang,
            width=s["width"], snr=s["snr"], mean_signal=s["mean"], source=source,
            line_snr=s["line_snr"], coverage=s["coverage"],
        ))
    streaks = [s for s in streaks if s.line_snr >= p.min_line_snr and s.coverage >= p.min_coverage]
    streaks = _suppress_duplicates(streaks)
    streaks.sort(key=lambda s: -s.line_snr * np.sqrt(s.length))
    trailing = _trailing_population(streaks, p)
    if trailing:
        streaks = [s for s in streaks if not _in_population(s, trailing, p)]
    for i, s in enumerate(streaks, 1):
        s.id = i
        s.accepted = s.line_snr >= p.accept_snr
        if s.length < p.short_length:
            if s.line_snr < p.short_accept_snr:
                s.accepted = False
            s.note = "short trail: check it is not a star pair or hot pixel"
        if not s.accepted and not s.note:
            s.note = "faint: confirm by eye"
    info = {"shape": [H, W], "kind": kind, "params": asdict(p), "radiant": radiant(streaks),
            "trailing": trailing}
    return streaks, info


def _fit_segment(xx, yy, w):
    w = np.clip(w, 1e-3, None)
    cx, cy = np.average(xx, weights=w), np.average(yy, weights=w)
    dx, dy = xx - cx, yy - cy
    cov = np.cov(np.vstack([dx, dy]), aweights=w)
    evals, evecs = np.linalg.eigh(cov)
    ux, uy = evecs[:, 1]
    t = dx * ux + dy * uy
    perp = -dx * uy + dy * ux
    lo, hi = t.min(), t.max()
    return {"x1": cx + lo * ux, "y1": cy + lo * uy, "x2": cx + hi * ux, "y2": cy + hi * uy,
            "width": float(2.355 * np.sqrt(max(evals[0], 0.25)))}


def _seg_dir(s):
    v = np.array([s["x2"] - s["x1"], s["y2"] - s["y1"]], float)
    n = np.linalg.norm(v)
    return v / n if n else np.array([1.0, 0.0]), n


def _merge(segs, p):
    segs = [dict(s) for s in segs]
    changed = True
    while changed:
        changed = False
        for i in range(len(segs)):
            for j in range(i + 1, len(segs)):
                a, b = segs[i], segs[j]
                ua, la = _seg_dir(a)
                ub, lb = _seg_dir(b)
                cosang = abs(float(ua @ ub))
                if cosang < np.cos(np.radians(p.merge_angle * 2)):
                    continue
                # use the longer one as the reference line
                ref, oth = (a, b) if la >= lb else (b, a)
                u, _ = _seg_dir(ref)
                nrm = np.array([-u[1], u[0]])
                o = np.array([ref["x1"], ref["y1"]])
                pts = np.array([[oth["x1"], oth["y1"]], [oth["x2"], oth["y2"]]]) - o
                if np.abs(pts @ nrm).max() > p.merge_offset + 0.5 * max(ref["width"], oth["width"]):
                    continue
                if cosang < np.cos(np.radians(p.merge_angle)):
                    continue
                tr = np.array([0.0, np.linalg.norm([ref["x2"] - ref["x1"], ref["y2"] - ref["y1"]])])
                to = np.sort(pts @ u)
                gap = max(to[0] - tr[1], tr[0] - to[1], 0.0)
                if gap > p.merge_gap:
                    continue
                allp = np.array([[ref["x1"], ref["y1"]], [ref["x2"], ref["y2"]],
                                 [oth["x1"], oth["y1"]], [oth["x2"], oth["y2"]]])
                t = (allp - o) @ u
                p1, p2 = o + u * t.min(), o + u * t.max()
                segs[i] = {"x1": p1[0], "y1": p1[1], "x2": p2[0], "y2": p2[1],
                           "width": max(a["width"], b["width"]), "snr": max(a["snr"], b["snr"])}
                segs.pop(j)
                changed = True
                break
            if changed:
                break
    return segs


def _join_refined(segs, p, refine):
    """Join pieces of one trail that the first merge kept apart.

    A trail's bright stretch can be lost (masked as a star, saturated), leaving
    its two ends as separate short pieces whose own angles are too rough for
    _merge. Two pieces belong together when all four endpoints lie close to the
    line through their two outermost ends; the joined line is walked again.
    """
    segs = list(segs)
    changed = True
    while changed:
        changed = False
        for i in range(len(segs)):
            for j in range(i + 1, len(segs)):
                a, b = segs[i], segs[j]
                pts = np.array([[a["x1"], a["y1"]], [a["x2"], a["y2"]],
                                [b["x1"], b["y1"]], [b["x2"], b["y2"]]], float)
                d = np.linalg.norm(pts[:, None] - pts[None], axis=2)
                k, m = np.unravel_index(np.argmax(d), d.shape)
                if {k, m} in ({0, 1}, {2, 3}):
                    continue                      # one contains the other: duplicates, not pieces
                u = (pts[m] - pts[k]) / d[k, m]
                nrm = np.array([-u[1], u[0]])
                off = np.abs((pts - pts[k]) @ nrm).max()
                if off > 0.5 * p.merge_offset + 0.5 * max(a["width"], b["width"]):
                    continue
                t = np.sort([((pts[0] + pts[1]) / 2 - pts[k]) @ u, ((pts[2] + pts[3]) / 2 - pts[k]) @ u])
                la, lb = np.hypot(*(pts[1] - pts[0])), np.hypot(*(pts[3] - pts[2]))
                gap = d[k, m] - la - lb
                if gap > min(p.merge_gap, la + lb):
                    continue
                j_seg = {"x1": pts[k][0], "y1": pts[k][1], "x2": pts[m][0], "y2": pts[m][1],
                         "width": max(a["width"], b["width"]), "snr": max(a["snr"], b["snr"])}
                js = refine(j_seg)
                # each piece was measured already: the joined trail spans at least both
                q = np.array([[js["x1"], js["y1"]], [js["x2"], js["y2"]], pts[k], pts[m]], float)
                tq = (q - pts[k]) @ u
                lo, hi = q[np.argmin(tq)], q[np.argmax(tq)]
                js.update(x1=float(lo[0]), y1=float(lo[1]), x2=float(hi[0]), y2=float(hi[1]))
                # the joined trail is at least as significant as its best piece
                # (its bright middle may be what the strict star mask removed)
                js["line_snr"] = max(js["line_snr"], a["line_snr"], b["line_snr"])
                js["coverage"] = max(js["coverage"], a["coverage"], b["coverage"])
                segs[i] = js
                segs.pop(j)
                changed = True
                break
            if changed:
                break
    return segs


def _refine(full, s, kind, robust=False):
    """Walk along the fitted line on full-res data to trim/extend ends and
    measure width and mean signal."""
    H, W = full.shape
    u, L = _seg_dir(s)
    nrm = np.array([-u[1], u[0]])
    c = np.array([(s["x1"] + s["x2"]) / 2, (s["y1"] + s["y2"]) / 2])
    ext = 0.5 * L + 100
    t = np.arange(-L / 2 - ext, L / 2 + ext, 2.0)
    offs = np.arange(-10, 11, 1.0)
    P = c[None, None, :] + t[:, None, None] * u + offs[None, :, None] * nrm  # (T,O,2)
    xs, ys = P[..., 0], P[..., 1]
    inside = (xs >= 0) & (xs < W - 1) & (ys >= 0) & (ys < H - 1)
    vals = ndi.map_coordinates(full, [ys.clip(0, H - 1), xs.clip(0, W - 1)], order=1)
    vals = np.where(inside, vals, np.nan)
    vals0 = vals          # masked pixels as 0: what the trail's significance is judged on
    if robust:
        vals = np.where(vals == 0, np.nan, vals)   # for the walk: masked = no data, not "no trail"
    # background from the outer bands, along-track profile from the core
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        if True:
            core = np.nanmean(vals[:, 8:13], axis=1)
            side = np.nanmedian(np.concatenate([vals[:, :4], vals[:, -4:]], axis=1), axis=1)
    d = core - side
    if robust:   # fill short no-data stretches (a masked star on the trail) from their neighbours
        ok = np.isfinite(d)
        if ok.sum() > 2:
            d = np.interp(np.arange(d.size), np.nonzero(ok)[0], d[ok])
    prof = ndi.uniform_filter1d(np.nan_to_num(d), 15)
    sides = np.concatenate([vals[:, :4], vals[:, -4:]], axis=1)
    sides = sides[np.isfinite(sides)]
    if robust:
        # difference images: star residuals in the side bands must not inflate
        # the noise; masked pixels (stars, borders) are exactly 0, leave them out
        sides = sides[sides != 0]
    if robust and sides.size > 50:
        bg_noise = float(np.median(np.abs(sides - np.median(sides)))) * 1.4826
    else:
        bg_noise = float(np.std(sides)) if sides.size else 1.0
    bg_noise = max(bg_noise, 1e-12)
    on = prof > max(2.0 * bg_noise / np.sqrt(5 * 15 / 2), 1e-9)
    if robust:   # a faint trail dips below the bar for a few px: don't cut it in two
        on = ndi.binary_closing(on, structure=np.ones(15)) | on
    # keep the longest run that overlaps the originally detected span
    orig = (t >= -L / 2) & (t <= L / 2)
    lab, n = ndi.label(on)
    if n:
        hits = np.unique(lab[orig & on])
        hits = hits[hits > 0]
        if hits.size:
            keep = np.isin(lab, hits)
            idx = np.nonzero(keep)[0]
            t0, t1 = t[idx[0]], t[idx[-1]]
        else:
            t0, t1 = -L / 2, L / 2
    else:
        t0, t1 = -L / 2, L / 2
    p1, p2 = c + u * t0, c + u * t1
    seg_mask = (t >= t0) & (t <= t1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        cross = np.nanmean(vals[seg_mask] - side[seg_mask, None], axis=0) if seg_mask.any() else np.zeros_like(offs)
    cross = np.clip(np.nan_to_num(cross), 0, None)
    if cross.sum() > 0:
        mu = (cross * offs).sum() / cross.sum()
        var = (cross * (offs - mu) ** 2).sum() / cross.sum()
        width = float(2.355 * np.sqrt(max(var, 0.25)))
    else:
        width = s["width"]
    mean = float(np.nanmean(core[seg_mask])) if seg_mask.any() else 0.0
    # Significance of the trail. Use the MEDIAN of ~20 px along-track bins so
    # that a couple of bright blobs (star residuals, hot pixels) chained
    # into a "line" do not count: a real trail is bright along its length.
    # Masked pixels count as 0 here, so a chain of star residuals between masks
    # does not score as a bright line.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        core0 = np.nanmean(vals0[:, 8:13], axis=1)
        side0 = np.nanmedian(np.concatenate([vals0[:, :4], vals0[:, -4:]], axis=1), axis=1)
    raw_core = np.nan_to_num(core0 - side0)[seg_mask]
    n = int(seg_mask.sum())
    bs = 10  # samples per bin (2 px step -> 20 px)
    nb = n // bs
    if nb >= 2:
        bins = raw_core[: nb * bs].reshape(nb, bs).mean(1)
        sig_bin = bg_noise / np.sqrt(5 * bs)
        line_snr = float(np.median(bins) / (sig_bin + 1e-12) * np.sqrt(nb))
        coverage = float((bins > 2 * sig_bin).mean())
    else:
        line_snr, coverage = 0.0, 0.0
    return {"x1": float(p1[0]), "y1": float(p1[1]), "x2": float(p2[0]), "y2": float(p2[1]),
            "width": min(width, s["width"]) if s["width"] > 0 else width,
            "snr": s["snr"], "mean": mean, "line_snr": line_snr, "coverage": coverage}


def _trailing_population(streaks: list[Streak], p: DetectParams):
    """Detect a population of short streaks sharing one direction.

    Trailed stars (wind shake, a bumped mount, a bad registration) leave
    many short dashes all pointing the same way, unlike meteors from a
    radiant, which fan out. Returns {angle, spread, length} or None.
    """
    short = [s for s in streaks if s.length < 1.5 * p.short_length]
    if len(short) < p.trail_pop_min:
        return None
    th = np.radians(np.array([s.angle for s in short]) % 180) * 2
    C, S_ = np.cos(th).mean(), np.sin(th).mean()
    R = float(np.hypot(C, S_))
    if R < 0.55:
        return None
    mean = (np.degrees(np.arctan2(S_, C)) / 2) % 180
    spread = float(np.degrees(np.sqrt(-2 * np.log(R))) / 2)
    return {"angle": float(mean), "spread": spread, "count": len(short),
            "length": float(np.median([s.length for s in short]))}


def _in_population(s: Streak, pop: dict, p: DetectParams) -> bool:
    d = abs((s.angle % 180 - pop["angle"] + 90) % 180 - 90)
    return d <= max(2.5 * pop["spread"], 8) and s.length < max(2.5 * pop["length"], 1.5 * p.short_length)


def _suppress_duplicates(streaks: list[Streak], tol: float = 50.0) -> list[Streak]:
    """Drop a streak if most of it lies alongside a stronger one."""
    keep: list[Streak] = []
    for s in sorted(streaks, key=lambda s: -s.line_snr * np.sqrt(s.length)):
        pts = np.linspace([s.x1, s.y1], [s.x2, s.y2], 20)
        dup = False
        for k in keep:
            dang = abs((s.angle - k.angle + 90) % 180 - 90)
            if dang > 15:
                continue
            a = np.array([k.x1, k.y1])
            d = np.array([k.x2 - k.x1, k.y2 - k.y1])
            t = np.clip(((pts - a) @ d) / (d @ d), 0, 1)
            dist = np.linalg.norm(pts - (a + t[:, None] * d), axis=1)
            if (dist < tol + k.width).mean() > 0.6:
                dup = True
                break
        if not dup:
            keep.append(s)
    return keep


def radiant(streaks: list[Streak], min_count: int = 3):
    """Least-squares point closest to all streak lines (weighted by length).
    For a meteor shower the lines converge on the radiant."""
    st = [s for s in streaks if s.accepted]
    if len(st) < min_count:
        return None
    A = np.zeros((2, 2))
    b = np.zeros(2)
    for s in st:
        u = np.array([s.x2 - s.x1, s.y2 - s.y1], float)
        u /= np.linalg.norm(u)
        n = np.array([-u[1], u[0]])
        w = s.length
        A += w * np.outer(n, n)
        b += w * np.outer(n, n) @ np.array([s.x1, s.y1])
    if np.linalg.cond(A) > 1e6:
        return None
    x, y = np.linalg.solve(A, b)
    res = []
    for s in st:
        u = np.array([s.x2 - s.x1, s.y2 - s.y1], float)
        u /= np.linalg.norm(u)
        n = np.array([-u[1], u[0]])
        res.append(abs(n @ (np.array([x, y]) - np.array([s.x1, s.y1]))))
    return {"x": float(x), "y": float(y), "n": len(st), "rms_px": float(np.sqrt(np.mean(np.square(res))))}


def streak_mask(shape, streaks: list[Streak], pad: float = 3.0) -> np.ndarray:
    """Boolean (H,W) mask covering each accepted streak (capsule shape)."""
    H, W = shape
    m = np.zeros((H, W), bool)
    for s in streaks:
        if not s.accepted:
            continue
        r = max(s.width, 2.0) / 2 * 1.5 + pad
        x0, x1 = int(max(min(s.x1, s.x2) - r, 0)), int(min(max(s.x1, s.x2) + r + 1, W))
        y0, y1 = int(max(min(s.y1, s.y2) - r, 0)), int(min(max(s.y1, s.y2) + r + 1, H))
        if x1 <= x0 or y1 <= y0:
            continue
        yy, xx = np.mgrid[y0:y1, x0:x1]
        a = np.array([s.x1, s.y1])
        d = np.array([s.x2 - s.x1, s.y2 - s.y1])
        dd = d @ d or 1.0
        t = np.clip(((xx - a[0]) * d[0] + (yy - a[1]) * d[1]) / dd, 0, 1)
        dist = np.hypot(xx - (a[0] + t * d[0]), yy - (a[1] + t * d[1]))
        m[y0:y1, x0:x1] |= dist <= r
    return m
