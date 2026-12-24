# AMI Meteor Studio: user guide

## The quick way: from camera files to a finished picture

1. In **Batch**, press *Browse* and pick the folder with your night's raw files (ARW, CR2, CR3, NEF, DNG, RAF, ORF or RW2).
2. Leave the reference on **Median** and press **Scan folder**. The app lines the subs up by their stars, stacks them into a master without meteors, and looks for meteors in every sub.
3. Click through the meteors it found and press **Accept** or **Reject** (keys `A` and `R`).
4. In **Export**, choose an output folder, leave **Finished picture** selected and press **Export all frames**.

You don't need PixInsight or Siril for this. If you want the best possible picture, process your stack there as you always have, then give the result to the app (see *Substitute Background*).

## What subs you can use

XISF, FITS, TIFF and camera raw files. Any file names work.

- **Camera raw files** are used as they are. The app removes single hot pixels, but it does not use darks or flats, so dark corners stay dark. If a folder holds both raw files and XISF/FITS/TIFF files, the app uses the kind there are more of; type `*.arw` (for example) in *Files* to choose. There is no raw support on Intel Macs. Pictures stay the way round the sensor sees them, so upright shots come out sideways.
- **Calibrated and debayered subs** from PixInsight or Siril give a cleaner result. In PixInsight's WBPP, the registered output is the best choice, but the debayered files work too.

## Lining up the subs

The stars must sit in the same place in every sub, so that they cancel and only the meteors are left. When you choose a folder, the app looks at 12 subs spread over the night (not only the first ones, so a bumped camera is noticed) and says what it found. One cloudy sub does not decide; if some subs are off, all are lined up.

- **"These subs are already lined up."** Nothing more is done.
- **"These subs are not lined up."** The app lines them up when you press *Scan folder*. With *Master* it lines them up to your master; otherwise to a sub from the middle of the night, and then stacks its own master.

Your files are never changed: the app remembers how each sub has to be moved and applies it when reading. It also corrects for lens distortion, and it handles a camera that was turned upside down by the mount or aimed somewhere else during the night, as long as the pictures overlap. Subs it cannot line up (clouds, another part of the sky) are left out and listed with the reason.

Switch **Line up the subs** off to use the subs exactly as they are. *Rolling median* never lines subs up.

- **Time:** the first scan takes roughly 10 to 15 seconds per 20-megapixel sub. The result is saved, so later scans are much quicker. See *Before you start* for the estimate for your own folder.
- **Fixed tripod:** the stars are lined up, so the ground moves from sub to sub and is blurred in the master. Use the *Foreground mask* to hide false detections there.
- **With your own master and subs that are not lined up**, more meteors may be marked *check* for you to accept. Letting the app make its own master avoids this.

## Before you start

Under the buttons in **Batch**, the app says how many subs it found and of what kind, about how long the scan will take, how much memory it needs and how much space on the cache drive, and what is already done. It is a guide, rounded upwards, and it gets better after your computer has done a scan or two. It warns when memory or disk space looks short; it never stops you. While a scan runs it shows about how much time is left.

With more than 300 camera raw subs there is a button **Try 100 subs first**: **Scan folder** then does 100 subs in a row from the middle of the set, so you can see the result soon. Press **Use all … subs** to go back. What the try worked out is used again where it still holds (the stars of each sub; scan results too when the subs did not need lining up).

## Stopping and carrying on

You can press **Stop scan**, quit, or lose power. The next **Scan folder** with the same subs and settings carries on where it stopped, and says so ("Carrying on from sub 812 of 1539"). The stars of each sub and each scanned sub are saved as they come; a long stack of our own master is saved every few minutes and when you press Stop (about 1 GB in the cache, removed when the master is ready). If a sub is changed, added or removed, or you change a setting, only what depends on it is done again. **Rescan all** scans every sub again.

## Getting started

