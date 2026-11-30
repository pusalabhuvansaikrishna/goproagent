"""Draws the placeholder app icon (same design as packaging/linux/goproagent.svg)
into packaging/windows/goproagent.ico and packaging/goproagent.png.

    python packaging/make_icons.py        (needs Pillow)

Have your own icon? Replace goproagent.ico (Windows: exe, shortcuts, Apps
list, window), goproagent.png (window icon, 256x256) and
linux/goproagent.svg (Linux menu), and don't run this script again.
"""

from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
S = 4  # draw 4x larger, then downscale: smooth edges


def draw(size: int = 256) -> Image.Image:
    big = size * S
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def box(x0, y0, x1, y1):  # coordinates in the 256-unit design space
        k = big / 256
        return [x0 * k, y0 * k, x1 * k, y1 * k]

    k = big / 256
    d.rounded_rectangle(box(8, 8, 248, 248), radius=52 * k, fill="#1565c0")
    d.rounded_rectangle(box(40, 76, 216, 196), radius=20 * k, fill="#ffffff")
    d.rounded_rectangle(box(58, 60, 106, 84), radius=8 * k, fill="#ffffff")
    d.ellipse(box(88, 96, 168, 176), fill="#1565c0")
    d.ellipse(box(104, 112, 152, 160), fill="#0d2b52")
    d.ellipse(box(181, 91, 199, 109), fill="#e53935")
    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    icon = draw(256)
    (HERE / "windows").mkdir(exist_ok=True)
    icon.save(HERE / "windows" / "goproagent.ico",
              sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    icon.save(HERE / "goproagent.png")
    print("wrote", HERE / "windows" / "goproagent.ico", "and", HERE / "goproagent.png")


if __name__ == "__main__":
    main()
