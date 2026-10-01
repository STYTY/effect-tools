"""Generate the icon set shipped with effect-tools and its bundled sub-tools.

Every icon is drawn programmatically with Pillow, so the repository needs no
binary artwork as its source of truth: re-running this script reproduces the
exact same files.

Design rules shared by the whole family:

* flat geometry only - solid fills, no gradients, no shadows, no external art;
* one palette, anchored on the application accent colour ``#2f80ed``;
* one corner radius for the outer plate and for the inner cells;
* one stroke weight (scaled per size, see :class:`Painter`).

The 16x16 frame is *not* a downscaled copy of the large artwork.  At that size
each icon switches to a simplified drawing (fewer details, bolder strokes, wider
shapes) so it stays readable in a taskbar, a file list or a setup wizard.

Usage:
    python scripts/make_icons.py
"""

from __future__ import annotations

import pathlib
import sys
from typing import Callable, Iterable, Sequence

from PIL import Image, ImageDraw


ROOT = pathlib.Path(__file__).resolve().parents[1]
ICON_DIR = ROOT / "assets" / "icons"

# Frames stored inside every .ico.  16/24/32/48 cover the Windows shell, 64/128
# cover Explorer's larger views and 256 is used by the installer and shortcuts.
SIZES: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)
PNG_SIZE = 256

SIMPLIFIED_AT = 16  # draw the simplified artwork at this size and below
BOLD_AT = 24  # thicken strokes at this size and below
SUPERSAMPLE = 4  # drawing is done at size * 4 and then reduced (anti-aliasing)

# --- palette -----------------------------------------------------------------
# The primary colour is the accent used by the Qt stylesheet in
# src/effect_tools/main.py; the rest is a small supporting set so that the four
# icons look like one family.
BLUE = (47, 128, 237, 255)  # #2f80ed
BLUE_DEEP = (21, 87, 183, 255)  # #1557b7
WHITE = (255, 255, 255, 255)
AMBER = (242, 153, 74, 255)  # #f2994a

# --- shared geometry ---------------------------------------------------------
# All coordinates below are normalized to the 0..1 unit square of the icon, so a
# drawing routine works for every output size.
#
# The plate is drawn edge to edge on purpose: an inset tile would blend with the
# transparent background on the outer pixel row, which reads as a blurry border
# on a 16px frame.  Full bleed keeps the silhouette crisp at every size.
PLATE_BOX = (0.0, 0.0, 1.0, 1.0)
PLATE_RADIUS = 0.20
CELL_RADIUS = 0.055
CELL_RADIUS_SMALL = 0.08


class Painter:
    """Draws with normalized coordinates on a supersampled RGBA canvas."""

    def __init__(self, size: int, simplified: bool) -> None:
        self.size = size
        self.simplified = simplified
        self.scale = size * SUPERSAMPLE
        self.weight = 1.5 if simplified else (1.25 if size <= BOLD_AT else 1.0)
        self.image = Image.new("RGBA", (self.scale, self.scale), (0, 0, 0, 0))
        self.draw = ImageDraw.Draw(self.image)

    # -- coordinate helpers ---------------------------------------------------
    def u(self, value: float) -> float:
        """Map a normalized coordinate to canvas pixels."""
        return value * self.scale

    def box(self, x0: float, y0: float, x1: float, y1: float) -> list[float]:
        return [self.u(x0), self.u(y0), self.u(x1), self.u(y1)]

    def stroke(self, width: float) -> int:
        """Stroke width in canvas pixels, thickened on small sizes."""
        return max(1, round(self.u(width) * self.weight))

    # -- primitives -----------------------------------------------------------
    def rrect(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        radius: float,
        fill: tuple[int, int, int, int] | None = None,
    ) -> None:
        limit = self.u(min(x1 - x0, y1 - y0)) / 2
        self.draw.rounded_rectangle(
            self.box(x0, y0, x1, y1), radius=min(self.u(radius), limit), fill=fill
        )

    def circle(
        self, cx: float, cy: float, r: float, fill: tuple[int, int, int, int]
    ) -> None:
        self.draw.ellipse(self.box(cx - r, cy - r, cx + r, cy + r), fill=fill)

    def ring(
        self,
        cx: float,
        cy: float,
        r: float,
        width: float,
        fill: tuple[int, int, int, int],
    ) -> None:
        self.draw.ellipse(
            self.box(cx - r, cy - r, cx + r, cy + r),
            outline=fill,
            width=self.stroke(width),
        )

    def poly(
        self, points: Iterable[tuple[float, float]], fill: tuple[int, int, int, int]
    ) -> None:
        self.draw.polygon([(self.u(x), self.u(y)) for x, y in points], fill=fill)

    def seg(
        self,
        start: tuple[float, float],
        end: tuple[float, float],
        width: float,
        fill: tuple[int, int, int, int],
    ) -> None:
        """A straight segment with round caps (used for the tree/branch shapes)."""
        self.draw.line(
            [self.u(start[0]), self.u(start[1]), self.u(end[0]), self.u(end[1])],
            fill=fill,
            width=self.stroke(width),
        )
        cap = width * self.weight / 2
        self.circle(start[0], start[1], cap, fill)
        self.circle(end[0], end[1], cap, fill)

    def finish(self) -> Image.Image:
        return self.image.resize((self.size, self.size), Image.Resampling.LANCZOS)


