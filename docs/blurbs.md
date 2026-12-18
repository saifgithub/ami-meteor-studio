# Blurbs

Ready-to-paste text for the GitHub page, release notes and forum posts.

## GitHub "About" box

**Description** (max 350 characters):

> Find, review and extract meteors from a night of astrophotography subs. Compares each registered sub with your master, finds the streaks, lets you accept, trim and colour each meteor, and exports meteor-only layers for PixInsight. Reads XISF, FITS and TIFF. Mac, Windows, Linux.

**Topics:**
`astrophotography` `meteor` `meteor-shower` `pixinsight` `xisf` `fits` `astronomy` `image-processing` `python` `fastapi`

## One-liner

> AMI Meteor Studio turns a night of subs into a clean meteor composite: it finds every meteor, lets you check each one, and hands PixInsight ready-made layers.

## Short description (README intro, app stores, social media)

> Shooting a meteor shower leaves you with hundreds of subs and a handful of meteors hiding in them. AMI Meteor Studio compares every registered sub with your stacked master, finds the streaks, and shows them to you one by one. Accept or reject each meteor, trim its ends to where the trail really fades out, and adjust its colour. Then export meteor-only layers you add onto your master in PixelMath, a combined composite, masks, a contact sheet of every meteor and stretched pictures ready to share. Your original files are never changed.

## Feature list

- **Finds meteors automatically.** Each sub is compared with your stacked master, or with a median of the subs themselves, so stars and sky cancel out and only what changed is left.
- **Copes with big sessions.** Scans hundreds of subs in parallel, and remembers what it has already done.
- **You stay in charge.** Accept or reject every streak with one key. Drag the ends, or let *Fit ends* place them using the trail's brightness profile. Draw in any meteor it missed. Undo and redo everything.
- **Colour that looks right.** Keep each meteor's own colour, boost it, or set it by hand, with a live before and after.
- **Made for PixInsight.** Exports linear meteor-only layers in XISF, FITS or TIFF, plus a PixelMath recipe to add them onto your master.
- **Ready to share.** Stretched JPEG, PNG or TIFF pictures with one shared stretch, a contact sheet of every meteor, and a CSV of positions, lengths and angles.
- **Safe.** Your subs are only read, never modified. Your decisions are saved next to the subs and come back when you reopen the folder.
- **Runs on your computer.** Mac (Apple Silicon and Intel), Windows and Linux. No account, no upload, no internet needed.

## Release notes: v0.1.0

> **AMI Meteor Studio 0.1.0: first release**
>
> Find, review and extract meteors from your astrophotography subs.
>
> - Automatic meteor detection against your stacked master or a median of the subs
> - Batch scanning of whole folders, in parallel, with results saved between sessions
> - Review with accept/reject, draggable ends, *Fit ends*, draw-your-own and undo/redo
> - Per-meteor colour: natural, boosted or manual, with live preview
> - Export: linear meteor layers (XISF, FITS, TIFF), combined composite, base + meteors, masks, PixelMath recipe, contact sheet, CSV and stretched pictures
>
> **Downloads:** `arm64.dmg` for Apple Silicon Macs, `x86_64.dmg` for Intel Macs (both need macOS 14 or later), `Setup.exe` for Windows 10/11. On Linux, install with pipx (see the README).
>
> Subs should be calibrated, debayered (colour cameras) and registered before use.

## Forum post (Cloudy Nights, PixInsight forum, Reddit r/astrophotography)

> **Title:** AMI Meteor Studio: a free tool to find and extract meteors from your subs
>
> After this year's Geminids I had hundreds of subs and no good way to find the meteors in them and get them onto my stack, so I wrote a tool for it, and it's now free and open source.
>
> You point it at a folder of registered subs and your master. It compares each sub against the master, finds the streaks, and lets you go through them one by one: accept or reject, trim the ends to where the trail really fades, and tweak the colour. When you're done it exports meteor-only layers that you add onto your master in PixelMath (the recipe is included), plus a combined composite, masks, a contact sheet of every meteor and stretched JPEGs.
>
> It reads XISF, FITS and TIFF, works with mono and colour subs, and never touches your original files. It runs on your own computer: Mac (Apple Silicon and Intel), Windows and Linux.
>
> Download and instructions: https://github.com/saifgithub/ami-meteor-studio
>
> It's a first release, so I'd love to hear how it works on your data, especially what it misses or gets wrong.
