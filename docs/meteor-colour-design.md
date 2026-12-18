# Meteor colour enhancement: design notes

Status: **implemented** (see the status section below). Design recorded 2026-12-18. This settles the histogram and stretch question left open in `import-export-design.md`.

## Status (2026-12-18)

**Implemented** in `colour.py`, wired into `export.py` and `app.py`:

- Measurement: `measure_colour()`, `POST /api/measure_colour`. The CSV carries the measured RGB.
- Colour calibration against the master: `colour_gains()` (star-based per-channel gains).
- Colour smoothing along the trail: `smooth_chroma()`.
- Modes None, Auto and Manual, with per-meteor brightness, saturation and smoothing: `apply_adjustments()`, `describe_settings()`. The settings are stored in the session and written into the export files.
- Shared display stretch: `arcsinh_stretch()`, `auto_stretch_params()`. Histogram: `histogram()`, `GET /api/histogram`, and a panel in the UI.
- The colour-the-overexposed-core option: `_core_tint()`. It has not been tested on real data, because none of the 21 subs has clipped cores.

**Differs from the design**

- Added: a "Neutral background / white balance" option (`neutralize_params()`). It is on by default and applies to stretched outputs only. Gains come from stars, for example `[1.55, 0.84, 0.99]` on the current master. It removes the green cast of the unbalanced master. Linear outputs stay raw. The CSV has both raw and balanced RGB.
- Measured colours: meteors on this set are mostly G about 0.5, R about 0.25, B about 0.25 in raw camera RGB. That is the camera's green-heavy response, not a property of the meteors, so the balanced values are the ones to read.

- UI: the per-meteor Colour panel sits in the Meteors tab and shows for any selected meteor. Its mode defaults to "Same as export". The sliders are active in Manual, and there is a Reset colour button; changes can be undone. A live before/after preview (`POST /api/colour_preview`) shows the brightest 140 px of the trail at 1:1 with the export's shared stretch. When the trail is faint, both images get the same display-only boost. List rows show the measured colour swatch and a badge for a per-meteor mode.

- Shared stretch UI: Black is shown and typed on a 16-bit scale (0-65535; 0-255 would be too coarse for linear sky at about 1% of full scale) but stored in 0-1. Pick samples a 25 px sky patch of the base (`GET /api/sample_black`) and sets black by the Auto rule. Stretch is set as Sky brightness (%, default 20). The factor is solved by `solve_stretch()` and shown read-only. The batch export has its own Export tab.

- Viewer "Export stretch" mode (Display > Stretch): shows the displayed frame with the shared export stretch (black, sky brightness, neutral). `/api/preview` and `/api/crop` take `stretch=export`. Touching a shared-stretch control switches to it automatically and updates live (debounced). An overlay link goes back to the previous mode.

**Remains**

- Test the core tint on a set that has clipped cores.
- Nothing else from the build order.

## Goal

Meteors show real colours from the elements burning in them (for example, green from magnesium and oxygen, orange-yellow from sodium, yellow from iron, violet from calcium) and from the air they excite (red from nitrogen). The goal is to **bring out each meteor's natural colour, per meteor**, and export both linear and stretched results, while staying honest to the data.

## Core rule: per-meteor adjustments are linear, and the stretch is shared

A per-meteor histogram or curves change is non-linear, and data changed that way can no longer be "added onto a master". So the work is split:

| Stage | Scope | Operations | Linear? |
|---|---|---|---|
| **1. Meteor adjustments** | Per meteor | Colour calibration, colour smoothing, brightness gain, saturation | **Yes**: every operation is a linear combination of channels or a smoothing |
| **2. Display stretch** | One for the whole image or set | Colour-preserving (arcsinh) stretch | No, but applied only for display and stretched exports |

Consequences:

- **The linear export** is the meteor layer after stage 1. It still adds correctly onto the master (`$T + meteors`).
- **The stretched export** is always *stage 2 applied to (master + linear layers)*, so the two exports always agree and the stretched one can be rebuilt from the linear one.
- **All per-meteor settings are stored as parameters**, not baked into the pixels. They are saved with the streak list (`Meteor:Streaks` / `.meteors.json`), so a re-export reproduces them and they can be changed at any time. While you work, they are also autosaved in the folder's session (`scan-results-design.md`), so they survive closing the app.

## Processing modes (user choice, per export and per meteor)

1. **None.** The raw meteor layer (frame minus reference, inside the mask), exactly as exported today.
2. **Auto.** Automatic colour calibration, colour measurement and colour smoothing (below). No subjective changes.
3. **Auto + manual.** Auto, plus per-meteor **brightness** and **saturation** sliders. The sliders start neutral, at 1.0.

The mode can be set globally, with a per-meteor override. For example: Auto for everything, manual saturation on two meteors, and None on one you want left untouched.

