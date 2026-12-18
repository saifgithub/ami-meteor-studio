# Import and export formats: design notes

Status: **implemented** (see the status section below). Design recorded 2026-12-18. The histogram and stretch question was settled later; see "Stretch and histogram (settled)" at the end.

## Status (2026-12-18)

**Implemented**

- `formats.py`, import: `open_image(path, flip=None)` reads XISF, FITS and TIFF. FITS: 8/16/32/64-bit integers and floats, BSCALE/BZERO, several image HDUs, ROWORDER, and tile-compressed images (GZIP_1 and GZIP_2). RICE, HCOMPRESS and PLIO are refused with a message. TIFF: float32 and 16-bit, none, Deflate and LZW.
- `formats.py`, export: `write_fits` (float32, optional lossless GZIP_2), `write_tiff` (float32 or 16-bit, optional Deflate), `write_png16`, `write_jpeg`. Output was checked in Siril 1.2.1.
- `formats.check_orientation()` compares star maps of a frame and the reference. It catches a vertical flip or a mirror. A flip option handles the fixable case.
- `export.py`: `run_export()`, `estimate_export()` (with the free-space check), `plan_outputs()`, `ExportOptions`, presets `layers_composite` and `everything`. Outputs: per-frame layers, combined meteors, base + meteors, mask, PixelMath recipe, meteor sheet, CSV, `.meteors.json` sidecars for FITS and TIFF. Layer compression is on by default.
- Endpoints in `app.py`: `POST /api/export/start` (a background job), `GET /api/export`, `POST /api/export/cancel`, `POST /api/export_estimate`, `POST /api/export_meteors`.
- Display exports use the shared arcsinh stretch from `meteor-colour-design.md`, not the interim auto stretch.

**Differs from the design**

- No astropy and no tifffile. The FITS and TIFF readers and writers are hand-written (numpy, zlib, Pillow). PNG16 is written by hand too.
- Siril 1.2.1 quirk: when it saves from TIFF or JPEG it writes `ROWORDER='TOP-DOWN'` on bottom-up data, and it ignores `ROWORDER` on load. `check_orientation` and the flip option cover this.
- TIFF LZW read works but is slow in pure Python.
- Compression results (lossless): meteor layers go from 242 MB to 0.3-0.7 MB as XISF (zlib + shuffle), about 1 MB as FITS GZIP_2, and about 0.6 MB as TIFF Deflate.
- Measured: a 14-frame "everything" export (XISF + JPEG) took 46 s and wrote 582 MB. Most of that is the full-size composites (about 242 MB each) and the mask (about 81 MB).
- A "Neutral background / white balance" option was added for stretched outputs (see `meteor-colour-design.md`). Linear outputs stay raw.

**Remains**

- Later, as before: animation, then annotated composite.
- Memory-mapping for uncompressed FITS is not confirmed; check before relying on it for very large sets.

## Principle

The app does not do post-processing. Its users process in PixInsight, Siril, APP or Photoshop. Its job is to **find meteors, review them, and get the pixels out cleanly**, in whatever format the next tool needs. The on-screen display keeps its STF-style auto stretch.

## Export

There are two kinds of export, and they must not be mixed.

| Kind | Formats | Purpose | Stretch |
|---|---|---|---|
| **Linear (data)** | XISF (exists), **FITS** 32-bit float, **TIFF** 32-bit float | Stacking or adding onto a master in PixInsight, Siril, APP, or Photoshop in 32-bit mode | **Never.** Raw linear values, so `$T + meteors` stays correct. |
| **Display (picture)** | **JPEG** 8-bit, **PNG** 16-bit, **TIFF** 16-bit | Sharing, web, timelapse frames, quick look | **Always.** One fixed stretch for the whole set (see below). |

### Linear exports

- **FITS (priority 1).**
  - **Data:** BITPIX −32 (float32), NAXIS1 = width, NAXIS2 = height, NAXIS3 = 3 for RGB.
  - **Keywords:** copy the FITS keywords from the source XISF. Skip structural ones (SIMPLE, BITPIX, NAXISn, EXTEND, BZERO, BSCALE), because the writer sets those itself.
  - **Meteor metadata:** add `METEORS` (count) and `HISTORY` lines describing the layer. Long data such as the streak list does not fit in keywords, so write a sidecar `<name>.meteors.json` next to the file.
  - **Row order:** write the standard bottom-up order and set `ROWORDER = 'BOTTOM-UP'`, so Siril and PixInsight both read it the right way up.
