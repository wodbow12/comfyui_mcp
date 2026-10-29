"""Build docs/screenshots/08_output_gallery.png from the newest generated originals."""

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

src = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.home() / "comfyui-mcp-outputs"
dst = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("docs/screenshots/08_output_gallery.png")
files = sorted(src.glob("mcp_*.png"), key=lambda p: p.stat().st_mtime)[-4:]
tile, pad = 420, 16
canvas = Image.new("RGB", (pad + len(files) * (tile + pad), tile + pad * 2 + 30), "#1b1e28")
d = ImageDraw.Draw(canvas)
try:
    font = ImageFont.truetype("consola.ttf", 15)
except OSError:
    font = ImageFont.load_default()
for i, f in enumerate(files):
    im = Image.open(f)
    w, h = im.size
    im.thumbnail((tile, tile))
    x = pad + i * (tile + pad)
    canvas.paste(im, (x + (tile - im.width) // 2, pad + (tile - im.height) // 2))
    d.text((x, tile + pad + 8), f"{f.name}  {w}x{h}", font=font, fill="#9aa0b4")
canvas.save(dst)
print(dst, [f.name for f in files])
