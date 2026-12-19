# Unregistered and landscape subs: options

Status: discussion notes, nothing built yet (2026-12-18).

## The problem

The app finds meteors by subtracting a reference (the master, or a median of the subs) from each sub. That only cancels stars if every sub lines up with the reference, so the subs must be registered first.

Meteor shooting often uses wide lenses with a foreground (horizon, trees, buildings) in the frame. Star-based registration often fails on these subs. A real case: PixInsight failed to register a batch of Geminid subs because of the foreground. Those subs can't go through the app's normal path either: scanning them as they are turns every misaligned star into a difference, giving a flood of false candidates.

### Why foreground breaks registration

- **Fake stars:** lights, bright branches, roof edges and noisy dark ground get detected as stars. They don't move with the sky, so the matcher sees two inconsistent sets of points.
- **Weak stars low down:** stars near the horizon are dimmed and blurred by haze and thick air, so usable stars bunch into the upper part of the frame.
- **Rotation and distortion:** on a fixed tripod the sky turns around the pole during the night. With a wide lens, distortion at the edges changes as stars move across the frame, and a simple shift, rotation and scale can't follow it.

### Foreground also causes false detections

Even when subs *are* registered to the stars, the foreground then shifts from frame to frame and lights up the difference image along the horizon. Swaying trees, passing car lights and lit windows add more. The app has nothing for this today.

## What users can do today (no app changes)

1. **Single-frame detection.** Open a sub, untick **Subtract set reference** in the Meteors tab, press **Find meteor streaks**. Finds straight lines in that sub alone, so registration doesn't matter. Less sensitive: faint meteors are missed. One sub at a time, not batch.
2. **Help PixInsight register them** (StarAlignment; exact option names vary by version):
   - Crop the foreground away first (DynamicCrop on the batch through an ImageContainer), then register only the sky. The most reliable fix.
   - Turn on distortion correction for wide lenses.
   - Raise the maximum number of stars and the RANSAC tolerance; switch off triangle similarity so it uses polygon matching.
   - Use a reference sub from the middle of the session, to keep the rotation to the first and last subs small.
3. **Use a landscape stacker:** Sequator (Windows) or Starry Landscape Stacker (Mac) separate sky and ground. Siril is another free option to try.
4. **Placing meteors on the final image:** exported layers are in each sub's own geometry. Without registration, putting them onto a registered master is a manual job (Photoshop, GIMP), as many landscape shooters already do.

## Options for the app

### A. Foreground mask (smallest, useful on its own): built (December 2026)

Built with moving keys: one polygon per folder, drawn on a sub and copied to other subs where it is moved or its corners adjusted. In-between subs get a per-vertex linear interpolation in time, with an optional margin. It is applied at load time, with no rescan, so detection itself is unchanged. See the Foreground mask section of the user guide. The text below is the original design.

The user marks the foreground once per folder (draw a horizon line, or paint a region) and the app ignores everything below it when detecting.

- Cuts false candidates from trees, lights and the shifting horizon on landscape subs, registered or not.
- Stored with the session; reused by Option C if that is built.
- Work: a drawing tool in the viewer, a mask saved in `meteor_session`, applied to the difference image before detection.

### B. Rolling median: compare each sub with its neighbours

**Built (December 2026), without the per-neighbour shift:** third Reference choice "Rolling median" in the Batch tab; 8 nearest subs in file order, built strip by strip in each worker, not cached. Export, the colour previews and Subtract-reference rebuild one sub's reference at a time from the scan's file order (small cache of 2; nothing on disk). Fixed-tripod subs still need the shift.

A variant of the **median** reference the app already has. The maths is the same (median of subs, subtracted from each sub); only the window changes.

| | Median mode today | Rolling median (B) |
|---|---|---|
| Reference | one for the whole folder | a new one for each sub |
| Built from | all subs (small sets) or 25 sampled evenly across the night | the few subs just before and after it (e.g. 4 to 10) |
| Stars must line up | across the whole night | only over the minutes either side |

When it helps:

- **Registered subs:** little gain over today's median, except when the sky changes during the night (cloud, dew, moonrise).
- **Unregistered subs, tracker:** the main use. The field drifts a lot over a night, so a night-long median smears and nothing cancels; over a few minutes the drift is small enough.
- **Unregistered subs, fixed tripod:** not enough alone. Stars move several pixels between 15 s subs, so each neighbour needs a small shift first (estimated from the stars, much simpler than option C).

Notes:

- A meteor in a neighbour sub shows as a dark streak in the difference; the median over several neighbours mostly removes it, and negative differences are ignored anyway.
- Exported layers stay in each sub's own geometry, so placing them on a master still needs registration somewhere (see point 4 above).
- **Cost:** each sub's median needs its neighbours too, so about N times the reading. Holding N full 240 MB subs per worker would run the Mac out of memory, so the median must be built in strips (as `reference.build_reference` already does), reading only a band of each neighbour at a time.
- Work: a third Reference choice ("Rolling median") in Batch, a strip-wise median per sub in the scan worker, the alignment check adapted to it. Optional per-neighbour shift for tripod subs. Moderate.

### C. Built-in registration with a sky mask (biggest): not planned

**Decision (December 2026): we will not build this.** Users register in PixInsight, Siril or a landscape stacker; the app checks the result (Option D) and copes with what it can (A and B). The notes below are kept for reference.

The app registers subs itself, using only stars in the sky region from Option A.

- Steps: find stars (already done for the star mask), match them between sub and reference with triangle or polygon descriptors, fit the transform with outlier rejection (RANSAC), resample with good interpolation (Lanczos). The MIT-licensed `astroalign` library covers shift, rotation and scale.
- **The hard part is lens distortion.** Wide lenses need a flexible warp (thin-plate splines fitted to all matched stars), otherwise the corners are off by several pixels.
- **Accuracy matters more here than for stacking:** stars off by half a pixel leave bright and dark pairs in the difference that look like short streaks.
- Cost: resampling hundreds of 240 MB subs adds a lot of time; it can run in parallel like the scan.
- Benefit: exported layers would line up with the master directly, and this is exactly the data where PixInsight struggles, so it would set the app apart.
- Work: large, plus careful testing on wide-field landscape sets.

### D. Check the subs instead of fixing them

Measure each sub and warn:

- **Not registered: done** (December 2026). The scan already fits each sub's stars against the reference; a sub is marked *misaligned* when its stars don't cancel (median star residual 0.4 or more, or half its stars off; aligned subs measure about 0.04 to 0.11). Its detections are hidden, never accepted or exported, and the Batch tab warns with the affected name ranges, e.g. "124 of 157 subs don't line up with the master". In median mode a cheaper star check does the same job. It works on old sessions without a rescan, and it catches the case found on the Geminid set: subs registered in separate runs to different reference frames, scanned against one run's master.
  - Still to do: it runs during the scan, not before it, so a bad set costs one scan before you find out. A quick pre-check on a few subs would warn first.
  - In median mode the median follows the largest group, so only the smaller groups get flagged.
- **Not debayered:** a fine 2x2 checker pattern in a colour-camera sub. Not built.
- **Not calibrated:** for example a strong vignette. Not built.

Catches the most common user mistakes without risking worse results than a proper tool. Shares the star-matching code with Option C. Work for the rest: small.

## Suggested order

1. **A (foreground mask):** small, and helps every landscape set.
2. **D (checks):** the registration check is done; the debayer and calibration checks are left, plus a pre-scan check so a wrong master is caught before a full scan.
3. **B (rolling median):** the app's answer for subs that can't be registered; try it on the failed Geminid subs first.
4. ~~**C (registration)**~~: not planned (see C).

## Not planned: calibration and debayering

Both are simpler maths than registration but need a lot of user interface: picking and matching dark, flat and bias frames, building masters, and handling Bayer patterns and DSLR raw files. Difference imaging is forgiving about calibration (hot pixels, dust shadows, vignetting and gradients largely cancel), and every user already has a stacker that does both well. Option D's checks cover the mistakes instead.