- **TIFF 32-bit float (priority 3).**
  - **Data:** planar or interleaved RGB, uncompressed or with lossless Deflate compression.
  - **Metadata:** TIFF has no FITS keywords, so put a short description in `ImageDescription` and write the same `.meteors.json` sidecar.
  - **Audience:** Photoshop and Affinity users working in 32-bit.
- **XISF:** unchanged.

### Display exports

- **Formats:** JPEG for sharing (lossy, 8-bit; the UI must label it "not for further processing"), and PNG 16-bit or TIFF 16-bit for lossless pictures.
- **One fixed stretch per set:** the same stretch must be applied to every frame in a batch and to the master. Otherwise frames don't match each other (timelapse) and can't be layered with Lighten in Photoshop.
- **Meteor layers can't be stretched on their own**, because their background is zero. The display export renders **master + layer** (or the full frame) with the shared stretch.
- **Until the stretch controls are agreed**, display exports use the current auto stretch (STF), computed once on the master or first frame and reused for the whole batch.

### Where export applies

All formats are available for:

- the meteor-only layer (per frame and combined)
- the mask (exists as PNG and XISF)
- "save image" (the edited frame)

The format is a dropdown next to the existing output-folder field.

## Export outputs (what to produce)

Agreed 2026-12-18.

### Core outputs (checkboxes)

| Output | Contents | Forms |
|---|---|---|
| **Per-frame meteor layers** | One file per frame with accepted meteors: meteors only, zero elsewhere (exists today) | Linear |
| **Meteors-only composite** | All meteor layers combined into one file (exists today as `meteors_combined`) | Linear, and optionally stretched over a black background |
| **Base + meteors composite** | The base frame with all meteors added: the finished picture | Linear **and** stretched |

- **Presets** for the common cases:
  - *Layers + composite*: per-frame layers and the meteors-only composite.
  - *Everything*: all three core outputs.
- **How meteors are combined:**
  - Meteor layers are merged with **max**, so overlapping trails don't double up. `sum` stays as an option.
  - The result is then **added** to the base: `base + meteors`.
- **Base frame choice:**
  - Default: the master or stack used as the reference.
  - Alternatively: any single sub (for example, your sharpest frame).
  - Either way it must be registered to the same frame as the subs. The size check from "Mixed sets" applies.
- **Stretched outputs** use the one shared colour-preserving stretch from `meteor-colour-design.md`.

### Additions (in scope)

1. **Lossless compression for meteor layers.**
   - **Why:** a layer is about 99.9 % zeros, so it shrinks from about 231 MB to a few MB.
   - **XISF:** zlib or LZ4 with byte shuffling, which the XISF spec supports natively.
   - **FITS:** tile compression (Rice or GZIP); for float data, use lossless GZIP with no quantisation.
   - **Default:** on for layers. Off for full-frame composites unless chosen, because they don't compress much and some tools read uncompressed files faster.
2. **Disk-space check before export.** Show the estimated total size and the free space on the destination. Warn, or refuse, if it would not fit with a safety margin.
3. **Combined mask export.** A greyscale file of where all exported meteors are, using the same soft capsule as the layers. PixInsight users can apply it to their own processed master and blend with their own PixelMath.
4. **PixelMath recipe file.** `pixelmath_recipe.txt` next to the export. It holds the exact expression (for example, `$T + meteors_combined`), the file names, the combine mode and the stretch settings used, so the composite can be reproduced in PixInsight.
5. **Meteor sheet.** A single JPEG grid of cropped meteors, each labelled with frame name, time (`DATE-OBS`) and meteor number, using the shared stretch. For sharing, quick review, and as a record of the night.
6. **CSV meteor list.** One row per meteor: frame, time, end points, length, angle, peak and mean brightness, measured colour, radiant alignment, and flags. Useful for counting and reporting. The data is already in the session.

### Later (optional)

- **"Meteors appear" animation.** A sequence in time order where each frame shows the base plus the meteors up to that time, so meteors appear one by one. Output as an image sequence, GIF or MP4. Uses the shared stretch.
- **Annotated composite.** The stretched base + meteors composite with the radiant marked and trails numbered to match the CSV. **Stretched only, never applied to linear data.**

### Not planned

