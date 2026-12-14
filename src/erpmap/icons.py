"""Generate the ERP icon set: 16 directional badges plus sign-plate variants.

The directional badges are blue-and-white rounded badges with upright "ERP"
text and a white arrow pointing along one of 16 compass bearings (22.5
degrees apart, 0 = north/upstream). The sign-plate variants reproduce the
gantry sign-plate look - a blue plate with upright white "ERP" and white
bars between the letters, no arrow - at three natural sizes: the wide
384x100 reference plate and the smaller directionless 96x36 / 64x24
candidates for dense gantry clusters.

    generate-erp-icons

Writes assets/erp-icons/: the 16 erp-arrow-<compass>.png badges, the
sign-plate PNGs, manifest.json and a contact-sheet.png preview.
Deterministic; no network access.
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

# Directionless plate variants: the same sign-plate look without the arrow,
# at smaller natural sizes so one plate per gantry does not clog dense areas
# at regional zoom. Screen size is zoom-independent, so the ground footprint
# is what changes: near Singapore the 384x100 reference plate spans ~460 m at
# zoom 17 (~920 m at zoom 16); 96x36 spans ~115 m and 64x24 ~76 m at zoom 17.
SMALL_PLATE_W, SMALL_PLATE_H = 96, 36
MINI_PLATE_W, MINI_PLATE_H = 64, 24

# Every sign-plate variant generate-erp-icons writes: (file, width, height,
# manifest note). The wide reference keeps its historical file name; the two
# small variants are the directionless candidates under design review.
PLATE_VARIANTS = (
    (
        "erp-sign-plate.png",
        PLATE_W,
        PLATE_H,
        "Wide reference sign plate (384x100): the original gantry-plate look; "
        "spans ~460 m of ground at zoom 17, so dense clusters clog (design test).",
    ),
    (
        "erp-plate-96x36.png",
        SMALL_PLATE_W,
        SMALL_PLATE_H,
        "Small directionless sign plate (96x36): no arrow; candidate for dense "
        "gantry clusters (see docs/directional-gantries.md, representation options).",
    ),
    (
        "erp-plate-64x24.png",
        MINI_PLATE_W,
        MINI_PLATE_H,
        "Smallest directionless sign plate (64x24): no arrow; candidate for "
        "dense gantry clusters (see docs/directional-gantries.md, representation options).",
    ),
)


def make_plate(width, height):
    """Sign-plate badge at the given natural size.

    Solid blue rectangle with stretched heavy white "ERP" and white separator
    bars centred in the inter-letter gaps. No arrow: the plate marks the
    gantry location, not the travel direction.
    """
    scale = SCALE
    w, h = width * scale, height * scale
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
    for ch, glyph_w in zip("ERP", widths, strict=True):
        gdraw.text((cursor, h // 2), ch, font=font, fill=WHITE, anchor="lm")
        cursor += glyph_w + spacing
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
    return plate.resize((width, height), Image.LANCZOS)


def make_sign_plate():
    """The wide 384x100 reference plate (historical entry point)."""
    return make_plate(PLATE_W, PLATE_H)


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

    for name, width, height, note in PLATE_VARIANTS:
        make_plate(width, height).save(out_dir / name)
        manifest.append(
            {
                "file": f"assets/erp-icons/{name}",
                "width_px": width,
                "height_px": height,
                "note": note,
            }
        )

    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    make_contact_sheet(icons).save(out_dir / "contact-sheet.png")
    print(
        f"Wrote {len(icons)} arrow icons, {len(PLATE_VARIANTS)} sign-plate variants, "
        f"manifest.json and contact-sheet.png to {out_dir}"
    )


if __name__ == "__main__":
    main()
