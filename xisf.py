"""Minimal, dependency-light XISF 1.0 reader/writer (monolithic files).

Supports:
  * Multiple <Image> elements per file (e.g. PixInsight masters with
    integration + rejection maps).
  * Sample formats UInt8/16/32, Int8/16/32, Float32/64.
  * Planar ("planar" default) and "normal" (interleaved) pixel storage.
  * attachment:, inline: (base64/hex) and embedded data blocks.
  * Compression: zlib, lz4/lz4hc (if the `lz4` package is installed),
    zstd (if `zstandard` is installed), each with optional byte shuffling.
  * FITSKeyword and Property elements (scalars, strings, vectors).

Writing produces a monolithic XISF file that keeps every element of the
original header (keywords, properties, metadata, ICC, ...) and rewrites only
the block locations. Pixel data can be written uncompressed or with lossless
zlib + byte shuffling (`compression="zlib+sh"`), which PixInsight reads
natively. `XISFFile.blank()` / `XISFImage.from_array()` build a new file from
arrays (used for FITS/TIFF sources).
"""
from __future__ import annotations

import base64
import copy
import struct
import zlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

NS = "http://www.pixinsight.com/xisf"
_Q = "{%s}" % NS
ET.register_namespace("", NS)
ET.register_namespace("xsi", "http://www.w3.org/2001/XMLSchema-instance")

SIGNATURE = b"XISF0100"

SAMPLE_DTYPES = {
    "UInt8": np.uint8, "UInt16": np.uint16, "UInt32": np.uint32, "UInt64": np.uint64,
    "Int8": np.int8, "Int16": np.int16, "Int32": np.int32, "Int64": np.int64,
    "Float32": np.float32, "Float64": np.float64,
}
DTYPE_SAMPLES = {np.dtype(v): k for k, v in SAMPLE_DTYPES.items()}

PROPERTY_SCALARS = {
    "Boolean": np.uint8, "Int8": np.int8, "UInt8": np.uint8, "Int16": np.int16,
    "UInt16": np.uint16, "Int32": np.int32, "UInt32": np.uint32, "Int64": np.int64,
    "UInt64": np.uint64, "Float32": np.float32, "Float64": np.float64,
}
PROPERTY_VECTORS = {
    "I8Vector": np.int8, "UI8Vector": np.uint8, "ByteArray": np.uint8,
    "I16Vector": np.int16, "UI16Vector": np.uint16, "I32Vector": np.int32,
    "UI32Vector": np.uint32, "I64Vector": np.int64, "UI64Vector": np.uint64,
    "F32Vector": np.float32, "F64Vector": np.float64,
}


class XISFError(Exception):
    pass


@dataclass
class FITSKeyword:
    name: str
    value: str
    comment: str = ""


@dataclass
class XISFImage:
    """One <Image> element. `data` is (channels, height, width)."""
    id: str | None
    element: ET.Element            # original XML element (kept for round-trip)
    geometry: tuple[int, ...]      # (width, height[, ...], channels)
    sample_format: str
    color_space: str
    image_type: str | None
    bounds: tuple[float, float] | None
    _loader: object = None
    _path: Path | None = None
    _data: np.ndarray | None = None
    keywords: list[FITSKeyword] = field(default_factory=list)
    properties: dict[str, object] = field(default_factory=dict)

    @property
    def width(self) -> int:
        return self.geometry[0]

    @property
    def height(self) -> int:
        return self.geometry[1]

    @property
    def channels(self) -> int:
        return self.geometry[-1]

    @property
    def data(self) -> np.ndarray:
        if self._data is None:
            self._data = self._loader()
        return self._data

    @data.setter
    def data(self, arr: np.ndarray):
        arr = np.asarray(arr)
        if arr.ndim == 2:
            arr = arr[None]
        self._data = arr
        self.geometry = (arr.shape[2], arr.shape[1], arr.shape[0])
        fmt = DTYPE_SAMPLES.get(arr.dtype)
        if fmt is None:
            raise XISFError(f"unsupported dtype {arr.dtype}")
        self.sample_format = fmt

    def memmap(self) -> np.ndarray | None:
        """Zero-copy (C,H,W) view of uncompressed attached planar data, else None."""
        el = self.element
        loc = el.get("location", "")
        if not loc.startswith("attachment") or el.get("compression") or \
                el.get("pixelStorage", "Planar").lower() != "planar" or self._path is None:
            return None
        pos = int(loc.split(":")[1])
        dtype = np.dtype(SAMPLE_DTYPES[self.sample_format])
        if el.get("byteOrder", "little") == "big":
            dtype = dtype.newbyteorder(">")
        return np.memmap(self._path, dtype=dtype, mode="r", offset=pos,
                         shape=(self.channels, self.height, self.width))

    def normalized(self) -> np.ndarray:
        """Data as float32 in [0, 1] (integers scaled by their range)."""
        d = self.data
        if np.issubdtype(d.dtype, np.integer):
            return d.astype(np.float32) / np.iinfo(d.dtype).max
        if self.bounds and self.bounds != (0.0, 1.0):
            lo, hi = self.bounds
            return ((d - lo) / (hi - lo)).astype(np.float32)
        return d.astype(np.float32, copy=False)

    @classmethod
    def from_array(cls, data: np.ndarray, keywords: list[FITSKeyword] | None = None,
                   properties: dict[str, str] | None = None, id: str | None = None,
                   image_type: str | None = None) -> "XISFImage":
        """A new image from (C,H,W) or (H,W) data. String properties only."""
        data = np.asarray(data)
        if data.ndim == 2:
            data = data[None]
        el = ET.Element(_Q + "Image")
        if id:
            el.set("id", id)
        if image_type:
            el.set("imageType", image_type)
        el.set("colorSpace", "RGB" if data.shape[0] == 3 else "Gray")
        for k, v in (properties or {}).items():
            p = ET.SubElement(el, _Q + "Property", id=k, type="String")
            p.text = str(v)
        img = cls(id=id, element=el, geometry=(data.shape[2], data.shape[1], data.shape[0]),
                  sample_format=DTYPE_SAMPLES[data.dtype], color_space=el.get("colorSpace"),
                  image_type=image_type, bounds=(0.0, 1.0) if data.dtype.kind == "f" else None)
        img._data = data
        img.keywords = list(keywords or [])
        img.properties = dict(properties or {})
        return img

    def keyword(self, name: str, default=None):
        for k in self.keywords:
            if k.name == name:
                return k.value
        return default


