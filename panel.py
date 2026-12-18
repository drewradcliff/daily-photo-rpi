"""Prepare the actual seven-colour frame before powering the display."""

import sys
from pathlib import Path

from PIL import Image, ImageOps

PORTRAIT = (480, 800)
PALETTE = Image.new("P", (1, 1))
# Indices 0..6 match epd7in3f.getbuffer.
PALETTE.putpalette((0, 0, 0, 255, 255, 255, 0, 255, 0, 0, 0, 255,
                    255, 0, 0, 255, 255, 0, 255, 128, 0))


def render(source, rotation, formats=("JPEG", "PNG"), max_edge=None):
    with Image.open(source, formats=formats) as photo:
        if photo.width * photo.height > 32_000_000 or (max_edge and max(photo.size) > max_edge):
            raise ValueError("photo too large")
        # Let libjpeg downsample during decode on the Zero.
        photo.draft("RGB", (800, 800))
        photo = ImageOps.exif_transpose(photo)
        if photo.has_transparency_data:
            rgba = photo.convert("RGBA")
            photo = Image.new("RGB", rgba.size, "white")
            photo.paste(rgba, mask=rgba.getchannel("A"))
        portrait = ImageOps.pad(photo.convert("RGB"), PORTRAIT,
                                method=Image.Resampling.LANCZOS, color="white")
    turn = Image.Transpose.ROTATE_270 if rotation == "cw" else Image.Transpose.ROTATE_90
    return portrait.transpose(turn).quantize(palette=PALETTE, dither=Image.Dither.FLOYDSTEINBERG)


def display(frame):
    # Importing epdconfig itself opens GPIO. Never import it for preview or a no-op.
    driver = Path(__file__).resolve().parent / "lib/e-Paper/RaspberryPi_JetsonNano/python/lib"
    sys.path.insert(0, str(driver))
    try:
        from waveshare_epd import epd7in3f
    finally:
        sys.path.pop(0)

    epd = epd7in3f.EPD()
    buffer = epd.getbuffer(frame)
    try:
        if epd.init() != 0:
            raise RuntimeError("panel init failed")
        try:
            epd.display(buffer)
        finally:
            epd.sleep()
    except BaseException:
        # sleep normally calls module_exit. Also cut power on init/sleep errors.
        epd7in3f.epdconfig.module_exit()
        raise
