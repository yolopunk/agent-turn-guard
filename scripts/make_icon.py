"""Generate the square marketplace icon without external design assets."""

from pathlib import Path

from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "assets" / "icon-180.png"
SCALE = 4
SIZE = 180 * SCALE


def s(value):
    return round(value * SCALE)


image = Image.new("RGB", (SIZE, SIZE), "#171513")
draw = ImageDraw.Draw(image)

draw.rounded_rectangle(
    (s(12), s(12), s(168), s(168)),
    radius=s(38),
    fill="#171513",
    outline="#FF8A3D",
    width=s(5),
)

# Shield silhouette.
draw.polygon(
    [
        (s(90), s(34)),
        (s(136), s(51)),
        (s(132), s(101)),
        (s(111), s(132)),
        (s(90), s(147)),
        (s(69), s(132)),
        (s(48), s(101)),
        (s(44), s(51)),
    ],
    fill="#F5EFE7",
)

# Clock hands inside the shield.
draw.ellipse((s(70), s(63), s(110), s(103)), fill="#171513")
draw.rounded_rectangle(
    (s(87), s(70), s(93), s(86)),
    radius=s(3),
    fill="#FF8A3D",
)
draw.rounded_rectangle(
    (s(89), s(82), s(103), s(88)),
    radius=s(3),
    fill="#FF8A3D",
)
draw.ellipse((s(85), s(78), s(95), s(88)), fill="#FF8A3D")

# Three turn markers read as small footsteps around the guard.
for x, y, radius in ((42, 90, 5), (138, 90, 5), (90, 156, 5)):
    draw.ellipse((s(x - radius), s(y - radius), s(x + radius), s(y + radius)), fill="#FF8A3D")

OUTPUT.parent.mkdir(parents=True, exist_ok=True)
image.resize((180, 180), Image.Resampling.LANCZOS).save(OUTPUT, optimize=True)
print(OUTPUT)
