# AMI Meteor Studio

Find, review and extract meteors from a night of astrophotography subs.

AMI Meteor Studio lines up your subs, compares each one with a reference (your stacked master, or one it makes from the subs), finds the streaks, and lets you accept or reject each one, trim its ends and adjust its colour. It then exports meteor-only layers to add onto your master in any image editor, plus a combined composite, masks, a contact sheet and stretched preview pictures.

![AMI Meteor Studio reviewing a Geminid meteor](docs/images/hero.jpg)

<p align="center"><img src="docs/images/composite.jpg" width="480" alt="A person making a heart shape with their hands under a starry sky with 16 meteors"></p>
<p align="center"><em>16 meteors from one night, placed behind a separate photo. This composite was made entirely in AMI Meteor Studio, from 72 camera raw files.</em></p>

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
pipx install "ami-meteor-studio[compression] @ git+https://github.com/saifgithub/ami-meteor-studio.git"
ami-meteor
```

`ami-meteor` starts the app and opens it in your browser. Press Ctrl+C in the terminal to stop it.

## Using it

Point it at a folder of subs: camera raw files (ARW, CR2, CR3, NEF, DNG, RAF, ORF, RW2), XISF, FITS or TIFF. If they are not registered, the app lines them up by their stars and stacks its own master. Calibrated, debayered subs from PixInsight or Siril give a cleaner result.

1. **Batch:** choose the folder of subs and a reference, then press **Scan folder**.
2. **Meteors:** go through each frame and accept or reject its streaks.
3. **Colour:** optionally adjust each meteor's colour.
4. **Export:** choose an output folder and press **Export all frames**.

| | |
|---|---|
| ![Batch scan of a folder of subs](docs/images/batch.jpg) | ![Colour panel with before and after](docs/images/colour.jpg) |
| **Batch:** scan a whole night of subs and see which ones caught a meteor. | **Colour:** adjust each meteor with a live before and after. |
| ![Export with the shared stretch preview](docs/images/export.jpg) | ![Built-in help guide](docs/images/help.jpg) |
| **Export:** meteor layers for your master, plus stretched pictures previewed in the viewer. | **Help:** a getting-started guide built in, plus tooltips on every control. |

The full guide is in [docs/user-guide.md](docs/user-guide.md), and in the app under **Help** (or press `?`). Your images are never modified.

## Building from source

See [packaging/README.md](packaging/README.md) for building the Mac and Windows apps yourself and for the automated GitHub builds.

## Licence

MIT. See [LICENSE](LICENSE).

Camera raw files are read with [rawpy](https://github.com/letmaik/rawpy) (MIT), which includes
[LibRaw](https://www.libraw.org) (LGPL 2.1 or CDDL 1.0) as a separate, replaceable library. There is no raw support
on Intel Macs (rawpy publishes no build for them): convert to XISF, FITS or TIFF first.
