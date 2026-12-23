"""Large-set meteor scan engine (see docs/large-set-scan-design.md).

    run_scan(folder, files, session, master=None, ...) -> summary dict
    rescore(session, radiant=None)  # end-of-scan pass; also usable on an old session

Per frame, in master mode (a meteor-free master, or a median of sampled frames
used like one):

  1. fit the master to the frame per channel (scale from star photometry,
     offset from the sky), skipping the master's star mask and the zero
     registration border;
  2. match the PSF per tile (blur the sharper of frame / master, blended
     smoothly between tiles);
  3. subtract, remove the smooth background, normalise, zero the star mask
     (built once from the master, radius grows with star brightness);
  4. detect, and detect again on the negated difference: the strongest
     negative detection is that frame's false-alarm level, so weaker positive
     trails are demoted to "check".

With a small set and no master the median of all frames is the reference and
the original detect() difference imaging is used unchanged (plus the negative
check).  Workers are a spawn process pool; the reference is a .npy that every
worker opens with mmap, so it is not copied.

After the workers finish, rescore() looks across frames: recurrence (static
features), continuation into the time-adjacent frames (planes, satellites) and
a radiant-based ranking.  Records are re-written with session.add_scan, so the
latest line per frame wins.
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import multiprocessing as mp
import os
import re
import sys
import threading
import time
import traceback
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from scipy import ndimage as ndi

try:                      # Unix only; on Windows the memory figure is simply omitted
    import resource
except ImportError:       # pragma: no cover
    resource = None

try:
    from formats import open_image
except ImportError:  # pragma: no cover
    from xisf import open_xisf as open_image

import estimate
import raw
import reference as _ref
import register
from paths import cache_dir, set_runtime_cache_dir
from detect import (DetectParams, _block_mean, _robust_sigma, _star_mask, detect,
                    radiant as _radiant, reference_params)
from session import Session, file_id, misaligned_reason, params_key

ENGINE_VERSION = "scan-2"   # 2: trail ends walked on a trail-preserving map, broken pieces joined


def _rss_mb():
    if resource is not None:
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1 << 20 if sys.platform == "darwin" else 1 << 10), 0)
    try:                  # Windows: only if psutil happens to be installed
        import psutil
        return round(psutil.Process().memory_info().rss / (1 << 20), 0)
    except Exception:     # noqa: BLE001
        return 0.0


# ----------------------------------------------------------------------------
# parameters
# ----------------------------------------------------------------------------
@dataclass
class ScanOpts:
    # reference / star mask (built once from the master)
    mask_k: float = 5.0          # mask master pixels brighter than this many frame-noise sigmas
    mask_grow: tuple = (2, 3, 5, 8, 12)   # dilation (px) for brightness levels mask_k * 4**i
    psf_tiles: int = 4
    psf_stars_per_tile: int = 40
    psf_min_sigma: float = 0.3   # do not blur for less than this (px)
    psf_max_sigma: float = 6.0
    # inverted-image check
    second_mask: bool = False    # also zero compact >4 sigma leftovers (detect._star_mask); eats faint trails
    neg_check: bool = True
    neg_margin: float = 1.3      # accept only if line_snr >= neg_margin * strongest negative
    # poor-match limits
    poor_sky_ratio: float = 1.6
    poor_star_resid: float = 0.5
    poor_min_stars: int = 15
    # master mode finds faint straight trails that may be satellites; below this they wait for review
    faint_review_snr: float = 80.0
    # median reference without a master
    median_max_frames: int = 40
    sample_frames: int = 25
    # rolling median: each sub against the median of its nearest neighbours in time
    rolling_neighbours: int = 8
    rolling_min: int = 3
    # cross-frame pass
    recur_frames: int = 3        # more than this many frames at one position -> static
    recur_offset: float = 25.0
    recur_angle: float = 6.0
    cont_offset: float = 30.0
    cont_angle: float = 4.0
    cont_gap_factor: float = 2.5  # neighbour must be within this many exposures


def master_params() -> DetectParams:
    """Detector settings for difference against a master (scale+offset+PSF matched).
    Tuned on the 21 Geminid subs. Difference imaging is far more sensitive than the median
    reference (it recovers 250-450 px faint trails the median mode missed), so the accept bar is
    raised: faint (<~20 sigma) trails stay candidates, and short (<100 px) ones need 20 sigma
    because residuals of bright stars give recurring 60-90 px blips at 10-18 sigma."""
    return DetectParams(min_line_snr=8.0, accept_snr=20.0, short_length=100.0, short_accept_snr=20.0)


def split_params(params: dict | None):
    """Flat override dict -> (DetectParams for master mode, ScanOpts, DetectParams for median mode)."""
    params = dict(params or {})
    dp, so, mp_ = master_params(), ScanOpts(), reference_params()
    dnames = {f.name for f in fields(DetectParams)}
    snames = {f.name for f in fields(ScanOpts)}
    for k, v in params.items():
        if k in dnames:
            setattr(dp, k, v)
            setattr(mp_, k, v)
        elif k in snames:
            setattr(so, k, v)
    return dp, so, mp_


# ----------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------
def hp_sigma(a: np.ndarray) -> float:
    """Pixel noise from a Laplacian-like high-pass (insensitive to smooth structure and stars)."""
    c = a[1:-1:3, 1:-1:3]
    d = c - 0.25 * (a[:-2:3, 1:-1:3] + a[2::3, 1:-1:3] + a[1:-1:3, :-2:3] + a[1:-1:3, 2::3])
    return float(1.4826 * np.median(np.abs(d - np.median(d))) / np.sqrt(1.25))


def _smooth_bg(lum: np.ndarray) -> np.ndarray:
    """Smooth background as detect.signal_map builds it (8x block means, 15x15 median)."""
    small = _block_mean(lum, 8)
    bg = ndi.median_filter(small, size=15)
    bg = ndi.zoom(bg, (lum.shape[0] / bg.shape[0], lum.shape[1] / bg.shape[1]), order=1)
    return bg[: lum.shape[0], : lum.shape[1]]


_FLIP: bool | None = None      # vertical flip of FITS/TIFF frames (set by run_scan / the workers)


def read_frame(path: Path):
    """(data (C,H,W) float32, keywords dict)."""
    f = open_image(path, True) if _FLIP else open_image(path)
    im = f.images[0]
    kw = {k.name: k.value for k in im.keywords}
    return im.normalized(), kw


def header_info(path: Path) -> dict:
    """Cheap header read: DATE-OBS (str, epoch) and exposure."""
    try:
        f = open_image(path)
        kw = {k.name: str(k.value).strip().strip("'").strip() for k in f.images[0].keywords}
    except Exception:
        kw = {}
    return {"time": kw.get("DATE-OBS") or kw.get("DATE_OBS"), "epoch": parse_time(kw.get("DATE-OBS") or kw.get("DATE_OBS")),
            "exposure": _float(kw.get("EXPTIME") or kw.get("EXPOSURE"))}


def _float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_time(s) -> float | None:
    if not s:
        return None
    import datetime as dt
    s = str(s).strip().strip("'")
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.timestamp()
    except ValueError:
        return None


def natural_key(p) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", Path(p).name)]


def order_files(files: list[Path], infos: dict | None = None) -> list[Path]:
    """Time order from DATE-OBS; frames without a time are ordered by name."""
    infos = infos or {p: header_info(p) for p in files}
    if all(infos[p]["epoch"] is not None for p in files):
        return sorted(files, key=lambda p: (infos[p]["epoch"], natural_key(p)))
    return sorted(files, key=natural_key)


# ----------------------------------------------------------------------------
# star photometry on stamps (PSF width + flux)
# ----------------------------------------------------------------------------
R_ST = 9           # stamp half size
R_AP = 7.0         # photometry aperture radius
_yy, _xx = np.mgrid[-R_ST:R_ST + 1, -R_ST:R_ST + 1]
_rr = np.hypot(_yy, _xx).astype(np.float32)


def _stamps(img: np.ndarray, ys: np.ndarray, xs: np.ndarray) -> np.ndarray:
    return img[ys[:, None, None] + _yy[None], xs[:, None, None] + _xx[None]]


def measure_stars(img: np.ndarray, ys: np.ndarray, xs: np.ndarray, centres=None):
    """Flux (aperture R_AP, local background removed) and half-flux radius per star.

    centres: optional (N,2) sub-pixel (cy, cx) offsets inside the stamp to use as the aperture
    centre (so frame and master are measured on the same aperture). Returns flux, hfr, centres.
    """
    st = _stamps(img, ys, xs).astype(np.float64)
    ring = (_rr >= 7.5) & (_rr <= R_ST + 0.5)
    bg = np.median(st[:, ring], axis=1)
    st = st - bg[:, None, None]
    if centres is None:
        w = np.clip(st, 0, None) * (_rr <= 4.5)
        tot = w.sum((1, 2)) + 1e-30
        cy = (w * _yy).sum((1, 2)) / tot
        cx = (w * _xx).sum((1, 2)) / tot
        centres = np.stack([cy, cx], 1)
    d = np.hypot(_yy[None] - centres[:, 0, None, None], _xx[None] - centres[:, 1, None, None])
    ap = d <= R_AP
    flux = (st * ap).sum((1, 2))
    # half-flux radius about this image's own centroid
    w = np.clip(st, 0, None) * (_rr <= 4.5)
    tot = w.sum((1, 2)) + 1e-30
    cy = (w * _yy).sum((1, 2)) / tot
    cx = (w * _xx).sum((1, 2)) / tot
    d2 = np.hypot(_yy[None] - cy[:, None, None], _xx[None] - cx[:, None, None]).reshape(len(ys), -1)
    v = (st.reshape(len(ys), -1)) * (d2 <= R_AP)
    order = np.argsort(d2, axis=1)
    ds = np.take_along_axis(d2, order, 1)
    cs = np.cumsum(np.take_along_axis(v, order, 1), axis=1)
    tf = cs[:, -1:]
    idx = (cs >= 0.5 * tf).argmax(1)
    i0 = np.clip(idx - 1, 0, None)
    r = np.arange(len(ys))
    c0, c1 = cs[r, i0], cs[r, idx]
    frac = np.where(c1 > c0, (0.5 * tf[:, 0] - c0) / (c1 - c0 + 1e-30), 0.0)
    hfr = ds[r, i0] + frac * (ds[r, idx] - ds[r, i0])
    return flux, hfr, centres


# ----------------------------------------------------------------------------
# master preparation (once per scan)
# ----------------------------------------------------------------------------
def _disk_dilate(seed: np.ndarray, r: float) -> np.ndarray:
    if not seed.any():
        return seed
    return ndi.distance_transform_edt(~seed, return_distances=True) <= r


def prepare_master(master: np.ndarray, sigma_f: float, opts: ScanOpts, build_mask: bool = True):
    """Star mask (uint8 H,W) and star catalogue from the master (C,H,W).

    Returns mask, stars dict(y, x, flux (n,C), hfr)."""
    C, H, W = master.shape
    mlum = master.mean(0, dtype=np.float32)
    sm = ndi.gaussian_filter(mlum, 1.0)
    ex = sm - _smooth_bg(sm)
    t0 = opts.mask_k * sigma_f
    mask = np.zeros((H, W), bool)
    for i, g in enumerate(opts.mask_grow if build_mask else ()):
        lvl = t0 * 4.0 ** i
        mask |= _disk_dilate(ex > lvl, g)
    # stars for PSF + photometry: isolated, bright but unsaturated, spread over tiles
    mx = ndi.maximum_filter(ex, size=21)
    peak = (ex == mx) & (ex > 12 * sigma_f)
    ys, xs = np.nonzero(peak)
    pk = ex[ys, xs]
    ok = (ys >= R_ST + 2) & (ys < H - R_ST - 2) & (xs >= R_ST + 2) & (xs < W - R_ST - 2)
    ok &= pk < 0.5 * float(np.percentile(pk, 99.5)) if pk.size > 50 else ok
    ys, xs, pk = ys[ok], xs[ok], pk[ok]
    n = opts.psf_tiles
    sel = []
    for ty in range(n):
        for tx in range(n):
            m = (ys * n // H == ty) & (xs * n // W == tx)
            idx = np.nonzero(m)[0]
            idx = idx[np.argsort(-pk[idx])][: opts.psf_stars_per_tile]
            sel.append(idx)
    sel = np.concatenate(sel) if sel else np.zeros(0, int)
    ys, xs = ys[sel], xs[sel]
    flux = np.stack([measure_stars(master[c], ys, xs)[0] for c in range(C)], 1)
    _, hfr, cen = measure_stars(mlum, ys, xs)
    good = np.isfinite(hfr) & (hfr > 0.8) & (hfr < 6) & (flux > 0).all(1)
    stars = {"y": ys[good], "x": xs[good], "flux": flux[good], "hfr": hfr[good], "cen": cen[good]}
    return mask.astype(np.uint8), stars


# ----------------------------------------------------------------------------
# per-frame difference image
# ----------------------------------------------------------------------------
def _tile_sigmas(stars, hf, hm, H, W, n):
    """Per-tile signed variance difference (frame - master) of the PSF sigma (px^2)."""
    s_f = hf / 1.1774
    s_m = hm / 1.1774
    d2 = s_f ** 2 - s_m ** 2
    tile = (stars["y"] * n // H) * n + (stars["x"] * n // W)
    glob = float(np.median(d2)) if d2.size else 0.0
    out = np.full(n * n, glob)
    for t in range(n * n):
        m = tile == t
        if m.sum() >= 5:
            out[t] = float(np.median(d2[m]))
    return out.reshape(n, n), glob


def psf_matched_difference(F: np.ndarray, M: np.ndarray, d2: np.ndarray, opts: ScanOpts) -> np.ndarray:
    """F - M with the sharper image blurred per tile (bilinear blend between tile centres).

    d2[ty,tx] > 0: frame is blurrier -> blur the master by sqrt(d2); < 0: blur the frame."""
    H, W = F.shape
    n = d2.shape[0]
    D = F - M
    cy = (np.arange(n) + 0.5) * H / n
    cx = (np.arange(n) + 0.5) * W / n

    def cells(c, size):
        # interval edges where the lower tile index changes
        edges = [0] + [int(round(v)) for v in c[1:-1]] + [size]
        return [(edges[i], edges[i + 1], i) for i in range(len(edges) - 1)]

    def frac(c, coords, lo):
        return np.clip((coords - c[lo]) / (c[lo + 1] - c[lo]), 0.0, 1.0)

    for (y0, y1, ly) in cells(cy, H):
        for (x0, x1, lx) in cells(cx, W):
            fy = frac(cy, np.arange(y0, y1) + 0.5, ly)[:, None]
            fx = frac(cx, np.arange(x0, x1) + 0.5, lx)[None, :]
            corners = [(ly, lx, (1 - fy) * (1 - fx)), (ly, lx + 1, (1 - fy) * fx),
                       (ly + 1, lx, fy * (1 - fx)), (ly + 1, lx + 1, fy * fx)]
            for (ty, tx, w) in corners:
                v = d2[ty, tx]
                s = float(np.sqrt(abs(v)))
                if s < opts.psf_min_sigma:
                    continue
                s = min(s, opts.psf_max_sigma)
                m = int(np.ceil(4 * s)) + 1
                a0, a1 = max(y0 - m, 0), min(y1 + m, H)
                b0, b1 = max(x0 - m, 0), min(x1 + m, W)
                src = M if v > 0 else F
                blur = ndi.gaussian_filter(src[a0:a1, b0:b1], s, mode="nearest")
                delta = (blur - src[a0:a1, b0:b1])[y0 - a0:y1 - a0, x0 - b0:x1 - b0]
                # blurring the master (v>0) subtracts less; blurring the frame adds
                D[y0:y1, x0:x1] += w.astype(np.float32) * (-delta if v > 0 else delta)
    return D


def build_signal(D: np.ndarray, invalid: np.ndarray, star_mask: np.ndarray | None,
                 star_clip: float, second_mask: bool = False):
    """Difference image -> (positive signal, negative signal, sigma) like detect.signal_map.

    Both are normalised, star-masked, border-masked, clipped. Negative is -z, with its own
    compact-source mask, so the two passes are exactly symmetric."""
    has_border = invalid.mean() > 1e-4
    if has_border:
        D = np.where(invalid, np.float32(np.median(D[~invalid][::50])), D)
    res = D - _smooth_bg(D)
    _, sig = _robust_sigma(res)
    z = res / np.float32(sig)
    if star_mask is not None:
        z[star_mask] = 0.0
    zn = -z
    if second_mask:
        z[_star_mask(z)] = 0.0
        zn[_star_mask(zn)] = 0.0
    if has_border:
        ib = ndi.binary_dilation(invalid[::4, ::4], iterations=11)
        ib = np.repeat(np.repeat(ib, 4, 0), 4, 1)[: z.shape[0], : z.shape[1]]
        z[ib] = 0.0
        zn[ib] = 0.0
    np.clip(z, -star_clip, star_clip, out=z)
    np.clip(zn, -star_clip, star_clip, out=zn)
    return z, zn, float(sig)


def fit_master(data: np.ndarray, M: np.ndarray, mask: np.ndarray, invalid: np.ndarray, stars: dict):
    """Per-channel scale a_c (star photometry: robust median flux ratio) and offset b_c (sky
    median of frame - a_c*master, outside the star mask and the zero border)."""
    C = data.shape[0]
    a = np.empty(C)
    b = np.empty(C)
    sky = ~mask[::3, ::3] & ~invalid[::3, ::3]
    for c in range(C):
        f = measure_stars(data[c], stars["y"], stars["x"], stars["cen"])[0]
        ok = (stars["flux"][:, c] > 0) & np.isfinite(f)
        r = f[ok] / stars["flux"][ok, c]
        for _ in range(3):  # clip
            med = np.median(r)
            mad = 1.4826 * np.median(np.abs(r - med)) + 1e-9
            r = r[np.abs(r - med) < 3 * mad]
        a[c] = float(np.median(r)) if r.size >= 5 else 1.0
        b[c] = float(np.median(data[c, ::3, ::3][sky] - a[c] * M[c, ::3, ::3][sky]))
    return a, b


def analyse_frame(data: np.ndarray, pack: dict, opts: ScanOpts, dp: DetectParams, source: str):
    """Master-mode analysis of one frame. Returns (streaks, neg_streaks, match dict)."""
    C, H, W = data.shape
    M, stars = pack["master"], pack["stars"]
    mask = pack["mask"]
    invalid = (data == 0).all(0)
    a, b = fit_master(data, M, mask, invalid, stars)
    F = data.mean(0, dtype=np.float32)
    model = np.zeros((H, W), np.float32)
    for c in range(C):
        model += np.float32(a[c]) * M[c]
    model *= np.float32(1.0 / C)
    model += np.float32(b.mean())
    # PSF
    ok = ~invalid[stars["y"], stars["x"]]
    sy, sx = stars["y"][ok], stars["x"][ok]
    _, hf, _ = measure_stars(F, sy, sx, stars["cen"][ok])
    sub = {"y": sy, "x": sx}
    d2, glob = _tile_sigmas(sub, hf, stars["hfr"][ok], H, W, opts.psf_tiles)
    D = psf_matched_difference(F, model, d2, opts)
    # residuals at the catalogue stars (match quality)
    fres, _, _ = measure_stars(D, sy, sx, stars["cen"][ok])
    fm = (stars["flux"][ok] * a[None]).mean(1)
    rel = np.abs(fres) / np.maximum(fm, 1e-9)
    hp = hp_sigma(D)
    z, zn, sig = build_signal(D, invalid, mask, dp.star_clip, opts.second_mask)
    match = {"scale": [round(float(v), 4) for v in a], "offset": [round(float(v), 6) for v in b],
             "fwhm_frame": round(float(np.median(hf)) * 2.0, 3),
             "fwhm_master": round(float(np.median(stars["hfr"][ok])) * 2.0, 3),
             "blur_sigma": round(float(np.sqrt(np.abs(d2)).max()), 3),
             "n_stars": int(ok.sum()), "star_resid": round(float(np.median(rel)), 4),
             "star_resid_bad": round(float((rel > 0.25).mean()), 3),
             "sky_ratio": round(float(sig / max(hp, 1e-12)), 3), "noise": round(float(hp), 7),
             "mask_frac": round(float(mask.mean()), 4)}
    streaks, info = detect(None, "image", dp, source=source, signal=z)
    neg, _ = detect(None, "image", dp, source=source, signal=zn) if opts.neg_check else ([], None)
    return streaks, neg, match


# ----------------------------------------------------------------------------
# streak records
# ----------------------------------------------------------------------------
def streak_record(s, neg_snr: float, opts: ScanOpts, poor: bool, master: bool = False) -> dict:
    """One streak as stored in the session. accepted0/flag0/note0 hold the frame's own verdict
    (detector + inverted-image check + match quality); rescore() starts from it each time."""
    d = s.to_dict()
    d["flag"] = ""
    d["radiant_deg"] = None
    d["score"] = 0.0
    if s.accepted:
        reason = None
        if neg_snr > 0 and s.line_snr < opts.neg_margin * neg_snr:
            reason = f"not clearly above this frame's inverted-image level (neg SNR {neg_snr:.1f}): check"
        elif poor:
            reason = "poor match to the master in this frame: check manually"
        elif master and s.line_snr < opts.faint_review_snr:
            reason = f"faint trail (SNR {s.line_snr:.0f}): meteor or satellite? check"
        if reason:
            d["accepted"] = False
            d["flag"] = "check"
            d["note"] = reason
    d["accepted0"], d["flag0"], d["note0"] = d["accepted"], d["flag"], d["note"]
    return d


def median_alignment(data: np.ndarray, ref: np.ndarray, opts: ScanOpts, cache: dict) -> dict:
    """Cheap alignment check for the median-reference mode (which has no master fit): photometry of
    the frame at the reference's star positions. Aligned: the same flux as the reference (a scale
    near 1, small residual). Misaligned: nothing there. Same field names as the master match."""
    if "stars" not in cache:
        r = np.asarray(ref)
        cache["stars"] = prepare_master(r, hp_sigma(r.mean(0, dtype=np.float32)), opts, build_mask=False)[1]
    st = cache["stars"]
    F = data.mean(0, dtype=np.float32)
    ok = ~(data == 0).all(0)[st["y"], st["x"]]
    fr = st["flux"][ok].mean(1)
    fm = measure_stars(F, st["y"][ok], st["x"][ok], st["cen"][ok])[0]
    good = np.isfinite(fm) & (fr > 0)
    if good.sum() < 5:
        return {"n_stars": int(good.sum())}
    fm, fr = fm[good], fr[good]
    r = fm / fr
    for _ in range(3):
        med = np.median(r)
        mad = 1.4826 * np.median(np.abs(r - med)) + 1e-9
        r = r[np.abs(r - med) < 3 * mad]
    sc = float(np.median(r)) if r.size >= 5 else float(np.median(fm / fr))
    rel = np.abs(fm - sc * fr) / (max(abs(sc), 0.05) * fr)
    return {"n_stars": int(good.sum()), "star_scale": round(sc, 4), "star_resid": round(float(np.median(rel)), 4),
            "star_resid_bad": round(float((rel > 0.25).mean()), 3)}


# demosaicing makes neighbouring pixels share their noise, so the pixel-to-pixel noise that sky_ratio
# divides by comes out low: 1.7 for two camera raw subs one after the other, 1.2 for the same two
# debayered by PixInsight
RAW_SKY_RATIO = 1.4


def judge_match(m: dict, opts: ScanOpts, from_raw: bool = False) -> bool:
    return bool(m["sky_ratio"] > opts.poor_sky_ratio * (RAW_SKY_RATIO if from_raw else 1.0) or m["star_resid_bad"] > opts.poor_star_resid
                or m["n_stars"] < opts.poor_min_stars)


# ----------------------------------------------------------------------------
# worker side
# ----------------------------------------------------------------------------
_W: dict = {}


def _init_worker(cfg: dict):
    """Process initializer: open the reference by mmap (shared pages, not copied)."""
    import warnings
    warnings.filterwarnings("ignore")
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    global _FLIP
    _FLIP = bool(cfg.get("flip"))
    register.set_registry(cfg.get("warps"))       # which subs are read lined up
    register.THREADS = int(cfg.get("warp_threads") or 2)
    _W["cfg"] = cfg
    set_runtime_cache_dir(cfg.get("cache_dir"))   # same folder as the parent process
    _W["dp"] = DetectParams(**cfg["dp"])
    _W["opts"] = ScanOpts(**{k: (tuple(v) if isinstance(v, list) else v) for k, v in cfg["opts"].items()})
    _W["mode"] = cfg["mode"]
    if cfg["mode"] == "master":
        z = np.load(cfg["stars"])
        _W["pack"] = {"master": np.load(cfg["master"], mmap_mode="r"),
                      "mask": np.load(cfg["mask"], mmap_mode="r").view(np.bool_),
                      "stars": {k: z[k] for k in z.files}}
    elif cfg["mode"] == "rolling":
        _W["files"] = list(cfg["files"])
        _W["index"] = {f: i for i, f in enumerate(_W["files"])}
    else:
        _W["ref"] = np.load(cfg["master"], mmap_mode="r")


def scan_frame(path: str, cfg: dict | None = None) -> dict:
    """Scan one frame -> the session record. Safe to call in a worker (or directly after
    _init_worker). Never raises: failures come back as status 'error'."""
    p = Path(path)
    t0 = time.time()
    rec = {"path": str(p), "name": p.name, **file_id(p), "status": "done", "key": (cfg or _W["cfg"])["key"]}
    try:
        data, kw = read_frame(p)
        tstr = (kw.get("DATE-OBS") or kw.get("DATE_OBS") or "")
        tstr = str(tstr).strip().strip("'").strip() or None
        rec["time"] = tstr
        rec["epoch"] = parse_time(tstr)
        rec["exposure"] = _float(kw.get("EXPTIME") or kw.get("EXPOSURE"))
        dp, opts, mode = _W["dp"], _W["opts"], _W["mode"]
        if mode == "master":
            ref = _W["pack"]["master"]
            if ref.shape != data.shape:
                raise ValueError(f"frame is {data.shape[2]}x{data.shape[1]}x{data.shape[0]}, reference is "
                                 f"{ref.shape[2]}x{ref.shape[1]}x{ref.shape[0]}: not registered to the same frame?")
            streaks, neg, match = analyse_frame(data, _W["pack"], opts, dp, p.name)
            match["mode"] = "master"
            poor = judge_match(match, opts, raw.is_raw(p))
        else:
            rolling = mode == "rolling"
            if rolling:       # this sub's own reference: median of its neighbours, built in strips
                i = _W["index"][str(p)]
                nb = _ref.neighbour_indices(i, len(_W["files"]), opts.rolling_neighbours)
                ref = _ref.build_rolling_reference([Path(_W["files"][j]) for j in nb], flip=_FLIP, shape=data.shape)
            else:
                ref = _W["ref"]
            if ref.shape != data.shape:
                raise ValueError("frame size differs from the reference")
            streaks, _ = detect(data, "image", dp, source=p.name, reference=ref)
            neg = []
            if opts.neg_check:
                neg, _ = detect(np.asarray(ref), "image", dp, source=p.name, reference=data)
            match = {"mode": "rolling" if rolling else "median",
                     **median_alignment(data, ref, opts, {} if rolling else _W)}   # own star list per sub
            poor = False
            del ref
        neg_snr = max([s.line_snr for s in neg], default=0.0) if opts.neg_check else 0.0
        recs = [streak_record(s, neg_snr, opts, poor, master=(mode == "master")) for s in streaks]
        rec["streaks"] = recs
        rec["flags"] = {"neg_snr": round(float(neg_snr), 2), "poor_match": bool(poor)}
        mis = misaligned_reason({"match": match})
        if mis:
            rec["flags"]["misaligned"] = True
            rec["flags"]["misaligned_reason"] = mis
        if neg:
            rec["flags"]["neg"] = [{"length": round(s.length), "snr": round(s.line_snr, 1),
                                    "x1": round(s.x1), "y1": round(s.y1), "x2": round(s.x2), "y2": round(s.y2)}
                                   for s in sorted(neg, key=lambda s: -s.line_snr)[:3]]
        rec["match"] = match
    except Exception as e:  # noqa: BLE001
        rec.update(status="error", error=f"{type(e).__name__}: {e}", streaks=[], flags={}, match=None,
                   trace=traceback.format_exc(limit=4))
    rec["seconds"] = round(time.time() - t0, 2)
    rec["rss_mb"] = _rss_mb()
    return rec


# ----------------------------------------------------------------------------
# cross-frame pass: recurrence, continuation, radiant
# ----------------------------------------------------------------------------
def _geom(streaks: list[dict]) -> dict:
    a = np.array([[s["x1"], s["y1"], s["x2"], s["y2"], s.get("width", 4.0)] for s in streaks], float).reshape(-1, 5)
    d = a[:, 2:4] - a[:, 0:2]
    L = np.hypot(d[:, 0], d[:, 1])
    u = d / np.maximum(L, 1e-9)[:, None]
    return {"p1": a[:, 0:2], "p2": a[:, 2:4], "u": u, "L": L, "w": a[:, 4]}


def _same_trail_row(i: int, g: dict, offset: float, angle: float) -> np.ndarray:
    """Boolean over all streaks: same line and overlapping as streak i (session.same_trail, vectorised)."""
    u, L, p1, p2, w = g["u"], g["L"], g["p1"], g["p2"], g["w"]
    cosang = np.abs(u @ u[i])
    ok = cosang >= np.cos(np.radians(angle))
    res = np.zeros(len(L), bool)
    for j in np.nonzero(ok)[0]:
        if L[i] >= L[j]:
            r, o = i, j
        else:
            r, o = j, i
        n = np.array([-u[r][1], u[r][0]])
        pts = np.stack([g["p1"][o], g["p2"][o]]) - p1[r]
        if np.abs(pts @ n).max() > offset + 0.5 * max(w[i], w[j]):
            continue
        t = np.sort(pts @ u[r])
        overlap = min(t[1], L[r]) - max(t[0], 0.0)
        res[j] = overlap > 0.3 * min(L[i], L[j])
    return res


def _collinear(a: dict, b: dict, offset: float, angle: float) -> bool:
    """Do two trails lie on one line (any overlap, or one extrapolating onto the other)?"""
    da = np.array([a["x2"] - a["x1"], a["y2"] - a["y1"]], float)
    db = np.array([b["x2"] - b["x1"], b["y2"] - b["y1"]], float)
    la, lb = np.linalg.norm(da), np.linalg.norm(db)
    if la < 1 or lb < 1:
        return False
    ua, ub = da / la, db / lb
    if abs(float(ua @ ub)) < np.cos(np.radians(angle)):
        return False
    for (r, ur, o) in ((a, ua, b), (b, ub, a)):
        n = np.array([-ur[1], ur[0]])
        pts = np.array([[o["x1"], o["y1"]], [o["x2"], o["y2"]]], float) - np.array([r["x1"], r["y1"]], float)
        if np.abs(pts @ n).max() > offset:
            return False
    return True


def rescore(session: Session, radiant=None, opts: ScanOpts | None = None, names=None) -> dict:
    """Recurrence veto, plane/satellite continuation and radiant ranking over a whole session.

    Idempotent: it starts from each streak's detector state (raw_accepted, note_raw) every time.
    radiant: optional (x, y) in image pixels; otherwise estimated from the confident trails.
    Changed records are re-written with session.add_scan. Returns counts."""
    opts = opts or ScanOpts()
    recs = [r for r in session.scan.values() if r.get("status") == "done" and (names is None or r["name"] in names)]
    # time order: DATE-OBS, else name
    if recs and all(r.get("epoch") is not None for r in recs):
        recs.sort(key=lambda r: (r["epoch"], natural_key(r["name"])))
    else:
        recs.sort(key=lambda r: natural_key(r["name"]))
    import copy
    new = {r["name"]: copy.deepcopy(r) for r in recs}
    for r in new.values():                       # back to each frame's own verdict
        r.pop("t", None)
        for s in r.get("streaks", []):
            if "accepted0" not in s:             # record from before rescoring existed
                s["accepted0"], s["flag0"], s["note0"] = s.get("accepted", False), s.get("flag", ""), s.get("note", "")
            s["accepted"], s["flag"], s["note"] = s["accepted0"], s["flag0"], s["note0"]
            s["radiant_deg"] = None
            s["score"] = 0.0
            s.pop("continues", None)

    # Subs that do not line up carry star residues, not meteors: keep them out of the cross-frame
    # evidence (they would vote streaks static and feed the radiant).
    off = {n for n, r in new.items() if misaligned_reason(r)}

    # ---- recurrence
    flat = [(n, i) for n, r in new.items() if n not in off for i in range(len(r.get("streaks", [])))]
    n_static = 0
    if flat:
        sts = [new[n]["streaks"][i] for n, i in flat]
        g = _geom(sts)
        frames = np.array([hash(n) for n, _ in flat])
        for k in range(len(flat)):
            m = _same_trail_row(k, g, opts.recur_offset, opts.recur_angle)
            if len({frames[j] for j in np.nonzero(m)[0]} | {frames[k]}) > opts.recur_frames:
                s = sts[k]
                s["flag"] = "static"
                s["accepted"] = False
                s["note"] = "same position and angle in more than %d frames: hot pixels, star leftovers or a fixed feature" % opts.recur_frames
                n_static += 1

    # ---- continuation into the time-adjacent frames
    order = [n for n in new if n not in off]
    n_plane = 0
    for a, b in zip(order[:-1], order[1:]):
        ra, rb = new[a], new[b]
        gap_ok = True
        if ra.get("epoch") is not None and rb.get("epoch") is not None:
            exp = ra.get("exposure") or rb.get("exposure")
            gap_ok = bool(exp) and (rb["epoch"] - ra["epoch"]) <= opts.cont_gap_factor * exp + 1.0
        if not gap_ok:
            continue
        for sa in ra.get("streaks", []):
            if sa.get("flag") == "static":
                continue
            for sb in rb.get("streaks", []):
                if sb.get("flag") == "static":
                    continue
                if _collinear(sa, sb, opts.cont_offset, opts.cont_angle):
                    for s, other in ((sa, b), (sb, a)):
                        if s["flag"] != "plane_or_satellite":
                            n_plane += 1
                        s["flag"] = "plane_or_satellite"
                        s["accepted"] = False
                        s["continues"] = other
                        s["note"] = f"continues in the neighbouring frame {other}: likely plane or satellite"

    # ---- radiant
    def as_obj(s):
        return SimpleNamespace(x1=s["x1"], y1=s["y1"], x2=s["x2"], y2=s["y2"], length=s["length"], accepted=True)
    rad = None
    if radiant is not None:
        rad = {"x": float(radiant[0]), "y": float(radiant[1]), "n": 0, "rms_px": 0.0, "given": True}
    else:
        conf = [as_obj(s) for n, r in new.items() if n not in off for s in r.get("streaks", [])
                if s.get("accepted") and not s.get("flag")]
        rad = _radiant(conf, 4)
        if rad:
            rad["given"] = False
    for r in new.values():
        for s in r.get("streaks", []):
            if rad is not None:
                mid = np.array([(s["x1"] + s["x2"]) / 2, (s["y1"] + s["y2"]) / 2])
                v = np.array([rad["x"], rad["y"]]) - mid
                u = np.array([s["x2"] - s["x1"], s["y2"] - s["y1"]], float)
                c = abs(float(u @ v)) / max(np.linalg.norm(u) * np.linalg.norm(v), 1e-9)
                s["radiant_deg"] = round(float(np.degrees(np.arccos(min(c, 1.0)))), 1)
            base = s["line_snr"] * np.sqrt(max(s["length"], 1.0) / 100.0)
            f = 1.0
            if s["radiant_deg"] is not None:
                f *= 0.75 + 0.75 * float(np.cos(np.radians(s["radiant_deg"]))) ** 2
            f *= {"static": 0.05, "plane_or_satellite": 0.25, "check": 0.6}.get(s.get("flag", ""), 1.0)
            if r.get("flags", {}).get("poor_match"):
                f *= 0.7
            s["score"] = round(float(base * f), 1)
        r.setdefault("flags", {})
        r["flags"]["static"] = sum(1 for s in r["streaks"] if s.get("flag") == "static")
        r["flags"]["plane_or_satellite"] = sum(1 for s in r["streaks"] if s.get("flag") == "plane_or_satellite")
        r["streaks"].sort(key=lambda s: -s["score"])
        for i, s in enumerate(r["streaks"], 1):
            s["id"] = i
    changed = 0
    for n, r in new.items():
        old = {k: v for k, v in session.scan[n].items() if k != "t"}
        if old != r:
            session.add_scan(r)
            changed += 1
    try:
        session.set_setup(radiant=rad)
    except Exception:
        pass
    return {"static": n_static, "plane_or_satellite": n_plane, "radiant": rad, "rewritten": changed}


# ----------------------------------------------------------------------------
# reference preparation and the scan driver
# ----------------------------------------------------------------------------
def _windows_free_ram() -> float:
    import ctypes

    class MemoryStatus(ctypes.Structure):           # MEMORYSTATUSEX
        _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32)] + \
            [(k, ctypes.c_ulonglong) for k in ("ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                                                "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")]

    m = MemoryStatus()
    m.dwLength = ctypes.sizeof(m)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        raise OSError("GlobalMemoryStatusEx failed")
    return float(m.ullAvailPhys)


def _free_ram() -> float:
    """Memory that can be had now, in bytes (no extra packages)."""
    try:
        if sys.platform.startswith("win"):
            return _windows_free_ram()
        if sys.platform == "darwin":
            import subprocess
            out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5).stdout
            ps = int(re.search(r"page size of (\d+)", out).group(1))
            tot = 0
            for key in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable"):
                m = re.search(key + r":\s+(\d+)", out)
                tot += int(m.group(1)) if m else 0
            return float(tot * ps)
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable"):
                    return float(line.split()[1]) * 1024
    except Exception:
        pass
    try:
        return float(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) / 2
    except (AttributeError, OSError, ValueError):
        return 8e9


def default_workers() -> int:
    return max(1, int(min((os.cpu_count() or 4) - 2, _free_ram() / 2e9, 6)))


def _ident(p: Path) -> str:
    st = Path(p).stat()
    ver = f"|{raw.VERSION}" if raw.is_raw(p) else ""       # pixels also depend on how raw is read
    return f"{Path(p).resolve()}|{st.st_size}|{int(st.st_mtime)}{ver}"


def _interruptible(fn, stop_check, *a):
    """Run fn(*a) in a thread and wait for it, raising InterruptedError as soon as stop_check()
    does. The abandoned computation finishes in the background and its result is dropped."""
    ex = cf.ThreadPoolExecutor(1)
    fu = ex.submit(fn, *a)
    ex.shutdown(wait=False)
    while True:
        try:
            return fu.result(timeout=0.2)
        except cf.TimeoutError:
            stop_check()


def _prepare_reference(files: list[Path], master, opts: ScanOpts, progress, stop_check=lambda: None,
                       rolling: bool = False, lineup: str = ""):
    """Decide the reference and write it where workers can mmap it.

    Returns (cfg_part, description, identity)."""
    CACHE = cache_dir() / "scan"
    CACHE.mkdir(parents=True, exist_ok=True)
    if rolling:
        # no shared reference: every sub gets the median of its neighbours in the worker
        need = opts.rolling_min + 1
        if len(files) < need:
            raise ValueError(f"Rolling median needs at least {need} frames (each sub needs {opts.rolling_min} neighbours)")
        ident = "rolling:" + hashlib.sha1("\n".join(_ident(f) for f in files).encode()).hexdigest()[:16]
        k = min(opts.rolling_neighbours, len(files) - 1)
        return {"mode": "rolling", "master": None, "files": [str(f) for f in files]}, \
            f"rolling median of the nearest {k} subs", ident
    if master is not None:
        ident = "master:" + _ident(Path(master))
        desc = f"master {Path(master).name}"
        src = lambda: (open_image(Path(master), True) if _FLIP else open_image(Path(master))).images[0].normalized()  # noqa: E731
        mode = "master"
    elif lineup:       # subs we lined up ourselves: stack them into our own master
        if len(files) < 3:
            raise ValueError(f"Only {len(files)} subs could be lined up; at least 3 are needed (or choose a master)")
        ident = "own:" + hashlib.sha1("\n".join([lineup] + sorted(_ident(f) for f in files)).encode()).hexdigest()[:16]
        desc = f"our own stacked master of {len(files)} subs"
        src = lambda: _ref.own_master(files, lambda f, m: progress(0.1 * f, m), flip=_FLIP or None)  # noqa: E731
        mode = "master"
    elif len(files) <= opts.median_max_frames:
        if len(files) < 3:
            raise ValueError("Need a master or at least 3 frames to build a median reference")
        ident = "median-all:" + hashlib.sha1("\n".join(sorted(_ident(f) for f in files)).encode()).hexdigest()[:16]
        desc = f"median of all {len(files)} frames"
        _ref.build_reference(files, lambda f, m: progress(0.15 * f, m), flip=_FLIP)
        path = cache_dir() / f"refc_{_ref._key(files, _FLIP)}.npy"
        return {"mode": "median", "master": str(path)}, desc, ident
    else:
        idx = np.unique(np.linspace(0, len(files) - 1, opts.sample_frames).round().astype(int))
        sample = [files[i] for i in idx]
        ident = "median-sample:" + hashlib.sha1("\n".join(sorted(_ident(f) for f in sample)).encode()).hexdigest()[:16]
        desc = f"median of {len(sample)} frames sampled evenly across {len(files)}"
        src = lambda: _ref.build_reference(sample, lambda f, m: progress(0.1 * f, m), flip=_FLIP)  # noqa: E731
        mode = "master"
    # noise of a typical frame (sets the star-mask depth)
    probe = [files[i] for i in np.unique(np.linspace(0, len(files) - 1, 3).round().astype(int))]
    sigs = []
    for f in probe:
        stop_check()
        sigs.append(_interruptible(lambda f=f: hp_sigma(read_frame(f)[0].mean(0)), stop_check))
    sig = float(np.median(sigs))
    okey = hashlib.sha1((ident + f"|{sig:.2e}|{opts.mask_k}|{opts.mask_grow}|{opts.psf_tiles}|{opts.psf_stars_per_tile}|{ENGINE_VERSION}").encode()).hexdigest()[:16]
    mpath, kpath, spath = CACHE / f"master_{okey}.npy", CACHE / f"mask_{okey}.npy", CACHE / f"stars_{okey}.npz"
    if not (mpath.exists() and kpath.exists() and spath.exists()):
        progress(0.1, "Preparing master: star mask and PSF stars")
        # our own master stops by itself between two subs (it saves its sums first): no thread to leave behind
        m = np.ascontiguousarray(src() if lineup and master is None else _interruptible(src, stop_check),
                                 dtype=np.float32)
        estimate.tick("prep", 0, 1)
        mask, stars = _interruptible(prepare_master, stop_check, m, sig, opts)
        for path, arr in ((mpath, m), (kpath, mask)):
            tmp = path.with_suffix(".tmp.npy")
            np.save(tmp, arr)
            tmp.replace(path)
        stop_check()
        tmp = spath.with_name(spath.stem + ".tmp.npz")
        np.savez(tmp, **stars)
        tmp.replace(spath)
        del m
    return {"mode": mode, "master": str(mpath), "mask": str(kpath), "stars": str(spath)}, desc, ident


def scan_key(mode: str, ident: str, params: dict | None, flip: bool, lineup: str) -> str:
    """The key a frame's record is stored under: the same key means the result still holds."""
    dp, opts, dp_median = split_params(params)
    scan_fields = {k: v for k, v in asdict(opts).items() if not k.startswith(("recur_", "cont_"))}
    kd = {"detect": asdict(dp if mode == "master" else dp_median), "opts": scan_fields, "mode": mode,
          # a median's identity changes with any frame; keying on it would rescan the whole set
          "reference": ident if ident.startswith("master:") else ident.split(":")[0],
          "engine": ENGINE_VERSION}
    if flip:
        kd["flip"] = True
    if lineup:                      # only when lining up, so earlier sessions keep their key
        kd["registration"] = lineup
    return params_key(kd)


