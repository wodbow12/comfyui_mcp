"""Render an ANSI-colored log (demo session, pytest output) as a terminal-style PNG.

    python scripts/render_terminal.py docs/demo_session.log docs/screenshots/04_stdio_demo_progress_retry.png \
        --title "python scripts/demo_client.py"
"""

from __future__ import annotations

import argparse
import asyncio
import html
import re
from pathlib import Path

from playwright.async_api import async_playwright

COLORS = {"31": "#ff6b6b", "32": "#5af78e", "33": "#f3f99d", "35": "#ff6ac1", "36": "#57c7ff"}
SGR = re.compile(r"\x1b\[([0-9;]*)m")


def ansi_to_html(text: str) -> str:
    out, open_spans = [], 0
    pos = 0
    for m in SGR.finditer(text):
        out.append(html.escape(text[pos : m.start()]))
        pos = m.end()
        for code in (m.group(1) or "0").split(";"):
            if code in ("0", ""):
                out.append("</span>" * open_spans)
                open_spans = 0
            elif code == "1":
                out.append('<span style="font-weight:700;color:#fff">')
                open_spans += 1
            elif code == "2":
                out.append('<span style="opacity:.55">')
                open_spans += 1
            elif code in COLORS:
                out.append(f'<span style="color:{COLORS[code]}">')
                open_spans += 1
    out.append(html.escape(text[pos:]))
    out.append("</span>" * open_spans)
    return "".join(out)


PAGE = """<!doctype html><meta charset="utf-8"><style>
body{{margin:0;background:#1b1e28;padding:28px;font-family:'Cascadia Mono','D2Coding','Consolas',monospace}}
.win{{background:#282a36;border-radius:10px;box-shadow:0 12px 40px rgba(0,0,0,.45);overflow:hidden;width:{width}px}}
.bar{{background:#21222c;padding:10px 14px;display:flex;align-items:center;gap:8px;color:#9aa0b4;font-size:13px}}
.dot{{width:12px;height:12px;border-radius:50%}}
pre{{margin:0;padding:18px 20px;color:#e6e6e6;font-size:14px;line-height:1.5;white-space:pre-wrap;word-break:break-all;
font-family:inherit}}
</style><div class="win"><div class="bar"><span class="dot" style="background:#ff5f56"></span>
<span class="dot" style="background:#ffbd2e"></span><span class="dot" style="background:#27c93f"></span>
<span style="margin-left:10px">{title}</span></div><pre>{body}</pre></div>"""


async def render(src: Path, dst: Path, title: str, width: int) -> None:
    body = ansi_to_html(src.read_text(encoding="utf-8").rstrip())
    async with async_playwright() as p:
        b = await p.chromium.launch()
        page = await b.new_page(viewport={"width": width + 56, "height": 400}, device_scale_factor=1.5)
        await page.set_content(PAGE.format(width=width, title=html.escape(title), body=body))
        await page.locator(".win").screenshot(path=dst)
        await b.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("src", type=Path)
    ap.add_argument("dst", type=Path)
    ap.add_argument("--title", default="terminal")
    ap.add_argument("--width", type=int, default=1180)
    a = ap.parse_args()
    asyncio.run(render(a.src, a.dst, a.title, a.width))
