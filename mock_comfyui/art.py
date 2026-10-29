"""Procedural stand-in for diffusion output: a seeded landscape whose palette follows the prompt."""

from __future__ import annotations

import hashlib
import math
import random

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

PALETTES = {
    # keyword: (sky top, sky bottom, sun, ridge far, ridge near); most specific first
    "cyberpunk": ("#120136", "#ff2e97", "#00f0ff", "#3a0ca3", "#10002b"),
    "sunset": ("#2b1055", "#ff7e5f", "#ffd27f", "#7a3b69", "#2a1636"),
    "night": ("#03060f", "#1b2a4a", "#e8edf7", "#1c2742", "#0a0f1c"),
    "space": ("#000000", "#14112b", "#ffffff", "#221a3d", "#0b0816"),
    "ocean": ("#0b3d91", "#6fc3df", "#fff6d5", "#1f6f8b", "#0b3954"),
    "forest": ("#a8d5ba", "#f1f7e7", "#fffbe0", "#4f7f52", "#1f3d2b"),
    "desert": ("#f6d365", "#fda085", "#fff1c1", "#c9734a", "#7d3c1f"),
    "snow": ("#9fb8d6", "#eef4fb", "#ffffff", "#b8c9de", "#6d86a5"),
}
DEFAULT = ("#355c7d", "#f8b195", "#fff3c4", "#6c5b7b", "#2d2a3e")


def _palette(prompt: str):
    p = prompt.lower()
    aliases = {"dusk": "sunset", "golden hour": "sunset", "star": "night", "moon": "night", "galaxy": "space",
               "sea": "ocean", "beach": "ocean", "lake": "ocean", "tree": "forest", "mountain": "forest",
               "sand": "desert", "winter": "snow", "neon": "cyberpunk", "city": "cyberpunk"}
    for k in PALETTES:
        if k in p:
            return k, PALETTES[k]
    for k, v in aliases.items():
        if k in p:
            return v, PALETTES[v]
    return "default", DEFAULT


def _hex(c: str) -> tuple[int, int, int]:
    c = c.lstrip("#")
    return tuple(int(c[i : i + 2], 16) for i in (0, 2, 4))


def _lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def render_landscape(prompt: str, seed: int, width: int, height: int, steps: int = 25, cfg: float = 7.0) -> Image.Image:
    rng = random.Random(int(hashlib.sha256(f"{prompt}|{seed}".encode()).hexdigest()[:12], 16))
    theme, (top, bottom, sun, far, near) = _palette(prompt)
    top, bottom, sun, far, near = map(_hex, (top, bottom, sun, far, near))

    img = Image.new("RGB", (width, height))
    px = ImageDraw.Draw(img)
    horizon = int(height * rng.uniform(0.55, 0.7))
    for y in range(height):
        px.line([(0, y), (width, y)], fill=_lerp(top, bottom, min(y / horizon, 1.0) ** 1.4))

    if theme in ("night", "space", "cyberpunk"):
        for _ in range(int(width * height / 2500)):
            x, y = rng.randrange(width), rng.randrange(horizon)
            r = rng.choice((1, 1, 1, 2))
            v = rng.randint(150, 255)
            px.ellipse([x, y, x + r, y + r], fill=(v, v, v))

    # sun / moon with glow
    sx, sy = int(width * rng.uniform(0.2, 0.8)), int(horizon * rng.uniform(0.35, 0.8))
    sr = int(min(width, height) * rng.uniform(0.07, 0.12))
    glow = Image.new("L", img.size, 0)
    ImageDraw.Draw(glow).ellipse([sx - sr * 3, sy - sr * 3, sx + sr * 3, sy + sr * 3], fill=120)
    glow = glow.filter(ImageFilter.GaussianBlur(sr * 1.2))
    img = Image.composite(Image.new("RGB", img.size, sun), img, glow)
    px = ImageDraw.Draw(img)
    px.ellipse([sx - sr, sy - sr, sx + sr, sy + sr], fill=sun)

    # mountain ridges: sum of seeded sines, far → near
    layers = 4
    for i in range(layers):
        t = i / (layers - 1)
        color = _lerp(_lerp(far, bottom, 0.35), near, t)
        base = horizon + int((height - horizon) * (t * 0.55 - 0.15))
        amp = height * (0.12 - t * 0.05)
        waves = [(rng.uniform(0.5, 4.5), rng.uniform(0, math.tau), rng.uniform(0.3, 1.0)) for _ in range(4)]
        pts = [(0, height)]
        for x in range(0, width + 8, 8):
            y = base - amp * sum(a * math.sin(f * x / width * math.tau + ph) for f, ph, a in waves) / 2.2
            pts.append((x, int(y)))
        pts.append((width, height))
        px.polygon(pts, fill=color)

    if theme == "ocean":
        water_top = int(height * 0.78)
        for y in range(water_top, height):
            k = (y - water_top) / (height - water_top)
            px.line([(0, y), (width, y)], fill=_lerp(_hex("#1b6ca8"), _hex("#062c43"), k))
        for _ in range(60):
            y = rng.randint(water_top, height)
            w = rng.randint(20, 120)
            x = sx + rng.randint(-w, w)
            px.line([(x - w // 2, y), (x + w // 2, y)], fill=_lerp(sun, _hex("#1b6ca8"), 0.4), width=2)

    # cfg ~ contrast, steps ~ smoothness (just so params visibly matter)
    img = ImageOps.autocontrast(img, cutoff=max(0, min(4, cfg - 5)))
    if steps < 10:
        img = img.filter(ImageFilter.GaussianBlur(radius=(10 - steps) * 0.6))
    grain = Image.effect_noise(img.size, 18).convert("RGB")
    img = Image.blend(img, grain, 0.04)
    return img


def render_img2img(source: Image.Image, prompt: str, seed: int, denoise: float, steps: int, cfg: float) -> Image.Image:
    src = source.convert("RGB")
    w, h = src.size
    w, h = max(64, w - w % 8), max(64, h - h % 8)
    src = src.resize((w, h))
    styled = render_landscape(prompt, seed, w, h, steps, cfg)
    posterized = ImageOps.posterize(src, 4).filter(ImageFilter.SMOOTH_MORE)
    tinted = Image.blend(posterized, styled, 0.35)
    return Image.blend(src, tinted, max(0.05, min(1.0, denoise)))


def badge(img: Image.Image, text: str) -> Image.Image:
    d = ImageDraw.Draw(img, "RGBA")
    try:
        font = ImageFont.truetype("arial.ttf", max(12, img.width // 64))
    except OSError:
        font = ImageFont.load_default()
    x0, y0, x1, y1 = d.textbbox((0, 0), text, font=font)
    pad = 8
    d.rounded_rectangle([12, img.height - (y1 - y0) - pad * 2 - 12, 12 + (x1 - x0) + pad * 2, img.height - 12],
                        radius=6, fill=(0, 0, 0, 140))
    d.text((12 + pad, img.height - (y1 - y0) - pad - 12 - y0), text, font=font, fill=(255, 255, 255, 230))
    return img