1. **Batch.** Click *Browse* to pick the folder of subs. Choose the **Reference**: **Master** (then *Browse* to your stacked master), **Median** (built from the subs themselves) or **Rolling median** (a separate median for each sub, built from its neighbours in time). Press **Scan folder**, or **Open folder** to reload a saved scan.
   - *Median*: needs no master. If the app has to line the subs up, it stacks all of them into its own master, with meteors, planes and satellites left out. If they are already lined up, it uses the per-pixel median of the subs themselves (up to 40 frames; for bigger sets 25 frames sampled evenly across the night). Most sensitive; the first scan builds it, later scans reuse the cache.
   - *Rolling median*: each sub is compared with the median of the 8 subs nearest to it in time (4 before and 4 after; at the start and end of the night, 8 from the one side). Use it for subs that are not registered (for example tracker subs whose stars drift slowly across the night) or nights when the sky changes. It only works when the stars move less than about half a pixel from one sub to the next; with a fixed tripod they move too far and every star shows up as a difference. It is slower than Median because every sub reads its 8 neighbours, and nothing is cached. Needs at least 4 subs. Export, the colour previews and the *Subtract set reference* option work after a rolling scan too: each sub then uses its own neighbours' median as its reference, built when needed (a few seconds per sub on full-size frames). The shared stretch and white balance are judged on the reference of the middle sub, and *Base + meteors* is greyed out: the subs don't line up with each other and there is no master, so there is no common picture to add the meteors to. Export the layers and the combined meteors instead. If you do have a picture to use, choose it under **Substitute Background** in the Export tab (or press *Selected sub*) and the option comes back.
   - *Master*: your stacked master, registered to the subs. Quicker to start on a big set; its own star mask is used.
2. **Review.** Click a frame in the list. In the **Meteors** tab, go through each streak: click it, then press **Accept** or **Reject** (or the keys `A` and `R`). **Accept All** and **Reject All** do the whole sub. A rejected streak stays in the list as a candidate, so you can accept it again; **Remove Candidates** takes every streak that is not accepted off the list (Undo brings them back). You can also drag the round end handles or press `E` to fit the ends, `D` to draw one that was missed. The profile shows brightness along the line: put the ends where the curve drops into the shaded noise band.
3. **Colour (optional).** Open the **Colour** panel for the selected meteor. Choose *Manual* for sliders; the before/after preview shows the effect.
4. **Export.** Choose the output folder and one of the three choices (see *What the files are*). To put the meteors on a picture you edited yourself, open **Substitute Background** and choose it (otherwise leave that closed). Set the **Shared stretch**: *Black* (use *Pick* on an empty patch of sky) and the *Sky brightness* slider; the viewer shows the result live (Display > Stretch > Export stretch). Then press **Export all frames**.

## What the files are

The three choices at the top of the Export tab:

- **Finished picture**: your picture with all the meteors, ready to share, and a sheet showing each meteor.
- **For editing**: the clean master, the meteors alone, the picture with meteors, the mask, and the lined-up subs that have a meteor.
- **Everything**: all of it, plus the layers, the CSV list and the PixelMath recipe. Only *All lined-up subs* stays off, because of its size.

Single items are under **Advanced**; the size of each is shown before you export. Every picture can be written **Linear** (never stretched, for PixInsight or Siril) and **Stretched** (ready to view; JPEG, PNG or TIFF). All stretched files use the same *Shared stretch*, so they match each other.

- **Base + meteors**: your picture with the meteors already added. See below.
- **Meteors only, combined**: the meteors of all subs on black. Add the linear one to a linear master (PixelMath: `$T + meteors_combined`); lay the stretched one over a stretched picture with *Screen* blending in Photoshop or GIMP.
- **Clean master**: your sky without any meteor, stacked from your subs. Needs at least 3 subs.
- **Meteor layers**: one picture per sub with only its meteors, on black. Use them like the combined one, but pick the meteors you want.
- **Lined-up subs with meteors** (registered subs): the whole picture of each sub that has a meteor, background kept, for masking a meteor in by hand. If your subs were already lined up, only stretched copies are written, because linear ones would be copies of your own files.
- **All lined-up subs**: the same for every sub, for stacking in other software. Big: about 120 MB for each 20-megapixel sub in 16-bit.
- **Mask**: black and white mask of the accepted trails.
- **Recipe**: a text file with PixelMath instructions to rebuild the base + meteors image.
- **Sheet**: one picture showing every accepted meteor.
- **CSV**: a list of every accepted meteor (frame, position, length, angle, brightness).

Exported files record the program that wrote them (`CREATOR = 'AMI Meteor Studio'` in FITS and XISF keywords) and the number of meteors in the file (`METEORS`).

## Substitute Background

This section of the **Export** tab is closed until you need it. Already edited your master in PixInsight or Photoshop? Choose it here and the meteors are added to it. It must show the same sky. Otherwise leave this empty, and the app uses the master from your scan. (To put the meteors on a completely different photo, use *Create Composite*.)