def summarize(session: Session, files: list[Path]) -> dict:
    out = {"accepted": 0, "candidates": 0, "check": 0, "static": 0, "plane_or_satellite": 0, "poor_match": 0,
           "misaligned": 0}
    out["masked"] = 0
    for idx, f in enumerate(files):
        r = session.scan.get(f.name)
        if not r:
            continue
        out["poor_match"] += bool(r.get("flags", {}).get("poor_match"))
        if misaligned_reason(r):        # star residues, not meteors: they count for nothing
            out["misaligned"] += 1
            continue
        sts, _ = session.frame_streaks(f.name) if session.fg_mask() else (r.get("streaks", []), False)
        msk = session.masked_streaks(f.name, sts, idx)
        out["masked"] += len(msk)
        for i, s in enumerate(sts):
            if i in msk:
                continue
            if s.get("accepted"):
                out["accepted"] += 1
            else:
                out["candidates"] += 1
                if s.get("flag") in ("check", "static", "plane_or_satellite"):
                    out[s["flag"]] += 1
    return out


def _kill_pool(pool, immediate: bool):
    """Shut a ProcessPoolExecutor down. immediate: terminate the workers now (a frame can take a
    minute) instead of waiting for them, so nothing is left running."""
    procs = list((getattr(pool, "_processes", None) or {}).values())
    if not immediate:
        pool.shutdown(wait=True)
        return
    pool.shutdown(wait=False, cancel_futures=True)
    for p in procs:
        try:
            p.terminate()
        except Exception:
            pass
    for p in procs:
        try:
            p.join(2.0)
            if p.is_alive():
                p.kill()
                p.join(1.0)
        except Exception:
            pass


