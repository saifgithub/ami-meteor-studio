# AMI Meteor Studio: user guide

## Before you start

The app works on **subs**: the individual exposures of your session (sub-frames, lights). For best results they should be:

- **Calibrated** with darks, flats and bias/dark-flats, so hot pixels, dust shadows and vignetting don't show up as differences.
- **Debayered** if they come from a colour (OSC) camera, so they are RGB images. Mono subs are used as they are.
- **Registered** (aligned) to each other, and to your master if you use one, so stars cancel and the meteor positions match across files.

XISF, FITS and TIFF are accepted. In PixInsight's WBPP, the registered output (for example the `_c_d_r` files) is what you want; any file names work.

## Getting started

1. **Batch.** Click *Browse* to pick the folder of registered subs. Choose the **Reference**: **Master** (then *Browse* to your stacked master), **Median** (built from the subs themselves) or **Rolling median** (a separate median for each sub, built from its neighbours in time). Press **Scan folder**, or **Open folder** to reload a saved scan.
   - *Median*: per-pixel median of the subs themselves (up to 40 frames; for bigger sets 25 frames sampled evenly across the night). Most sensitive; the first scan builds it, later scans reuse the cache.
   - *Rolling median*: each sub is compared with the median of the 8 subs nearest to it in time (4 before and 4 after; at the start and end of the night, 8 from the one side). Use it for subs that are not registered (for example tracker subs whose stars drift slowly across the night) or nights when the sky changes. It only works when the stars move less than about half a pixel from one sub to the next; with a fixed tripod they move too far and every star shows up as a difference. It is slower than Median because every sub reads its 8 neighbours, and nothing is cached. Needs at least 4 subs. Export, the colour previews and the *Subtract set reference* option work after a rolling scan too: each sub then uses its own neighbours' median as its reference, built when needed (a few seconds per sub on full-size frames). The shared stretch and white balance are judged on the reference of the middle sub, and *Base + meteors* is greyed out: the subs don't line up with each other and there is no master, so there is no common picture to add the meteors to. Export the layers and the meteors composite instead. If you do have a picture to use, type it or choose it in the *base* box in the Export tab (or press *Selected sub*) and the option comes back.
   - *Master*: your stacked master, registered to the subs. Quicker to start on a big set; its own star mask is used.
2. **Review.** Click a frame in the list. In the **Meteors** tab, go through each streak: `A` accept, `R` reject, drag the round end handles or press `E` to fit the ends, `D` to draw one that was missed. The profile shows brightness along the line: put the ends where the curve drops into the shaded noise band.
3. **Colour (optional).** Open the **Colour** panel for the selected meteor. Choose *Manual* for sliders; the before/after preview shows the effect.
4. **Export.** Choose the output folder. In **Meteors on your picture**, give the base (your finished picture, your master, or *Selected sub*) and tick *Base + meteors*. Under **Write as**, choose *Linear*, *Stretched* or both. Then tick the other outputs. Set the **Shared stretch**: *Black* (use *Pick* on an empty patch of sky) and the *Sky brightness* slider; the viewer shows the result live (Display > Stretch > Export stretch). Then press **Export all frames**.

## What the files are

- **Layers**: one linear, meteor-only image per frame. Add them onto your master in PixelMath.
- **Meteors composite**: all frames combined into `meteors_combined`. In PixelMath: `$T + meteors_combined`.
- **Base + meteors**: your picture with the meteors already added. It is written in the formats you choose under *Write as*. The box *Meteors on your picture* in the Export tab holds this option. Choosing a base ticks it for you. See below.
- **Stretched pictures**: ready-to-view JPEG / PNG / TIFF made with the Shared stretch. *Stretched* is on by default, so you get a picture that looks right in any viewer. Linear files are never stretched.
- **Mask**: black and white mask of the accepted trails.
- **Recipe**: a text file with PixelMath instructions to rebuild the base + meteors image.
- **Sheet**: one picture showing every accepted meteor.
- **CSV**: a list of every accepted meteor (frame, position, length, angle, brightness).

Exported files record the program that wrote them (`CREATOR = 'AMI Meteor Studio'` in FITS and XISF keywords) and the number of meteors in the file (`METEORS`).

## Meteors on your picture

