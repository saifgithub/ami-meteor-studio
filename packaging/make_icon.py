"""Generate packaging/AppIcon.icns (macOS, needs iconutil), AppIcon.ico (Windows) and AppIcon.png
(a meteor streak over a night sky). Needs Pillow. On non-macOS only the .ico and .png are written."""
import random
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

HERE = Path(__file__).parent


def draw(n=1024):
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    bg = Image.new("RGBA", (n, n))
    d = ImageDraw.Draw(bg)
    for y in range(n):
        t = y / n
        d.line([(0, y), (n, y)], fill=(int(8 + 14 * t), int(12 + 22 * t), int(32 + 50 * t), 255))
    mask = Image.new("L", (n, n), 0)
    ImageDraw.Draw(mask).rounded_rectangle([n * 0.05, n * 0.05, n * 0.95, n * 0.95], n * 0.22, fill=255)
    img.paste(bg, (0, 0), mask)
    rnd = random.Random(7)
    st = ImageDraw.Draw(img)
    for _ in range(70):
        x, y, r = rnd.uniform(.1, .9) * n, rnd.uniform(.1, .9) * n, rnd.uniform(1.5, 4.5)
        a = rnd.randint(110, 230)
        st.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, a))
    glow = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    g = ImageDraw.Draw(glow)
    x1, y1, x2, y2 = n * .22, n * .24, n * .74, n * .72
    for w, col in ((70, (79, 209, 255, 70)), (36, (140, 230, 255, 120)), (14, (255, 255, 255, 235))):
        g.line([(x1, y1), (x2, y2)], fill=col, width=w)
    g.ellipse([x2 - 34, y2 - 34, x2 + 34, y2 + 34], fill=(255, 255, 255, 255))
    glow = glow.filter(ImageFilter.GaussianBlur(6))
    img = Image.alpha_composite(img, glow)
    return img


def main():
    icon = draw()
    icon.save(HERE / "AppIcon.ico", sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])
    icon.resize((256, 256), Image.LANCZOS).save(HERE / "AppIcon.png")
    if sys.platform != "darwin":
        return
    iconset = HERE / "AppIcon.iconset"
    iconset.mkdir(exist_ok=True)
    for s in (16, 32, 64, 128, 256, 512, 1024):
        icon.resize((s, s), Image.LANCZOS).save(iconset / f"icon_{s}x{s}.png")
    # iconutil wants name@2x pairs
    for s in (16, 32, 128, 256, 512):
        (iconset / f"icon_{s}x{s}@2x.png").write_bytes((iconset / f"icon_{s*2}x{s*2}.png").read_bytes())
    (iconset / "icon_64x64.png").unlink()
    (iconset / "icon_1024x1024.png").rename(iconset / "icon_512x512@2x.png")
    subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(HERE / "AppIcon.icns")], check=True)
    for f in iconset.iterdir():
        f.unlink()
    iconset.rmdir()
    icon.resize((256, 256), Image.LANCZOS).save(HERE / "AppIcon.png")


if __name__ == "__main__":
    sys.exit(main())
