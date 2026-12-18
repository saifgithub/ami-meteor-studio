# AMI Meteor Studio

Find, review and extract meteors from a night of astrophotography subs.

AMI Meteor Studio compares each registered sub against a reference (your stacked master, or a median of the subs), finds the streaks, and lets you accept or reject each one, trim its ends and adjust its colour. It then exports meteor-only layers you can add onto your master in PixelMath, plus a combined composite, masks, a contact sheet and stretched preview pictures.

<!-- TODO: screenshot -->

## Download

Get the installer for your computer from the [Releases](../../releases) page:

| Computer | File |
|---|---|
| Mac with Apple Silicon (M1 and later) | `AMI-Meteor-Studio-<version>-arm64.dmg` |
| Mac with Intel processor | `AMI-Meteor-Studio-<version>-x86_64.dmg` |
| Windows 10 / 11 (64-bit) | `AMI-Meteor-Studio-<version>-Setup.exe` |

The Mac apps need macOS 14 (Sonoma) or later. On a Mac, open the `.dmg` and drag the app to Applications. On Windows, run the installer; it does not need administrator rights.

### Linux, or running from Python

With Python 3.10 or later and [pipx](https://pipx.pypa.io):

```bash
pipx install "ami-meteor-studio[compression] @ git+https://github.com/OWNER/REPO.git"
ami-meteor
```

`ami-meteor` starts the app and opens it in your browser. Press Ctrl+C in the terminal to stop it.

## Using it

Your subs should be calibrated, debayered (for colour cameras) and registered. XISF, FITS and TIFF files are accepted.

1. **Batch:** choose the folder of subs and a reference, then press **Scan folder**.
2. **Meteors:** go through each frame and accept or reject its streaks.
3. **Colour:** optionally adjust each meteor's colour.
4. **Export:** choose an output folder and press **Export all frames**.

The full guide is in [docs/user-guide.md](docs/user-guide.md), and in the app under **Help** (or press `?`). Your images are never modified.

## Building from source

See [packaging/README.md](packaging/README.md) for building the Mac and Windows apps yourself and for the automated GitHub builds.

## Licence

<!-- TODO: choose a licence (e.g. MIT or GPL-3.0) and add a LICENSE file -->
