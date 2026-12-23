"""Camera raw subs (ARW CR2 CR3 NEF DNG RAF ORF RW2), read with rawpy / LibRaw.

A raw file is returned as linear RGB float32 (3, H, W) in the sensor's orientation: camera black
level off, no tone curve, no auto brightness, no highlight reconstruction, no noise reduction.
One fixed white balance for every sub of a camera (its daylight multipliers: the "as shot" one can
differ from sub to sub) and the camera's matrix to sRGB primaries.  A small constant PEDESTAL is
added so that sky noise below black is not cut off at 0 (0 means "no data" when subs are lined up).

rawpy is imported when first needed: without it the app runs, only raw files cannot be read.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import os
import shutil
from pathlib import Path

import numpy as np

RAW_EXTS = {".arw", ".cr2", ".cr3", ".nef", ".dng", ".raf", ".orf", ".rw2"}
VERSION = "raw-1"            # part of cache names: change when the pixels change
PEDESTAL = 0.04              # of full scale, added to all channels after the colour matrix
_DEMOSAIC_PEDESTAL = 256     # raw counts kept below black through LibRaw, taken off again here
HOT_SIGMAS = 8.0             # a hot pixel stands this far above its own colour around it ...
HOT_SHARE = 0.15             # ... while the pixels touching it stay below this share of that
TMP_DIR = "rawtmp"           # under the cache folder
TMP_LIMIT = 6 * 1000 ** 3    # bytes of temporary decoded subs

MISSING = ("Camera raw files need the 'rawpy' package, which is not part of this installation. "
           "Install it (pip install rawpy), or convert the raw files to XISF, FITS or TIFF first.")


def is_raw(path) -> bool:
    return Path(path).suffix.lower() in RAW_EXTS


def _rawpy():
    try:
        import rawpy
    except Exception as e:  # noqa: BLE001  not installed, or its LibRaw library fails to load
        raise ValueError(MISSING) from e
    return rawpy


def available() -> bool:
    try:
        _rawpy()
        return True
    except ValueError:
        return False


def _open(path):
    rawpy = _rawpy()
    try:
        return rawpy.imread(str(path))
    except OSError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"not a readable raw file ({_text(e)})") from e


def _text(e: Exception) -> str:
    a = e.args[0] if e.args else type(e).__name__
    return a.decode("ascii", "replace") if isinstance(a, bytes) else str(a)


# ======================================================================================
# header: size and records, without demosaicing
# ======================================================================================
def _thumb_exif(r) -> dict:
    """EXIF of the embedded preview picture (camera name, and date if LibRaw has none)."""
    try:
        from PIL import Image
        th = r.extract_thumb()
        if th.format.name != "JPEG":
            return {}
        with Image.open(io.BytesIO(th.data)) as im:
            ex = im.getexif()
            out = dict(ex)
            out.update(ex.get_ifd(0x8769))
        return out
    except Exception:  # noqa: BLE001  no preview: the records are simply shorter
        return {}


def _exif_time(s) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(str(s).strip("\0 "), "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None


_INFO: dict = {}


def info(path) -> dict:
    """{width, height, keywords: [(name, value as FITS text, comment)]}.  Remembered per file."""
    st = Path(path).stat()
    key = (str(path), st.st_size, st.st_mtime_ns)
    if key not in _INFO:
        _INFO[key] = _info(path)
    return _INFO[key]


def _info(path) -> dict:
    with _open(path) as r:
        s = r.sizes
        width, height = int(s.width), int(s.height)
        other = getattr(r, "other", None)
        ex = _thumb_exif(r)

    def text(v) -> str:
        return "'" + str(v).strip("\0 ").replace("'", "''") + "'"

    kw = []
    make, model = str(ex.get(271, "")).strip("\0 "), str(ex.get(272, "")).strip("\0 ")
    if model:
        name = model if not make or model.lower().startswith(make.lower().split()[0]) else f"{make.title()} {model}"
        kw.append(("INSTRUME", text(name), "camera"))
    when = getattr(other, "timestamp", None)
    if not when or when.year < 1990:
        when = _exif_time(ex.get(36867) or ex.get(306))
    if when:
        offset = str(ex.get(36881, "")).strip("\0 ")       # "+03:00" when the camera records its zone
        local = when.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            aware = dt.datetime.fromisoformat(local + offset) if offset else None
        except ValueError:
            aware = None
        if aware:
            utc = aware.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            kw.append(("DATE-OBS", text(utc), "UTC"))
            kw.append(("DATE-LOC", text(local), "camera clock"))
        else:
            kw.append(("DATE-OBS", text(local), "camera clock, time zone not recorded"))
    def number(attr: str, tag: int) -> float:       # LibRaw's figure, else the preview's EXIF
        for v in (getattr(other, attr, None), ex.get(tag)):
            try:
                if float(v) > 0:
                    return float(v)
            except (TypeError, ValueError, ZeroDivisionError):
                pass
        return 0.0

    exposure, iso = number("shutter_speed", 33434), number("iso_speed", 34855)
    focal, aperture = number("focal_length", 37386), number("aperture", 33437)
    if exposure > 0:
        kw.append(("EXPTIME", f"{exposure:.6f}", "seconds"))
    if iso > 0:
        kw.append(("ISOSPEED", f"{iso:.0f}", "ISO"))
    if focal > 0:
        kw.append(("FOCALLEN", f"{focal:.2f}", "mm"))
        if aperture > 0:
            kw.append(("APTDIA", f"{focal / aperture:.2f}", "mm"))
    return {"width": width, "height": height, "keywords": kw}


# ======================================================================================
# pixels
# ======================================================================================
_XYZ_FROM_SRGB = np.array([[0.412453, 0.357580, 0.180423],
                           [0.212671, 0.715160, 0.072169],
                           [0.019334, 0.119193, 0.950227]])


def _white_balance(r) -> np.ndarray:
    """R, G, B multipliers, G = 1: the camera's daylight ones (a property of the model, so every sub
    gets the same); only if a file gives none, its "as shot" ones."""
    for wb in (r.daylight_whitebalance, r.camera_whitebalance):
        m = np.array(wb[:3], float)
        if np.all(m > 0) and not np.allclose(m, m[0]):
            return m / m[1]
    return np.ones(3)


def _colour_matrix(r) -> np.ndarray:
    """White balanced camera RGB -> linear sRGB (the usual dcraw construction)."""
    cam = np.array(r.rgb_xyz_matrix, float)[:3]
    if cam.shape == (3, 3) and np.abs(cam).sum() > 0:
        m = cam @ _XYZ_FROM_SRGB
        total = m.sum(1, keepdims=True)
        if np.all(np.abs(total) > 1e-6):
            try:
                return np.linalg.inv(m / total)
            except np.linalg.LinAlgError:
                pass
    m = np.array(r.color_matrix, float)[:3, :3]
    return m if np.abs(m.sum(1) - 1).max() < 0.05 else np.eye(3)


def hot_pixels(d: np.ndarray) -> tuple:
    """(rows, cols, replacement values) of single hot pixels in a 2x2 (Bayer) mosaic.

    A hot pixel stands far above the pixels of its own colour two away *and* leaves the pixels
    touching it at sky level.  A star or a meteor is several pixels wide here, so the pixels touching
    its peak are bright too and it is left alone."""
    d = np.asarray(d)
    H, W = d.shape
    none = (np.zeros(0, int), np.zeros(0, int), np.zeros(0, d.dtype))
    if H < 16 or W < 16:
        return none
    a = d.astype(np.int32)
    sample = a[3:-3:7, 3:-3:7] - a[3:-3:7, 5:-1:7]                 # same colour, two apart
    sigma = max(1.4826 * float(np.median(np.abs(sample))) / np.sqrt(2), 1.0)
    step = HOT_SIGMAS * sigma
    c = a[3:-3, 3:-3]                                              # first pass, cheap: candidates
    near = np.maximum(a[1:-5, 3:-3], a[5:-1, 3:-3])
    np.maximum(near, a[3:-3, 1:-5], out=near)
    np.maximum(near, a[3:-3, 5:-1], out=near)
    ys, xs = np.nonzero(c - near > step / 2)
    if not len(ys):
        return none
    ys, xs = ys + 3, xs + 3
    oy, ox = (v.ravel() for v in np.mgrid[-3:4, -3:4])
    win = a[ys[:, None] + oy, xs[:, None] + ox].astype(np.float32)   # (candidates, 49)
    centre = (oy == 0) & (ox == 0)
    excess = np.empty_like(win)
    for py in (0, 1):
        for px in (0, 1):                                          # the sky level of each colour
            m = (oy % 2 == py) & (ox % 2 == px) & ~centre
            excess[:, m] = win[:, m] - np.median(win[:, m], axis=1)[:, None]
    own = (oy % 2 == 0) & (ox % 2 == 0) & (np.abs(oy) <= 2) & (np.abs(ox) <= 2) & ~centre
    level = np.median(win[:, own], axis=1)
    e = a[ys, xs] - level
    around = (np.maximum(np.abs(oy), np.abs(ox)) == 1) | own
    hot = (e > step) & (excess[:, around].max(1) < HOT_SHARE * e + 2 * sigma)
    return ys[hot], xs[hot], np.rint(level[hot]).astype(d.dtype)


def fix_hot_pixels(r) -> int:
    """Replace single hot pixels in the mosaic (before demosaicing spreads each into a coloured blob).
    Returns how many."""
    if r.raw_pattern is None or r.raw_pattern.shape != (2, 2):
        return 0
    d = r.raw_image_visible                      # a view: writing it changes what gets demosaiced
    ys, xs, values = hot_pixels(d)
    d[ys, xs] = values
    return len(ys)


def _check_complete(d: np.ndarray):
    """LibRaw fills the missing end of a cut-off file by repeating its last rows, without saying so.
    A sensor's noise never gives the same row again and again."""
    if d.shape[0] > 64 and np.ptp(d[-1]) > 0 and all(np.array_equal(d[-1], d[-k]) for k in (3, 5, 9)):
        raise ValueError("this raw file is cut short or damaged")