It can be any picture of the same sky, not only the registered master: your finished PixInsight or Siril result, cropped, slightly rotated, resized, even mirrored. It can be an XISF, FITS or TIFF file, or a JPEG or PNG (8 or 16 bit, grey or colour). When you choose it, the app finds the stars the frames and the picture share and shows the result under the box: for example "Lined up by 214 stars (0.4 px): scale 0.98, rotated 1.3°". The meteors are then moved onto the picture's own stars, and *Base + meteors* comes out in the picture's size and orientation. If the picture is the size and position of your frames, nothing is moved and the result is as before. If no common stars are found, the box says so and *Base + meteors* is refused.

- **Linear picture** (XISF, FITS, 32-bit or low-sky 16-bit TIFF): the meteors are added to it as linear data, and written linear and/or stretched as you chose.
- **Stretched picture** (any JPEG, 8-bit file, or a file whose sky median is above 0.08, which is what a stretched picture looks like): adding linear light to it would be wrong, so the meteors are stretched on their own with the Shared stretch and screen-blended onto the picture (`1 - (1 - picture) * (1 - meteors)`). Only the stretched output is written for *Base + meteors* (tick *Stretched*); the box says so.
- The Shared stretch for a picture that was moved or is stretched is judged on the frames' reference, not on your picture.
- The layers, combined meteors, mask, sheet, CSV and recipe stay in the frames' geometry, as always.

Limits: the picture must show the same stars as the frames (the same part of the sky, roughly the same field), and needs about a dozen stars the app can pick out. A very small crop of empty sky, or a picture with the stars removed, will fail. Lens distortion is not corrected beyond a straight stretch/shear fit, so a heavily distorted picture may be off at its edges. In a rolling-median scan the frames are not registered to each other, so the meteors are placed by the middle sub of the scan: meteors from the start or the end of the night may sit off from the true star positions by the drift of the night. A 16-bit colour PNG is read as 8 bit by the PNG reader the app uses.

## Select Meteors

Press **Select Meteors…** (in **Export** or in **Meteors**) to see every accepted meteor of the folder on one picture: your Substitute Background if you chose one, else the one from your scan. The list beside it shows each meteor's sub, time, length and strength (SNR).

- Click a meteor on the picture, or its tick in the list, to **leave it out of the export**. Click again to take it back. **All** and **None** tick or untick everything.
- A meteor you leave out stays accepted in your review. It is only missing from the files you export. The Export tab says how many are left out.
- Your choice is saved for the folder. A meteor you reject and later accept again starts as included.
- **Lines** shows where the meteors are. **Real look** shows them blended in as the export will write them. The first time, the app reads each sub once; you can see how far it is.
- Scroll or pinch to zoom, drag to move, **Fit** to see the whole picture. A dashed box shows your crop.
- **Open sub** opens the sub of the selected meteor. Up and Down move in the list, Space ticks or unticks, Esc closes.
- After a rolling median scan the places on the picture are only approximate.

## Crop

In **Export**, press **Crop…** to cut the stretched pictures to a box. The window shows the picture the finished one is based on (your Substitute Background if you chose one, else the one from your scan) with the meteors marked. Drag the box, a side or a corner; drag outside to draw a new one. Shapes: *Free*, *Original*, *3:2*, *16:9*, *4:5* and *Square*, and a button to swap portrait and landscape. A warning appears when a meteor is cut or falls outside. **Trim edges** cuts away empty borders; if the app lined your subs up, also the edges that only a few subs cover. Arrow keys move the box by 1% (Shift: 1 pixel), Enter applies, Esc cancels.

- The crop is for the **stretched** pictures: *Base + meteors*, the clean master, the meteors combined, the layers and the lined-up subs. They are all cut to the same box, so they still fit on top of each other. The brightness of a picture does not change with the crop.
- **Linear files and the mask stay full size**, so they fit a full-size master. Tick **Crop the linear files too** to cut them to the same box as well.
- The meteor sheet and the CSV list are never cropped (their positions are in full-picture pixels).
- If your Substitute Background has its own size or framing, the box belongs to that picture: only *Base + meteors* is cropped.
- A meteor outside the box still gets its layer and lined-up sub, so the set is complete.
- The crop is remembered for each folder. It is never applied to your own files.

## Finishing touches

Open **Finishing touches** in the **Export** tab to give the finished picture a last polish.

- **Saturation**: 1 leaves the colours as they are, 0 is grey, 2 is strong. The dark sky gets only a little of a boost, so its noise is not coloured.
- **Curve**: the grey shape behind it is the brightness of your picture (dark on the left). Click to add a point, drag to move it, double-click or Delete to remove it, arrow keys nudge. Drag the two end points to set black and white.
- **Presets**: *None*, *Gentle contrast*, *Strong contrast*, *Lift faint detail*. They set the curve only. **Reset** clears curve and saturation.
- **On** switches it off and on. To watch the change, press **See it on the picture…**, or open **Select Meteors** and choose **Real look**; hold **Before** to compare.

