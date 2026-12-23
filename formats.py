"""Image file formats for AMI Meteor Studio: FITS and TIFF import, FITS / TIFF / PNG / JPEG export.

Everything here is pure numpy + zlib + Pillow (no astropy, no tifffile).

Import
    ``open_image(path, flip=None)`` returns a document with the same surface the app uses on
    ``xisf.XISFFile``: ``.path``, ``.kind``, ``.images`` (``xisf.XISFImage`` objects holding
    float32 (C, H, W) data in [0, 1], top row first), ``.properties`` and ``.save()``.
    ``.xisf`` files are returned as plain ``XISFFile`` objects.

    * FITS: BITPIX 8/16/32/64/-32/-64, BSCALE/BZERO, several image HDUs, ROWORDER handling and
      tile-compressed images (GZIP_1, GZIP_2, NOCOMPRESS; no Rice/HCOMPRESS/PLIO).
    * TIFF: classic TIFF, II/MM, strips or tiles, none / Deflate / LZW, predictor 1/2/3,
      uint/int/float 8-64 bit, chunky or planar, 1 or 3 samples (extra alpha is dropped).

Export
    ``write_fits`` (float32 / float64 / unsigned 16-bit, optional lossless GZIP_2 tiles),
    ``write_tiff`` (32-bit float or 16-bit, chunky, optional Deflate), ``write_png16``,
    ``write_jpeg``.

Registration check
    ``check_orientation(frame, ref)`` compares star maps of a frame and a reference to detect
    vertically flipped or mirrored frames.

Row order: internally images are top row first (XISF convention). FITS is normally stored
bottom-up, so FITS readers flip unless ROWORDER says TOP-DOWN; FITS writers flip back and
write ``ROWORDER = 'BOTTOM-UP'``.
"""
from __future__ import annotations

import os
import re
import struct
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np

import raw
import register
import xisf
from xisf import FITSKeyword, XISFFile, XISFImage

__all__ = [
    "IMAGE_EXTS", "ImageDoc", "open_image", "write_fits", "write_tiff", "write_png16",
    "write_jpeg", "check_orientation", "read_base_picture", "BASE_EXTS", "SUB_EXTS", "pick_subs",
]

IMAGE_EXTS = {".xisf", ".fit", ".fits", ".fts", ".tif", ".tiff"}
SUB_EXTS = IMAGE_EXTS | raw.RAW_EXTS                # what a sub may be (IMAGE_EXTS also: what a master may be)
BASE_EXTS = SUB_EXTS | {".jpg", ".jpeg", ".png"}     # what a base picture may be (a raw one: usually a sub of the set)
_FITS_EXTS = {".fit", ".fits", ".fts"}
_TIFF_EXTS = {".tif", ".tiff"}
_THREADS = max(2, min(os.cpu_count() or 2, 8))

_STRUCT_RE = re.compile(
    r"^(SIMPLE|BITPIX|NAXIS\d*|EXTEND|BZERO|BSCALE|ROWORDER|PCOUNT|GCOUNT|XTENSION|END|"
    r"TFIELDS|TTYPE\d+|TFORM\d+|TDIM\d+|TUNIT\d+|TNULL\d+|TSCAL\d+|TZERO\d+|THEAP|"
    r"Z(IMAGE|CMPTYPE|BITPIX|NAXIS\d*|TILE\d+|NAME\d+|VAL\d+|QUANTIZ|DITHER0|MASKCMP|SIMPLE|"
    r"TENSION|EXTEND|PCOUNT|GCOUNT|HECKSUM|DATASUM|BLANK|SCALE|ZERO)|CHECKSUM|DATASUM|INHERIT)$")
_NUM_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([EeDd][+-]?\d+)?$")


# ======================================================================================
# Document
# ======================================================================================
class ImageDoc:
    """A FITS or TIFF file presented like ``xisf.XISFFile`` (read-only pixels, XISF export)."""

    def __init__(self, path: str | Path, kind: str, images: list[XISFImage],
                 properties: dict[str, object] | None = None):
        self.path = Path(path)
        self.kind = kind
        self.images = images
        self.properties: dict[str, object] = dict(properties or {})

    def image(self, key: int | str = 0) -> XISFImage:
        if isinstance(key, int):
            return self.images[key]
        for im in self.images:
            if im.id == key:
                return im
        raise KeyError(key)

    def save(self, path: str | Path, images: list[XISFImage] | None = None,
             extra_properties: dict[str, str] | None = None, compression: str | None = None) -> None:
        """Write the images as a monolithic XISF (same signature as ``XISFFile.save``)."""
        imgs = self.images if images is None else images
        XISFFile.blank(list(imgs)).save(path, images=list(imgs), extra_properties=extra_properties,
                                        compression=compression)


def open_image(path: str | Path, flip: bool | None = None, registered: bool = True):
    """Open an XISF, FITS, TIFF or camera raw file (raw: linear RGB, see raw.py).

    ``flip``: ``None`` = automatic (FITS: honour ROWORDER, else assume bottom-up; TIFF: top-down),
    ``True`` = flip rows vertically, ``False`` = never flip. Ignored for XISF.

    A file in the line-up registry (register.py) is returned lined up: its first image has the
    reference's size and is resampled when read; ``registered=False`` gives the file as it is.
    """
    if registered and register.active():
        entry = register.get(path)
        if entry is not None:      # the transform was fitted with this row order
            return register.apply_to_doc(_open_file(path, True if entry.get("flip") else None), entry)
    return _open_file(path, flip)


def _open_file(path: str | Path, flip: bool | None = None):
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".xisf":
        return xisf.open_xisf(p)
    if ext in _FITS_EXTS or (ext == ".fz" and p.stem.lower().endswith(tuple(_FITS_EXTS))):
        return _read_fits(p, flip)
    if ext in _TIFF_EXTS:
        return _read_tiff(p, flip)
    if ext in raw.RAW_EXTS:
        return _read_raw(p)          # `flip` is for FITS / TIFF row order; raw stays as the sensor gives it
    raise ValueError(f"unsupported image type {ext!r}; expected one of {sorted(SUB_EXTS)}")


def _read_raw(path: Path) -> ImageDoc:
    """Size and records now, the pixels (demosaicing) only when they are asked for."""
    head = raw.info(path)
    kws = [FITSKeyword(n, v, c) for n, v, c in head["keywords"]]
    props = {"Import:Format": "RAW", "Import:Bits": "16", "Import:Pedestal": f"{raw.PEDESTAL:g}"}
    img = XISFImage.from_array(np.zeros((3, 1, 1), np.float32), kws, props)
    img.geometry = (head["width"], head["height"], 3)
    img._data, img._loader = None, lambda: raw.load(path)
    return ImageDoc(path, "raw", [img], img.properties)


