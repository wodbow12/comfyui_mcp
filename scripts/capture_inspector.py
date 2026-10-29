"""Capture MCP Inspector screenshots for the portfolio.

Prereqs (separate terminals):
    python -m mock_comfyui.server --port 8188
    DANGEROUSLY_OMIT_AUTH=true MCP_AUTO_OPEN_ENABLED=false \
      npx @modelcontextprotocol/inspector -e COMFY_URL=http://127.0.0.1:8188 python -m comfyui_mcp.server

    python scripts/capture_inspector.py --out docs/screenshots
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from playwright.async_api import Page, async_playwright

URL = "http://localhost:6274/"


async def connect(page: Page) -> None:
    await page.goto(URL)
    await page.wait_for_timeout(1500)
    banner_close = page.locator("button").first  # deprecation banner "x"
    if await banner_close.is_visible():
        await banner_close.click()
    await page.get_by_role("button", name="Connect").click()
    await page.get_by_text("Connected", exact=True).wait_for(timeout=30000)
    await page.get_by_role("button", name="Clear").last.click()  # stderr log noise in notifications


async def open_tool(page: Page, title: str) -> None:
    await page.get_by_role("tab", name="Tools").click()
    if not await page.get_by_text(title).is_visible():
        await page.get_by_role("button", name="List Tools").click()
    await page.get_by_text(title).click()
    await page.wait_for_timeout(600)


async def run_tool(page: Page, fields: dict[str, str], wait_text: str, timeout: int = 60000) -> None:
    for name, value in fields.items():
        el = page.locator(f"#{name}")
        await el.fill(value)
    await page.get_by_role("button", name="Run Tool").click()
    await page.get_by_text(wait_text).first.wait_for(timeout=timeout)
    await page.wait_for_timeout(800)


async def scroll_to_result(page: Page) -> None:
    # put the result block at the top of the (internally scrolling) tool panel
    await page.get_by_text("Tool Result:").first.evaluate("e => e.scrollIntoView({block: 'start'})")
    await page.wait_for_timeout(300)


async def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(viewport={"width": 1600, "height": 1300}, device_scale_factor=1.5)
        await connect(page)

        # 1. tools/list: YAML params -> JSON Schema -> generated form
        await open_tool(page, "Generate · txt2img_sdxl")
        await page.screenshot(path=out / "01_inspector_tools_schema.png")

        # 2. checkpoint enum filled from /object_info
        await page.locator("#checkpoint").click()
        await page.wait_for_timeout(400)
        await page.screenshot(path=out / "02_checkpoint_enum_from_object_info.png")
        await page.keyboard.press("Escape")

        # 3. successful generation: thumbnail + original path + progress notifications
        await run_tool(page, {"prompt": "sunset over snowy mountains, golden hour", "seed": "20261029",
                              "steps": "20"}, "원본:")
        await scroll_to_result(page)
        await page.screenshot(path=out / "03_generate_result_thumbnail.png")

        # 5. readable failure with retry hint (isError=true)
        await run_tool(page, {"prompt": "neon cyberpunk city at night", "width": "2048", "height": "2048",
                              "seed": "-1"}, "힌트:")
        await scroll_to_result(page)
        await page.screenshot(path=out / "05_oom_error_with_hint.png")

        # 6. resource template: workflow YAML
        await page.get_by_role("tab", name="Resources").click()
        await page.get_by_role("button", name="List Templates").click()
        await page.get_by_text("workflow_yaml").first.click()
        await page.wait_for_timeout(400)
        await page.locator("button:has-text('Enter name')").click()
        await page.keyboard.type("txt2img_sdxl")
        await page.keyboard.press("Escape")
        await page.get_by_role("button", name="Read Resource").click()
        await page.get_by_text("application/yaml").first.wait_for(timeout=10000)
        await page.screenshot(path=out / "06_resource_workflow_yaml.png")

        await browser.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("docs/screenshots"))
    asyncio.run(main(ap.parse_args().out))