It changes the stretched *Base + meteors* picture only. Linear files, layers, the clean master, lined-up subs and the sheet are never touched. With a Substitute Background it changes the whole picture. A crop does not change the look. Your choice is remembered for each folder.

## Create Composite

Press **Create Composite…** in the **Export** tab to lay your finished meteor picture over a completely different photo: a rock, a person, a night landscape. It needs a finished picture, so scan and review first. What goes on the photo is *Base + meteors* as **Real look** shows it: meteors you left out are left out, and finishing touches are on it.

1. **Choose photo…**: JPEG, PNG, TIFF or camera raw (DNG and the like). It is turned upright by itself. **HEIC** (what iPhones save) works on a Mac; on Windows and Linux, export it as JPEG first.
2. **Choose how to join them.** **Blend** adds light, like *Screen* in a photo editor. **Cut-out** replaces the photo's sky with the meteor picture (see below).
3. **Place the meteor picture.** Drag it to move it, drag a corner to resize it (its shape never changes), drag the round handle to turn it (Shift: steps of 15°). Or type **Size %**, **Turn**, **Across %** and **Down %**. **Fill the photo** (in Cut-out: **Fill the sky**), **Turn 90°** and **Reset** are shortcuts; arrow keys move it. Drag outside it, or hold Space, to move your view; scroll or pinch to zoom.
4. **Light of the photo.** **Brightness**, **Warmth** and **Saturation** change the photo only. **Night** makes it darker and cooler; **As shot** undoes that. Hold **Before** to see the photo as it was.
5. **Crop…** if you like, as in the Export tab.
6. **Save picture** writes `composite.jpg` (or PNG / TIFF, your stretched format) into `stretched/` in the export folder. **Long side** makes it smaller; it is never enlarged.

**Blend** adds light where the meteor picture is bright. It suits photos with a **dark, empty sky**. In a daylight photo the meteors barely show, and a photo with its own stars will show two sets of stars. A warning appears when the meteor picture is enlarged so much that it looks soft.

### Cut-out

Choose **Cut-out** and the app makes a first guess at which part of the photo is sky. It suits daylight photos too. Correct the guess with a brush:

- **Place** moves the meteor picture, **Paint** brushes. Only one is active, so they never get in each other's way.
- Brush **Sky** where the meteor picture should show, and **Keep photo** where the photo must stay. The edge then follows the outlines in the photo. A stroke changes nothing far from it.
- **Brush size**: the slider, or the `[` and `]` keys. **Undo** / **Redo**: the buttons, or Cmd+Z / Shift+Cmd+Z (Ctrl on Windows).
- While painting, move your view with a right-drag, or hold Space and drag. Zoom in for fine work.
- **Show mask** tints the sky part. **Soft edge** softens the join. **Guess again** starts over (Undo brings your strokes back).

**Fill the sky** makes the meteor picture just big enough for the sky part. Where it does not reach, the photo's own sky shows. The app remembers your cut-out for each folder and photo; **Factory reset** forgets it. Fine hair and thin branches will not be perfect.

Your placing is remembered for each folder. Your photo and your other files are never changed. The saved picture says in its file information that it is a composite; the photo's own file information (place, date, camera) is not copied into it.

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

The app remembers your subs folder, master, output folder and every other choice in the window between runs. When you open a folder that has saved export settings of its own, those win. To put everything back to the defaults, open **Settings** and press **Factory reset** (it also forgets cut-outs); your scans, decisions, foreground masks and cache are kept.

## Cache folder

Medians, prepared masters and star masks made during scans are kept in a cache folder (about 0.5 to 2 GB per folder of subs, and about 1 GB more while a stopped scan of a big set waits to carry on) so later scans of the same folder are quick. By default it is in the standard cache location of your computer. If your internal disk is small, open **Settings** (top bar), choose a folder on an external drive with **Browse**, and press **Save**; with *Move existing cache files* ticked the current files are moved there. The dialog shows how much the cache uses and how much space the drive has left. **Clear cache** deletes only the files the app made (never anything else in that folder); it is safe, everything is rebuilt when needed. The folder cannot be changed while a scan or export is running. The environment variables `AMI_METEOR_CACHE` / `XISF_METEOR_CACHE`, if set, override the setting (Settings then shows it read-only). The choice is stored in `settings.json` in the app's settings folder (see packaging/README.md).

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
