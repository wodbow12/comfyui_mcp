"""ComfyUI MCP server (design doc §6).

Tools are generated from ``workflows/*.yaml`` at start-up: each template becomes a
``generate_<name>`` tool whose JSON Schema comes from the YAML ``params`` block.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import inspect
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import Field

from .client import ComfyAPIError, ComfyClient
from .images import THUMB_MIME, image_size, thumbnail
from .mapper import TemplateError, WorkflowTemplate, load_templates
from .runner import ComfyRunner, JobResult

log = logging.getLogger("comfyui-mcp")

PY_TYPES: dict[str, type] = {"string": str, "integer": int, "number": float, "boolean": bool}

INSTRUCTIONS = (
    "ComfyUI 이미지 생성 서버. 먼저 list_workflows로 사용 가능한 워크플로와 파라미터를 확인한 뒤 "
    "generate_<workflow> tool을 호출하세요. 결과는 긴 변 512px 썸네일이며 원본 경로가 함께 옵니다. "
    "실패 시 오류 메시지의 힌트를 보고 파라미터를 바꿔 재시도하세요. "
    "여러 장을 한꺼번에 만들 때는 submit_job / get_job을 사용하세요."
)

ERROR_HINTS = [
    ("out of memory", "VRAM이 부족합니다. width/height를 1024 이하로 낮추거나 steps를 줄여 다시 시도하세요."),
    ("value not in list", "설치되지 않은 모델/값입니다. list_models로 실제 파일명을 확인하세요."),
    ("연결할 수 없습니다", "ComfyUI가 실행 중인지, COMFY_URL이 올바른지 확인하세요."),
    ("연결 실패", "ComfyUI가 실행 중인지, COMFY_URL이 올바른지 확인하세요."),
]


@dataclass
class Settings:
    comfy_url: str = "http://127.0.0.1:8188"
    workflows_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parents[2] / "workflows")
    output_dir: Path = field(default_factory=lambda: Path.home() / "comfyui-mcp-outputs")
    timeout: float = 600
    thumb_side: int = 512
    progress_interval: float = 0.5

    @classmethod
    def from_env(cls) -> "Settings":
        s = cls()
        s.comfy_url = os.environ.get("COMFY_URL", s.comfy_url)
        if v := os.environ.get("COMFYUI_MCP_WORKFLOWS"):
            s.workflows_dir = Path(v)
        if v := os.environ.get("COMFYUI_MCP_OUTPUT_DIR"):
            s.output_dir = Path(v)
        if v := os.environ.get("COMFYUI_MCP_TIMEOUT"):
            s.timeout = float(v)
        return s


def _error(text: str) -> CallToolResult:
    """Readable failure the model can act on (isError=True instead of raising)."""
    hints = [h for key, h in ERROR_HINTS if key in text.lower()]
    if hints:
        text += "\n힌트: " + hints[0]
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)


async def fetch_choices(
    templates: dict[str, WorkflowTemplate], client: ComfyClient
) -> dict[str, dict[str, list[str]]]:
    """Resolve ``choices_from`` against /object_info so installed models become JSON Schema enums."""
    out: dict[str, dict[str, list[str]]] = {}
    for t in templates.values():
        for name, p in t.params.items():
            src = p.get("choices_from")
            if not src:
                continue
            try:
                values = await client.input_choices(src["node_class"], src["input"])
            except httpx.HTTPError as e:
                log.warning("choices_from %s.%s 조회 실패 (%r) — enum 없이 진행", t.name, name, e)
                continue
            if values:
                out.setdefault(t.name, {})[name] = values
    return out


class ComfyMCP:
    """Holds runtime state and builds the FastMCP instance."""

    def __init__(self, settings: Settings, choices: dict[str, dict[str, list[str]]] | None = None):
        self.settings = settings
        self.templates = load_templates(settings.workflows_dir)
        self.choices = choices or {}
        self.client = ComfyClient(settings.comfy_url)
        self.runner = ComfyRunner(self.client)
        self.jobs: dict[str, str] = {}  # prompt_id -> template name (submit_job)
        self.mcp = FastMCP("comfyui", instructions=INSTRUCTIONS)
        self._register()

    # --- shared helpers --------------------------------------------------
    def tool_name(self, t: WorkflowTemplate) -> str:
        return f"generate_{t.name}"

    async def _deliver(self, result: JobResult, extra: dict[str, Any]) -> list[TextContent | ImageContent]:
        """Save originals to disk, return thumbnails + paths."""
        self.settings.output_dir.mkdir(parents=True, exist_ok=True)
        out: list[TextContent | ImageContent] = []
        for img in result.images:
            png = await self.client.view(img)
            path = self.settings.output_dir / img["filename"]
            path.write_bytes(png)
            thumb = thumbnail(png, self.settings.thumb_side)
            w, h = image_size(png)
            out.append(ImageContent(type="image", mimeType=THUMB_MIME, data=base64.b64encode(thumb).decode()))
            meta = ", ".join(f"{k}={v}" for k, v in extra.items())
            out.append(
                TextContent(
                    type="text",
                    text=(
                        f"원본: {path} ({w}x{h}, {len(png) // 1024}KB → 썸네일 {len(thumb) // 1024}KB)\n"
                        f"resource: comfyui://outputs/{img['filename']}\n"
                        f"prompt_id={result.prompt_id}" + (f", {meta}" if meta else "")
                    ),
                )
            )
        return out

    def _throttled(self, ctx: Context):
        last_sent = 0.0

        async def on_progress(value: float, total: float, message: str) -> None:
            nonlocal last_sent
            now = time.monotonic()
            # sampler steps can fire dozens of times a second
            if now - last_sent < self.settings.progress_interval and value < total:
                return
            last_sent = now
            await ctx.report_progress(progress=value, total=total, message=message)
            log.info("progress %s/%s %s", value, total, message)

        return on_progress

    async def generate(self, t: WorkflowTemplate, args: dict[str, Any], ctx: Context):
        try:
            graph = t.render(args)
        except TemplateError as e:
            return _error(f"파라미터 오류: {e}")
        applied = t.applied_values(graph)
        await ctx.info(f"{t.name} 실행: {applied}")

        result = await self.runner.run(
            graph,
            t.output_node_ids(),
            t.node_titles(),
            on_progress=self._throttled(ctx),
            timeout=self.settings.timeout,
        )
        if result.error:
            return _error(f"생성 실패: {result.error}")
        if not result.images:
            return _error("출력 노드에서 이미지를 받지 못했습니다. YAML의 outputs 매핑을 확인하세요.")
        extra = {k: applied[k] for k in ("seed", "width", "height", "steps") if k in applied}
        return CallToolResult(content=await self._deliver(result, extra))

    # --- registration ----------------------------------------------------
    def _make_generate_fn(self, t: WorkflowTemplate):
        """Build a coroutine with a real typed signature so FastMCP derives the JSON Schema
        (and validates arguments) from the YAML spec instead of an empty ``**kwargs``."""
        choices = self.choices.get(t.name, {})

        async def generate(ctx: Context, **kwargs: Any):
            return await self.generate(t, kwargs, ctx)

        params = [inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context)]
        annotations: dict[str, Any] = {"ctx": Context, "return": CallToolResult}
        for name, p in t.params.items():
            typ: Any = PY_TYPES[p["type"]]
            default = p.get("default", inspect.Parameter.empty)
            if choices.get(name):
                typ = Literal[tuple(choices[name])]
                if default not in choices[name]:
                    default = choices[name][0]
            if p.get("required"):
                default = inspect.Parameter.empty
            elif default is inspect.Parameter.empty:
                typ, default = typ | None, None
            ann = Annotated[typ, Field(description=p.get("description"), ge=p.get("min"), le=p.get("max"))]
            params.append(inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=ann))
            annotations[name] = ann

        generate.__signature__ = inspect.Signature(params, return_annotation=CallToolResult)
        generate.__annotations__ = annotations
        generate.__name__ = self.tool_name(t)
        return generate

    def _register(self) -> None:
        mcp = self.mcp

        for t in self.templates.values():
            mcp.add_tool(
                self._make_generate_fn(t),
                name=self.tool_name(t),
                title=f"Generate · {t.name}",
                description=(
                    f"{t.description}\n"
                    f"워크플로 템플릿 '{t.name}'로 이미지를 생성합니다. 완료까지 대기하며(보통 20~60초) "
                    "진행률 알림을 보냅니다. seed=-1이면 매번 다른 결과, 같은 seed면 재현됩니다."
                ),
                annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False),
                structured_output=False,
            )

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        async def list_workflows() -> str:
            """사용 가능한 ComfyUI 워크플로 템플릿과 각 파라미터(기본값·범위)를 나열합니다."""
            lines = []
            for t in self.templates.values():
                lines.append(f"- {t.name} → tool `{self.tool_name(t)}`: {t.description}")
                for k, v in t.params.items():
                    bits = [v["type"]]
                    if v.get("required"):
                        bits.append("필수")
                    if "default" in v:
                        bits.append(f"기본 {v['default']}")
                    if "min" in v or "max" in v:
                        bits.append(f"범위 {v.get('min', '')}~{v.get('max', '')}")
                    if c := self.choices.get(t.name, {}).get(k):
                        bits.append(f"선택지 {len(c)}개")
                    lines.append(f"    · {k} ({', '.join(bits)}) {v.get('description', '')}".rstrip())
            return "\n".join(lines) or "등록된 워크플로가 없습니다"

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        async def list_models(kind: Literal["checkpoint", "lora", "vae", "controlnet"] = "checkpoint") -> str:
            """ComfyUI에 설치된 모델 파일 목록을 조회합니다 (/object_info)."""
            try:
                names = await self.client.list_models(kind)
            except (httpx.HTTPError, ComfyAPIError) as e:
                return f"모델 목록 조회 실패: {e!r}"
            return "\n".join(names) or f"{kind} 모델이 없습니다"

        @mcp.tool()
        async def upload_image(
            path: Annotated[str | None, Field(description="로컬 이미지 파일 경로")] = None,
            data_base64: Annotated[str | None, Field(description="base64 인코딩된 이미지 (path 대신)")] = None,
            filename: Annotated[str, Field(description="data_base64 사용 시 저장할 파일명")] = "upload.png",
        ) -> CallToolResult:
            """이미지를 ComfyUI input 폴더에 업로드하고, img2img의 image 파라미터에 넣을 파일명을 돌려줍니다."""
            try:
                if path:
                    p = Path(path).expanduser()
                    if not p.is_file():
                        return _error(f"파일이 없습니다: {p}")
                    name = await self.client.upload_file(p)
                elif data_base64:
                    name = await self.client.upload(Path(filename).name, base64.b64decode(data_base64, validate=True))
                else:
                    return _error("path 또는 data_base64 중 하나가 필요합니다")
            except (httpx.HTTPError, ComfyAPIError, binascii.Error) as e:
                return _error(f"업로드 실패: {e!r}")
            return CallToolResult(content=[TextContent(type="text", text=f"업로드 완료: {name}")])

        @mcp.tool()
        async def submit_job(
            workflow: Annotated[str, Field(description="list_workflows의 템플릿 이름")],
            params: Annotated[dict[str, Any], Field(description="템플릿 파라미터 (generate_* 와 동일)")] = {},  # noqa: B006
        ) -> CallToolResult:
            """작업을 큐에 넣고 즉시 prompt_id를 반환합니다 (배치·장시간 작업용). 결과는 get_job으로 확인."""
            t = self.templates.get(workflow)
            if t is None:
                return _error(f"알 수 없는 워크플로 '{workflow}'. 사용 가능: {list(self.templates)}")
            try:
                graph = t.render(params)
            except TemplateError as e:
                return _error(f"파라미터 오류: {e}")
            prompt_id, err = await self.runner.queue(graph)
            if err:
                return _error(f"큐잉 실패: {err}")
            self.jobs[prompt_id] = t.name
            seed = t.applied_values(graph).get("seed")
            return CallToolResult(
                content=[TextContent(type="text", text=f"queued prompt_id={prompt_id}" + (f" seed={seed}" if seed is not None else ""))]
            )

        @mcp.tool()
        async def get_job(prompt_id: str) -> CallToolResult:
            """submit_job(또는 타임아웃된 generate_*)의 상태를 조회합니다. 완료되면 썸네일과 원본 경로를 돌려줍니다."""
            try:
                entry = await self.client.history(prompt_id)
                if entry is None:
                    q = await self.client.queue_status()
                    running = [j[1] for j in q.get("queue_running", [])]
                    pending = [j[1] for j in q.get("queue_pending", [])]
                    if prompt_id in running:
                        state = "running (실행 중)"
                    elif prompt_id in pending:
                        state = f"pending (대기 {pending.index(prompt_id) + 1}번째)"
                    else:
                        return _error(f"prompt_id '{prompt_id}' 를 찾을 수 없습니다")
                    return CallToolResult(content=[TextContent(type="text", text=f"status: {state}")])
            except httpx.HTTPError as e:
                return _error(f"조회 실패: {e!r}")

            result = JobResult(prompt_id)
            t = self.templates.get(self.jobs.get(prompt_id, ""))
            outputs = t.output_node_ids() if t else list(entry.get("outputs", {}))
            await self.runner._collect_from_history(result, outputs)
            if result.error:
                return _error(f"작업 실패: {result.error}")
            return CallToolResult(
                content=[TextContent(type="text", text="status: completed")] + await self._deliver(result, {})
            )

        @mcp.resource("comfyui://workflows/{name}", mime_type="application/yaml")
        async def workflow_yaml(name: str) -> str:
            """워크플로 템플릿의 YAML 매핑 설정 원문."""
            t = self.templates.get(name)
            if t is None:
                raise ValueError(f"unknown workflow '{name}'")
            return t.path.read_text(encoding="utf-8")

        @mcp.resource("comfyui://outputs/{filename}", mime_type="image/png")
        async def output_image(filename: str) -> bytes:
            """생성 결과 원본 PNG."""
            root = self.settings.output_dir.resolve()
            p = (root / filename).resolve()
            if p.parent != root or not p.is_file():
                raise ValueError(f"no such output '{filename}'")
            return p.read_bytes()


def _setup_logging(settings: Settings) -> None:
    # stdout is the JSON-RPC channel under stdio: logs go to stderr + file only.
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stderr),
            logging.FileHandler(settings.output_dir / "comfyui-mcp.log", encoding="utf-8"),
        ],
    )


def _run_stdio_protected(mcp: FastMCP) -> None:
    """Keep the real stdout for JSON-RPC only; any stray print() from a dependency
    is redirected to stderr instead of corrupting the protocol stream."""
    from io import TextIOWrapper

    import anyio
    from mcp.server.stdio import stdio_server

    protocol_out = TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
    sys.stdout = sys.stderr

    async def serve() -> None:
        async with stdio_server(stdout=anyio.wrap_file(protocol_out)) as (read, write):
            server = mcp._mcp_server
            await server.run(read, write, server.create_initialization_options())

    anyio.run(serve)


def build(settings: Settings | None = None) -> ComfyMCP:
    settings = settings or Settings.from_env()
    templates = load_templates(settings.workflows_dir)  # fail fast on bad mappings
    choices = asyncio.run(fetch_choices(templates, ComfyClient(settings.comfy_url)))
    return ComfyMCP(settings, choices)


def main() -> None:
    settings = Settings.from_env()
    _setup_logging(settings)
    app = build(settings)
    log.info("templates=%s comfy=%s tools=%s", list(app.templates), settings.comfy_url,
             [app.tool_name(t) for t in app.templates.values()])
    _run_stdio_protected(app.mcp)


if __name__ == "__main__":
    main()