- **One file per meteor instead of per frame.** Per-meteor colour settings are already applied inside each frame's layer, so this adds files without adding anything useful.

### Output folder layout

```
meteor_layers/
  linear/      per-frame layers, meteors_combined, base_plus_meteors, combined mask
  stretched/   base_plus_meteors and meteors-only composite as JPEG / PNG / TIFF 16
  extras/      meteor_sheet.jpg, meteors.csv, pixelmath_recipe.txt, (later) animation
```

Every export is recorded in the session's export log (`scan-results-design.md`).

## Import

**Requirement: frames must already be registered** to a common reference, by PixInsight StarAlignment, WBPP, Siril, DSS or similar. The app does not register frames.

| Format | Extensions | Priority | Notes |
|---|---|---|---|
| XISF | `.xisf` | exists | |
| FITS | `.fit`, `.fits`, `.fts` | **2** | The format of Siril, NINA, ASIAIR, APP and DSS users |
| TIFF | `.tif`, `.tiff` | 3 | DSS and Siril can write registered TIFFs |
| Camera raw | CR2, NEF, ARW and similar | **out of scope** | Not registered; that is the stacking software's job |

### FITS details to get right

- **Integer data:**
  - 16-bit is stored signed with `BZERO = 32768`. Apply `BSCALE` and `BZERO`, then normalise to [0, 1].
  - Also handle 8-bit and 32-bit integers, and 32-bit and 64-bit floats.
  - Float data may be scaled to [0, 1] or to [0, 65535]. Detect which from the data range or the `DATAMIN`/`DATAMAX` keywords.
- **Colour:** RGB is stored as NAXIS3 = 3 (planes), which matches the internal (C, H, W) layout. Mono is NAXIS = 2.
- **Row order (critical for alignment):** FITS is conventionally stored bottom-up, while XISF is top-down.
  - Honour `ROWORDER` (Siril writes `TOP-DOWN` or `BOTTOM-UP`). When it is absent, assume bottom-up and flip.
  - Getting this wrong mirrors a FITS frame against an XISF master, so every trail lands in the wrong place.
  - Provide a "flip vertically" override in case a tool writes non-standard files.
- **Multiple images:** use the primary image (or the first image extension if the primary is empty). List the others, the way XISF images are listed now.
- **Large-set scan:** memory-mapping should work for uncompressed FITS, as `XISFImage.memmap()` does today, so FITS frames can be read one at a time cheaply.

### Mixed sets

- **Allowed:** an XISF master with FITS subs, or the reverse, as long as they share the registration.
- **Checks on load:**
  - **Size:** the same width, height and channel count. If they differ, stop with a clear message.
  - **Orientation:** a quick star cross-match between the master and the first frame (or comparing the bright-star centroids). That catches an upside-down or mirrored frame. Warn and offer the flip.

## Dependencies

- **FITS:** `astropy.io.fits` (standard, reliable, handles the edge cases). The alternative is a small hand-written reader and writer, since FITS is simple. Preference: astropy, falling back to the hand-written code only if a dependency must be avoided.
- **TIFF float:** `tifffile`. Pillow cannot write 32-bit float RGB TIFFs.
- **JPEG and PNG:** Pillow (already used). PNG 16-bit RGB needs `tifffile`/`imageio` or `pypng`, because Pillow's 16-bit support is mono only.

## Build order

1. FITS export (linear) (done)
2. FITS import, with the BZERO and row-order handling and the mixed-set checks (done)
3. TIFF float export, then TIFF import (done)
4. Display exports (JPEG, PNG 16, TIFF 16) with one stretch per set (done)
5. Export outputs:
   1. Lossless layer compression and the disk-space check, done early because the drive is nearly full (done)
   2. Base + meteors composite with base-frame choice, plus the presets (done)
   3. Combined mask and PixelMath recipe (done)
   4. CSV meteor list and meteor sheet (done)
   5. Later: animation, then annotated composite (still later)

## Stretch and histogram (settled)

Decided in `meteor-colour-design.md`:

- **Display exports** use one shared **colour-preserving arcsinh stretch** for the whole image or set, applied to (master + meteor layers). It replaces the interim auto stretch mentioned above.
- **Per-meteor colour work** is linear only (calibration, colour smoothing, gain, saturation), so linear exports stay additive.
- **The histogram** is a read-only view plus the control for that shared stretch.
