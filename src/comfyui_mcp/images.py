"""Thumbnails: the model judges a <=512px preview; the original stays on disk (design doc §3).

Diffusion output is photographic noise, so a 512px PNG still weighs ~170KB. JPEG q85 keeps
the preview visually equivalent for the model at roughly a quarter of the size.
"""

from __future__ import annotations

import io

from PIL import Image

THUMB_MIME = "image/jpeg"


def thumbnail(png: bytes, max_side: int = 512, quality: int = 85) -> bytes:
    im = Image.open(io.BytesIO(png))
    im.thumbnail((max_side, max_side))
    if im.mode != "RGB":
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im.convert("RGBA"), mask=im.convert("RGBA").getchannel("A"))
        im = bg
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def image_size(png: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(png)) as im:
        return im.size