def load(path, algorithm: str = "AHD", srgb: bool = True, hot: bool = True) -> np.ndarray:
    """Linear float32 (3, H, W) in 0..1. The keyword arguments exist for testing."""
    rawpy = _rawpy()
    with _open(path) as r:
        try:
            if r.num_colors != 3:
                raise ValueError(f"raw files with {r.num_colors} colour channels are not supported")
            _check_complete(r.raw_image_visible)
            mul, matrix = _white_balance(r), _colour_matrix(r) if srgb else np.eye(3)
            black = [float(b) for b in r.black_level_per_channel]
            sat = r.camera_white_level_per_channel
            sat = float(min(sat)) if sat is not None and min(sat) > max(black) else float(r.white_level)
            if hot:
                fix_hot_pixels(r)
            ped = int(min(_DEMOSAIC_PEDESTAL, min(black)))
            # LibRaw takes user_sat as the white level *after* black is taken off (checked on the numbers)
            full = int(round(sat - float(np.mean(black)))) + ped
            params = dict(gamma=(1, 1), no_auto_bright=True, output_bps=16, user_flip=0,
                          output_color=rawpy.ColorSpace.raw, use_camera_wb=False, use_auto_wb=False,
                          user_wb=[float(mul[0]), 1.0, float(mul[2]), 1.0], user_black=0,
                          user_cblack=[int(round(b)) - ped for b in black], user_sat=full,
                          adjust_maximum_thr=0.0, highlight_mode=rawpy.HighlightMode.Clip)
            if r.raw_pattern is not None and r.raw_pattern.shape == (2, 2):     # X-Trans: LibRaw's own method
                params["demosaic_algorithm"] = getattr(rawpy.DemosaicAlgorithm, algorithm)
            out = r.postprocess(**params)
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001  damaged or unsupported file
            raise ValueError(f"cannot read this raw file ({_text(e)})") from e
    # out = (raw - black + ped) * mul / min(mul) * 65535 / full, clipped to 65535
    offset = ped * (mul / mul.min()) / full
    white = float(1.0 - offset.max())                      # where the first channel is clipped
    H, W = out.shape[:2]
    data = np.empty((3, H, W), np.float32)
    M = (matrix / white * (1.0 - PEDESTAL)).astype(np.float32)
    off = offset.astype(np.float32)
    for y in range(0, H, 256):
        cam = out[y:y + 256].astype(np.float32) * np.float32(1.0 / 65535.0) - off
        np.minimum(cam, np.float32(white), out=cam)        # saturated: white, not magenta
        for c in range(3):
            v = cam[..., 0] * M[c, 0]
            v += cam[..., 1] * M[c, 1]
            v += cam[..., 2] * M[c, 2]
            v += np.float32(PEDESTAL)
            np.clip(v, 0.0, 1.0, out=data[c, y:y + 256])
    return data