The base can be any picture of the same sky, not only the registered master: your finished PixInsight or Siril result, cropped, slightly rotated, resized, even mirrored. It can be an XISF, FITS or TIFF file, or a JPEG or PNG (8 or 16 bit, grey or colour). When you choose it, the app finds the stars the frames and the picture share and shows the result under the box: for example "Lined up by 214 stars (0.4 px): scale 0.98, rotated 1.3°". The meteors are then moved onto the picture's own stars, and *Base + meteors* comes out in the picture's size and orientation. If the picture is the size and position of your frames, nothing is moved and the result is as before. If no common stars are found, the box says so and *Base + meteors* is refused.

- **Linear picture** (XISF, FITS, 32-bit or low-sky 16-bit TIFF): the meteors are added to it as linear data, and written linear and/or stretched as you chose.
- **Stretched picture** (any JPEG, 8-bit file, or a file whose sky median is above 0.08, which is what a stretched picture looks like): adding linear light to it would be wrong, so the meteors are stretched on their own with the Shared stretch and screen-blended onto the picture (`1 - (1 - picture) * (1 - meteors)`). Only the stretched output is written for *Base + meteors* (tick *Stretched*); the box says so.
- The Shared stretch for a picture that was moved or is stretched is judged on the frames' reference, not on your picture.
- The layers, composite, mask, sheet, CSV and recipe stay in the frames' geometry, as always.

Limits: the picture must show the same stars as the frames (the same part of the sky, roughly the same field), and needs about a dozen stars the app can pick out. A very small crop of empty sky, or a picture with the stars removed, will fail. Lens distortion is not corrected beyond a straight stretch/shear fit, so a heavily distorted picture may be off at its edges. In a rolling-median scan the frames are not registered to each other, so the meteors are placed by the middle sub of the scan: meteors from the start or the end of the night may sit off from the true star positions by the drift of the night. A 16-bit colour PNG is read as 8 bit by the PNG reader the app uses.

## Subs that don't line up

If some subs don't line up with the reference (their stars don't cancel), the Batch tab shows a warning above the frame list and marks those frames *misaligned*. Their detections are only star residues, not meteors, so they are hidden, count as zero meteors in the totals and are never exported. Opening such a frame shows a banner instead of its streaks; **Show anyway** reveals them (flagged, and they can't be accepted), and streaks you draw by hand still work. This usually means the subs were registered in separate runs, each to a different reference frame, or that the master isn't the one they were registered to. Register all subs in one run, use that run's master, then **Rescan all**. With a master the check uses how well the master's stars fit each sub; with the median reference it compares each sub's stars with the median's (scans made before this check existed only have it in master mode until rescanned).

## Foreground mask

A foreground that moves through the night (a telescope, a tree, a roof edge) lights up the difference image and gives false streaks. The foreground mask hides them. It is saved per folder and needs no rescan.

1. On a sub near the start of the night, open the **Foreground mask** section in the Meteors tab, click **Draw mask**, click the outline of the foreground and finish with a double-click (or Enter). This sub becomes a *key*.
2. Go to a sub near the end of the night. Click **Add key here**, then **Move mask** and drag the polygon to fit the foreground, or drag single corners. Each key keeps the same corners.
3. Check some subs in between. Their mask is interpolated corner by corner between the neighbouring keys, and the overlay (toggle **Show on subs**) shows it on every sub; key subs are marked. Add a key anywhere it does not fit. Before the first key and after the last key the nearest key is used. **Delete key** and **Clear mask** undo your work.
4. **Margin** grows the mask (default 30 px; raise it if detections remain just outside the edge).

A streak is hidden when at least half of it lies inside that sub's mask. Hidden detections are not accepted, not counted in the frame list and not exported. The Meteors tab shows how many are hidden, with **Show anyway** to look at them, and the Batch tab shows the total. Streaks you draw by hand are never hidden. Turn **Apply** off to see the results without the mask.

## Your decisions are saved

Accept/reject choices and end positions are saved automatically in a `meteor_session` folder inside the subs folder, and come back when you open the folder again. If the folder is read-only the session is kept in the cache instead. Undo with Cmd+Z (Ctrl+Z), redo with Shift+Cmd+Z (Ctrl+Y). Your images are never modified.

## Settings are remembered

The app remembers your subs folder, master, output folder and every other choice in the window between runs. When you open a folder that has saved export settings of its own, those win. To put everything back to the defaults, open **Settings** and press **Factory reset**; your scans, decisions, foreground masks and cache are kept.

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