def plate(p: Painter) -> None:
    """The rounded blue tile shared by every icon."""
    p.rrect(*PLATE_BOX, PLATE_RADIUS, fill=BLUE)


# --- icon artwork ------------------------------------------------------------
def draw_effect_tools(p: Painter) -> None:
    """A rounded tile holding a 2x2 tool grid (the toolbox / main program)."""
    plate(p)
    if p.simplified:
        # 16px: four chunky cells, no cut-out, wider radius so nothing blurs away.
        cell, gap, origin, radius = 0.22, 0.06, 0.25, CELL_RADIUS_SMALL
    else:
        cell, gap, origin, radius = 0.205, 0.055, 0.2675, CELL_RADIUS
    for row in range(2):
        for col in range(2):
            x0 = origin + col * (cell + gap)
            y0 = origin + row * (cell + gap)
            selected = (row, col) == (1, 1)
            p.rrect(x0, y0, x0 + cell, y0 + cell, radius, fill=AMBER if selected else WHITE)
            if selected and not p.simplified:
                # Detail dropped on the 16px frame: the highlighted cell (the
                # "selected tool") keeps a hole showing the plate colour.
                half = cell / 2
                p.rrect(
                    x0 + half / 2,
                    y0 + half / 2,
                    x0 + cell - half / 2,
                    y0 + cell - half / 2,
                    radius / 2,
                    fill=BLUE_DEEP,
                )


def draw_erofs_parser(p: Painter) -> None:
    """An optical disc / image plate with a download arrow (unpacking EROFS)."""
    plate(p)
    if p.simplified:
        centre, disc, hole = (0.5, 0.325), 0.24, 0.085
        shaft = ((0.5, 0.535), (0.5, 0.645), 0.15)
        head = [(0.27, 0.635), (0.73, 0.635), (0.5, 0.925)]
    else:
        centre, disc, hole = (0.5, 0.35), 0.215, 0.07
        shaft = ((0.5, 0.555), (0.5, 0.665), 0.10)
        head = [(0.325, 0.655), (0.675, 0.655), (0.5, 0.885)]
    p.circle(centre[0], centre[1], disc, fill=WHITE)
    if not p.simplified:
        # Detail dropped on the 16px frame: the data track of the disc.
        p.ring(centre[0], centre[1], 0.14, 0.026, BLUE_DEEP)
        # ... and its centre hole, which would read as noise at 16px.
        p.circle(centre[0], centre[1], hole, fill=BLUE)
    p.seg(shaft[0], shaft[1], shaft[2], AMBER)
    p.poly(head, AMBER)


def draw_reminder_tool(p: Painter) -> None:
    """A bell with clock dots (a scheduled reminder)."""
    plate(p)
    if p.simplified:
        # 16px: no knob, no clock dots - just a wide, high-contrast bell.
        p.poly(
            [
                (0.255, 0.665),
                (0.255, 0.45),
                (0.30, 0.325),
                (0.375, 0.255),
                (0.5, 0.225),
                (0.625, 0.255),
                (0.70, 0.325),
                (0.745, 0.45),
                (0.745, 0.665),
            ],
            fill=WHITE,
        )
        p.rrect(0.145, 0.635, 0.855, 0.755, 0.06, fill=WHITE)
        p.circle(0.5, 0.845, 0.10, fill=AMBER)
        return
    p.rrect(0.455, 0.145, 0.545, 0.245, 0.045, fill=WHITE)
    p.poly(
        [
            (0.31, 0.68),
            (0.31, 0.455),
            (0.35, 0.33),
            (0.42, 0.255),
            (0.5, 0.235),
            (0.58, 0.255),
            (0.65, 0.33),
            (0.69, 0.455),
            (0.69, 0.68),
        ],
        fill=WHITE,
    )
    p.rrect(0.20, 0.655, 0.80, 0.765, 0.055, fill=WHITE)
    p.circle(0.5, 0.85, 0.075, fill=AMBER)
    # Detail dropped on the 16px frame: the four clock dots on the bell body.
    for dx, dy in ((0.0, -0.10), (0.085, 0.0), (0.0, 0.10), (-0.085, 0.0)):
        p.circle(0.5 + dx, 0.475 + dy, 0.036, fill=BLUE_DEEP)