# ======================================================================================
# a raw file as an ordinary photo (for "Put it on a photo")
# ======================================================================================
_TURN = {3: 3, 5: 8, 6: 6}      # LibRaw "flip" -> EXIF orientation


def load_picture(path):
    """A Pillow picture, upright, as the camera would have shown it: its own full-size preview when the
    file carries one (iPhone DNGs do), else developed with the camera's white balance and LibRaw's
    automatic brightness, in sRGB."""
    from PIL import Image, ImageOps
    rawpy = _rawpy()
    with _open(path) as r:
        try:
            full = max(r.sizes.width, r.sizes.height)
            try:
                th = r.extract_thumb()
                if th.format.name == "JPEG":
                    im = Image.open(io.BytesIO(th.data))
                    if max(im.size) >= 0.9 * full:
                        im.load()
                        turn = im.getexif().get(274) or _TURN.get(r.sizes.flip)
                        out = ImageOps.exif_transpose(im) if im.getexif().get(274) else _turned(im, turn)
                        if im.info.get("icc_profile"):
                            out.info["icc_profile"] = im.info["icc_profile"]
                        return out
            except (rawpy.LibRawError, OSError):
                pass                                 # no usable preview: develop it
            return Image.fromarray(r.postprocess(use_camera_wb=True, output_bps=8, gamma=(2.4, 12.92),
                                                 output_color=rawpy.ColorSpace.sRGB))
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001  damaged or unsupported file
            raise ValueError(f"cannot read this raw file ({_text(e)})") from e


