"""Put the finished meteor picture (the "sky") on a completely different photo.

The photo is the frame: it is never turned, stretched or moved.  The sky picture lies over it with one
scale for both directions, a rotation and a position, and is screen-blended where it covers the photo.

    photo = load_photo(path)                        # (H, W, 3) uint8, upright, sRGB
    out = composite(photo, sky, place, ...)         # (3, h, w)

place = {cx, cy, scale, rotation}, all relative to the photo so that a preview and the full size agree:
cx, cy    centre of the sky picture as a share of the photo's width and height
scale     width of the sky picture as a share of the photo's width
rotation  degrees, clockwise

mask (optional): (h, w) over the whole upright photo, any resolution, 1 = keep the photo, 0 = sky.
mode "blend": screen, with the sky held back where the mask keeps the photo.
mode "cut": the sky replaces the photo where the mask says sky.  cutout.py makes that mask.

The page does the same sums on its preview (COMP in static/index.html): change both together.
"""
from __future__ import annotations

import io
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

import raw
from finish import LUMA
from paths import cache_dir

PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"} | raw.RAW_EXTS
HEIC_EXTS = {".heic", ".heif"}
HEIC_TEXT = ("This HEIC photo (as iPhones save them) cannot be read here. Export the photo as JPEG "
             "(in Photos: File > Export) and choose that: it works.")
SIPS = "/usr/bin/sips"  # macOS: reads HEIC
NOTE = ("Composite: a photo and a meteor picture put together by AMI Meteor Studio. "
        "It is not a single exposure.")
FEATHER = 0.18          # soft edge of the sky picture, as a share of its shorter side
BLOCK = 256             # output rows worked on at a time
NEUTRAL_LIGHT = {"brightness": 0.0, "warmth": 0.0, "saturation": 1.0}


# ======================================================================================
# the photo
# ======================================================================================
def load_photo(path) -> np.ndarray:
    """(H, W, 3) uint8: upright, in sRGB.  ValueError with words for the user if it cannot be used."""
    p = Path(path)
    ext = p.suffix.lower()
    with open(p, "rb") as f:
        head = f.read(12)
    if ext in HEIC_EXTS or (head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"hevc")):
        return _load_heic(p)
    if ext not in PHOTO_EXTS:
        raise ValueError("Choose a JPEG, PNG, TIFF or camera raw photo (DNG and the like).")
    try:
        if ext in raw.RAW_EXTS:
            im = raw.load_picture(p)
        else:
            with Image.open(p) as f:
                f.load()
                im = ImageOps.exif_transpose(f)
        return _to_srgb(im)
    except ValueError:
        raise
    except Exception as e:  # noqa: BLE001  damaged, or a kind Pillow cannot read
        raise ValueError(f"Cannot read this photo ({type(e).__name__}: {e})") from e


def _load_heic(p: Path) -> np.ndarray:
    """On a Mac the system's own sips makes a lossless copy in the cache folder (it keeps the colour profile and
    the rotation tag), which is read and removed.  Elsewhere, or if that fails: say so."""
    if sys.platform != "darwin" or not os.path.isfile(SIPS):
        raise ValueError(HEIC_TEXT)
    tmp = None
    try:
        folder = cache_dir() / "heic"
        folder.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="sips_", suffix=".png", dir=folder)
        os.close(fd)
        subprocess.run([SIPS, "-s", "format", "png", str(p.resolve()), "--out", tmp], check=True, timeout=60,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with Image.open(tmp) as f:
            f.load()
            im = ImageOps.exif_transpose(f)
        return _to_srgb(im)
    except Exception as e:  # noqa: BLE001  not a picture, too slow, no room
        raise ValueError(HEIC_TEXT) from e
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)


