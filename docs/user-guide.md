# AMI Meteor Studio: user guide

## Before you start

The app works on **subs**: the individual exposures of your session (sub-frames, lights). For best results they should be:

- **Calibrated** with darks, flats and bias/dark-flats, so hot pixels, dust shadows and vignetting don't show up as differences.
- **Debayered** if they come from a colour (OSC) camera, so they are RGB images. Mono subs are used as they are.
- **Registered** (aligned) to each other, and to your master if you use one, so stars cancel and the meteor positions match across files.

XISF, FITS and TIFF are accepted. In PixInsight's WBPP, the registered output (for example the `_c_d_r` files) is what you want; any file names work.

## Getting started

1. **Batch.** Click *Browse* to pick the folder of registered subs. Choose the **Reference**: **Master** (then *Browse* to your stacked master) or **Median** (built from the subs themselves). Press **Scan folder**, or **Open folder** to reload a saved scan.
   - *Median*: per-pixel median of the subs themselves (up to 40 frames; for bigger sets 25 frames sampled evenly across the night). Most sensitive; the first scan builds it, later scans reuse the cache.
   - *Master*: your stacked master, registered to the subs. Quicker to start on a big set; its own star mask is used.
2. **Review.** Click a frame in the list. In the **Meteors** tab, go through each streak: `A` accept, `R` reject, drag the round end handles or press `E` to fit the ends, `D` to draw one that was missed. The profile shows brightness along the line: put the ends where the curve drops into the shaded noise band.
3. **Colour (optional).** Open the **Colour** panel for the selected meteor. Choose *Manual* for sliders; the before/after preview shows the effect.
4. **Export.** Choose the output folder, the base (your master, or *Selected sub*) and the outputs. Set the **Shared stretch**: *Black* (use *Pick* on an empty patch of sky) and the *Sky brightness* slider; the viewer shows the result live (Display > Stretch > Export stretch). Then press **Export all frames**.

## What the files are

- **Layers**: one linear, meteor-only image per frame. Add them onto your master in PixelMath.
- **Meteors composite**: all frames combined into `meteors_combined`. In PixelMath: `$T + meteors_combined`.
- **Base + meteors**: your master with the meteors already added (linear).
- **Stretched pictures**: ready-to-view JPEG / PNG / TIFF made with the Shared stretch. Linear files are never stretched.
- **Mask**: black and white mask of the accepted trails.
- **Recipe**: a text file with PixelMath instructions to rebuild the base + meteors image.
- **Sheet**: one picture showing every accepted meteor.
- **CSV**: a list of every accepted meteor (frame, position, length, angle, brightness).

Exported files record the program that wrote them (`CREATOR = 'AMI Meteor Studio'` in FITS and XISF keywords) and the number of meteors in the file (`METEORS`).

## Your decisions are saved

Accept/reject choices and end positions are saved automatically in a `meteor_session` folder inside the subs folder, and come back when you open the folder again. If the folder is read-only the session is kept in the cache instead. Undo with Cmd+Z (Ctrl+Z), redo with Shift+Cmd+Z (Ctrl+Y). Your images are never modified.

## Cache folder

Medians, prepared masters and star masks made during scans are kept in a cache folder (about 0.5 to 2 GB per folder of subs) so later scans of the same folder are quick. By default it is in the standard cache location of your computer. If your internal disk is small, open **Settings** (top bar), choose a folder on an external drive with **Browse**, and press **Save**; with *Move existing cache files* ticked the current files are moved there. The dialog shows how much the cache uses and how much space the drive has left. **Clear cache** deletes only the files the app made (never anything else in that folder); it is safe, everything is rebuilt when needed. The folder cannot be changed while a scan or export is running. The environment variables `AMI_METEOR_CACHE` / `XISF_METEOR_CACHE`, if set, override the setting (Settings then shows it read-only). The choice is stored in `settings.json` in the app's settings folder (see packaging/README.md).

## Keys

| Key | Action |
| --- | --- |
| `N` / `P` (or Down / Up) | next / previous streak |
| `A` | accept |
| `R` | reject |
| Backspace | delete the streak |
| `D` | draw a streak (drag on the image) |
| `E` | fit ends to the trail |
| Cmd+Z / Shift+Cmd+Z | undo / redo (Ctrl on Windows and Linux) |
| `F` | fit the image to the window |
| `1` | 1:1 pixels |
| scroll / drag | zoom / pan |
| Esc | deselect, stop drawing, cancel black Pick |
| `?` | open the Help guide |