def _turned(im, orientation):
    from PIL import Image
    t = {3: Image.Transpose.ROTATE_180, 6: Image.Transpose.ROTATE_270, 8: Image.Transpose.ROTATE_90}.get(orientation)
    return im.transpose(t) if t is not None else im


# ======================================================================================
# temporary decoded copies, for the medians that read many subs a strip at a time
# ======================================================================================
def _tmp_dir() -> Path:
    from paths import cache_dir
    return cache_dir() / TMP_DIR


def clear_tmp():
    shutil.rmtree(_tmp_dir(), ignore_errors=True)


def _make_room(folder: Path, need: int):
    files = []
    for f in folder.glob("*.npy"):
        try:
            st = f.stat()
            files.append((st.st_mtime, st.st_size, f))
        except OSError:
            pass
    total = sum(s for _, s, _ in files)
    for _, size, f in sorted(files):
        if total + need <= TMP_LIMIT:
            break
        try:
            f.unlink()            # an open memory map keeps its data (on Windows the delete just fails)
            total -= size
        except OSError:
            pass


def mapped(path) -> np.ndarray:
    """The sub as a memory-mapped uint16 (3, H, W) array, decoded once into the cache folder. Used
    where many raw subs are needed at the same time: in memory they would take 240 MB each."""
    path = Path(path)
    st = path.stat()
    key = hashlib.sha1(f"{VERSION}|{path.resolve()}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:20]
    folder = _tmp_dir()
    f = folder / f"{key}.npy"
    try:
        return np.load(f, mmap_mode="r")
    except (OSError, ValueError):
        pass
    a = np.rint(load(path) * np.float32(65535.0)).astype(np.uint16)
    folder.mkdir(parents=True, exist_ok=True)
    _make_room(folder, a.nbytes)
    if shutil.disk_usage(folder).free < a.nbytes + 10 ** 9:
        raise ValueError("Not enough free space in the cache folder for the raw files' temporary copies "
                         "(move the cache to a bigger drive in Settings)")
    tmp = folder / f"{key}.{os.getpid()}.tmp.npy"
    np.save(tmp, a)
    tmp.replace(f)
    return np.load(f, mmap_mode="r")