def run_scan(folder, files, session: Session, master=None, params: dict | None = None, workers: int | None = None,
             progress=None, cancel: threading.Event | None = None, force: bool = False, radiant=None,
             flip: bool = False, rolling: bool = False, registration: dict | None = None) -> dict:
    """Scan `files` (Paths) into `session`. See the module docstring.

    params: flat dict of overrides for DetectParams and ScanOpts fields (see master_params()).
    radiant: optional (x, y) pixel position to rank trails against.
    flip: read FITS/TIFF frames flipped vertically (XISF is never flipped).
    rolling: no master; each sub is compared with the median of its nearest neighbours in the whole
    `files` list (name/time order), also when only some of the subs need scanning.
    registration: result of register.compute_registration for these files (not with rolling): subs are
    read lined up, those it left out are recorded with their reason and not scanned."""
    global _FLIP
    _FLIP = bool(flip)
    t_start = time.time()
    progress = progress or (lambda f, m: None)
    cancel = cancel or threading.Event()
    files = [Path(f) for f in files]
    dp, opts, dp_median = split_params(params)
    def stop_check():
        if cancel.is_set():
            raise InterruptedError("cancelled")

    _progress = progress

    def progress(f, m):      # every progress report is a chance to stop (median build reports per strip)
        stop_check()
        _progress(f, m)

    progress(0.0, f"Reading headers of {len(files)} frames")
    ex = cf.ThreadPoolExecutor(8)
    try:
        futs = [ex.submit(header_info, f) for f in files]
        for fu in futs:
            while True:
                try:
                    fu.result(timeout=0.3)
                    break
                except cf.TimeoutError:
                    stop_check()
            stop_check()
        infos = {f: fu.result() for f, fu in zip(files, futs)}
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    files = order_files(files, infos)
    summary = {"frames": len(files), "scanned": 0, "skipped": 0, "errors": 0, "cancelled": False}
    if not files:
        return {**summary, "seconds": 0.0, "workers": 0, "reference": None}

    every, left, lineup = files, [], ""
    if registration is not None:
        register.set_registry(register.entries_for(registration, folder))
        lineup = register.identity_of(registration)
        records = registration["records"]
        left = [f for f in files if not records.get(f.name, {}).get("ok")]
        files = [f for f in files if records.get(f.name, {}).get("ok")]
        summary["left_out"] = len(left)
    cfg_ref, desc, ident = _prepare_reference(files, master, opts, progress, stop_check, rolling=rolling and master is None,
                                              lineup=lineup)
    mode = cfg_ref["mode"]
    use_dp = dp if mode == "master" else dp_median
    key = scan_key(mode, ident, params, flip, lineup)
    todo = [f for f in files if force or session.needs_scan(f, key) is not None]
    summary["skipped"] = len(files) - len(todo)
    for f in left:                  # listed with the reason; not scanned and not an error
        why = registration["records"].get(f.name, {}).get("reason", "not lined up")
        session.add_scan({"path": str(f), "name": f.name, **file_id(f), "status": "left_out", "error": why, "key": key,
                          "streaks": [], "flags": {}, "match": None, "epoch": infos[f]["epoch"], "time": infos[f]["time"]})
    auto = default_workers()
    if lineup:          # lining a sub up as it is read needs about 1 GB more per worker
        auto = max(1, min(auto, int(_free_ram() / 3e9)))
    nw = max(1, min(workers or auto, len(todo))) if todo else 0
    cfg = {**cfg_ref, "dp": asdict(use_dp), "opts": asdict(opts), "key": key, "flip": bool(flip), "cache_dir": str(cache_dir()),
           "warps": register.entries() if lineup else {},
           "warp_threads": 1 if nw >= 4 else 2}
    session.set_setup(reference=desc, reference_ident=ident, mode=mode, engine=ENGINE_VERSION, key=key,
                      master=str(master) if master else None, files=len(every), flip=bool(flip),
                      registration={"active": True, "id": lineup} if lineup else None,
                      reference_file=cfg_ref.get("master"),
                      **({"order": [f.name for f in files]} if mode == "rolling" else {}))   # neighbours for export and previews
    rss = 0.0
    sec = []
    if todo and summary["skipped"] and not force:
        done = summary["skipped"]
        estimate.carry(f"Carrying on from sub {done + 1} of {len(files)}" if todo == files[done:]
                       else f"{done} of {len(files)} subs were scanned before")
    step = "roll" if mode == "rolling" else "scan"
    if todo:
        estimate.tick(step, 0, len(todo))
        progress(0.15, f"Scanning {len(todo)} frames with {nw} workers ({desc})")
        ctx = mp.get_context("spawn")
        done_n = 0
        pool = cf.ProcessPoolExecutor(nw, mp_context=ctx, initializer=_init_worker, initargs=(cfg,))
        try:
            it = iter(todo)
            pending: set = set()
            exhausted = False

            def harvest(done):
                nonlocal rss, done_n
                for fu in done:
                    try:
                        rec = fu.result()
                    except Exception as e:  # worker crash
                        rec = None
                        summary["errors"] += 1
                        _progress(0.15 + 0.8 * done_n / len(todo), f"worker failed: {e}")
                    if rec is None:
                        continue
                    rss = max(rss, rec.pop("rss_mb", 0.0))
                    sec.append(rec["seconds"])
                    rec.pop("trace", None) if rec["status"] != "error" else None
                    session.add_scan(rec)
                    done_n += 1
                    summary["scanned"] += 1
                    summary["errors"] += rec["status"] == "error"
                    estimate.tick(step, done_n, len(todo))
                    _progress(0.15 + 0.8 * done_n / len(todo), f"Scanned {done_n}/{len(todo)}: {rec['name']}")

            while True:
                while not exhausted and not cancel.is_set() and len(pending) < nw + 1:
                    try:
                        f = next(it)
                    except StopIteration:
                        exhausted = True
                        break
                    pending.add(pool.submit(scan_frame, str(f)))
                if cancel.is_set():
                    # keep what already finished, drop the rest at once (frames in flight are lost)
                    harvest([fu for fu in pending if fu.done() and not fu.cancelled()])
                    summary["cancelled"] = True
                    break
                if not pending:
                    break
                done, pending = cf.wait(pending, timeout=0.3, return_when=cf.FIRST_COMPLETED)
                harvest(done)
        finally:
            _kill_pool(pool, immediate=summary["cancelled"])
    if summary["cancelled"]:
        cross = None          # skip the cross-frame pass; the next scan or Re-score does it
    else:
        if todo:
            estimate.tick("finish", 0, len(files))
        _progress(0.96, "Cross-frame pass: recurrence, continuation, radiant")
        cross = rescore(session, radiant=radiant, opts=opts, names={f.name for f in files})
        _progress(1.0, "Done")
    raw.clear_tmp()          # decoded copies of raw subs (median references)
    summary.update(summarize(session, every))
    summary.update({"seconds": round(time.time() - t_start, 1), "workers": nw, "reference": desc, "mode": mode,
                    "sec_per_frame": round(float(np.mean(sec)), 2) if sec else None,
                    "peak_rss_mb_per_worker": rss, "cross": cross, "key": key})
    return summary
