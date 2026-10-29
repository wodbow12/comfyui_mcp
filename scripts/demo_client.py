"""End-to-end demo over the real stdio transport.

Spawns ``python -m comfyui_mcp.server`` as a subprocess (exactly how Claude Desktop /
Claude Code launch it), then walks through the agent-style flow:
list_workflows -> generate (progress) -> OOM failure -> retry with smaller size -> resources.

    python scripts/demo_client.py [--log demo.log]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import os
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
C = {"dim": "\033[2m", "b": "\033[1m", "g": "\033[32m", "r": "\033[31m", "c": "\033[36m", "y": "\033[33m",
     "m": "\033[35m", "0": "\033[0m"}


class Out:
    def __init__(self, log_path: Path | None):
        self.f = log_path.open("w", encoding="utf-8") if log_path else None

    def __call__(self, s: str = "", end: str = "\n") -> None:
        sys.stdout.write(s + end)
        sys.stdout.flush()
        if self.f and end == "\n":
            self.f.write(s + "\n")
            self.f.flush()


def short(text: str, n: int = 200) -> str:
    return text if len(text) <= n else text[:n] + "…"


async def main(log_path: Path | None) -> None:
    out = Out(log_path)
    env = {**os.environ, "COMFY_URL": os.environ.get("COMFY_URL", "http://127.0.0.1:8188"),
           "PYTHONIOENCODING": "utf-8"}
    params = StdioServerParameters(command=sys.executable, args=["-m", "comfyui_mcp.server"], env=env, cwd=str(ROOT))

    out(f"{C['b']}$ python -m comfyui_mcp.server{C['0']}  {C['dim']}(stdio, COMFY_URL={env['COMFY_URL']}){C['0']}")
    async with stdio_client(params, errlog=open(os.devnull, "w")) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            out(f"{C['g']}✓ initialize{C['0']}  server={init.serverInfo.name} "
                f"protocol={init.protocolVersion}")

            tools = (await s.list_tools()).tools
            out(f"{C['g']}✓ tools/list{C['0']}  {len(tools)} tools")
            for t in tools:
                props = list(t.inputSchema.get("properties", {}))
                out(f"   {C['c']}{t.name:<24}{C['0']} {C['dim']}{', '.join(props) or '-'}{C['0']}")

            gen = next(t for t in tools if t.name == "generate_txt2img_sdxl")
            ck = gen.inputSchema["properties"]["checkpoint"]
            out(f"   {C['dim']}checkpoint.enum ← /object_info: {ck.get('enum')}{C['0']}")

            async def call(name: str, args: dict, label: str):
                out(f"\n{C['b']}▶ tools/call {name}{C['0']} {C['dim']}{args}{C['0']}  {C['y']}# {label}{C['0']}")
                t0 = time.perf_counter()
                async def progress(p: float, total: float | None, msg: str | None):
                    pct = p / total * 100 if total else 0
                    bar = "█" * int(pct / 5) + "░" * (20 - int(pct / 5))
                    line = f"   {C['m']}progress{C['0']} [{bar}] {pct:5.1f}%  {msg}"
                    sys.stdout.write("\r" + line + " " * 10)
                    sys.stdout.flush()
                    if out.f:  # the server already throttles to <=2 notifications/s
                        out.f.write(line + "\n")

                res = await s.call_tool(name, args, progress_callback=progress)
                sys.stdout.write("\n")
                dt = time.perf_counter() - t0
                tag = f"{C['r']}isError=true{C['0']}" if res.isError else f"{C['g']}ok{C['0']}"
                out(f"   ← {tag} ({dt:.1f}s)")
                for c in res.content:
                    if c.type == "text":
                        for ln in c.text.splitlines():
                            out(f"   {C['r'] if res.isError else ''}│ {ln}{C['0']}")
                    elif c.type == "image":
                        kb = len(base64.b64decode(c.data)) // 1024
                        out(f"   │ {C['c']}[{c.mimeType} thumbnail {kb}KB]{C['0']}")
                return res

            wf = await s.call_tool("list_workflows", {})
            out(f"\n{C['b']}▶ tools/call list_workflows{C['0']}")
            for ln in wf.content[0].text.splitlines()[:6]:
                out(f"   │ {ln}")
            out("   │ …")

            await call("generate_txt2img_sdxl",
                       {"prompt": "sunset over snowy mountains, golden hour", "seed": 20261029, "steps": 20},
                       "기본 생성")
            await call("generate_txt2img_sdxl",
                       {"prompt": "neon cyberpunk city at night", "width": 2048, "height": 2048, "steps": 20},
                       "의도적 실패: VRAM 초과")
            await call("generate_txt2img_sdxl",
                       {"prompt": "neon cyberpunk city at night", "width": 1024, "height": 1024, "steps": 20,
                        "seed": 77},
                       "힌트대로 해상도 낮춰 재시도")
            await call("generate_txt2img_sdxl",
                       {"prompt": "x", "checkpoint": "sd15_unknown.safetensors"}, "스키마 enum 위반 → 호출 전 차단")

            tmpl = (await s.list_resource_templates()).resourceTemplates
            out(f"\n{C['g']}✓ resources/templates/list{C['0']}  " + ", ".join(t.uriTemplate for t in tmpl))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", type=Path)
    a = ap.parse_args()
    if sys.platform == "win32":
        os.system("")  # enable ANSI escapes in the Windows console
    asyncio.run(main(a.log))
