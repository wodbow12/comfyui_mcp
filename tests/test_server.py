"""MCP protocol level: an in-memory MCP client talks to the server, which talks to mock ComfyUI."""

import asyncio
import base64
import io

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image

from comfyui_mcp.client import ComfyClient
from comfyui_mcp.mapper import load_templates
from comfyui_mcp.server import ComfyMCP, Settings, fetch_choices

from .conftest import WORKFLOWS


@pytest.fixture
async def app(mock_comfy, tmp_path):
    settings = Settings(comfy_url=mock_comfy["url"], workflows_dir=WORKFLOWS, output_dir=tmp_path / "out",
                        progress_interval=0)
    choices = await fetch_choices(load_templates(WORKFLOWS), ComfyClient(settings.comfy_url))
    return ComfyMCP(settings, choices)


def text_of(res):
    return "\n".join(c.text for c in res.content if c.type == "text")


async def test_tools_and_schema(app):
    async with create_connected_server_and_client_session(app.mcp) as s:
        tools = {t.name: t for t in (await s.list_tools()).tools}
        assert set(tools) == {"generate_txt2img_sdxl", "generate_img2img_sdxl", "list_workflows", "list_models",
                              "upload_image", "submit_job", "get_job"}
        schema = tools["generate_txt2img_sdxl"].inputSchema
        assert schema["required"] == ["prompt"]
        assert "ctx" not in schema["properties"]
        assert schema["properties"]["width"]["minimum"] == 512
        assert schema["properties"]["width"]["maximum"] == 2048
        assert schema["properties"]["checkpoint"]["enum"] == [
            "sd_xl_base_1.0.safetensors", "juggernautXL_v9.safetensors", "dreamshaperXL_turbo.safetensors"]
        assert set(tools["generate_img2img_sdxl"].inputSchema["required"]) == {"image", "prompt"}


async def test_generate_returns_thumbnail_and_progress(app):
    progress = []

    async def on_progress(p, total, msg):
        progress.append((p, total, msg))

    async with create_connected_server_and_client_session(app.mcp) as s:
        res = await s.call_tool("generate_txt2img_sdxl",
                                {"prompt": "night sky over a lake", "seed": 123, "steps": 6,
                                 "width": 1024, "height": 768}, progress_callback=on_progress)
    assert not res.isError, text_of(res)
    img = next(c for c in res.content if c.type == "image")
    thumb = Image.open(io.BytesIO(base64.b64decode(img.data)))
    assert max(thumb.size) == 512 and thumb.size == (512, 384)
    txt = text_of(res)
    assert "seed=123" in txt and "1024x768" in txt and "comfyui://outputs/" in txt
    assert any(m == "샘플링 6/6" for *_, m in progress)
    assert progress[-1][2] == "완료"


async def test_schema_validation_rejects_out_of_range(app):
    async with create_connected_server_and_client_session(app.mcp) as s:
        res = await s.call_tool("generate_txt2img_sdxl", {"prompt": "x", "width": 4096})
    assert res.isError and "width" in text_of(res)


async def test_oom_error_is_readable_with_hint(app):
    async with create_connected_server_and_client_session(app.mcp) as s:
        res = await s.call_tool("generate_txt2img_sdxl", {"prompt": "x", "width": 2048, "height": 2048, "steps": 5})
    assert res.isError
    assert "out of memory" in text_of(res) and "힌트" in text_of(res)


async def test_upload_then_img2img(app, tmp_path):
    src = tmp_path / "in.png"
    Image.new("RGB", (640, 480), (200, 80, 40)).save(src)
    async with create_connected_server_and_client_session(app.mcp) as s:
        up = await s.call_tool("upload_image", {"path": str(src)})
        assert text_of(up) == "업로드 완료: in.png"
        res = await s.call_tool("generate_img2img_sdxl", {"image": "in.png", "prompt": "forest", "steps": 4})
    assert not res.isError, text_of(res)
    assert "640x480" in text_of(res)


async def test_submit_and_get_job(app):
    async with create_connected_server_and_client_session(app.mcp) as s:
        sub = await s.call_tool("submit_job", {"workflow": "txt2img_sdxl",
                                               "params": {"prompt": "desert", "steps": 3, "width": 512, "height": 512}})
        pid = text_of(sub).split("prompt_id=")[1].split()[0]
        for _ in range(100):
            res = await s.call_tool("get_job", {"prompt_id": pid})
            if "completed" in text_of(res):
                break
            await asyncio.sleep(0.05)
    assert "status: completed" in text_of(res)
    assert any(c.type == "image" for c in res.content)


async def test_resources(app):
    async with create_connected_server_and_client_session(app.mcp) as s:
        templates = {t.uriTemplate for t in (await s.list_resource_templates()).resourceTemplates}
        assert templates == {"comfyui://workflows/{name}", "comfyui://outputs/{filename}"}
        r = await s.read_resource("comfyui://workflows/txt2img_sdxl")
        assert "name: txt2img_sdxl" in r.contents[0].text


async def test_list_workflows_and_models(app):
    async with create_connected_server_and_client_session(app.mcp) as s:
        wf = text_of(await s.call_tool("list_workflows", {}))
        models = text_of(await s.call_tool("list_models", {"kind": "lora"}))
    assert "generate_txt2img_sdxl" in wf and "prompt (string, 필수)" in wf
    assert models.splitlines() == ["add-detail-xl.safetensors", "pixel-art-xl.safetensors"]