def pick_subs(files: list) -> tuple[list, list]:
    """(subs, left aside) for a folder that holds camera raw files and XISF / FITS / TIFF files too:
    they are the same night twice (or a master, or a picture saved there), so take one kind: the one
    with more files, and on a tie the processed one."""
    raws = [f for f in files if raw.is_raw(f)]
    others = [f for f in files if not raw.is_raw(f)]
    if not raws or not others:
        return list(files), []
    if len(raws) > len(others) and (raw.available() or len(others) < 3):
        return raws, others
    return others, raws


def read_base_picture(path: str | Path, image: int = 0) -> tuple[np.ndarray, dict]:
    """A base picture as float32 (C, H, W) in 0..1, plus {kind, bits, integer}.

    Besides the formats open_image reads, JPEG and PNG (8 or 16 bit grey / RGB, via Pillow) are
    accepted.  `bits` is the stored sample depth (32 for float data, 0 when unknown), `integer`
    whether the file holds integer samples (a picture that has normally been stretched)."""
    p = Path(path)
    ext = p.suffix.lower()
    if ext in (".jpg", ".jpeg", ".png"):
        from PIL import Image
        with Image.open(p) as im:
            mode = im.mode
            if mode in ("I;16", "I;16L", "I;16B", "I;16N", "I"):
                a = np.asarray(im).astype(np.float32)[None] / np.float32(65535.0)
                bits = 16
            else:
                if mode in ("LA", "La"):
                    im = im.convert("L")
                elif mode not in ("L", "RGB"):
                    im = im.convert("RGB")
                a = np.asarray(im, dtype=np.uint8)
                a = (a[None] if a.ndim == 2 else a.transpose(2, 0, 1)).astype(np.float32) / np.float32(255.0)
                bits = 8
        return np.ascontiguousarray(a), {"kind": ext.lstrip(".").replace("jpeg", "jpg"), "bits": bits, "integer": True}
    doc = open_image(p)
    im = doc.images[image]
    kind = getattr(doc, "kind", "") or ext.lstrip(".")
    sf = str((im.properties or {}).get("Import:SampleFormat", ""))
    bits = int((im.properties or {}).get("Import:Bits", 0) or 0)
    integer = bool(np.issubdtype(im.data.dtype, np.integer)) or (kind == "tiff" and sf in ("1", "2"))
    if not bits:
        bits = int(im.data.dtype.itemsize * 8)
    a = im.normalized()
    return a, {"kind": kind, "bits": bits, "integer": integer, "keywords": list(im.keywords)}


def _as_chw(data: np.ndarray) -> np.ndarray:
    d = np.asarray(data)
    if d.ndim == 2:
        d = d[None]
    if d.ndim != 3:
        raise ValueError(f"expected (C,H,W) or (H,W) data, got shape {d.shape}")
    return d