def draw_knowledge_base(p: Painter) -> None:
    """An open book with a branching tree above it (a categorised knowledge base)."""
    plate(p)
    if p.simplified:
        p.rrect(0.105, 0.545, 0.455, 0.875, 0.07, fill=WHITE)
        p.rrect(0.545, 0.545, 0.895, 0.875, 0.07, fill=WHITE)
        p.seg((0.5, 0.555), (0.5, 0.32), 0.095, WHITE)
        p.seg((0.5, 0.385), (0.26, 0.20), 0.09, WHITE)
        p.seg((0.5, 0.385), (0.74, 0.20), 0.09, WHITE)
        p.circle(0.26, 0.185, 0.10, fill=AMBER)
        p.circle(0.74, 0.185, 0.10, fill=AMBER)
        return
    p.rrect(0.135, 0.555, 0.465, 0.865, 0.06, fill=WHITE)
    p.rrect(0.535, 0.555, 0.865, 0.865, 0.06, fill=WHITE)
    p.seg((0.5, 0.555), (0.5, 0.345), 0.075, WHITE)
    p.seg((0.5, 0.415), (0.275, 0.245), 0.068, WHITE)
    p.seg((0.5, 0.415), (0.725, 0.245), 0.068, WHITE)
    p.circle(0.5, 0.415, 0.055, fill=AMBER)
    p.circle(0.275, 0.225, 0.082, fill=AMBER)
    p.circle(0.725, 0.225, 0.082, fill=AMBER)
    # Detail dropped on the 16px frame: the text lines on both pages.
    for y in (0.655, 0.725):
        p.seg((0.185, y), (0.415, y), 0.030, BLUE_DEEP)
        p.seg((0.585, y), (0.815, y), 0.030, BLUE_DEEP)


# Icon name -> drawing routine.  The names match the PyInstaller --name values.
ICONS: tuple[tuple[str, Callable[[Painter], None]], ...] = (
    ("effect-tools", draw_effect_tools),
    ("erofs-parser", draw_erofs_parser),
    ("reminder-tool", draw_reminder_tool),
    ("knowledge-base", draw_knowledge_base),
)


def render(draw_fn: Callable[[Painter], None], size: int) -> Image.Image:
    """Render one frame at exactly ``size`` pixels (not a resample of another)."""
    painter = Painter(size, simplified=size <= SIMPLIFIED_AT)
    draw_fn(painter)
    return painter.finish()


def write_icon(name: str, draw_fn: Callable[[Painter], None]) -> tuple[pathlib.Path, pathlib.Path, list[tuple[int, int]]]:
    """Write ``<name>.ico`` (all frames) and ``<name>.png`` (256px)."""
    frames = {size: render(draw_fn, size) for size in SIZES}
    png_path = ICON_DIR / f"{name}.png"
    ico_path = ICON_DIR / f"{name}.ico"
    frames[PNG_SIZE].save(png_path, format="PNG", optimize=True)
    # The 256px frame is the base image; every other frame is passed through
    # append_images so the .ico keeps the artwork rendered for that size instead
    # of a resample of the largest one.
    frames[PNG_SIZE].save(
        ico_path,
        format="ICO",
        sizes=[(size, size) for size in SIZES],
        append_images=[frames[size] for size in SIZES if size != PNG_SIZE],
    )
    with Image.open(ico_path) as written:
        stored = sorted(written.ico.sizes())
    return png_path, ico_path, stored


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv:
        print(f"usage: {pathlib.Path(sys.argv[0]).name} (no arguments)")
        return 2
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    for name, draw_fn in ICONS:
        png_path, ico_path, stored = write_icon(name, draw_fn)
        wanted = [(size, size) for size in SIZES]
        print(f"{name}:")
        print(f"  {png_path.relative_to(ROOT)}  {PNG_SIZE}x{PNG_SIZE}  {png_path.stat().st_size} bytes")
        print(
            f"  {ico_path.relative_to(ROOT)}  {ico_path.stat().st_size} bytes  "
            f"frames: {', '.join(f'{w}x{h}' for w, h in stored)}"
        )
        if stored != wanted:
            print(f"  ERROR: expected frames {wanted}, found {stored}")
            return 1
    print(f"Wrote {len(ICONS)} .ico + {len(ICONS)} .png into {ICON_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