BLANK_HEADER = ('<?xml version="1.0" encoding="UTF-8"?><xisf version="1.0" xmlns="http://www.pixinsight.com/xisf">'
                '<Metadata><Property id="XISF:CreatorApplication" type="String">AMI Meteor Studio</Property>'
                '</Metadata></xisf>')


class XISFFile:
    kind = "xisf"

    def __init__(self, path: str | Path | None, header_xml: str | None = None):
        self.path = Path(path) if path is not None else None
        if header_xml is None:
            with open(self.path, "rb") as f:
                head = f.read(16)
                if head[:8] != SIGNATURE:
                    raise XISFError("not a monolithic XISF 1.0 file")
                (hlen,) = struct.unpack("<I", head[8:12])
                header_xml = f.read(hlen).decode("utf-8")
        self.header_xml = header_xml
        self.root = ET.fromstring(self.header_xml)
        if self.root.tag != _Q + "xisf":
            raise XISFError("root element is not <xisf>")
        self.images: list[XISFImage] = []
        self.properties: dict[str, object] = {}
        for el in self.root:
            if el.tag == _Q + "Image":
                self.images.append(self._parse_image(el))
            elif el.tag == _Q + "Property":
                k, v = self._parse_property(el)
                self.properties[k] = v
            elif el.tag == _Q + "Metadata":
                for p in el.findall(_Q + "Property"):
                    k, v = self._parse_property(p)
                    self.properties[k] = v

    @classmethod
    def blank(cls, images: list["XISFImage"] | None = None, path=None) -> "XISFFile":
        """A new, empty document (no pixel data on disk); add images with from_array."""
        doc = cls(path, BLANK_HEADER)
        doc.images = list(images or [])
        return doc

    # ------------------------------------------------------------------ read
    def image(self, key: int | str = 0) -> XISFImage:
        if isinstance(key, int):
            return self.images[key]
        for im in self.images:
            if im.id == key:
                return im
        raise KeyError(key)

    def _read_block(self, el: ET.Element) -> bytes:
        loc = el.get("location", "")
        parts = loc.split(":")
        kind = parts[0]
        if kind == "attachment":
            pos, size = int(parts[1]), int(parts[2])
            with open(self.path, "rb") as f:
                f.seek(pos)
                raw = f.read(size)
        elif kind == "inline":
            enc = parts[1]
            txt = (el.text or "").strip()
            raw = base64.b64decode(txt) if enc == "base64" else bytes.fromhex(txt)
        elif kind == "embedded":
            d = el.find(_Q + "Data")
            if d is None:
                raise XISFError("embedded block without <Data>")
            enc = d.get("encoding", "base64")
            txt = (d.text or "").strip()
            raw = base64.b64decode(txt) if enc == "base64" else bytes.fromhex(txt)
        else:
            raise XISFError(f"unsupported location {loc!r}")
        comp = el.get("compression")
        if comp:
            raw = _decompress(raw, comp, el.get("subblocks"))
        return raw

    def _parse_image(self, el: ET.Element) -> XISFImage:
        geom = tuple(int(x) for x in el.get("geometry").split(":"))
        fmt = el.get("sampleFormat")
        if fmt not in SAMPLE_DTYPES:
            raise XISFError(f"unsupported sampleFormat {fmt}")
        b = el.get("bounds")
        bounds = tuple(float(x) for x in b.split(":")) if b else None
        dtype = np.dtype(SAMPLE_DTYPES[fmt])
        if el.get("byteOrder", "little") == "big":
            dtype = dtype.newbyteorder(">")
        layout = el.get("pixelStorage", "Planar")

        def loader():
            raw = self._read_block(el)
            arr = np.frombuffer(raw, dtype=dtype)
            w, h, ch = geom[0], geom[1], geom[-1]
            if layout.lower() == "normal":
                arr = arr.reshape(h, w, ch).transpose(2, 0, 1)
            else:
                arr = arr.reshape(ch, h, w)
            return np.ascontiguousarray(arr.astype(dtype.newbyteorder("="), copy=False))

        img = XISFImage(
            id=el.get("id"), element=el, geometry=geom, sample_format=fmt,
            color_space=el.get("colorSpace", "Gray"), image_type=el.get("imageType"),
            bounds=bounds, _loader=loader, _path=self.path,
        )
        for kw in el.findall(_Q + "FITSKeyword"):
            img.keywords.append(FITSKeyword(kw.get("name", ""), kw.get("value", ""), kw.get("comment", "")))
        for p in el.findall(_Q + "Property"):
            k, v = self._parse_property(p)
            img.properties[k] = v
        return img

    def _parse_property(self, el: ET.Element):
        pid, typ = el.get("id"), el.get("type")
        try:
            if typ == "String":
                if el.get("location"):
                    return pid, self._read_block(el).decode("utf-8")
                return pid, el.text or ""
            if typ == "TimePoint":
                return pid, el.get("value")
            if typ in PROPERTY_SCALARS:
                v = el.get("value")
                if typ == "Boolean":
                    return pid, v in ("1", "true")
                return pid, (float(v) if typ.startswith("Float") else int(v))
            if typ in PROPERTY_VECTORS:
                if el.get("value") is not None:
                    return pid, el.get("value")
                return pid, np.frombuffer(self._read_block(el), dtype=PROPERTY_VECTORS[typ]).tolist()
        except Exception as e:  # never fail a whole file for one property
            return pid, f"<unreadable {typ}: {e}>"
        return pid, f"<{typ}>"

    # ----------------------------------------------------------------- write
    def save(self, path: str | Path, images: list[XISFImage] | None = None,
             extra_properties: dict[str, str] | None = None, compression: str | None = None,
             level: int = 6):
        """Write a monolithic XISF.

        `compression`: None (uncompressed) or "zlib+sh" / "zlib" (lossless).

        `images` defaults to all images. Each image's current `data`,
        `keywords` and string `properties` override its original XML.
        `extra_properties` adds/overwrites String properties on image 0.
        """
        images = self.images if images is None else images
        root = copy.deepcopy(self.root)
        for el in [e for e in root if e.tag == _Q + "Image"]:
            root.remove(el)

        elements, blobs = [], []
        for i, img in enumerate(images):
            el = copy.deepcopy(img.element)
            data = np.ascontiguousarray(img.data)
            if data.dtype.byteorder == ">":
                data = data.astype(data.dtype.newbyteorder("<"))
            el.set("geometry", f"{data.shape[2]}:{data.shape[1]}:{data.shape[0]}")
            el.set("sampleFormat", DTYPE_SAMPLES[data.dtype.newbyteorder("=")])
            el.set("pixelStorage", "Planar")
            for a in ("compression", "subblocks", "byteOrder"):
                el.attrib.pop(a, None)
            if data.shape[0] == 1:
                el.set("colorSpace", "Gray")
            elif data.shape[0] == 3 and el.get("colorSpace") == "Gray":
                el.set("colorSpace", "RGB")
            if np.issubdtype(data.dtype, np.floating):
                el.set("bounds", "0:1")
            else:
                el.attrib.pop("bounds", None)
            # keywords
            for kw in el.findall(_Q + "FITSKeyword"):
                el.remove(kw)
            insert_at = 0
            for kw in img.keywords:
                k = ET.Element(_Q + "FITSKeyword", name=kw.name, value=kw.value, comment=kw.comment)
                el.insert(insert_at, k)
                insert_at += 1
            props = dict(extra_properties or {}) if i == 0 else {}
            for pid, val in props.items():
                for p in el.findall(_Q + "Property"):
                    if p.get("id") == pid:
                        el.remove(p)
                p = ET.SubElement(el, _Q + "Property", id=pid, type="String")
                p.text = str(val)
            # move attachment-located string properties inline so they survive
            for p in el.findall(_Q + "Property"):
                loc = p.get("location", "")
                if loc.startswith("attachment") and p.get("type") == "String":
                    txt = self._read_block(p).decode("utf-8")
                    for a in ("location", "compression", "subblocks"):
                        p.attrib.pop(a, None)
                    p.text = txt
                elif loc.startswith("attachment"):
                    raw = self._read_block(p)
                    for a in ("compression", "subblocks"):
                        p.attrib.pop(a, None)
                    p.set("location", "inline:base64")
                    p.text = base64.b64encode(raw).decode()
            blob = memoryview(data).cast("B")          # no second copy of the pixels
            if compression:
                blob = _compress(blob, compression, data.dtype.itemsize, level, el)
            elements.append(el)
            blobs.append(blob)

        # Placeholder locations, then fix up once header size is known.
        align = 4096
        for el, blob in zip(elements, blobs):
            el.set("location", f"attachment:{'9' * 12}:{len(blob)}")
            root.insert(len([e for e in root if e.tag == _Q + "Image"]), el)

        def header_bytes():
            body = ET.tostring(root, encoding="unicode")
            return ('<?xml version="1.0" encoding="UTF-8"?>' + body).encode("utf-8")

        # Offsets are computed with 12-digit placeholders; real numbers are
        # shorter, so the final header never overruns the first block.
        hb = header_bytes()
        pos = _align(16 + len(hb), align)
        offsets = []
        for blob in blobs:
            offsets.append(pos)
            pos = _align(pos + len(blob), align)
        for el, blob, off in zip(elements, blobs, offsets):
            el.set("location", f"attachment:{off}:{len(blob)}")
        hb2 = header_bytes()

        tmp = Path(str(path) + ".tmp")
        with open(tmp, "wb") as f:
            f.write(SIGNATURE + struct.pack("<I", len(hb2)) + b"\0\0\0\0")
            f.write(hb2)
            for blob, off in zip(blobs, offsets):
                f.write(b"\0" * (off - f.tell()))
                f.write(blob)
        tmp.replace(path)


