"""Line the frames up with any picture of the same sky, by its stars.

``align_to_base(ref, base)`` finds the transform that maps pixel coordinates of the frames'
reference image onto a base picture (cropped, rotated, resized, mirrored, or simply the same
registration).  Stars are detected on a binned, background-subtracted luminance copy and
centred at full resolution, matched with triangle invariants (sorted side ratios of triangles
made from each star's nearest neighbours), the best similarity transform is found by voting and
inlier counting, then refined by least squares (and a full affine when it clearly helps).

Coordinates are pixel-centre coordinates, (x, y) with x to the right and y down, the convention
of ``scipy.ndimage``.  The transform is a 2x3 matrix M: ``[xb, yb] = M @ [x, y, 1]``.
Pure numpy / scipy.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from scipy import ndimage as ndi
from scipy.spatial import cKDTree

FAIL_TEXT = ("Couldn't find the same stars in this picture. "
             "It must show the same part of the sky as your frames. "
             "To put the meteors on a different photo, use Create Composite.")
MIN_INLIERS = 12            # stars that must agree for a match to count
MAX_RMS = 1.5               # base pixels
SAME_PX = 0.3               # a transform that moves no pixel by more than this is "already aligned"
STRETCHED_SKY = 0.08        # a float / 16-bit picture whose sky median is above this counts as stretched
MAX_STARS = 250


# --------------------------------------------------------------------------------------
# star detection
# --------------------------------------------------------------------------------------
def _binned_luminance(img: np.ndarray, b: int) -> tuple[np.ndarray, float]:
    """(binned channel-mean luminance, maximum of the full-resolution luminance), strip by strip."""
    C, H, W = img.shape
    hb, wb = H // b, W // b
    out = np.empty((hb, wb), np.float32)
    step = max(b, (256 // b) * b)
    mx = 0.0
    for y in range(0, hb * b, step):
        y1 = min(y + step, hb * b)
        s = img[:, y:y1, :wb * b].mean(axis=0, dtype=np.float32)
        mx = max(mx, float(s.max()))
        out[y // b:y1 // b] = s if b == 1 else s.reshape((y1 - y) // b, b, wb, b).mean(axis=(1, 3))
    return out, mx


def _background(a: np.ndarray, block: int = 32) -> np.ndarray:
    """Smooth background: block medians (zero pixels ignored) interpolated back to full size."""
    h, w = a.shape
    nby, nbx = -(-h // block), -(-w // block)
    pad = np.pad(a, ((0, nby * block - h), (0, nbx * block - w)), mode="edge")
    blocks = pad.reshape(nby, block, nbx, block).transpose(0, 2, 1, 3).reshape(nby, nbx, -1)
    nz = np.where(blocks > 0, blocks, np.nan)
    with np.errstate(all="ignore"):
        med = np.nanmedian(nz, axis=2)
    med = np.where(np.isfinite(med), med, np.nanmedian(med) if np.isfinite(med).any() else 0.0)
    if med.shape == (1, 1):
        return np.full((h, w), float(med[0, 0]), np.float32)
    yy = (np.arange(h) + 0.5) / block - 0.5
    xx = (np.arange(w) + 0.5) / block - 0.5
    grid = np.meshgrid(np.clip(yy, 0, nby - 1), np.clip(xx, 0, nbx - 1), indexing="ij")
    return ndi.map_coordinates(med.astype(np.float32), grid, order=1, mode="nearest").astype(np.float32)


def find_stars(img: np.ndarray, max_stars: int = MAX_STARS, target: int = 2000) -> np.ndarray:
    """Brightest well-separated, non-saturated point sources of a (C, H, W) image.

    Returns (N, 2) float64 (x, y), brightest first, centroids refined at full resolution."""
    img = np.asarray(img)
    if img.ndim == 2:
        img = img[None]
    C, H, W = img.shape
    b = max(1, int(np.ceil(max(H, W) / target)))
    lum, gmax = _binned_luminance(img, b)
    hb, wb = lum.shape
    if hb < 24 or wb < 24:
        return np.zeros((0, 2))
    zero = lum <= 0
    valid = None
    if zero.mean() > 0.001:                 # black borders of a rotated / cropped picture
        fill = float(np.median(lum[~zero])) if (~zero).any() else 0.0
        lum = np.where(zero, fill, lum)
        valid = ndi.binary_erosion(~zero, iterations=6)
    r = lum - _background(lum)
    sm = ndi.gaussian_filter(r, 1.2)
    sig = 1.4826 * float(np.median(np.abs(sm - np.median(sm)))) + 1e-9
    thr = float(np.median(sm)) + 6.0 * sig
    peak = (sm == ndi.maximum_filter(sm, size=11)) & (sm > thr)
    if valid is not None:
        peak &= valid
    peak[:6] = peak[-6:] = False
    peak[:, :6] = peak[:, -6:] = False
    ys, xs = np.nonzero(peak)
    if len(ys) == 0:
        return np.zeros((0, 2))
    rmax = ndi.maximum_filter(r, size=3)[ys, xs]
    keep = sm[ys, xs] >= 0.2 * rmax                     # hot pixels keep little of their peak when smoothed
    ys, xs = ys[keep], xs[keep]
    val = sm[ys, xs]
    # blends: another candidate right next to it
    if len(ys) > 1:
        t = cKDTree(np.c_[xs, ys])
        d, _ = t.query(np.c_[xs, ys], k=2)
        ok = d[:, 1] > 7.0
        ys, xs, val = ys[ok], xs[ok], val[ok]
    order = np.argsort(-val)[:int(max_stars * 1.6)]
    ys, xs = ys[order], xs[order]
    del lum, r, sm

    hw = max(5, 3 * b + 1)
    sat_level = 0.98 * gmax if gmax > 0.5 else None
    out = []
    for yb, xb in zip(ys, xs):
        cx, cy = xb * b + (b - 1) / 2.0, yb * b + (b - 1) / 2.0
        x0, y0 = int(round(cx)) - hw, int(round(cy)) - hw
        if x0 < 0 or y0 < 0 or x0 + 2 * hw + 1 > W or y0 + 2 * hw + 1 > H:
            continue
        win = img[:, y0:y0 + 2 * hw + 1, x0:x0 + 2 * hw + 1].mean(axis=0, dtype=np.float64)
        if sat_level is not None and (win >= sat_level).sum() >= 4:
            continue
        p = np.maximum(win - np.median(win), 0.0)
        if p.sum() <= 0:
            continue
        gy, gx = np.mgrid[-hw:hw + 1, -hw:hw + 1]
        mx, my = cx - x0 - hw, cy - y0 - hw             # current estimate relative to the window centre
        sg = max(1.5, 0.8 * b + 1.0)
        for _ in range(4):
            wgt = p * np.exp(-((gx - mx) ** 2 + (gy - my) ** 2) / (2 * sg * sg))
            s = wgt.sum()
            if s <= 0:
                break
            mx, my = float((wgt * gx).sum() / s), float((wgt * gy).sum() / s)
        fx, fy = x0 + hw + mx, y0 + hw + my
        if abs(fx - cx) > 2.0 * b + 1 or abs(fy - cy) > 2.0 * b + 1:
            continue
        out.append((fx, fy))
        if len(out) >= max_stars:
            break
    return np.asarray(out, np.float64).reshape(-1, 2)


# --------------------------------------------------------------------------------------
# triangle matching
# --------------------------------------------------------------------------------------
def _triangles(P: np.ndarray, k: int = 8):
    """Triangles of each star with pairs of its k nearest neighbours.

    Returns (verts (T,3) star indices ordered by the length of the opposite side, longest first;
    inv (T,2) = (b/c, a/c) of the sorted sides; sign (T,) orientation of the ordered vertices)."""
    n = len(P)
    kk = min(k + 1, n)
    _, idx = cKDTree(P).query(P, kk)
    ia, ib = np.triu_indices(kk - 1, 1)
    nb = idx[:, 1:]
    tri = np.stack([np.repeat(np.arange(n)[:, None], len(ia), 1), nb[:, ia], nb[:, ib]], -1).reshape(-1, 3)
    tri = np.unique(np.sort(tri, axis=1), axis=0)
    p = P[tri]                                           # (T, 3, 2)
    s = np.stack([np.linalg.norm(p[:, 1] - p[:, 2], axis=1), np.linalg.norm(p[:, 0] - p[:, 2], axis=1),
                  np.linalg.norm(p[:, 0] - p[:, 1], axis=1)], 1)    # side opposite each vertex
    order = np.argsort(-s, axis=1)
    ss = np.take_along_axis(s, order, 1)
    v = np.take_along_axis(tri, order, 1)
    q = P[v]
    cross = (q[:, 1, 0] - q[:, 0, 0]) * (q[:, 2, 1] - q[:, 0, 1]) - (q[:, 1, 1] - q[:, 0, 1]) * (q[:, 2, 0] - q[:, 0, 0])
    c = ss[:, 0]
    with np.errstate(divide="ignore", invalid="ignore"):
        inv = np.stack([ss[:, 1] / c, ss[:, 2] / c], 1)
        good = (c > 0) & (np.abs(cross) / (c * c) > 0.05) & (inv[:, 0] < 0.95) & (inv[:, 1] < 0.95 * inv[:, 0])
    return v[good], inv[good], np.sign(cross[good])


def _fit_similarity(a: np.ndarray, b: np.ndarray, flip: bool) -> tuple[complex, complex]:
    """Least-squares s, t with b = s * a' + t (complex), a' = a with x negated when `flip`."""
    za = (a[:, 1] * 1j) + (-a[:, 0] if flip else a[:, 0])
    zb = b[:, 0] + 1j * b[:, 1]
    ma, mb = za.mean(), zb.mean()
    ca, cb = za - ma, zb - mb
    den = float((np.abs(ca) ** 2).sum())
    s = complex((np.conj(ca) * cb).sum() / den) if den > 0 else 1.0 + 0j
    return s, mb - s * ma


def _matrix(s: complex, t: complex, flip: bool) -> np.ndarray:
    f = -1.0 if flip else 1.0
    return np.array([[s.real * f, -s.imag, t.real], [s.imag * f, s.real, t.imag]])


def _apply(M: np.ndarray, P: np.ndarray) -> np.ndarray:
    return P @ M[:, :2].T + M[:, 2]


def _inliers(M: np.ndarray, A: np.ndarray, tb: cKDTree, tol: float):
    """(index into A, index into B, distance) of the unique nearest matches within tol."""
    d, j = tb.query(_apply(M, A), distance_upper_bound=tol)
    ok = np.isfinite(d)
    ia = np.nonzero(ok)[0]
    ja, da = j[ok], d[ok]
    if len(ia):                                          # one A star per B star: keep the closest
        o = np.lexsort((da, ja))
        first = np.r_[True, ja[o][1:] != ja[o][:-1]]
        keep = o[first]
        ia, ja, da = ia[keep], ja[keep], da[keep]
    return ia, ja, da


def _refine(M: np.ndarray, A: np.ndarray, B: np.ndarray, tb: cKDTree, tols=(3.0, 2.0, 1.5, 1.2)):
    flip = np.linalg.det(M[:, :2]) < 0
    ia = ja = None
    for tol in tols:
        ia, ja, _ = _inliers(M, A, tb, tol)
        if len(ia) < 4:
            break
        s, t = _fit_similarity(A[ia], B[ja], flip)
        M = _matrix(s, t, flip)
    return M, ia, ja


def _fit_affine(A: np.ndarray, B: np.ndarray) -> np.ndarray:
    X = np.c_[A, np.ones(len(A))]
    sol, *_ = np.linalg.lstsq(X, B, rcond=None)
    return sol.T


def _describe(M: np.ndarray) -> dict:
    L = M[:, :2]
    det = float(np.linalg.det(L))
    flipped = det < 0
    scale = float(np.sqrt(abs(det)))
    cx = -1.0 if flipped else 1.0
    rot = float(np.degrees(np.arctan2(L[1, 0] * cx, L[0, 0] * cx)))
    return {"scale": scale, "rotation": rot, "flipped": bool(flipped)}


@dataclass
class AlignResult:
    ok: bool = False
    matrix: list = field(default_factory=lambda: [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])   # frame xy -> base xy
    aligned: bool = False        # same geometry: no warp needed
    matched: int = 0             # stars that fall near a base star after the fit
    inliers: int = 0             # stars used by the final fit
    rms: float = 0.0             # base pixels
    scale: float = 1.0
    rotation: float = 0.0        # degrees (y down: positive is clockwise on screen)
    flipped: bool = False
    affine: bool = False
    stars_ref: int = 0
    stars_base: int = 0
    stretched: bool = False
    sky: float = 0.0
    base_shape: tuple = ()
    frame_shape: tuple = ()
    message: str = ""

    def M(self) -> np.ndarray:
        return np.asarray(self.matrix, np.float64)

    def summary(self) -> str:
        if not self.ok:
            return self.message or FAIL_TEXT
        if self.aligned:
            return "Same size and position as your frames: the picture is already aligned."
        txt = (f"Lined up by {self.inliers} stars ({self.rms:.1f} px): scale {self.scale:.2f}, "
               f"rotated {self.rotation:.1f}\u00b0")
        if self.flipped:
            txt += ", flipped"
        return txt


def classify_stretched(base: np.ndarray, meta: dict | None = None) -> tuple[bool, float]:
    """(is it a stretched picture, sky median 0..1).

    8-bit pictures (JPEG, 8-bit PNG / TIFF) are always taken as stretched; float, 32-bit and
    16-bit data (XISF, FITS, TIFF, PNG) are stretched when the sky median is above STRETCHED_SKY
    (a linear stack has its sky near 0.01 to 0.05)."""
    s = base[:, ::8, ::8]
    lum = s.mean(axis=0)
    v = lum[lum > 0]
    sky = float(np.median(v)) if v.size else 0.0
    meta = meta or {}
    if meta.get("integer") and int(meta.get("bits") or 0) == 8:
        return True, sky
    return sky >= STRETCHED_SKY, sky


def match_stars(A: np.ndarray, B: np.ndarray, frame_shape: tuple, base_shape: tuple) -> AlignResult:
    """Transform mapping star list A (frames) onto star list B (base)."""
    res = AlignResult(stars_ref=len(A), stars_base=len(B), frame_shape=tuple(frame_shape), base_shape=tuple(base_shape))
    res.message = FAIL_TEXT
    if len(A) < MIN_INLIERS or len(B) < MIN_INLIERS:
        return res
    tb = cKDTree(B)
    best = None                                   # (count, M)

    def consider(M):
        nonlocal best
        ia, _, _ = _inliers(M, A, tb, 3.0)
        if best is None or len(ia) > best[0]:
            best = (len(ia), M)

    if tuple(frame_shape[-2:]) == tuple(base_shape[-2:]):
        consider(np.array([[1.0, 0, 0], [0, 1.0, 0]]))
    if best is None or best[0] < MIN_INLIERS:
        va, ia_, sa = _triangles(A)
        vb, ib_, sb = _triangles(B)
        if len(va) and len(vb):
            d, j = cKDTree(ib_).query(ia_, k=3, distance_upper_bound=0.015)
            d, j = d.reshape(len(ia_), -1), j.reshape(len(ia_), -1)
            ra, rk = np.nonzero(np.isfinite(d))
            rb = j[ra, rk]
            if len(ra) > 60000:
                sel = np.random.default_rng(1).choice(len(ra), 60000, replace=False)
                ra, rb = ra[sel], rb[sel]
            flip = sa[ra] != sb[rb]
            pa, pb = A[va[ra]], B[vb[rb]]                           # (R, 3, 2)
            za = np.where(flip[:, None], -pa[..., 0], pa[..., 0]) + 1j * pa[..., 1]
            zb = pb[..., 0] + 1j * pb[..., 1]
            ma, mb = za.mean(1), zb.mean(1)
            ca, cb = za - ma[:, None], zb - mb[:, None]
            s = (np.conj(ca) * cb).sum(1) / (np.abs(ca) ** 2).sum(1)
            t = mb - s * ma
            sc, ang = np.abs(s), np.degrees(np.angle(s))
            okh = (sc > 0.05) & (sc < 20)
            key = np.stack([flip.astype(int), np.round(np.log(np.where(okh, sc, 1)) / 0.02).astype(int),
                            np.round(ang / 2.0).astype(int) % 180], 1)
            key[~okh] = -9
            uk, inv, cnt = np.unique(key, axis=0, return_inverse=True, return_counts=True)
            inv = np.asarray(inv).reshape(-1)
            rng = np.random.default_rng(2)
            for ki in np.argsort(-cnt)[:12]:
                if cnt[ki] < 3 or uk[ki][0] == -9:
                    continue
                mem = np.nonzero(inv == ki)[0]
                if len(mem) > 25:
                    mem = rng.choice(mem, 25, replace=False)
                for h in mem:
                    consider(_matrix(s[h], t[h], bool(flip[h])))
    if best is None or best[0] < 6:
        return res
    M, ia, ja = _refine(best[1], A, B, tb)
    if ia is None or len(ia) < MIN_INLIERS:
        return res
    ia3, _, _ = _inliers(M, A, tb, 3.0)
    res.matched = int(len(ia3))
    resid = np.linalg.norm(_apply(M, A[ia]) - B[ja], axis=1)
    rms = float(np.sqrt((resid ** 2).mean()))
    if len(ia) >= 15:                                       # full affine when it clearly lowers the residual
        Ma = _fit_affine(A[ia], B[ja])
        sv = np.linalg.svd(Ma[:, :2], compute_uv=False)
        rms_a = float(np.sqrt((np.linalg.norm(_apply(Ma, A[ia]) - B[ja], axis=1) ** 2).mean()))
        if rms_a < 0.8 * rms and sv[1] / sv[0] > 0.9 and np.sign(np.linalg.det(Ma[:, :2])) == np.sign(np.linalg.det(M[:, :2])):
            ia2, ja2, _ = _inliers(Ma, A, tb, 1.5)
            if len(ia2) >= len(ia) - 1:
                M, ia, ja = _fit_affine(A[ia2], B[ja2]), ia2, ja2
                resid = np.linalg.norm(_apply(M, A[ia]) - B[ja], axis=1)
                rms, res.affine = float(np.sqrt((resid ** 2).mean())), True
    d = _describe(M)
    res.matrix, res.inliers, res.rms = M.tolist(), int(len(ia)), rms
    res.scale, res.rotation, res.flipped = d["scale"], d["rotation"], d["flipped"]
    if res.inliers < MIN_INLIERS or rms > MAX_RMS or not (0.05 < d["scale"] < 20):
        return res
    res.ok = True
    res.message = ""
    # already aligned: no corner of the frame moves by more than SAME_PX
    if tuple(frame_shape[-2:]) == tuple(base_shape[-2:]):
        h, w = frame_shape[-2:]
        corners = np.array([[0, 0], [w - 1, 0], [0, h - 1], [w - 1, h - 1]], float)
        if float(np.abs(_apply(M, corners) - corners).max()) < SAME_PX:
            res.aligned = True
            res.matrix = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    return res


_CACHE: dict = {}


def align_to_base(ref: np.ndarray, base: np.ndarray, meta: dict | None = None, key=None) -> AlignResult:
    """Find the transform frame xy -> base xy.  `ref` is the frames' reference (C, H, W), `base` the
    base picture (C, H, W) in 0..1, `meta` as read_base_picture returns.  `key` (hashable, e.g.
    (path, mtime, image, reference id)) caches the result."""
    if key is not None and key in _CACHE:
        return _CACHE[key]
    A = find_stars(ref)
    B = find_stars(base)
    res = match_stars(A, B, ref.shape, base.shape)
    res.stretched, res.sky = classify_stretched(base, meta)
    res.base_shape, res.frame_shape = tuple(base.shape), tuple(ref.shape)
    if key is not None:
        _CACHE.clear()          # one entry is enough: the picture in use
        _CACHE[key] = res
    return res


def warp_to_base(layer: np.ndarray, M: np.ndarray, out_hw: tuple[int, int], channels: int | None = None) -> np.ndarray:
    """Resample a frame-geometry (C, H, W) array into base geometry (bilinear, zero outside).
    Strong shrinking is pre-smoothed a little so thin trails are not lost."""
    C = layer.shape[0]
    Mf = np.vstack([np.asarray(M, np.float64), [0.0, 0.0, 1.0]])
    inv = np.linalg.inv(Mf)                                   # base xy -> frame xy
    sc = float(np.sqrt(abs(np.linalg.det(Mf[:2, :2]))))
    # ndimage works on (row, col) = (y, x)
    mat = np.array([[inv[1, 1], inv[1, 0]], [inv[0, 1], inv[0, 0]]])
    off = np.array([inv[1, 2], inv[0, 2]])
    out = np.empty((channels or C, *out_hw), np.float32)
    for c in range(out.shape[0]):
        src = layer[min(c, C - 1)]
        if sc < 0.75:
            src = ndi.gaussian_filter(src, 0.5 / sc)
        ndi.affine_transform(src, mat, offset=off, output_shape=out_hw, output=out[c], order=1,
                             mode="constant", cval=0.0, prefilter=False)
    return out