def _to_srgb(im: Image.Image) -> np.ndarray:
    icc = im.info.get("icc_profile")
    if im.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I"):
        im = Image.fromarray((np.clip(np.asarray(im, np.int64), 0, 65535) // 257).astype(np.uint8), "L")
    if im.mode in ("P", "LA", "La", "PA", "RGBa") or "transparency" in im.info:
        im = im.convert("RGBA")
    if im.mode == "RGBA":
        under = Image.new("RGB", im.size)
        under.paste(im, mask=im.getchannel("A"))
        im = under
    if icc:          # iPhones save Display P3: without this the colours would come out flat
        try:
            from PIL import ImageCms
            want = "CMYK" if im.mode == "CMYK" else "L" if im.mode == "L" else "RGB"
            im = ImageCms.profileToProfile(im.convert(want), ImageCms.ImageCmsProfile(io.BytesIO(icc)),
                                           ImageCms.createProfile("sRGB"), outputMode="RGB")
        except Exception:  # noqa: BLE001  unreadable profile: the numbers are used as they are
            pass
    return np.asarray(im.convert("RGB"), np.uint8)


# ======================================================================================
# light
# ======================================================================================
def normalize_light(light: dict | None) -> dict:
    v = {**NEUTRAL_LIGHT, **(light or {})}
    lim = {"brightness": (-1.0, 1.0), "warmth": (-1.0, 1.0), "saturation": (0.0, 2.0)}
    out = {}
    for k, (lo, hi) in lim.items():
        x = float(v[k])
        out[k] = min(max(x, lo), hi) if math.isfinite(x) else NEUTRAL_LIGHT[k]
    return out


def apply_light(a: np.ndarray, light: dict) -> np.ndarray:
    """Warmth, brightness, then saturation on a (3, h, w) float32 picture in 0..1, in place."""
    b, w, s = light["brightness"], light["warmth"], light["saturation"]
    if w:
        for c, k in enumerate((0.25, 0.02, -0.25)):
            a[c] *= np.float32(1 + k * w)
        np.clip(a, 0.0, 1.0, out=a)
    if b < 0:
        a *= np.float32(2.0 ** (1.6 * b))
    elif b > 0:
        np.subtract(1.0, a, out=a)
        a **= np.float32(1 + 1.5 * b)
        np.subtract(1.0, a, out=a)
    if s != 1:
        y = a[0] * LUMA[0]
        y += a[1] * LUMA[1]
        y += a[2] * LUMA[2]
        a -= y
        a *= np.float32(s)
        a += y
        np.clip(a, 0.0, 1.0, out=a)
    return a


# ======================================================================================
# geometry
# ======================================================================================
def normalize_place(place: dict) -> dict:
    try:
        out = {k: float(place[k]) for k in ("cx", "cy", "scale", "rotation")}
    except (KeyError, TypeError, ValueError):
        raise ValueError("The place of the sky picture is not valid: press Reset")
    if not all(math.isfinite(v) for v in out.values()):
        raise ValueError("The place of the sky picture is not valid: press Reset")
    out["scale"] = min(max(out["scale"], 0.02), 40.0)
    out["cx"], out["cy"] = (min(max(out[k], -20.0), 20.0) for k in ("cx", "cy"))
    return out


class Geometry:
    """Where the sky picture (sw x sh) lies on a photo (pw x ph)."""

    def __init__(self, place: dict, photo_wh: tuple, sky_wh: tuple, sky_part: list | None = None):
        p = normalize_place(place)
        self.pw, self.ph = photo_wh
        self.sw, self.sh = sky_wh
        self.s = p["scale"] * self.pw / self.sw              # photo pixels per sky pixel
        t = math.radians(p["rotation"])
        cos, sin = math.cos(t), math.sin(t)
        cos, sin = (round(v) if abs(v - round(v)) < 1e-12 else v for v in (cos, sin))
        cx, cy = p["cx"] * self.pw, p["cy"] * self.ph
        # sky (u, v) = A @ photo (x, y) + b
        self.A = np.array([[cos, sin], [-sin, cos]], float) / self.s
        self.b = np.array([self.sw / 2, self.sh / 2]) - self.A @ (cx, cy)
        # how far the photo reaches beyond each side of the sky picture, in sky pixels
        # (in a cut-out: only the sky part of the photo counts; sky_part = its corners as shares of the photo)
        corners = [[0, 0], [1, 0], [0, 1], [1, 1]] if sky_part is None or not len(sky_part) else sky_part
        q = (np.array(corners, float) * (self.pw, self.ph)) @ self.A.T + self.b
        beyond = (-q[:, 0].min(), q[:, 0].max() - self.sw, -q[:, 1].min(), q[:, 1].max() - self.sh)
        f = FEATHER * min(self.sw, self.sh)
        # a soft edge only where the sky picture's side lies inside the photo, growing with how far inside
        self.soft = [min(f, max(e, 0.0)) for e in beyond]          # left, right, top, bottom

    def alpha(self, u: np.ndarray, v: np.ndarray, out_per_sky: float) -> np.ndarray:
        """How much of the sky picture shows at sky positions (u, v).  out_per_sky: output px per sky px."""
        a = np.ones(u.shape, np.float32)
        for d, soft in zip((u, self.sw - u, v, self.sh - v), self.soft):
            if soft * out_per_sky > 1:
                t = np.clip(d / np.float32(soft), 0.0, 1.0)
                a *= t * t * (3 - 2 * t)
            else:                                            # a plain anti-aliased edge
                a *= np.clip(d * np.float32(out_per_sky) + 0.5, 0.0, 1.0)
        return a


def output_frame(photo_wh: tuple, box: tuple | None, long_side: int = 0) -> tuple:
    """(box (x, y, w, h) in the photo, output (width, height), output px per photo px).  Never enlarged."""
    x, y, w, h = box or (0, 0, *photo_wh)
    k = min(1.0, long_side / max(w, h)) if long_side else 1.0
    return (x, y, w, h), (max(1, int(w * k + 1e-6)), max(1, int(h * k + 1e-6))), k


# ======================================================================================
# put together
# ======================================================================================
def composite(photo: np.ndarray, sky: np.ndarray, place: dict, light: dict | None = None, mode: str = "blend",
              mask: np.ndarray | None = None, box: tuple | None = None, long_side: int = 0,
              dtype=np.float32, block: int = BLOCK, progress=None, sky_part: list | None = None, under: np.ndarray | None = None) -> np.ndarray:
    """photo: (H, W, 3) uint8.  sky: (3 or 1, h, w), float in 0..1 or uint16.  box: (x, y, w, h) of the
    photo to keep.  Returns (3, out_h, out_w) as float32 0..1, or uint8 / uint16 if asked.
    progress(fraction) is called between blocks and may raise to stop."""
    if mode not in ("blend", "cut"):
        raise ValueError(f"unknown mode {mode!r}")
    if mode == "cut" and mask is None:
        raise ValueError("Cut-out needs a mask")
    light = normalize_light(light)
    say = progress or (lambda f: None)
    ph, pw = photo.shape[:2]
    C, sh, sw = sky.shape
    g = Geometry(place, (pw, ph), (sw, sh), sky_part)
    (bx, by, bw, bh), (ow, oh), k = output_frame((pw, ph), box, long_side)
    src_box = (bx, by, min(bx + ow / k, pw), min(by + oh / k, ph))
    say(0.0)

    # --- the photo at the output size (Lanczos reduces without aliasing)
    if (ow, oh) == (bw, bh):
        small = photo[by:by + bh, bx:bx + bw]
    else:
        small = np.asarray(Image.fromarray(photo).resize((ow, oh), Image.LANCZOS, box=src_box))
    # cut-out: `photo` has clean edges, `under` is the photo as taken; that one shows where no sky picture comes
    if under is not None:
        under = (under[by:by + bh, bx:bx + bw] if (ow, oh) == (bw, bh)
                 else np.asarray(Image.fromarray(under).resize((ow, oh), Image.LANCZOS, box=src_box)))
    keep = None
    if mask is not None:
        m = np.asarray(mask, np.float32)
        mh, mw = m.shape
        keep = np.asarray(Image.fromarray(m).resize(
            (ow, oh), Image.BILINEAR, box=(src_box[0] * mw / pw, src_box[1] * mh / ph,
                                           src_box[2] * mw / pw, src_box[3] * mh / ph)), np.float32)
    say(0.1)

    # --- the sky picture: reduced first (antialiased) if it gets smaller, then turned and moved
    out_per_sky = g.s * k
    tw, th = sw, sh
    if out_per_sky < 0.999:
        tw, th = max(1, round(sw * out_per_sky)), max(1, round(sh * out_per_sky))
    planes = []
    for c in range(C):
        plane = np.asarray(sky[c], np.float32)
        if sky.dtype == np.uint16:
            plane = plane * np.float32(1 / 65535.0)
        im = Image.fromarray(np.ascontiguousarray(plane))
        planes.append(im if (tw, th) == (sw, sh) else im.resize((tw, th), Image.LANCZOS))
        say(0.1 + 0.2 * (c + 1) / C)

    A = g.A / k                                              # sky px per output px
    b = g.A @ (bx, by) + g.b
    fx, fy = tw / sw, th / sh
    out = np.empty((3, oh, ow), dtype)
    top = 1.0 if out.dtype.kind == "f" else float(np.iinfo(out.dtype).max)
    xs = np.arange(ow, dtype=np.float64) + 0.5
    for y0 in range(0, oh, block):
        n = min(block, oh - y0)
        ys = np.arange(y0, y0 + n, dtype=np.float64)[:, None] + 0.5
        u = (A[0, 0] * xs + A[0, 1] * ys + b[0]).astype(np.float32)
        v = (A[1, 0] * xs + A[1, 1] * ys + b[1]).astype(np.float32)
        a = g.alpha(u, v, out_per_sky)
        del u, v
        a *= (a > 1e-5)
        base = small[y0:y0 + n].transpose(2, 0, 1).astype(np.float32)
        base *= np.float32(1 / 255.0)
        apply_light(base, light)
        if under is not None and (a < 1).any():
            own = under[y0:y0 + n].transpose(2, 0, 1).astype(np.float32)
            own *= np.float32(1 / 255.0)
            apply_light(own, light)
            base -= own
            base *= a
            base += own
        if keep is not None:
            a *= np.clip(1 - keep[y0:y0 + n], 0.0, 1.0)
        if a.any():
            data = (A[0, 0] * fx, A[0, 1] * fx, (A[0, 1] * y0 + b[0]) * fx,
                    A[1, 0] * fy, A[1, 1] * fy, (A[1, 1] * y0 + b[1]) * fy)
            for c in range(3):
                if c < C:
                    s = np.array(planes[c].transform((ow, n), Image.AFFINE, data, resample=Image.BICUBIC),
                                 np.float32)
                    np.clip(s, 0.0, 1.0, out=s)
                if mode == "cut":
                    base[c] += a * (s - base[c])
                else:
                    base[c] += a * s * (1 - base[c])
        np.clip(base, 0.0, 1.0, out=base)
        if out.dtype.kind == "f":
            out[:, y0:y0 + n] = base
        else:
            base *= np.float32(top)
            out[:, y0:y0 + n] = np.rint(base)
        say(0.3 + 0.7 * (y0 + n) / oh)
    return out
