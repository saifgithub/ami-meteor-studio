# Saving scan results and edits: design notes

Status: **implemented** (see the status section below). Design recorded 2026-12-18. Needed by both `large-set-scan-design.md` (resume, reopen) and `meteor-colour-design.md` (per-meteor colour settings that survive closing the app).

## Status (2026-12-18)

**Implemented**

- `session.py`, class `Session`: `meteor_session/` next to the frames, with `scan.jsonl` (one line per frame, appended as the scan goes) and `session.json` (set-up, decisions, settings, export log). Writes are atomic (temp file, rename), with `session.json.bak`. If the folder is read-only it falls back to `~/.cache/xisf_meteor/sessions/`.
- Main methods: `add_scan`, `compact`, `needs_scan`, `set_decision`, `frame_streaks`, `set_settings`, `log_export`, `frames`, `clear`, `summary`. `rebuild_from_exports()` rebuilds a session from exported files.
- Endpoints in `app.py`: `GET /api/session`, `POST /api/session/frame`, `/api/session/rescore`, `/api/session/clear`, `/api/session/rebuild`.
- Resume and stale detection: `needs_scan()` returns `new`, `unfinished`, `changed` (size or mtime differ) or `settings` (scan key differs). Frames with a current result are skipped.
- Decisions are kept apart from detector output. A rescan never undoes an accept, reject, delete or hand-drawn streak. `same_trail()` matches decisions to new detections.
- Colour settings and the export log are stored (`set_settings`, `log_export`).

**Differs from the design**

- The scan key is the detector parameters plus the reference mode, not the frame-list hash. Decision: in median mode the key should use "median-of-set", so one changed frame does not force a full rescan. Stale frames are found by size and mtime instead. `scan.run_scan` keys a median reference by its mode only ("median-all" or "median-sample"); a master is keyed by its size and mtime.

**Remains**

- Nothing from the build order. The fix to the median key (above) is open.

- Streak end editing: with a streak selected, drag either end handle to lengthen, shorten or re-aim it. The first drag stores the detected line (`det`) and marks the streak `edited`, which shows as a tag. A rescan never moves an edited or hand-drawn streak. "Reset to detected" restores the line. A brightness profile under the streak (`GET /api/profile`) shows the frame minus the set's median along the line and past both ends: raw samples, a ~30 px running mean, the ±2σ noise band and the current ends. It updates live while you drag.
- Fit ends (button or E, `GET /api/fit_ends`) moves both ends along the line to where the trail fades into the noise. It takes the maximum-scoring stretch of the profile's per-sample significance (d/sigma - 0.7) and widens the window if the trail runs past it. It is conservative at a very faint head, where it may stop 30-45 px short. Plain 2-sigma threshold crossings were tried first and moved by 50 px under half-pixel shifts. A fit counts as an edit.
- Undo/redo (Cmd/Ctrl+Z, Cmd/Ctrl+Shift+Z or Ctrl+Y, plus buttons) covers drags, Fit ends, Reset, draw, delete, accept/reject (single and bulk) and per-meteor colour. History is per frame, up to 50 steps, and lasts for the browser session. A fresh detection run clears that frame's history.

## Problem

Today the batch results and every edit live only in the running app's memory: detections, accepted or rejected decisions, hand-drawn streaks. Closing the app or a crash loses them. With 1500 frames, or with per-meteor colour work, that is not acceptable.

## What gets saved

One **session** per folder of frames:

| Part | Contents |
|---|---|
| **Set-up** | Reference used: the master path or "median of N frames", plus its identity (size + mtime). Detection parameters. Format version. |
| **Frames** | For each frame: path, size, mtime, status (pending / done / error / poor match), scan time, time order (`DATE-OBS`). |
| **Detections** | For each frame's streaks: end points, width, length, scores, flags (plane or satellite, radiant alignment, recurrence veto), and whether it was found by the scan or drawn by hand. |
| **Your decisions** | Accepted, rejected or edited for each streak. Kept separately from what the detector said. |
| **Colour settings** | For each meteor: mode (None, Auto, Manual), brightness, saturation, smoothing strength, the overexposed-core option, and the measured colour. |
| **Shared settings** | Display stretch settings and the last export settings (folder, format, margins). |
| **Export log** | What was exported, when, where, in which format, and with which settings. |

## Where it is saved

**The proposed default is next to the frames**, in a visible folder named `meteor_session/`. It sits beside the existing `meteor_layers/` export folder.

- **Why next to the frames:** the results travel with the data when you move, copy or back up the folder.
- **Fallback:** if the folder can't be written to (read-only disk, network share), the session goes to `~/.cache/xisf_meteor/sessions/` instead and the app says so.
- **Unchanged:** the median reference cache stays in `~/.cache/xisf_meteor/`. It is large and can always be rebuilt.
- **Never touched:** the source frames themselves. The app only writes inside `meteor_session/` and the export folder.

## File format

- **`scan.jsonl`:** one line per frame, appended as soon as that frame is scanned. A crash loses at most the frame being worked on. This keeps a 1500-frame scan cheap to save as it goes.
- **`session.json`:** set-up, your decisions, colour settings, shared settings and the export log. It is small and rewritten whenever you change something.
- **Safe writes:** write to a temporary file, then rename it over the old one, so a crash never leaves a half-written file. Keep the previous version as `session.json.bak`.
- **Plain text:** both are readable JSON, so they can be inspected, diffed or backed up.

## Behaviour

- **Autosave.** Every edit (accept, reject, draw a streak, move a slider) is saved a moment after it happens. There is no Save button to forget.
- **Reopen.** Opening a folder that has a `meteor_session/` restores the frame list, the detections, your decisions and the colour settings exactly as you left them.
- **Resume.** Re-running a scan skips frames already done whose file is unchanged (same size and mtime) and whose detection settings are unchanged. It only scans new, changed or unfinished frames.
- **Changed files.** A frame whose file changed on disk since it was scanned is marked **stale** and rescanned. Your decisions on it are kept and matched to the new detections where the trail is in the same place.
- **Your decisions always win.** A rescan never undoes an accept, a reject, a hand-drawn streak or a colour setting. New detections from the rescan are added as candidates for you to review.
- **Changing the reference or the settings.** Switching master, or changing the detection thresholds, offers a full rescan. Your decisions carry over in the same way.
- **Start fresh.** A "Clear session" button keeps a backup copy before clearing.

## Relation to exported files

- **Exports stay self-describing.** Exported XISF files still carry `Meteor:Streaks` (and FITS and TIFF their `.meteors.json` sidecar) with the colour settings used. That works even without the session.
- **Import from an export.** Optionally, the streaks and settings can be read back from an exported file. That rebuilds a session if `meteor_session/` was deleted.

## Build order

This should come **before** the colour work and the large-set scan, because both depend on it:

1. Session file: save and reopen the batch results and your decisions (done)
2. Autosave on edits (done)
3. Resume, plus stale-frame detection (done)
4. Colour settings and the export log, added when those features are built (done)