def _align(n: int, a: int) -> int:
    return (n + a - 1) // a * a


def _compress(raw: bytes, codec: str, item: int, level: int, el: ET.Element) -> bytes:
    """Compress a pixel block and set the element's compression attribute."""
    usize = len(raw)
    if codec not in ("zlib", "zlib+sh"):
        raise XISFError(f"unsupported compression for writing: {codec}")
    if usize >= 0xFFFFFFFF:
        raise XISFError("blocks over 4 GiB cannot be compressed without sub-blocks")
    if codec.endswith("+sh") and item > 1:
        n = usize // item
        a = np.frombuffer(raw[: n * item], dtype=np.uint8).reshape(n, item).T
        raw = a.tobytes() + raw[n * item:]
        el.set("compression", f"zlib+sh:{usize}:{item}")
    else:
        el.set("compression", f"zlib:{usize}")
    return zlib.compress(raw, level)


def _decompress(raw: bytes, comp: str, subblocks: str | None) -> bytes:
    parts = comp.split(":")
    codec = parts[0]
    shuffle = codec.endswith("+sh")
    codec = codec.replace("+sh", "")
    usize = int(parts[1])
    item = int(parts[2]) if shuffle and len(parts) > 2 else 1

    chunks = []
    if subblocks:
        off = 0
        for sb in subblocks.split(":"):
            c, u = (int(x) for x in sb.split(","))
            chunks.append((raw[off:off + c], u))
            off += c
    else:
        chunks = [(raw, usize)]

    out = bytearray()
    for data, u in chunks:
        if codec == "zlib":
            out += zlib.decompress(data)
        elif codec in ("lz4", "lz4hc"):
            try:
                import lz4.block
            except ImportError as e:
                raise XISFError("lz4 compression needs `pip install lz4`") from e
            out += lz4.block.decompress(data, uncompressed_size=u)
        elif codec == "zstd":
            try:
                import zstandard
            except ImportError as e:
                raise XISFError("zstd compression needs `pip install zstandard`") from e
            out += zstandard.ZstdDecompressor().decompress(data, max_output_size=u)
        else:
            raise XISFError(f"unsupported compression {codec}")
    out = bytes(out)
    if shuffle and item > 1:
        n = len(out) // item
        a = np.frombuffer(out[: n * item], dtype=np.uint8).reshape(item, n).T
        out = a.tobytes() + out[n * item:]
    return out


def open_xisf(path) -> XISFFile:
    return XISFFile(path)
