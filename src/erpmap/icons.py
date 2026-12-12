"""Generate the 16 directional ERP badge icons used by the gantry prototype.

Each icon is a blue-and-white rounded badge with upright "ERP" text and a
white arrow pointing along one of 16 compass bearings (22.5 degrees apart,
0 = north/upstream).

    generate-erp-icons

Writes assets/erp-icons/erp-arrow-<compass>.png plus manifest.json and a
contact-sheet.png preview. Deterministic; no network access.
"""

import argparse
import json
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from erpmap.paths import REPO_ROOT

SIZE = 128
SCALE = 4  # supersample factor for smooth edges
FONT_PATH = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"
BADGE_BLUE = (25, 103, 210, 255)  # #1967D2
WHITE = (255, 255, 255, 255)

DIRECTIONS = [
    (0.0, "n"),
    (22.5, "nne"),
    (45.0, "ne"),
    (67.5, "ene"),
    (90.0, "e"),
    (112.5, "ese"),
    (135.0, "se"),
    (157.5, "sse"),
    (180.0, "s"),
    (202.5, "ssw"),
    (225.0, "sw"),
    (247.5, "wsw"),
    (270.0, "w"),
    (292.5, "wnw"),
    (315.0, "nw"),
    (337.5, "nnw"),
]

LABELS = {
    "n": "N",
    "nne": "NNE",
    "ne": "NE",
    "ene": "ENE",
    "e": "E",
    "ese": "ESE",
    "se": "SE",
    "sse": "SSE",
    "s": "S",
    "ssw": "SSW",
    "sw": "SW",
    "wsw": "WSW",
    "w": "W",
    "wnw": "WNW",
    "nw": "NW",
    "nnw": "NNW",
}


def arrow_points(bearing_deg, center, scale):
    """Arrow polygon pointing along the bearing, clockwise from north."""
    theta = math.radians(bearing_deg)
    # Forward unit vector on screen (y grows downward): north is up.
    forward = (math.sin(theta), -math.cos(theta))
    right = (math.cos(theta), math.sin(theta))
    cx, cy = center

    def along(dist, side):
        return (
            (cx + scale * (dist * forward[0] + side * right[0])) * SCALE,
            (cy + scale * (dist * forward[1] + side * right[1])) * SCALE,
        )

    return [
        along(28, 0),  # tip
        along(9, 14),  # head base, right
        along(9, 5),  # shaft shoulder, right
        along(-24, 5),  # tail, right
        along(-24, -5),  # tail, left
        along(9, -5),  # shaft shoulder, left
        along(9, -14),  # head base, left
    ]


def make_icon(bearing_deg):
    big = SIZE * SCALE
    image = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    # Rounded badge with a white border.
    pad, radius, border = 6 * SCALE, 28 * SCALE, 3 * SCALE
    draw.rounded_rectangle(
        (pad, pad, big - pad, big - pad),
        radius=radius,
        fill=BADGE_BLUE,
        outline=WHITE,
        width=border,
    )

    # Upright ERP text in the upper third.
    font = ImageFont.truetype(FONT_PATH, 30 * SCALE)
    draw.text((big // 2, 30 * SCALE), "ERP", font=font, fill=WHITE, anchor="mm")

    # Direction arrow below the text, rotated to the bearing.
    draw.polygon(arrow_points(bearing_deg, (64, 84), 1.0), fill=WHITE)

    return image.resize((SIZE, SIZE), Image.LANCZOS)


PLATE_BLUE = (43, 87, 154, 255)  # sign blue of the reference gantry plate
PLATE_W, PLATE_H = 384, 100
PLATE_FONT = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"


def make_sign_plate():
    """Wide sign-plate badge: solid blue rectangle, stretched heavy white ERP."""
    scale = SCALE
    w, h = PLATE_W * scale, PLATE_H * scale
    plate = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(plate)
    draw.rectangle((0, 0, w - 1, h - 1), fill=PLATE_BLUE)

    font = ImageFont.truetype(PLATE_FONT, int(h * 0.84))
    glyphs = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glyphs)
    spacing = int(h * 0.84 * 0.20)
    widths = [gdraw.textlength(ch, font=font) for ch in "ERP"]
    total = int(sum(widths)) + spacing * (len("ERP") - 1)
    cursor = (w - total) // 2
    letter_ends = []
    for ch, width in zip("ERP", widths, strict=True):
        gdraw.text((cursor, h // 2), ch, font=font, fill=WHITE, anchor="lm")
        cursor += width + spacing
        letter_ends.append(cursor - spacing)
    bbox = glyphs.getbbox()
    if bbox:
        # White separator bars centred in each inter-letter gap, capped to the
        # glyph height so they read as sign dividers, not extra strokes.
        bar_w = int(font.size * 0.035)
        bar_top, bar_bottom = bbox[1], bbox[3]
        bar_top = bar_top + (bar_bottom - bar_top) // 10
        bar_bottom = bar_bottom - (bar_bottom - bar_top) // 10
        for gap_x in (letter_ends[0] + spacing // 2, letter_ends[1] + spacing // 2):
            gdraw.rectangle(
                (gap_x - bar_w // 2, bar_top, gap_x + bar_w // 2, bar_bottom),
                fill=WHITE,
            )
        bbox = glyphs.getbbox()
    if bbox:
        # Stretch the wordmark to the reference proportions: ~86% of the plate
        # wide, ~62% tall, centred.
        stretched = glyphs.crop(bbox).resize((int(w * 0.82), int(h * 0.60)), Image.LANCZOS)
        plate.paste(
            stretched,
            ((w - stretched.width) // 2, (h - stretched.height) // 2),
            stretched,
        )
    return plate.resize((PLATE_W, PLATE_H), Image.LANCZOS)


def make_contact_sheet(icons):
    cell, margin = 168, 24
    sheet = Image.new("RGB", (4 * cell + margin, 4 * cell + margin + 40), (242, 242, 242))
    label_font = ImageFont.truetype(FONT_PATH, 22)
    for index, (bearing, compass, icon) in enumerate(icons):
        column, row = index % 4, index // 4
        x = margin // 2 + column * cell
        y = margin // 2 + row * cell
        sheet.paste(icon, (x + (cell - SIZE) // 2, y + (cell - SIZE) // 2 - 12), icon)
        draw = ImageDraw.Draw(sheet)
        caption = f"{LABELS[compass]} {bearing:g}\u00b0"
        draw.text((x + cell // 2, y + cell - 26), caption, font=label_font, fill=(60, 60, 60), anchor="mm")
    return sheet


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out", default=None, help="output directory (default: assets/erp-icons in the repo)")
    args = cli.parse_args(argv)

    out_dir = REPO_ROOT / "assets" / "erp-icons" if args.out is None else Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    icons = []
    manifest = []
    for bearing, compass in DIRECTIONS:
        icon = make_icon(bearing)
        name = f"erp-arrow-{compass}.png"
        icon.save(out_dir / name)
        icons.append((bearing, compass, icon))
        manifest.append(
            {
                "file": f"assets/erp-icons/{name}",
                "compass": LABELS[compass],
                "bearing_degrees": bearing,
                "note": "Arrow points along the charged carriageway travel direction; 0 is north/up-map.",
            }
        )

    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    make_contact_sheet(icons).save(out_dir / "contact-sheet.png")
    make_sign_plate().save(out_dir / "erp-sign-plate.png")
    print(f"Wrote {len(icons)} icons, manifest.json, contact-sheet.png and erp-sign-plate.png to {out_dir}")


if __name__ == "__main__":
    main()