# ======================================================================================
# Normalisation shared by FITS and TIFF
# ======================================================================================
def _normalize_float(a: np.ndarray) -> np.ndarray:
    """In-place heuristic scaling of float data to ~[0, 1]; NaN -> 0."""
    np.nan_to_num(a, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
    mx = float(a.max()) if a.size else 0.0
    if mx <= 1.5:
        return a
    a /= np.float32(65535.0 if mx <= 70000.0 else mx)
    return a


# ======================================================================================
# FITS reader
# ======================================================================================
def _parse_card(card: str) -> tuple[str, str, str]:
    """(name, value-as-FITS-text, comment). Strings keep their quotes."""
    name = card[:8].rstrip()
    if name in ("", "COMMENT", "HISTORY") or card[8:10] != "= ":
        return name, "", card[8:].rstrip() if name in ("COMMENT", "HISTORY", "") else card[8:].strip()
    s = card[10:].lstrip()
    if s.startswith("'"):
        i, out = 1, []
        while i < len(s):
            if s[i] == "'":
                if i + 1 < len(s) and s[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                break
            out.append(s[i])
            i += 1
        text = "".join(out).rstrip()
        rest = s[i + 1:]
        comment = rest.split("/", 1)[1].strip() if "/" in rest else ""
        return name, "'" + text.replace("'", "''") + "'", comment
    v, _, c = s.partition("/")
    return name, v.strip(), c.strip()


def _read_header(mm: np.ndarray, pos: int) -> tuple[list[tuple[str, str, str]], int] | None:
    cards: list[tuple[str, str, str]] = []
    p = pos
    first = True
    while p + 2880 <= mm.size:
        block = bytes(mm[p:p + 2880]).decode("latin-1")
        p += 2880
        for i in range(0, 2880, 80):
            raw = block[i:i + 80]
            if first:
                first = False
                if not (raw.startswith("SIMPLE") or raw.startswith("XTENSION")):
                    return None
            if raw[:8].rstrip() == "END":
                return cards, p - pos
            cards.append(_parse_card(raw))
    return None


def _hnum(h: dict[str, str], name: str, default: float | None = None) -> float | None:
    v = h.get(name)
    if v is None or v.startswith("'"):
        return default
    try:
        return float(v.replace("D", "E").replace("d", "e"))
    except ValueError:
        return default


def _hstr(h: dict[str, str], name: str, default: str = "") -> str:
    v = h.get(name)
    if v is None:
        return default
    if v.startswith("'"):
        return v[1:-1].replace("''", "'").strip()
    return v


def _tform_width(tform: str) -> int:
    m = re.match(r"^(\d*)([PQ])", tform.strip())
    if m:
        return 8 if m.group(2) == "P" else 16
    m = re.match(r"^(\d*)([A-Z])", tform.strip())
    if not m:
        raise ValueError(f"bad TFORM {tform!r}")
    rep = int(m.group(1)) if m.group(1) else 1
    if m.group(2) == "X":
        return (rep + 7) // 8
    return rep * {"L": 1, "B": 1, "A": 1, "I": 2, "J": 4, "K": 8, "E": 4, "D": 8, "C": 8, "M": 16}[m.group(2)]


_BITPIX_DT = {8: ">u1", 16: ">i2", 32: ">i4", 64: ">i8", -32: ">f4", -64: ">f8"}


def _unshuffle(raw: bytes, item: int) -> bytes:
    n = len(raw) // item
    return np.frombuffer(raw, np.uint8, n * item).reshape(item, n).T.tobytes() + raw[n * item:]


def _decode_tiles(mm: np.ndarray, dpos: int, h: dict[str, str]) -> np.ndarray:
    """Decode a tile-compressed image HDU to a raw (ZNAXISn reversed) array of ZBITPIX type."""
    cmp_ = _hstr(h, "ZCMPTYPE").upper()
    if cmp_ not in ("GZIP_1", "GZIP_2", "NOCOMPRESS"):
        raise ValueError(f"tile compression {cmp_!r} is not supported; save the FITS uncompressed "
                         "(or with GZIP) in the originating program")
    zbitpix = int(_hnum(h, "ZBITPIX"))
    znaxis = [int(_hnum(h, f"ZNAXIS{i + 1}")) for i in range(int(_hnum(h, "ZNAXIS")))]
    ztile = [int(_hnum(h, f"ZTILE{i + 1}", znaxis[i] if i == 0 else 1)) for i in range(len(znaxis))]
    quant = _hstr(h, "ZQUANTIZ", "NONE").upper()
    ncols = int(_hnum(h, "TFIELDS"))
    cols: dict[str, tuple[int, str]] = {}
    off = 0
    for i in range(1, ncols + 1):
        tf = _hstr(h, f"TFORM{i}")
        cols[_hstr(h, f"TTYPE{i}").upper()] = (off, tf)
        off += _tform_width(tf)
    rowlen, nrows = int(_hnum(h, "NAXIS1")), int(_hnum(h, "NAXIS2"))
    table = np.asarray(mm[dpos:dpos + rowlen * nrows]).reshape(nrows, rowlen)
    heap0 = dpos + int(_hnum(h, "THEAP", rowlen * nrows))

    def desc(name: str):
        o, tf = cols[name]
        big = "Q" in tf.upper().split("(")[0]
        w = 16 if big else 8
        return np.ascontiguousarray(table[:, o:o + w]).view(">i8" if big else ">i4").reshape(nrows, 2).astype(np.int64)

    def column(name: str, dt: str):
        o, tf = cols[name]
        return np.ascontiguousarray(table[:, o:o + np.dtype(dt).itemsize]).view(dt).reshape(nrows)

    if "COMPRESSED_DATA" not in cols:
        raise ValueError("tile-compressed image has no COMPRESSED_DATA column")
    d_main = desc("COMPRESSED_DATA")
    d_gz = desc("GZIP_COMPRESSED_DATA") if "GZIP_COMPRESSED_DATA" in cols else None
    quantised = "ZSCALE" in cols and zbitpix < 0
    if quantised and quant != "NO_DITHER":
        raise ValueError(f"quantised tile compression ({quant}) is not supported; save the FITS "
                         "uncompressed or with lossless GZIP")
    scale = column("ZSCALE", ">f8") if quantised else None
    zero = column("ZZERO", ">f8") if quantised else None
    tdt = np.dtype(">i4") if quantised else np.dtype(_BITPIX_DT[zbitpix])
    out_dt = np.float32 if zbitpix == -32 else (np.float64 if zbitpix == -64 else tdt.newbyteorder("="))
    out = np.empty(znaxis[::-1], dtype=out_dt)
    ntiles = [(znaxis[i] + ztile[i] - 1) // ztile[i] for i in range(len(znaxis))]
    total = int(np.prod(ntiles))
    if total != nrows:
        raise ValueError(f"tile table has {nrows} rows, expected {total}")
    for t in range(total):
        idx, r = [], t
        for n in ntiles:
            idx.append(r % n)
            r //= n
        lo = [idx[i] * ztile[i] for i in range(len(znaxis))]
        ext = [min(ztile[i], znaxis[i] - lo[i]) for i in range(len(znaxis))]
        shape = ext[::-1]
        cnt, ho = d_main[t]
        gz_float = False
        if cnt == 0 and d_gz is not None and d_gz[t][0] > 0:
            cnt, ho = d_gz[t]
            gz_float = True
        blob = bytes(mm[heap0 + ho:heap0 + ho + cnt])
        if cmp_ == "NOCOMPRESS" and not gz_float:
            raw = blob
        else:
            raw = zlib.decompress(blob, 47)
            if cmp_ == "GZIP_2" and not gz_float:
                raw = _unshuffle(raw, tdt.itemsize)
        tile = np.frombuffer(raw, tdt if not gz_float else np.dtype(_BITPIX_DT[zbitpix])).reshape(shape)
        if quantised:
            tile = tile.astype(np.float64) * scale[t] + zero[t]
        sl = tuple(slice(lo[i], lo[i] + ext[i]) for i in range(len(znaxis)))[::-1]
        out[sl] = tile
    return out


def _fits_to_float(raw: np.ndarray, bitpix: int, bscale: float, bzero: float, flip: bool) -> np.ndarray:
    """Convert a raw (C,H,W) array (any byte order) to float32 [0,1], optionally flipped."""
    c, hgt, wid = raw.shape
    out = np.empty((c, hgt, wid), np.float32)
    if bitpix > 0:
        if bitpix == 8:
            denom = 255.0 * bscale + bzero if (bscale, bzero) != (1.0, 0.0) else 255.0
        else:
            tmax = float(2 ** (bitpix - 1) - 1)
            denom = float(2 ** bitpix - 1) if (bscale == 1.0 and bzero == 2.0 ** (bitpix - 1)) else tmax * bscale + bzero
        if denom <= 0:
            denom = 1.0
        a, b = np.float32(bscale / denom), np.float32(bzero / denom)
        for i in range(c):
            plane = raw[i, ::-1] if flip else raw[i]
            out[i] = plane.astype(np.float32) * a + b
        return out
    for i in range(c):
        plane = raw[i, ::-1] if flip else raw[i]
        out[i] = plane
        if bscale != 1.0:
            out[i] *= np.float32(bscale)
        if bzero != 0.0:
            out[i] += np.float32(bzero)
    return _normalize_float(out)


def _read_fits(path: Path, flip: bool | None) -> ImageDoc:
    mm = np.memmap(path, dtype=np.uint8, mode="r")
    pos = 0
    hdus = []  # (cards, header dict, data position, data bytes)
    while pos < mm.size:
        hd = _read_header(mm, pos)
        if hd is None:
            break
        cards, hlen = hd
        h = {n: v for n, v, _ in cards if n not in ("COMMENT", "HISTORY", "")}
        bitpix = int(_hnum(h, "BITPIX", 8))
        naxis = int(_hnum(h, "NAXIS", 0))
        shape = [int(_hnum(h, f"NAXIS{i + 1}", 0)) for i in range(naxis)]
        pcount, gcount = int(_hnum(h, "PCOUNT", 0)), int(_hnum(h, "GCOUNT", 1))
        nbytes = (abs(bitpix) // 8) * gcount * (pcount + (int(np.prod(shape)) if shape else 0))
        hdus.append((cards, h, pos + hlen, nbytes))
        pos += hlen + (nbytes + 2879) // 2880 * 2880
    if not hdus:
        raise ValueError(f"{path.name}: not a FITS file")

    primary_kw = [FITSKeyword(n, v, c) for n, v, c in hdus[0][0] if not _STRUCT_RE.match(n)]
    images: list[XISFImage] = []
    for hi, (cards, h, dpos, nbytes) in enumerate(hdus):
        xt = _hstr(h, "XTENSION")
        compressed = xt == "BINTABLE" and _hstr(h, "ZIMAGE").upper() == "T"
        if hi > 0 and xt != "IMAGE" and not compressed:
            continue
        if compressed:
            raw = _decode_tiles(mm, dpos, h)
            bitpix = int(_hnum(h, "ZBITPIX"))
        else:
            naxis = int(_hnum(h, "NAXIS", 0))
            if naxis < 2:
                continue
            bitpix = int(_hnum(h, "BITPIX"))
            if bitpix not in _BITPIX_DT:
                raise ValueError(f"unsupported BITPIX {bitpix}")
            shape = [int(_hnum(h, f"NAXIS{i + 1}")) for i in range(naxis)]
            if naxis > 3 and any(s != 1 for s in shape[3:]):
                raise ValueError(f"unsupported FITS with NAXIS={naxis}")
            shape = shape[:3]
            if min(shape) <= 0:
                continue
            raw = np.memmap(path, dtype=_BITPIX_DT[bitpix], mode="r", offset=dpos, shape=tuple(shape[::-1]))
        if raw.ndim == 2:
            raw = raw[None]
        bscale, bzero = _hnum(h, "BSCALE", 1.0), _hnum(h, "BZERO", 0.0)
        ro = _hstr(h, "ROWORDER").upper()
        stored = ro if ro in ("TOP-DOWN", "BOTTOM-UP") else "BOTTOM-UP"
        do_flip = (stored == "BOTTOM-UP") if flip is None else bool(flip)
        data = _fits_to_float(raw, bitpix, bscale, bzero, do_flip)
        kws = [FITSKeyword(n, v, c) for n, v, c in cards if not _STRUCT_RE.match(n)]
        if hi > 0:
            have = {k.name for k in kws if k.name not in ("COMMENT", "HISTORY", "")}
            kws = [k for k in primary_kw if k.name in ("COMMENT", "HISTORY", "") or k.name not in have] + kws
        extname = _hstr(h, "EXTNAME") or None
        props = {
            "Import:Format": "FITS",
            "Import:RowOrder": stored if ro == stored else "BOTTOM-UP (assumed)",
            "Import:Flipped": "true" if do_flip else "false",
            "Import:HDU": str(hi),
        }
        if compressed:
            props["Import:Compression"] = _hstr(h, "ZCMPTYPE")
        images.append(XISFImage.from_array(data, kws, props, id=extname or (None if not images else f"hdu{hi}")))
    if not images:
        raise ValueError(f"{path.name}: no image HDU found")
    return ImageDoc(path, "fits", images, images[0].properties)


# ======================================================================================
# FITS writer
# ======================================================================================
def _fmt_value(v: str) -> str | None:
    """FITS value text for a keyword (quoted if it is a bare non-numeric string)."""
    v = v.strip()
    if v == "":
        return None
    if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
        return v
    if v in ("T", "F") or _NUM_RE.match(v):
        return v.replace("d", "E").replace("D", "E")
    return "'" + v.replace("'", "''") + "'"


def _card(name: str, value: str | None, comment: str = "") -> str:
    name = name.upper()
    if name in ("COMMENT", "HISTORY", ""):
        return (f"{name:<8}" + (comment or (value or "")))[:80].ljust(80)
    hier = len(name) > 8 or not re.match(r"^[A-Z0-9_-]+$", name)
    head = f"HIERARCH {name} = " if hier else f"{name:<8}= "
    if value is None:
        body = ""
    elif value.startswith("'"):
        text = value[1:-1].replace("''", "'")
        room = 80 - len(head) - 2
        while len(text.replace("'", "''")) > room:
            text = text[:-1]
        q = "'" + text.replace("'", "''").ljust(8) + "'"
        body = q.ljust(20) if not hier else q
    else:
        body = value.rjust(20) if not hier else value
    line = head + body
    if comment and len(line) + 3 <= 80:
        line = (line + " / " + comment)[:80]
    return line[:80].ljust(80)


def _int_card(name: str, v: int, comment: str = "") -> str:
    return _card(name, str(v), comment)


def _header_bytes(cards: Iterable[str]) -> bytes:
    s = "".join(cards) + "END".ljust(80)
    s += " " * (-len(s) % 2880)
    return s.encode("ascii", "replace")


def _copy_cards(keywords: Iterable[FITSKeyword], history: Iterable[str]) -> list[str]:
    cards = []
    for k in keywords:
        name = (k.name or "").strip().upper()
        if _STRUCT_RE.match(name):
            continue
        if name in ("COMMENT", "HISTORY", ""):
            cards.append(_card(name or "COMMENT", None, k.comment or k.value))
        else:
            cards.append(_card(name, _fmt_value(str(k.value)), k.comment or ""))
    for text in history:
        text = str(text)
        for i in range(0, max(len(text), 1), 72):
            cards.append(_card("HISTORY", None, text[i:i + 72]))
    return cards


def _store_array(data: np.ndarray, bitpix: int) -> tuple[np.ndarray, list[str]]:
    """Stored-order (bottom-up, big-endian) (C,H,W) array and extra structural cards."""
    flipped = data[:, ::-1]
    if bitpix == -32:
        return flipped.astype(">f4"), []
    if bitpix == -64:
        return flipped.astype(">f8"), []
    if bitpix == 16:
        u = np.rint(np.clip(flipped, 0.0, 1.0) * np.float32(65535.0)).astype(np.uint16)
        s = (u.astype(np.int32) - 32768).astype(">i2")
        return s, [_int_card("BZERO", 32768), _int_card("BSCALE", 1)]
    raise ValueError("bitpix must be -32, -64 or 16")


def write_fits(path: str | Path, data: np.ndarray, keywords: Sequence[FITSKeyword] = (),
               history: Sequence[str] = (), compress: bool = False, bitpix: int = -32) -> None:
    """Write a FITS file (bottom-up, ROWORDER = 'BOTTOM-UP').

    ``data``: (C,H,W) or (H,W); float [0,1] for bitpix=16. ``compress=True`` writes a lossless
    tile-compressed (GZIP_2, one tile per row) image in a BINTABLE extension.
    """
    d = _as_chw(data)
    if d.dtype != np.float32 and bitpix != -64:
        d = d.astype(np.float32)
    c, hgt, wid = d.shape
    store, extra = _store_array(d, bitpix)
    extra_cards = _copy_cards(keywords, history)
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    item = store.dtype.itemsize
    axes = [wid, hgt] + ([c] if c > 1 else [])
    with open(tmp, "wb") as f:
        if not compress:
            cards = [_card("SIMPLE", "T", "conforms to FITS standard"), _int_card("BITPIX", bitpix),
                     _int_card("NAXIS", len(axes))]
            cards += [_int_card(f"NAXIS{i + 1}", n) for i, n in enumerate(axes)]
            cards += ["EXTEND  = " + "T".rjust(20) + " " * 50] + extra
            cards += [_card("ROWORDER", "'BOTTOM-UP'", "bottom row first")] + extra_cards
            f.write(_header_bytes(cards))
            nb = 0
            for i in range(c):
                for r0 in range(0, hgt, 512):
                    blk = np.ascontiguousarray(store[i, r0:r0 + 512])
                    f.write(blk.data)
                    nb += blk.nbytes
            f.write(b"\0" * (-nb % 2880))
        else:
            f.write(_header_bytes([_card("SIMPLE", "T"), _int_card("BITPIX", 8), _int_card("NAXIS", 0),
                                   _card("EXTEND", "T")]))
            tiles = _gzip2_tiles(store.reshape(c * hgt, wid), item)
            sizes = [len(t) for t in tiles]
            heap = sum(sizes)
            if heap >= 2 ** 31:
                raise ValueError("compressed data too large for 32-bit heap descriptors")
            offs = np.concatenate([[0], np.cumsum(sizes)[:-1]]).astype(">i4")
            table = np.empty((len(tiles), 2), ">i4")
            table[:, 0], table[:, 1] = sizes, offs
            cards = [_card("XTENSION", "'BINTABLE'", "binary table extension"), _int_card("BITPIX", 8),
                     _int_card("NAXIS", 2), _int_card("NAXIS1", 8), _int_card("NAXIS2", len(tiles)),
                     _int_card("PCOUNT", heap), _int_card("GCOUNT", 1), _int_card("TFIELDS", 1),
                     _card("TTYPE1", "'COMPRESSED_DATA'"), _card("TFORM1", f"'1PB({max(sizes)})'"),
                     _card("ZIMAGE", "T", "tile-compressed image"), _card("ZCMPTYPE", "'GZIP_2'"),
                     _int_card("ZBITPIX", bitpix), _int_card("ZNAXIS", len(axes))]
            cards += [_int_card(f"ZNAXIS{i + 1}", n) for i, n in enumerate(axes)]
            cards += [_int_card("ZTILE1", wid)] + [_int_card(f"ZTILE{i + 2}", 1) for i in range(len(axes) - 1)]
            cards += [_card("ZQUANTIZ", "'NONE'", "lossless")] + extra
            cards += [_card("ROWORDER", "'BOTTOM-UP'", "bottom row first")] + extra_cards
            f.write(_header_bytes(cards))
            f.write(table.tobytes())
            for t in tiles:
                f.write(t)
            f.write(b"\0" * (-(table.nbytes + heap) % 2880))
    tmp.replace(path)


def _gzip2_tiles(rows: np.ndarray, item: int, level: int = 6) -> list[bytes]:
    """GZIP_2 (byte-shuffled gzip) compress each row of a big-endian 2-D array."""
    n, w = rows.shape
    out: list[bytes] = [b""] * n

    def work(span: tuple[int, int]) -> None:
        a, b = span
        blk = np.ascontiguousarray(rows[a:b]).view(np.uint8).reshape(b - a, w, item)
        blk = np.ascontiguousarray(blk.transpose(0, 2, 1))
        for k in range(b - a):
            co = zlib.compressobj(level, zlib.DEFLATED, 31)  # gzip container
            out[a + k] = co.compress(blk[k].data) + co.flush()

    spans = [(a, min(a + 256, n)) for a in range(0, n, 256)]
    with ThreadPoolExecutor(_THREADS) as ex:
        list(ex.map(work, spans))
    return out


# ======================================================================================
# TIFF reader
# ======================================================================================
_TIFF_TYPES = {1: ("B", 1), 2: ("c", 1), 3: ("H", 2), 4: ("I", 4), 5: ("II", 8), 6: ("b", 1), 7: ("B", 1),
               8: ("h", 2), 9: ("i", 4), 10: ("ii", 8), 11: ("f", 4), 12: ("d", 8)}


def _read_ifd(mm: np.ndarray, off: int, bo: str) -> tuple[dict[int, object], int]:
    (n,) = struct.unpack(bo + "H", bytes(mm[off:off + 2]))
    ents = bytes(mm[off + 2:off + 2 + 12 * n])
    (nxt,) = struct.unpack(bo + "I", bytes(mm[off + 2 + 12 * n:off + 6 + 12 * n]))
    tags: dict[int, object] = {}
    for i in range(n):
        tag, typ, cnt = struct.unpack(bo + "HHI", ents[i * 12:i * 12 + 8])
        if typ not in _TIFF_TYPES:
            continue
        fmt, sz = _TIFF_TYPES[typ]
        total = sz * cnt
        if total <= 4:
            raw = ents[i * 12 + 8:i * 12 + 8 + total]
        else:
            (vo,) = struct.unpack(bo + "I", ents[i * 12 + 8:i * 12 + 12])
            raw = bytes(mm[vo:vo + total])
        if typ == 2:
            tags[tag] = raw.split(b"\0")[0].decode("utf-8", "replace")
        elif typ in (5, 10):
            vals = struct.unpack(bo + fmt[0] * (2 * cnt), raw)
            tags[tag] = [vals[2 * k] / vals[2 * k + 1] if vals[2 * k + 1] else 0.0 for k in range(cnt)]
        else:
            tags[tag] = list(struct.unpack(bo + fmt * cnt, raw))
    return tags, nxt


def _lzw_decode(data: bytes, nbytes: int) -> bytes:
    """TIFF LZW (MSB-first, early change) in pure Python. Slow: roughly 5-10 MB of output per second."""
    base = [bytes((i,)) for i in range(256)] + [b"", b""]
    table = list(base)
    out: list[bytes] = []
    acc = nb = 0
    width, nxt = 9, 258
    prev: bytes | None = None
    total = 0
    for byte in data:
        acc = (acc << 8) | byte
        nb += 8
        while nb >= width:
            nb -= width
            code = acc >> nb
            acc &= (1 << nb) - 1
            if code == 256:
                table = list(base)
                width, nxt, prev = 9, 258, None
                continue
            if code == 257:
                return b"".join(out)
            if prev is None:
                entry = table[code]
            else:
                entry = table[code] if code < nxt else prev + prev[:1]
                table.append(prev + entry[:1])
                nxt += 1
                if nxt >= (1 << width) - 1 and width < 12:
                    width += 1
            out.append(entry)
            total += len(entry)
            prev = entry
            if total >= nbytes:
                return b"".join(out)
    return b"".join(out)


def _read_tiff(path: Path, flip: bool | None) -> ImageDoc:
    mm = np.memmap(path, dtype=np.uint8, mode="r")
    sig = bytes(mm[:4])
    if sig[:2] == b"II":
        bo = "<"
    elif sig[:2] == b"MM":
        bo = ">"
    else:
        raise ValueError(f"{path.name}: not a TIFF file")
    magic = struct.unpack(bo + "H", sig[2:4])[0]
    if magic == 43:
        raise ValueError("BigTIFF is not supported; save a classic TIFF (under 4 GB)")
    if magic != 42:
        raise ValueError(f"{path.name}: not a TIFF file")
    (off,) = struct.unpack(bo + "I", bytes(mm[4:8]))
    images: list[XISFImage] = []
    while off and off < mm.size:
        tags, off_next = _read_ifd(mm, off, bo)
        off = off_next
        if tags.get(254, [0])[0] & 1 or 256 not in tags:  # reduced-resolution / non-image page
            continue
        images.append(_tiff_image(mm, path, tags, bo, flip, len(images)))
    if not images:
        raise ValueError(f"{path.name}: no image found")
    return ImageDoc(path, "tiff", images, images[0].properties)


def _tiff_image(mm: np.ndarray, path: Path, t: dict[int, object], bo: str, flip: bool | None, idx: int) -> XISFImage:
    g = lambda k, d=None: (t[k][0] if k in t else d)  # noqa: E731
    w, h = int(g(256)), int(g(257))
    spp = int(g(277, 1))
    bps = [int(b) for b in t.get(258, [1])]
    bits = bps[0]
    sf = int(g(339, 1))
    comp, pred = int(g(259, 1)), int(g(317, 1))
    planar = int(g(284, 1))
    photo = int(g(262, 1))
    if len(set(bps)) > 1:
        raise ValueError("TIFF with differing sample sizes is not supported")
    if photo == 3:
        raise ValueError("palette TIFFs are not supported")
    if photo not in (0, 1, 2):
        raise ValueError(f"TIFF photometric interpretation {photo} is not supported")
    key = (sf, bits)
    dts = {(1, 8): "u1", (1, 16): "u2", (1, 32): "u4", (1, 64): "u8", (2, 8): "i1", (2, 16): "i2",
           (2, 32): "i4", (2, 64): "i8", (3, 16): "f2", (3, 32): "f4", (3, 64): "f8"}
    if key not in dts or sf == 4:
        raise ValueError(f"unsupported TIFF sample format/bit depth ({sf}, {bits}); need 8/16/32-bit samples")
    if bits == 16 and sf == 3 and pred == 3:
        raise ValueError("half-float predictor is not supported")
    dt = np.dtype(dts[key]).newbyteorder(bo)
    native = dt.newbyteorder("=")
    bps_b = bits // 8
    if comp not in (1, 5, 8, 32946):
        raise ValueError(f"TIFF compression {comp} is not supported; save an uncompressed or Deflate TIFF")
    if pred not in (1, 2, 3):
        raise ValueError(f"TIFF predictor {pred} is not supported")

    tiled = 322 in t
    if tiled:
        cw, ch = int(g(322)), int(g(323))
        offsets, counts = t[324], t[325]
        across, down = -(-w // cw), -(-h // ch)
    else:
        cw, ch = w, min(int(g(278, h)), h)
        offsets, counts = t[273], t[279]
        across, down = 1, -(-h // ch)
    per_plane = across * down
    nplanes = spp if planar == 2 else 1
    if len(offsets) < per_plane * nplanes:
        raise ValueError("TIFF strip/tile table is incomplete")

    out = np.empty((spp, h, w), native)
    nsamp = 1 if planar == 2 else spp
    for p in range(nplanes):
        for j in range(per_plane):
            i = p * per_plane + j
            ty, tx = divmod(j, across)
            y0, x0 = ty * ch, tx * cw
            rows = ch if tiled else min(ch, h - y0)
            cols = cw
            need = rows * cols * nsamp * bps_b
            raw = mm[offsets[i]:offsets[i] + counts[i]]
            if comp == 1:
                raw = np.asarray(raw)
            else:
                blob = bytes(raw)
                raw = np.frombuffer(zlib.decompress(blob) if comp in (8, 32946) else _lzw_decode(blob, need), np.uint8)
            if raw.size < need:
                raise ValueError("TIFF strip shorter than expected (corrupt or unsupported layout)")
            raw = raw[:need]
            if pred == 3:
                b = raw.reshape(rows, -1)
                b = np.cumsum(b.reshape(rows, -1, nsamp), axis=1, dtype=np.uint8).reshape(rows, bps_b, cols * nsamp)
                b = np.ascontiguousarray(b.transpose(0, 2, 1))
                chunk = b.view(np.dtype(dts[key]).newbyteorder(">")).reshape(rows, cols, nsamp).astype(native)
            else:
                chunk = np.frombuffer(raw, dt, rows * cols * nsamp).reshape(rows, cols, nsamp).astype(native)
                if pred == 2:
                    chunk = np.cumsum(chunk, axis=1, dtype=native)
            ye, xe = min(y0 + rows, h), min(x0 + cols, w)
            chunk = chunk[:ye - y0, :xe - x0]
            if planar == 2:
                out[p, y0:ye, x0:xe] = chunk[:, :, 0]
            else:
                out[:, y0:ye, x0:xe] = chunk.transpose(2, 0, 1)

    if spp in (2, 4):  # gray/RGB + alpha: drop the extra sample
        out = out[:spp - 1]
    elif spp not in (1, 3):
        raise ValueError(f"unsupported TIFF sample count {spp}")
    if native.kind in "ui":
        data = out.astype(np.float32) * np.float32(1.0 / float(np.iinfo(native).max))
        if native.kind == "i":
            np.clip(data, -1.0, 1.0, out=data)
    else:
        data = _normalize_float(out.astype(np.float32))
    del out
    if photo == 0:
        data = np.float32(1.0) - data
    do_flip = bool(flip)
    if do_flip:
        data = np.ascontiguousarray(data[:, ::-1])
    desc = t.get(270, "")
    props = {"Import:Format": "TIFF", "Import:Bits": str(bits), "Import:SampleFormat": str(sf),
             "Import:RowOrder": "TOP-DOWN", "Import:Flipped": "true" if do_flip else "false",
             "Import:Compression": {1: "none", 5: "LZW", 8: "Deflate", 32946: "Deflate"}[comp]}
    if desc:
        props["ImageDescription"] = str(desc)
    return XISFImage.from_array(data, [], props, id=None if idx == 0 else f"page{idx}")


# ======================================================================================
# TIFF writer
# ======================================================================================
def write_tiff(path: str | Path, data: np.ndarray, bits: int = 32, description: str = "",
               compress: bool = False) -> None:
    """Write a chunky little-endian TIFF with ~64-row strips.

    ``bits=32``: float32; ``bits=16``: uint16 (data in [0,1] scaled to 0..65535).
    ``compress=True``: Deflate (with predictor 3 for float / 2 for 16-bit).
    Data rows are written top row first (TIFF convention).
    """
    if bits not in (16, 32):
        raise ValueError("bits must be 16 or 32")
    d = _as_chw(data)
    c, hgt, wid = d.shape
    if c not in (1, 3):
        raise ValueError("write_tiff needs 1 or 3 channels")
    rps = 64
    nstrips = -(-hgt // rps)
    bps_b = bits // 8
    pred = (3 if bits == 32 else 2) if compress else 1

    def encode(s: int) -> bytes:
        a, b = s * rps, min((s + 1) * rps, hgt)
        blk = d[:, a:b]
        if bits == 16 and blk.dtype == np.uint16:
            arr = blk.astype("<u2")
        elif bits == 16:
            arr = np.rint(np.clip(blk, 0.0, 1.0) * np.float32(65535.0)).astype("<u2")
        else:
            arr = np.asarray(blk, np.float32).astype("<f4")
        arr = np.ascontiguousarray(arr.transpose(1, 2, 0))  # (rows, W, C)
        if not compress:
            return arr.tobytes()
        rows = b - a
        if pred == 2:
            diff = arr.copy()
            diff[:, 1:] -= arr[:, :-1]
            arr = diff
        else:  # floating-point predictor: byte planes (MSB first), then byte-wise differences
            be = arr.astype(">f4").view(np.uint8).reshape(rows, wid * c, 4)
            planes = np.ascontiguousarray(be.transpose(0, 2, 1)).reshape(rows, 4 * wid * c)
            v = planes.reshape(rows, -1, c)
            dd = v.copy()
            dd[:, 1:] -= v[:, :-1]
            arr = dd
        return zlib.compress(arr.tobytes(), 6)

    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    sizes, offs = [], []
    with open(tmp, "wb") as f:
        f.write(b"II*\0\0\0\0\0")
        with ThreadPoolExecutor(_THREADS) as ex:
            for blob in ex.map(encode, range(nstrips)):
                offs.append(f.tell())
                sizes.append(len(blob))
                f.write(blob)
        if f.tell() % 2:
            f.write(b"\0")
        extra = bytearray()

        def put(b: bytes) -> int:
            o = f.tell() + len(extra)
            extra.extend(b)
            if len(extra) % 2:
                extra.extend(b"\0")
            return o

        desc = (description or "").encode("ascii", "replace") + b"\0"
        soft = b"AMI Meteor Studio\0"
        ent: list[tuple[int, int, int, int | bytes]] = []  # tag, type, count, value-or-bytes

        def ifd_val(typ: int, vals: list[int]) -> int | bytes:
            fmt = {3: "H", 4: "I"}[typ]
            raw = struct.pack("<" + fmt * len(vals), *vals)
            return raw if len(raw) > 4 else raw.ljust(4, b"\0")

        ent.append((256, 4, 1, wid))
        ent.append((257, 4, 1, hgt))
        ent.append((258, 3, c, ifd_val(3, [bits] * c)))
        ent.append((259, 3, 1, 8 if compress else 1))
        ent.append((262, 3, 1, 2 if c == 3 else 1))
        if len(desc) > 1:
            ent.append((270, 2, len(desc), desc))
        ent.append((273, 4, nstrips, ifd_val(4, offs)))
        ent.append((277, 3, 1, c))
        ent.append((278, 4, 1, rps))
        ent.append((279, 4, nstrips, ifd_val(4, sizes)))
        ent.append((282, 5, 1, struct.pack("<II", 72, 1)))
        ent.append((283, 5, 1, struct.pack("<II", 72, 1)))
        ent.append((284, 3, 1, 1))
        ent.append((296, 3, 1, 2))
        ent.append((305, 2, len(soft), soft))
        if pred != 1:
            ent.append((317, 3, 1, pred))
        ent.append((339, 3, c, ifd_val(3, [3 if bits == 32 else 1] * c)))
        ent.sort(key=lambda e: e[0])
        packed = []
        for tag, typ, cnt, val in ent:
            if isinstance(val, int):
                v = struct.pack("<H", val) + b"\0\0" if typ == 3 else struct.pack("<I", val)
            else:
                v = bytes(val).ljust(4, b"\0") if len(val) <= 4 else struct.pack("<I", put(bytes(val)))
            packed.append(struct.pack("<HHI", tag, typ, cnt) + v)
        ifd_off = f.tell() + len(extra)
        ifd = struct.pack("<H", len(packed)) + b"".join(packed) + struct.pack("<I", 0)
        f.write(bytes(extra))
        f.write(ifd)
        f.seek(4)
        f.write(struct.pack("<I", ifd_off))
    tmp.replace(path)


# ======================================================================================
# PNG / JPEG writers
# ======================================================================================
def _png_chunk(tag: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)


def write_png16(path: str | Path, data: np.ndarray, description: str | None = None) -> None:
    """16-bit RGB or grayscale PNG from float [0,1] data (C,H,W) or (H,W), or uint16 as it is."""
    d = _as_chw(data)
    c, hgt, wid = d.shape
    if c not in (1, 3):
        raise ValueError("write_png16 needs 1 or 3 channels")
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    co = zlib.compressobj(3)
    with open(tmp, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        f.write(_png_chunk(b"IHDR", struct.pack(">IIBBBBB", wid, hgt, 16, 2 if c == 3 else 0, 0, 0, 0)))
        if description:
            f.write(_png_chunk(b"tEXt", b"Description\0" + description.encode("latin-1", "replace")))
            f.write(_png_chunk(b"tEXt", b"Software\0AMI Meteor Studio"))
        prev = np.zeros(wid * c * 2, np.uint8)
        pending = b""
        for a in range(0, hgt, 128):
            b = min(a + 128, hgt)
            u = d[:, a:b].astype(">u2") if d.dtype == np.uint16 else \
                np.rint(np.clip(d[:, a:b], 0.0, 1.0) * np.float32(65535.0)).astype(">u2")
            rows = np.ascontiguousarray(u.transpose(1, 2, 0)).view(np.uint8).reshape(b - a, wid * c * 2)
            filt = np.empty((b - a, 1 + rows.shape[1]), np.uint8)
            filt[:, 0] = 2  # "Up" filter
            filt[0, 1:] = rows[0] - prev
            filt[1:, 1:] = rows[1:] - rows[:-1]
            prev = rows[-1]
            pending += co.compress(filt.tobytes())
            if len(pending) >= 1 << 20:
                f.write(_png_chunk(b"IDAT", pending))
                pending = b""
        pending += co.flush()
        if pending:
            f.write(_png_chunk(b"IDAT", pending))
        f.write(_png_chunk(b"IEND", b""))
    tmp.replace(path)


def write_jpeg(path: str | Path, data: np.ndarray, quality: int = 92, description: str | None = None) -> None:
    """8-bit JPEG from float [0,1] data (C,H,W) or (H,W), or uint8 as it is, via Pillow."""
    from PIL import Image
    d = _as_chw(data)
    u = d if d.dtype == np.uint8 else np.rint(np.clip(d, 0.0, 1.0) * np.float32(255.0)).astype(np.uint8)
    if u.shape[0] == 1:
        im = Image.fromarray(u[0], "L")
    elif u.shape[0] == 3:
        im = Image.fromarray(np.ascontiguousarray(u.transpose(1, 2, 0)), "RGB")
    else:
        raise ValueError("write_jpeg needs 1 or 3 channels")
    from PIL import ImageFile
    # optimize=True encodes in one block; a noisy full-size image at subsampling=0 can exceed Pillow's
    # default block (width*height bytes) and fail with "Suspension not allowed here". Allow up to raw size.
    ImageFile.MAXBLOCK = max(ImageFile.MAXBLOCK, u.size + (1 << 20))
    more = {}
    if description:
        exif = Image.Exif()
        exif[270], exif[305] = description, "AMI Meteor Studio"      # ImageDescription, Software
        more = {"comment": description.encode("utf-8"), "exif": exif}
    im.save(path, "JPEG", quality=int(quality), subsampling=0, optimize=True, **more)


# ======================================================================================
# Orientation check
# ======================================================================================
def _star_map(frame: np.ndarray, binning: int = 4, max_stars: int = 400) -> tuple[np.ndarray, int]:
    from scipy import ndimage as ndi
    a = np.asarray(frame)
    if a.ndim == 3:
        a = a.mean(axis=0, dtype=np.float32) if a.shape[0] > 1 else a[0]
    h, w = (a.shape[0] // binning) * binning, (a.shape[1] // binning) * binning
    b = a[:h, :w].astype(np.float32, copy=False).reshape(h // binning, binning, w // binning, binning)
    b = b.mean(axis=(1, 3))
    hp = b - ndi.gaussian_filter(b, 4.0)
    med = float(np.median(hp))
    sig = 1.4826 * float(np.median(np.abs(hp - med))) + 1e-12
    peaks = (hp == ndi.maximum_filter(hp, size=7)) & (hp > med + 8.0 * sig)
    ys, xs = np.nonzero(peaks)
    if len(ys) > max_stars:
        keep = np.argsort(hp[ys, xs])[-max_stars:]
        ys, xs = ys[keep], xs[keep]
    m = np.zeros_like(hp)
    m[ys, xs] = np.minimum(hp[ys, xs] / sig, 200.0)  # cap so one bright star cannot dominate
    return ndi.gaussian_filter(m, 1.5), int(len(ys))


def _best_corr(a: np.ndarray, b: np.ndarray, max_shift: int = 16) -> float:
    """Peak normalised cross-correlation of two maps over shifts within +-max_shift pixels."""
    fa, fb = np.fft.rfft2(a), np.fft.rfft2(b)
    cc = np.fft.irfft2(fa * np.conj(fb), s=a.shape)
    n = float(np.sqrt((a * a).sum() * (b * b).sum())) + 1e-12
    s = max_shift
    win = np.concatenate([cc[:s + 1], cc[-s:]], axis=0)
    win = np.concatenate([win[:, :s + 1], win[:, -s:]], axis=1)
    return float(win.max() / n)


def check_orientation(frame: np.ndarray, ref: np.ndarray) -> dict:
    """Compare a frame with a reference as-is, flipped vertically or mirrored horizontally.

    Returns ``dict(result=..., ok=, flipped=, mirrored=, rotated=, stars=)`` where result is
    'ok', 'flipped' (needs a vertical flip), 'mirrored' (needs a horizontal mirror) or
    'mismatch' (sizes differ, too few stars, or nothing matches; a 180-degree rotation also
    reports 'mismatch' with ``best='rotated'``).
    """
    fa, ra = np.asarray(frame), np.asarray(ref)
    if fa.shape[-2:] != ra.shape[-2:]:
        return dict(result="mismatch", reason="size", ok=0.0, flipped=0.0, mirrored=0.0, rotated=0.0, stars=0)
    (mf, nstars), (mr, _) = _star_map(fa), _star_map(ra)
    if mf.max() <= 0 or mr.max() <= 0:
        return dict(result="mismatch", reason="no stars", ok=0.0, flipped=0.0, mirrored=0.0, rotated=0.0, stars=0)
    scores = {
        "ok": _best_corr(mf, mr),
        "flipped": _best_corr(mf[::-1], mr),
        "mirrored": _best_corr(mf[:, ::-1], mr),
        "rotated": _best_corr(mf[::-1, ::-1], mr),
    }
    best = max(scores, key=scores.get)
    top = scores[best]
    others = max(v for k, v in scores.items() if k != best)
    confident = top >= 0.15 and top >= 2.0 * others
    result = best if (confident and best != "rotated") else "mismatch"
    return dict(result=result, best=best, reason="" if result != "mismatch" else "no confident match",
                ok=scores["ok"], flipped=scores["flipped"],
                mirrored=scores["mirrored"], rotated=scores["rotated"], stars=nstars)
