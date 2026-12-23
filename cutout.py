"""Cut-out for "Put it on a photo": which part of the photo is sky, and a soft mask that follows its edges.

guess_sky()  a first guess, on a reduced copy.
Matte        the mask being worked on.  It lives at the size of the preview picture:

    h       hard choice for every pixel, 1 = keep the photo, 0 = sky (first guess plus brush strokes)
    a, b    the edge filter:  keep = curve(a . photo + b)     (a colour guided filter, He, Sun and Tang)
    keep    that, on the preview photo: what the page shows
    front   the preview photo with the old sky's colour taken out of the edge pixels

full() applies the same a, b and curve to the full-size photo, so the saved picture and the preview agree.
Everything is a pure function of h and the softness, worked out in fixed tiles: a brush stroke can change
nothing further from it than reach(), and undo gives back exactly the same pixels.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, PngImagePlugin
from scipy import ndimage as ndi
from scipy.spatial import ConvexHull, QhullError

from paths import config_dir

GUESS_SIDE = 1200       # long side the first guess is made on
TILE = 192              # preview px
NEAR = 4                # within this of the drawn edge, the colours decide which side a pixel is on
MEAN = 8                # radius: "what do the two sides look like just here"
GUIDE = 4               # radius of the guided filter
EPS = 5e-4              # its smoothness: a little above the noise of a night photo
FRONT = 7               # radius: the colour of the old sky next to an edge
CENTRE, WIDTH = 0.55, 0.7       # the curve: a little over one half pulls the edge in, away from the old sky
SOFT_SIGMA = 6.0        # extra blur at full softness, preview px
FLOOR = 0.3             # decontamination divides by no less than this
HISTORY = 100
KEPT = 40               # remembered masks
NOTCH = 14              # how far (preview px) the first guess may reach into narrow gaps at the finer size


# ======================================================================================
# first guess
# ======================================================================================
def guess_sky(photo: np.ndarray) -> np.ndarray:
    """photo (H, W, 3) uint8 -> bool (H, W): True = sky.

    1. Watershed on the colour gradient, flooded from the top and from the bottom: the two meet on the
       strongest edge between them, so stars and small clouds end up in the sky around them.
    2. A smooth colour model of that sky; what does not match it is not sky (hair, sand, a dark rock that
       the flood ran into), what matches it very well and touches the sky is.
    """
    H, W = photo.shape[:2]
    k = min(1.0, GUESS_SIDE / max(H, W))
    w, h = max(8, round(W * k)), max(8, round(H * k))
    f = np.asarray(Image.fromarray(photo).resize((w, h), Image.BOX), np.float32) / 255.0
    m = np.stack([ndi.median_filter(f[..., c], 5) for c in range(3)], -1)        # stars and noise out
    feat = np.stack([m @ np.float32([0.3, 0.6, 0.1]), m[..., 0] - m[..., 1],
                     (m[..., 0] + m[..., 1]) / 2 - m[..., 2]], -1)
    g = np.sqrt(sum(ndi.gaussian_gradient_magnitude(feat[..., c], 1.5) ** 2 for c in range(3)))
    levels = (np.clip(g / 0.25, 0, 1) * 65535).astype(np.uint16)
    marks = np.zeros((h, w), np.int16)
    band = max(2, h // 200)
    marks[:band], marks[-band:] = 1, 2
    flood = ndi.watershed_ift(levels, marks, structure=np.ones((3, 3))) == 1

    smooth = np.stack([ndi.gaussian_filter(feat[..., c], 1.0) for c in range(3)], -1)
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    x, y = x / w * 2 - 1, y / h * 2 - 1
    basis = np.stack([np.ones_like(x), x, y, x * x, x * y, y * y, y ** 3], -1)
    core = np.flatnonzero(ndi.binary_erosion(flood, iterations=4, border_value=1))[::17]
    if len(core) < 50:
        return flood
    A, V = basis.reshape(-1, basis.shape[-1])[core], smooth.reshape(-1, 3)[core]
    low = float(np.percentile(y.ravel()[core], 99.5))
    cy = np.minimum(y, low)
    held = np.stack([np.ones_like(x), x, cy, x * x, x * cy, cy * cy, cy ** 3], -1)
    use = np.ones(len(core), bool)
    for _ in range(5):
        coef = np.linalg.lstsq(A[use], V[use], rcond=None)[0]
        r = V - A @ coef
        sigma = np.maximum(np.median(np.abs(r[use]), 0) * 1.48, 0.015)
        use = np.sqrt(((r / sigma) ** 2).sum(1)) < 4
        if use.sum() < 50:
            return flood
    far = np.sqrt((((smooth - held @ coef) / sigma) ** 2).sum(-1))     # "how unlike the sky"

    bottom = np.flatnonzero(flood.any(1))
    above = np.arange(h)[:, None] <= (np.percentile(np.nonzero(flood)[0], 99.5) if len(bottom) else 0)
    sky = (flood & (far < 5.0)) | (above & (far < 4.0))
    sky = ndi.binary_dilation(ndi.binary_erosion(sky, iterations=2, border_value=1), iterations=2)  # cuts thin leaks
    lab, _ = ndi.label(sky)
    top = np.unique(lab[:3])
    sky = np.isin(lab, top[top > 0])
    lab, _ = ndi.label(~sky)                        # small things wholly inside the sky belong to it
    area = np.bincount(lab.ravel())
    small = np.setdiff1d(np.flatnonzero(area < 0.012 * h * w), np.r_[0, np.unique(lab[-3:])])
    sky |= np.isin(lab, small)
    if (w, h) == (W, H):
        return sky
    sky = np.asarray(Image.fromarray(sky.astype(np.float32)).resize((W, H), Image.BILINEAR)) > 0.5

    # narrow gaps (between rocks, under a ledge) are lost on the small copy: look again, near the edge only
    f = photo.astype(np.float32) / np.float32(255)
    f = np.stack([ndi.median_filter(f[..., c], 3) for c in range(3)], -1)
    xs = (np.arange(W, dtype=np.float32) + 0.5) / W * 2 - 1
    like = np.empty((H, W), bool)
    for y0 in range(0, H, 256):
        v = f[y0:y0 + 256]
        y = (np.arange(y0, y0 + len(v), dtype=np.float32) + 0.5)[:, None] / H * 2 - 1
        y = np.broadcast_to(np.minimum(y, low), v.shape[:2])
        x = np.broadcast_to(xs, v.shape[:2])
        m = np.stack([np.ones_like(x), x, y, x * x, x * y, y * y, y ** 3], -1) @ coef.astype(np.float32)
        d = np.stack([v @ np.float32([0.3, 0.6, 0.1]), v[..., 0] - v[..., 1],
                      (v[..., 0] + v[..., 1]) / 2 - v[..., 2]], -1) - m
        like[y0:y0 + 256] = (((d / sigma.astype(np.float32)) ** 2).sum(-1)) < 3.0 ** 2
    return ndi.binary_dilation(sky, iterations=NOTCH, mask=sky | like)


# ======================================================================================
# the mask being worked on
# ======================================================================================
def _box(a: np.ndarray, r: int) -> np.ndarray:
    return ndi.uniform_filter(a, 2 * r + 1, mode="nearest")


def curve(x: np.ndarray, soft: float) -> np.ndarray:
    t = np.clip((x - np.float32(CENTRE)) / np.float32(WIDTH + 0.4 * soft) + np.float32(0.5), 0.0, 1.0)
    return t * t * (3 - 2 * t)


def reach(soft: float) -> int:
    """How far (preview px) from a brush stroke the mask can change."""
    return max(NEAR + MEAN, FRONT + 2) + 2 * GUIDE + int(4 * SOFT_SIGMA * soft + 0.5) + 2


def _coefficients(h: np.ndarray, I: np.ndarray, soft: float) -> tuple:
    """h (y, x) 0/1 float32, I (y, x, 3) float32 -> a (y, x, 3), b (y, x)."""
    size = 2 * NEAR + 1
    near = ndi.maximum_filter(h, size) != ndi.minimum_filter(h, size)
    alpha = h.copy()
    if near.any():
        means, have = [], []
        for side in (h > 0.5, h <= 0.5):
            s = (side & ~near).astype(np.float32)
            n = _box(s, MEAN)
            have.append(n > 0.004)
            means.append(np.stack([_box(I[..., c] * s, MEAN) for c in range(3)], -1) / np.maximum(n, 1e-6)[..., None])
        line = means[0] - means[1]
        d2 = (line * line).sum(-1)
        along = np.clip(((I - means[1]) * line).sum(-1) / np.maximum(d2, 1e-6), 0.0, 1.0)
        sure = d2 / (d2 + 0.012) * (have[0] & have[1] & near)      # two sides that look alike: keep what was drawn
        alpha += sure * (along - h)
    if soft > 0:
        alpha = ndi.gaussian_filter(alpha, SOFT_SIGMA * soft)

    mI = np.stack([_box(I[..., c], GUIDE) for c in range(3)], -1)
    mp = _box(alpha, GUIDE)
    cov = np.stack([_box(I[..., c] * alpha, GUIDE) for c in range(3)], -1) - mI * mp[..., None]
    var = {}
    for i in range(3):
        for j in range(i, 3):
            var[i, j] = _box(I[..., i] * I[..., j], GUIDE) - mI[..., i] * mI[..., j] + (EPS if i == j else 0)
    rr, rg, rb, gg, gb, bb = var[0, 0], var[0, 1], var[0, 2], var[1, 1], var[1, 2], var[2, 2]
    i00, i01, i02 = gg * bb - gb * gb, gb * rb - rg * bb, rg * gb - gg * rb
    i11, i12, i22 = rr * bb - rb * rb, rg * rb - rr * gb, rr * gg - rg * rg
    det = np.maximum(rr * i00 + rg * i01 + rb * i02, 1e-12)
    c0, c1, c2 = cov[..., 0], cov[..., 1], cov[..., 2]
    a = np.stack([(i00 * c0 + i01 * c1 + i02 * c2) / det,
                  (i01 * c0 + i11 * c1 + i12 * c2) / det,
                  (i02 * c0 + i12 * c1 + i22 * c2) / det], -1)
    b = mp - (a * mI).sum(-1)
    return (np.stack([_box(a[..., c], GUIDE) for c in range(3)], -1), _box(b, GUIDE))


class Matte:
    def __init__(self, photo: np.ndarray, h: np.ndarray, soft: float = 0.25):
        """photo: the preview picture (y, x, 3) uint8.  h: (y, x), nonzero = keep the photo."""
        self.photo = photo
        self.H, self.W = photo.shape[:2]
        self.h = (np.asarray(h) != 0).astype(np.uint8)
        self.soft = float(soft)
        self.a = np.zeros((self.H, self.W, 3), np.float32)
        self.b = np.zeros((self.H, self.W), np.float32)
        self.keep = np.zeros((self.H, self.W), np.uint8)
        self.front = photo.copy()
        self.sky = np.zeros((self.H, self.W, 3), np.uint8)       # the old sky's colour next to edges
        self.has_sky = np.zeros((self.H, self.W), bool)
        self.undo_list: list = []
        self.redo_list: list = []
        self.update()

    # ---- working out ----------------------------------------------------------------
    def update(self, rect: tuple | None = None) -> tuple:
        """Work out the tiles that a change of h inside rect (x0, y0, x1, y1) can touch.
        Returns the rectangle that was rewritten."""
        x0, y0, x1, y1 = rect or (0, 0, self.W, self.H)
        R = reach(self.soft)
        tx0, ty0 = max(0, x0 - R) // TILE, max(0, y0 - R) // TILE
        tx1, ty1 = (min(self.W, x1 + R) - 1) // TILE, (min(self.H, y1 + R) - 1) // TILE
        M = R + 8
        for ty in range(ty0, ty1 + 1):
            for tx in range(tx0, tx1 + 1):
                self._tile(tx * TILE, ty * TILE, M)
        return tx0 * TILE, ty0 * TILE, min(self.W, (tx1 + 1) * TILE), min(self.H, (ty1 + 1) * TILE)

    def _tile(self, x: int, y: int, M: int) -> None:
        x1, y1 = min(self.W, x + TILE), min(self.H, y + TILE)
        X0, Y0, X1, Y1 = max(0, x - M), max(0, y - M), min(self.W, x1 + M), min(self.H, y1 + M)
        inner = (slice(y - Y0, y1 - Y0), slice(x - X0, x1 - X0))
        out = (slice(y, y1), slice(x, x1))
        h = self.h[Y0:Y1, X0:X1]
        if h.min() == h.max():                       # all one thing: nothing to work out
            self.a[out], self.b[out], self.keep[out] = 0.0, float(h[0, 0]), 255 * h[0, 0]
            self.front[out], self.sky[out], self.has_sky[out] = self.photo[out], 0, False
            return
        I = self.photo[Y0:Y1, X0:X1].astype(np.float32) / np.float32(255)
        a, b = _coefficients(h.astype(np.float32), I, self.soft)
        alpha = curve((a * I).sum(-1) + b, self.soft)
        keep = np.rint(alpha * 255).astype(np.uint8)
        sure = ((keep < 6) & (ndi.maximum_filter(h, 5) == 0)).astype(np.float32)
        n = _box(sure, FRONT)
        old = np.stack([_box(I[..., c] * sure, FRONT) for c in range(3)], -1) / np.maximum(n, 1e-6)[..., None]
        has = n > 0.004
        self.a[out], self.b[out], self.keep[out] = a[inner], b[inner], keep[inner]
        self.sky[out] = np.rint(np.clip(old[inner], 0, 1) * 255).astype(np.uint8)
        self.has_sky[out] = has[inner]
        self.front[out] = _clean(self.photo[out], keep[inner], self.sky[out], self.has_sky[out])

    # ---- changes --------------------------------------------------------------------
    def _set(self, rect: tuple, new: np.ndarray) -> tuple | None:
        x0, y0, x1, y1 = rect
        old = self.h[y0:y1, x0:x1]
        diff = old != new
        if not diff.any():
            return None
        ys, xs = np.flatnonzero(diff.any(1)), np.flatnonzero(diff.any(0))
        rect = (x0 + int(xs[0]), y0 + int(ys[0]), x0 + int(xs[-1]) + 1, y0 + int(ys[-1]) + 1)
        cut = (slice(rect[1] - y0, rect[3] - y0), slice(rect[0] - x0, rect[2] - x0))
        shape = old[cut].shape
        self.undo_list.append((rect, shape, np.packbits(old[cut]), np.packbits(new[cut])))
        del self.undo_list[:-HISTORY]
        self.redo_list.clear()
        self.h[y0:y1, x0:x1] = new
        return self.update(rect)

    def stroke(self, points, radius: float, keep: bool) -> tuple | None:
        """points [(x, y)] and radius in preview px.  Returns the rectangle rewritten, or None."""
        pts = np.clip(np.asarray(points, float).reshape(-1, 2), -1e5, 1e5)
        if not len(pts) or not np.isfinite(pts).all() or not radius > 0:
            return None
        r = min(float(radius), float(max(self.W, self.H)))
        x0, y0 = (int(max(0, np.floor(pts[:, i].min() - r - 1))) for i in (0, 1))
        x1 = int(min(self.W, np.ceil(pts[:, 0].max() + r + 2)))
        y1 = int(min(self.H, np.ceil(pts[:, 1].max() + r + 2)))
        if x1 <= x0 or y1 <= y0:
            return None
        k = 4                                        # drawn 4x and reduced: a smooth outline
        im = Image.new("L", ((x1 - x0) * k, (y1 - y0) * k), 0)
        d = ImageDraw.Draw(im)
        q = [((px - x0) * k, (py - y0) * k) for px, py in pts]
        if len(q) > 1:
            d.line(q, fill=255, width=max(1, round(2 * r * k)))
        for px, py in q:                             # round ends and joints
            d.ellipse((px - r * k, py - r * k, px + r * k, py + r * k), fill=255)
        hit = np.asarray(im.resize((x1 - x0, y1 - y0), Image.BOX)) >= 128
        new = self.h[y0:y1, x0:x1].copy()
        new[hit] = 1 if keep else 0
        return self._set((x0, y0, x1, y1), new)

    def replace(self, h: np.ndarray) -> tuple | None:
        return self._set((0, 0, self.W, self.H), (np.asarray(h) != 0).astype(np.uint8))

    def step(self, back: bool) -> tuple | None:
        src, dst = (self.undo_list, self.redo_list) if back else (self.redo_list, self.undo_list)
        if not src:
            return None
        item = src.pop()
        rect, shape, before, after = item
        v = np.unpackbits(before if back else after, count=shape[0] * shape[1]).reshape(shape)
        self.h[rect[1]:rect[3], rect[0]:rect[2]] = v
        dst.append(item)
        return self.update(rect)

    def set_soft(self, soft: float) -> tuple | None:
        soft = min(max(float(soft), 0.0), 1.0)
        if soft == self.soft:
            return None
        self.soft = soft
        return self.update()

    # ---- using it -------------------------------------------------------------------
    def hull(self) -> list:
        """Corners of the smallest convex shape around the sky part, as shares of width and height."""
        step = max(1, max(self.W, self.H) // 500)
        ys, xs = np.nonzero(self.keep[::step, ::step] < 128)
        if not len(xs):
            return []
        x0, y0 = xs * step, ys * step
        p = np.concatenate([np.stack([x0 + dx, y0 + dy], 1) for dx in (0, step) for dy in (0, step)])
        p = np.minimum(p, (self.W, self.H)).astype(float)
        try:
            p = p[ConvexHull(p).vertices]
        except (QhullError, ValueError):
            pass
        return [[round(float(x) / self.W, 5), round(float(y) / self.H, 5)] for x, y in p]

    def full(self, photo: np.ndarray, progress=None, block: int = 256) -> tuple:
        """photo: the full-size picture (H, W, 3) uint8.
        -> (photo with clean edges, uint8), (keep, float32 0..1, H x W)."""
        H, W = photo.shape[:2]
        if (W, H) == (self.W, self.H):
            return self.front.copy(), self.keep.astype(np.float32) / np.float32(255)
        front = photo.copy()
        keep = np.empty((H, W), np.float32)
        planes = [Image.fromarray(np.ascontiguousarray(self.a[..., c])) for c in range(3)] + [Image.fromarray(self.b)]
        # the old sky's colour, spread into the places that have none so that enlarging does not mix in black
        if self.has_sky.any():
            _, (iy, ix) = ndi.distance_transform_edt(~self.has_sky, return_indices=True)
            old = self.sky[iy, ix]
        else:
            old = self.sky
        old = Image.fromarray(np.ascontiguousarray(old))
        has = Image.fromarray(self.has_sky.astype(np.uint8) * 255)
        sx, sy = self.W / W, self.H / H
        for y0 in range(0, H, block):
            n = min(block, H - y0)
            box = (0, y0 * sy, self.W, (y0 + n) * sy)
            I = photo[y0:y0 + n].astype(np.float32) / np.float32(255)
            x = np.array(planes[3].resize((W, n), Image.BILINEAR, box=box), np.float32)
            for c in range(3):
                x += np.asarray(planes[c].resize((W, n), Image.BILINEAR, box=box), np.float32) * I[..., c]
            alpha = curve(x, self.soft)
            keep[y0:y0 + n] = alpha
            front[y0:y0 + n] = _clean(photo[y0:y0 + n], np.rint(alpha * 255).astype(np.uint8),
                                      np.asarray(old.resize((W, n), Image.BILINEAR, box=box)),
                                      np.asarray(has.resize((W, n), Image.NEAREST, box=box)) > 0)
            if progress:
                progress((y0 + n) / H)
        return front, keep


def _clean(photo: np.ndarray, keep: np.ndarray, old: np.ndarray, has: np.ndarray) -> np.ndarray:
    """An edge pixel is part foreground, part old sky: I = k F + (1-k) B.  Gives F (uint8)."""
    out = photo.copy()
    edge = has & (keep > 4) & (keep < 251)
    if edge.any():
        k = keep[edge].astype(np.float32)[:, None] / 255
        B = old[edge].astype(np.float32)
        F = B + (photo[edge].astype(np.float32) - B) / np.maximum(k, FLOOR)     # floor: noise is not blown up
        out[edge] = np.rint(np.clip(F, 0, 255)).astype(np.uint8)
    return out


# ======================================================================================
# remembered per folder and photo, as a small black and white PNG in the app's settings folder
# ======================================================================================
_NAME = re.compile(r"[0-9a-f]{20}\.png")


def _mask_dir() -> Path:
    return config_dir() / "masks"


def _mask_file(folder: str, photo: Path) -> Path:
    key = f"{folder}\0{photo.resolve()}".encode("utf-8", "surrogateescape")
    return _mask_dir() / (hashlib.sha1(key).hexdigest()[:20] + ".png")


def _stamp(photo: Path) -> str:
    st = photo.stat()
    return json.dumps([st.st_size, st.st_mtime_ns])


def save_mask(folder: str, photo: Path, h: np.ndarray) -> None:
    """Best effort: a mask that cannot be written is only not remembered."""
    try:
        f = _mask_file(folder, photo)
        f.parent.mkdir(parents=True, exist_ok=True)
        info = PngImagePlugin.PngInfo()
        info.add_text("photo", _stamp(photo))
        tmp = f.with_name(f.name + ".tmp")
        Image.fromarray(h.astype(bool)).save(tmp, "PNG", pnginfo=info)
        tmp.replace(f)
        old = sorted((p for p in f.parent.iterdir() if _NAME.fullmatch(p.name)), key=lambda p: p.stat().st_mtime)
        for p in old[:-KEPT]:
            p.unlink()
    except OSError:
        pass


def load_mask(folder: str, photo: Path, size: tuple) -> np.ndarray | None:
    """The mask kept for this photo in this folder, if the photo is unchanged.  size = (width, height)."""
    try:
        with Image.open(_mask_file(folder, photo)) as im:
            im.load()
            if im.size != tuple(size) or im.info.get("photo") != _stamp(photo):
                return None
            return np.asarray(im.convert("L")) > 127
    except (OSError, ValueError):
        return None


def forget_masks() -> None:
    """Factory reset.  Only the files this module wrote."""
    d = _mask_dir()
    if not d.is_dir() or d.is_symlink():
        return
    for p in d.iterdir():
        if _NAME.fullmatch(p.name.removesuffix(".tmp")):
            p.unlink(missing_ok=True)
    try:
        d.rmdir()
    except OSError:
        pass
