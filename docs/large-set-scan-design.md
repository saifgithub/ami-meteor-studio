# Large-set meteor scan: design notes

Status: **implemented** (see the status section below). Design recorded 2026-12-18 at the end of the discussion, before moving on to post-processing.

- Faint trails in master mode: decided to keep them as candidates. Trails below `ScanOpts.faint_review_snr` (80) are not auto-accepted; they get the note "faint trail: meteor or satellite? check". On the 21 subs: 10 accepted (all SNR 85+), the 4 likely satellites plus the faint real meteors (09279, 09315, 09359, 09446 #2, 09516) and 09418 wait as candidates. Median mode is unchanged (15 accepted).

## Status (2026-12-18)

**Implemented** in `scan.py`, called from `app.py`:

- `run_scan()`: a spawn worker pool, one frame at a time per worker. The reference is a `.npy` that every worker opens with mmap. Results go to the session as they finish, so a scan resumes. `default_workers()` picks the count from CPU count and free RAM.
- `scan_frame()` and `analyse_frame()`: per-channel fit of the master to the frame (`fit_master`), PSF matching per tile (`psf_matched_difference`), star mask built once from the master (`prepare_master`), signal and detection, then the inverted-image check. `judge_match()` sets the poor-match flag.
- `rescore()`: recurrence veto, continuation into time-adjacent frames (planes and satellites), and radiant ranking. It is idempotent and can be re-run from the UI.
- Endpoints: `POST /api/batch/start`, `GET /api/batch`, `POST /api/batch/cancel`, `POST /api/session/rescore`. The Batch tab has the flags, sorting and a hits-only list.
- All image formats are accepted (`formats.open_image`). The orientation check runs first and offers a flip.

- Trail length (engine `scan-2`, median mode). The strict star mask in `detect.signal_map` chops a bright trail whose core breaks into short pieces, so lines covered only a trail's faint ends (10X09516: 82 px of about 290; 10X09418: two pieces of one trail). Detection still uses the strict mask, which keeps faint satellite trails out. A found trail's ends are walked on a second map (`signal_maps`) where pieces within 2 px count as one component, masked pixels are "no data" and short dips are bridged. Pieces whose endpoints lie on one line are joined (`_join_refined`). Significance is still judged on the strict map, so a chain of star residuals doesn't score higher. On the 21-frame set: the same 15 meteors plus 09418 and 09433 accepted, the 4 meteor-free frames have no accepts, and lines are longer throughout.
- Rescan after review (`Session.frame_streaks`): a detected streak you accepted or rejected takes the rescan's line, and keeps your choice and your own fields. Pieces of one trail collapse into one line. Hand-drawn streaks are never touched.

**Differs from the design**

- Scan key: detector parameters plus the reference identity. Decision: for a median reference the identity is "median-of-set", not the frame-list hash, so one changed frame does not force a full rescan. Stale frames are found by size and mtime. In the code, `run_scan` keys a median by its mode only ("median-all" or "median-sample").
- No-master fallback (answers the open question below): with more than 40 frames, the reference is the median of 25 frames sampled evenly across the set, cached. With 40 frames or fewer, it is the median of all frames. In the UI the default reference is "Median of these frames", and "Master file" is an option. A rolling median of neighbours was not built.
- Median mode (no master, 40 frames or fewer) uses the original `detect()` difference imaging, plus the negative check.
- Tuned master parameters: `accept_snr` 20, `short_accept_snr` 20, `min_line_snr` 8, `neg_margin` 1.3, star mask `k` 5.0. The second star-leftover mask is off, because it erased the faint 09386 trail.
- Strobe periodicity, twin tracks and end shape were not built (still "possible later").

**Results on the 21-sub tuning set**

- Master mode: all 15 bright meteors found. Faint 09433 (candidate) and 09516 found.
- Long faint straight trails were also accepted on 09096, 09316, 09319 and 09388, frames believed to be meteor-free. They are visually real thin trails, probably satellites. SNR cannot separate them from faint real meteors. Continuation cannot fire, because the subs are far apart in time. **Decided (2026-12-18): keep them as candidates:** how to treat these.
- 09535 is flagged poor_match (FWHM 5.8 against 3.0 px).
- Median mode: 15 accepted in 14 frames, 6 candidates.
- Timing: about 36-49 s for 21 frames with 4-6 workers, about 2-2.3 GB RAM per worker.

**Remains**

- The user's decision on the faint straight trails.
- Strobe periodicity, twin red/green tracks, end shape, and a more sensitive continuation check that samples pixels (all later).
- Not yet run on a large real set (about 1500 frames).

## Where things stand

XISF Meteor Studio (`xisf_meteor/`) works today on a small set of registered subs:

| Piece | File | What it does |
|---|---|---|
| XISF reader/writer | `xisf.py` | Reads and writes monolithic XISF. Supports compression and keeps keywords and properties. `memmap()` gives zero-copy access to frames. |
| Detector | `detect.py` | Oriented line filter, per-segment fit, along-track SNR, duplicate and trailing-star filters. With `reference=` it works on a difference image and uses `reference_params()`. |
| Median reference | `reference.py` | Per-pixel, per-channel median of all frames in a folder. The cache is `~/.cache/xisf_meteor/refc_<hash>.npy`. |
| Meteor-only layer | `meteor_layer.py` | Frame minus reference, kept inside a feathered capsule around each accepted trail and gated by trail signal. Zero elsewhere. |
| App | `app.py`, `static/index.html` | The Batch tab scans a folder, builds the reference, lists the frames, then does per-frame review and exports the meteor layers (per frame plus combined). |

Results on the 21 Geminid `_c_d_r` subs:

- **Real meteors:** 17 found. 15 were auto-accepted. 09433 and 09516 came out as review candidates.
- **Negative control:** the no-meteor Processed master gives 0 accepted.
- **Export:** the layers are in `Geminid/Meteor/meteor_layers/`. Stack them in PixelMath as `$T + meteors_combined` (add, not max).

## Problem: the current approach does not scale

With about 1500 frames, of which about 20 have meteors:

1. **Memory.** One median strip of 128 rows across all frames is about 12.7 GB.
2. **Open files.** All frames are memory-mapped at once, and macOS allows about 256 open files.
3. **One reference for the whole night.** Sky level, gradient, haze and seeing all drift, which causes residual stars and gradients and so false trails.
4. **Time.** About 4 s of detection per frame, roughly 100 min on one core, and about 360 GB read twice. There is no resume.
5. **Satellites and planes.** A long set will contain many of them, and on a single frame they look like meteors.

The export side scales fine: it only writes frames with accepted trails.

## Agreed approach: a clean master as the reference

Inputs:

1. **One meteor-free master XISF.** It must be registered to the same reference frame as the subs.
2. **The folder of frames.** Any number of them, with or without meteors.

For each frame, independently:

1. Load the frame.
2. Fit the master to the frame **per channel with scale and offset**. Today only a luminance scale is fitted.
3. Match PSFs (see below).
4. Subtract the matched master from the frame.
5. Detect, using the existing pipeline.
6. Record the result.
7. Close the frame.

Why this works:

- **Memory stays constant, at about 1.5 GB per worker** (master about 240 MB, frame about 240 MB, working space about 1 GB). It does not depend on the number of frames.
- **No median build and no open-file limit.** Each frame is read once.
- **Frames are independent**, so the scan can run on several cores (4–8 workers) and resume after an interruption.
- **Estimated time for 1500 frames:** about 15–30 min on an SSD with parallel workers. Reading the data sets a floor of about 6 min on a fast SSD and 40+ min on a spinning disk.
- **The same master can serve as the reference for meteor-layer export.** That also solves the single-frame case.

Requirements and risks:

- **Registration must match.** WBPP or StarAlignment output from the same reference frame is fine.
- **The master may not represent every part of the night** (cloud, refocus). Flag frames whose background or star match differs a lot as "poor match, check manually" rather than trusting their score.
- **Thresholds need recalibrating for master-reference mode.** The 21 subs plus the Processed master are the ready-made test set: 17 known meteors, and the Processed master should give 0.

## Star leftovers: mitigations

Star leftovers come from the PSF differing between the frame and the master, from sub-pixel misalignment, and from brightness changes. The agreed plan is to use all four mitigations below. Together they add about 2–3 s per frame.

### 1. Build the star mask once from the master

- **How:** detect stars on the deep master once, and scale each star's mask radius to its brightness. Bright stars get larger masks, which covers halos and spikes.
- **Cost:** about zero per frame.
- **Trade-off:** dense Milky Way areas lose sky, and trails get gaps where they cross stars. The line detector already bridges such gaps.

### 2. Match PSFs before subtracting (the main fix)

- **Measure:** the star FWHM in the frame and in the master, from a few hundred stars.
- **Blur:** convolve the sharper of the two with a Gaussian of `sigma = sqrt(s_blurry^2 - s_sharp^2)`.
- **Tile:** do this per tile (for example 4×4), because PSF varies across a wide field (corners, coma).
- **Cost:** about 1–2 s per frame.
- **Effect:** removes most ring-shaped leftovers.

### 3. Inverted-image check (per-frame false-alarm calibration)

- **Why it works:** meteors only add light. Star leftovers are bipolar (ring or dipole).
- **How:** run the detector, or a cheaper version of it, on the **negated** difference image. Anything found there is an artefact. Use the strongest negative detection to set that frame's threshold.
- **Bonus:** this adapts automatically to poorly matching frames.
- **Cost:** about +1 s per frame.

### 4. Recurrence veto

- **How:** keep a running map of where detections land. A detection that recurs at the same position, with a similar angle, in more than a few frames is static and gets rejected. This catches star leftovers, hot pixels, saturated-star bleed and fixed lights.
- **When it gets strong:** after a few hundred frames. Do a quick re-score pass at the end, so early frames benefit too.
- **Cost:** about zero.

### Optional: diffraction spikes on alt-az mounts

Field rotation changes the angle of the spikes on registered frames, so they look like short lines. Mask a cross around bright stars at the frame's rotation angle, or use larger masks on bright stars. This is not needed on equatorial mounts.

What we give up:

- **Detection along the parts of a trail that cross masked bright stars.** The exported layer can still include those pixels.
- **Very faint meteors in dense star fields.**

## Telling planes and satellites from meteors

On a single frame a satellite or plane is still a trail, so the output is a **ranked list**, not a verdict.

How they differ, in a 15 s frame:

| Sign | Plane | Satellite | Meteor |
|---|---|---|---|
| Duration | Minutes. Runs edge to edge and continues into neighbouring frames. | Minutes. Continues into neighbouring frames. | Under about 2 s. One frame only. |
| Brightness along the trail | Blinking white strobes (about 1 Hz) give a dashed or dotted trail. | Steady, or an even flare (Starlink, Iridium). | Rises and fades: tapered ends, often lopsided, sometimes a flare or terminal burst. |
| Colour | Red (left wingtip) and green (right) steady lights give parallel twin tracks. | Single, neutral. | Single track. Colour can change along it. |
| Ends | Abrupt (exposure start or end), or off the frame. | Abrupt. | Gradual fade. |
| Direction | Any. | Any. | Points back to the radiant during a shower. |

### In scope for the large-set scan

1. **Continuation across consecutive frames (the strongest test).**
   - **How:** sort the frames in time order using `DATE-OBS`, falling back to the file name. For each trail, look in the frames just before and after for a detection on the same line (perpendicular offset within a few tens of px, angle within a few degrees).
   - **Result:** a match flags the trail as *plane or satellite* and moves it down the list. A trail that crosses the frame edge in the direction of the match strengthens the flag.
   - **Cost:** nearly free. It uses only the detection lists the scan already saves, with no extra pixel work. Do it in the end-of-scan re-score pass, so every frame has neighbours on both sides.
   - **Limit:** a satellite too faint to be detected in the neighbouring frame will not be matched. Optionally, a later version could sample the predicted line's pixels in the neighbouring frame for a more sensitive check.
2. **Radiant alignment (ranking only, never a reject).**
   - **How:** score each trail by the angle between its line and the direction to the radiant. Get the radiant from a user-given shower (for example, Geminids) projected through the plate solution if the header has one, or from `radiant()` on the confident trails.
   - **Result:** aligned trails rank higher. This matters on shower nights. On sporadic nights the score is ignored.
   - **Cost:** trivial.

### Possible later additions (only if real data shows planes still near the top)

3. **Strobe periodicity.** Look for a repeating pattern in the brightness along the trail, which `_refine()` already measures (an FFT or autocorrelation peak near the strobe frequency for the trail's speed). This is the next one to add, since the data is already there.
4. **Twin red/green tracks.** Compare per-channel cross-sections for parallel offset tracks in R and G.
5. **End shape.** Abrupt versus tapered ends. This is a weak signal on its own and only useful combined with the others.

## Output of a large-set scan

- **Ranked list:** frame, trail endpoints and length, score, radiant alignment, and a likely-meteor / plane-or-satellite / check / poor-match flag.
- **CSV export**, so you can copy or move the selected frames yourself.
- **Results saved to disk as it goes**, so the scan can resume and a folder can be reopened. See `scan-results-design.md`.
- **A Batch list that shows only frames with hits.**
- **Meteor-layer export from the selected frames**, using the master as the reference.

## Open questions for implementation

- ~~Fallback when no master is given~~: settled. Median of all frames up to 40; above that, median of 25 frames sampled evenly across the set.
- **Worker count and memory cap.** Auto-detect from CPU count and free RAM?
- ~~Where scan results live~~: settled in `scan-results-design.md` (a `meteor_session/` folder next to the frames, falling back to `~/.cache/xisf_meteor/sessions/`).