## Automatic steps

### A. Colour calibration against the master

- **Why:** the subs are not colour-calibrated, but the master may be (PixInsight SPCC or PCC).
- **How:** cross-match stars between the frame and the master, fit a per-channel gain (frame to master), and apply it to the frame's meteor layer.
- **Result:** every meteor's colour is on the **same calibrated scale as the stars in the master**, which is the most defensible "natural colour".
- **If the master is not colour-calibrated:** the step still makes colours consistent across frames, which matters for the combined layer.
- **Shortcut:** this overlaps with the per-channel scale and offset fit planned for master-reference subtraction in `large-set-scan-design.md`, so one fit can serve both.

### B. Colour measurement

- **Whole trail:** sum the background-subtracted layer across the trail width, per channel, to get the **true colour ratio of each meteor**. Show it as a swatch in the streak list.
- **Along the trail:** measure in sections along the trail to get a **colour profile** (head to tail). Real meteors can change colour as different elements burn. Show it as a small gradient strip.
- **Overexposed pixels:** exclude clipped pixels from the measurement (any channel near the maximum).

### C. Colour smoothing along the trail

- **Why:** trails are only a few pixels wide, so debayering gives them false colour (alternating red, green and blue speckle along diagonal lines). Saturation boosts would amplify it.
- **How:** smooth **only the colour, not the brightness**, along the trail direction. Detail stays sharp and colour becomes stable.
- **Linearity:** it stays linear, because smoothing is a weighted average.
- **When it runs:** before any saturation change. Always on in Auto, with an optional strength setting.

## Manual per-meteor controls

- **Brightness:** gain on the whole meteor layer. Linear.
- **Saturation:** linear mix around the meteor's own brightness, `out = L + s * (rgb - L)`, where L is the brightness (luminance). It keeps hue, and s = 1 is neutral.
- **Optional, off by default: colour the overexposed core.**
  - Bright meteors are clipped to white in the core, which carries no colour information.
  - This option tints the clipped core with the colour **measured in the unclipped edges and tail**.
  - It is an estimate, so it must be **clearly labelled** in the UI and recorded in the export metadata.

Deliberately **not** offered:

- **Per-meteor hue shifts.** They invent colour.
- **Per-meteor stretches.** They would make the stretched export disagree with the linear one, and make meteors inconsistent with each other and with the sky.

## Display stretch (shared)

- **Method:** a **colour-preserving arcsinh stretch** (as in PixInsight ArcsinhStretch). It scales brightness while keeping each pixel's colour ratios, so bright meteors keep their colour and don't go white, which is what an ordinary per-channel histogram or STF stretch does to them.
- **Scope:** one set of stretch settings (black point, stretch strength) for the whole image, or the whole batch for timelapse and Lighten layering.
- **Starting point:** Auto settings computed from the master.
- **On-screen view:** keeps the current STF auto stretch as the default, with arcsinh available as a viewer choice to preview what the stretched export will look like.

## Histogram (role decided)

- **A read-only RGB histogram** of the current view or frame. It shows clipping, background level, colour cast, and frame-versus-master match.
- **The control for the shared display stretch** (stage 2 only). It never alters individual meteors.

## Export summary

| Export | Contents |
|---|---|
| Linear meteor layer (XISF / FITS / TIFF float) | Stage 1 applied (or raw, if the mode is None). Additive onto the master. |
| Linear composite (optional) | Master + all stage-1 layers, still linear |
| Stretched picture (JPEG / PNG 16 / TIFF 16) | Stage 2 arcsinh stretch of (master + stage-1 layers), one stretch for the set |
| Metadata | Per-meteor mode, gains, saturation, measured colour, a core-colour flag, and the stretch settings, in `Meteor:Streaks` (XISF) or the `.meteors.json` sidecar (FITS and TIFF) |

## UI sketch

- **Streak list:** each row shows a colour swatch and a head-to-tail colour strip, plus a mode badge (None, Auto or Manual).
- **Selected-meteor panel:** mode selector, brightness and saturation sliders, colour-smoothing strength, the "colour the overexposed core" checkbox with its "estimate" label, and Reset.
- **Before/after toggle:** shown on the canvas for the selected meteor.
- **Export panel:** a format dropdown (from `import-export-design.md`), plus "Linear", "Stretched" or both.

## Build order (after FITS import and export, and the session file in `scan-results-design.md`)

1. Colour measurement and swatches (read-only, no risk) (done)
2. Colour smoothing and colour calibration (Auto mode) (done)
3. Per-meteor brightness and saturation (Manual mode), saved with the streak list (done)
4. Arcsinh display stretch and stretched export (done)
5. Histogram panel (done)
6. Colour-the-overexposed-core (optional, last) (built, untested on real data)
