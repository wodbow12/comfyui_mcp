# ComfyUI MCP 서버 설계 및 개발 문서

Oct 29, 2026 · @dongwon lee

## 1. 프로젝트 개요

Claude 같은 LLM 에이전트가 자연어 요청만으로 ComfyUI 이미지 생성 파이프라인을 실행하도록, ComfyUI를 MCP(Model Context Protocol) 서버로 감싼 프로젝트입니다. 노드 그래프를 직접 다루는 대신 "워크플로 템플릿 + 파라미터" 수준의 Tool을 노출해, 모델이 안정적으로 호출하고 결과 이미지를 바로 확인·재시도할 수 있게 했습니다.

| 항목 | 내용 |
| --- | --- |
| 역할 | 설계·구현 전담 (1인) |
| 기간 | (기입) |
| 언어/런타임 | Python 3.11+, asyncio |
| 핵심 라이브러리 | `mcp` (FastMCP), `httpx`, `websockets`, `PyYAML`, `Pillow` |
| 외부 시스템 | ComfyUI HTTP API (`/prompt`, `/history`, `/view`, `/upload/image`, `/object_info`), WebSocket `/ws` |
| 전송 방식 | stdio (Claude Desktop / Claude Code 연동), Streamable HTTP 확장 가능 |
| 산출물 | MCP 서버 패키지, 워크플로 템플릿 매핑 설정(YAML), 테스트 스크립트 |

## 2. 시스템 아키텍처

MCP 서버는 Claude와 ComfyUI 사이의 어댑터 역할만 합니다. Claude는 노드 그래프를 모르고, ComfyUI는 MCP를 모르며, 둘을 잇는 변환·중계·상태 추적이 전부 서버 안에 있습니다.

&#91;embedded content: 시스템 아키텍처 · 3개 컴포넌트, 요청 처리 5단계\]

Claude가 stdio로 `tools/call`을 보내면 서버가 YAML 매핑에 따라 템플릿 워크플로를 치환해 `/prompt`에 큐잉하고, WebSocket으로 진행률을 받아 MCP progress notification으로 되돌려 준 뒤 완성 이미지를 image 콘텐츠로 반환합니다.

**모듈 책임**

| 모듈 | 책임 | 주요 파일 |
| --- | --- | --- |
| Tools | MCP tool 정의, 입력 스키마, 에러 메시지 | `server.py` |
| Template Mapper | YAML 매핑 로드, 노드 탐색, 입력값 치환 | `mapper.py`, `workflows/*.yaml` |
| Job Runner | 큐잉, WebSocket 수신, 진행률 전달, 결과 수집 | `runner.py` |
| ComfyUI Client | HTTP 호출 래퍼 (`/prompt`, `/history`, `/view`, `/upload/image`) | `client.py` |

## 3. 핵심 설계 결정

세 가지 결정이 사용성과 안정성을 갈랐습니다. 각각 대안과 선택 이유를 함께 적습니다.

| 결정 항목 | 선택 | 기각한 대안 | 이유 |
| --- | --- | --- | --- |
| Tool 추상화 수준 | 템플릿 + 의미 파라미터 (`generate_image(prompt, width, seed…)`) | 원시 워크플로 JSON을 받는 `queue_prompt(workflow)` 하나 | LLM이 노드 그래프를 직접 조립하면 실패율과 토큰 비용이 급증. 파라미터만 노출하면 호출 정확도가 높고 설명도 짧아짐 |
| 실행 방식 | 동기 블로킹 + progress notification (기본), 잡 방식은 옵션 | 폴링 전용 잡 방식 | 단일 이미지는 20\~60초라 한 번의 tool 호출로 끝내는 게 모델·사용자 모두 편함. 배치는 `submit_job` / `get_job` 쌍으로 분리 |
| 결과 반환 형태 | 썸네일(긴 변 512px) base64 image 콘텐츠 + 원본 경로 텍스트 | 원본 PNG 전체 base64 | 1024² PNG는 1\~2MB라 컨텍스트 낭비. 썸네일로 모델이 판단하고 원본은 경로/URL로 전달 |
| 노드 식별 | `_meta.title` 우선, 없으면 `class_type` + 순번 | 노드 ID 하드코딩 | ComfyUI에서 노드를 추가·삭제하면 ID가 바뀌어 매핑이 깨짐. 제목 기반은 템플릿 재저장에도 안전 |
| 에러 처리 | 실패 원인을 읽을 수 있는 텍스트로 반환 (`isError=True`) | 예외 전파 | 모델이 원인(모델 파일 없음, VRAM 부족)을 보고 파라미터를 바꿔 재시도할 수 있어야 함 |
| 로깅 | stderr + 파일 | stdout print | stdio 전송에서 stdout은 JSON-RPC 채널이라 print 한 줄이 프로토콜을 깨뜨림 |

## 4. 워크플로 템플릿 매핑 설정 구조

워크플로를 추가할 때 코드를 수정하지 않도록, "어느 노드의 어느 입력이 어떤 파라미터에 대응하는지"를 YAML 한 장으로 분리했습니다. 서버는 기동 시 `workflows/*.yaml`을 읽어 Tool 목록과 입력 스키마를 자동으로 구성합니다.

### 4.1 디렉터리 구조

```
workflows/
├── txt2img_sdxl.yaml        # 매핑 설정
├── txt2img_sdxl.api.json    # ComfyUI "Save (API Format)"로 내보낸 그래프
├── img2img_sdxl.yaml
└── img2img_sdxl.api.json
```

### 4.2 YAML 스키마

```yaml
name: txt2img_sdxl
description: SDXL 기반 텍스트→이미지 생성. 사진풍 일반 용도.
graph: txt2img_sdxl.api.json

# Claude에게 노출되는 파라미터. 키 이름이 곧 tool 인자명이 된다.
params:
  prompt:
    type: string
    required: true
    description: 긍정 프롬프트 (영문 권장)
    target: { node: "Positive Prompt", input: text }
  negative_prompt:
    type: string
    default: "blurry, lowres, watermark"
    target: { node: "Negative Prompt", input: text }
  width:
    type: integer
    default: 1024
    min: 512
    max: 2048
    step: 64
    target: { node: "Empty Latent Image", input: width }
  height:
    type: integer
    default: 1024
    min: 512
    max: 2048
    step: 64
    target: { node: "Empty Latent Image", input: height }
  seed:
    type: integer
    default: -1            # -1이면 서버가 랜덤 생성
    target: { node: "KSampler", input: seed }
  steps:
    type: integer
    default: 25
    min: 1
    max: 60
    target: { node: "KSampler", input: steps }
  cfg:
    type: number
    default: 6.5
    target: { node: "KSampler", input: cfg }
  checkpoint:
    type: string
    default: sd_xl_base_1.0.safetensors
    choices_from: { node_class: CheckpointLoaderSimple, input: ckpt_name }   # /object_info에서 동적 조회
    target: { node: "Load Checkpoint", input: ckpt_name }

# 결과를 읽을 노드
outputs:
  - node: "Save Image"
    kind: image
```

설계 포인트:

- `target.node`는 ComfyUI 노드의 `_meta.title`로 지정합니다. 제목이 없으면 `class_type#순번` 형식(`KSampler#0`)으로 대체 지정할 수 있습니다.
- `type`, `min`, `max`, `default`, `description`은 그대로 MCP tool의 JSON Schema로 변환됩니다. 설명을 YAML에 쓰면 Claude가 그걸 읽고 호출하므로 설명 품질이 곧 UX입니다.
- `choices_from`은 기동 시 `/object_info`를 조회해 실제 설치된 체크포인트·LoRA 목록을 `enum`으로 채웁니다. 존재하지 않는 모델명을 호출하는 실패를 사전에 막습니다.

### 4.3 노드 탐색과 치환 로직 (`mapper.py`)

```python
import json, re, random
from pathlib import Path
from typing import Any
import yaml

class TemplateError(ValueError):
    pass

class WorkflowTemplate:
    def __init__(self, yaml_path: Path):
        self.spec = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        self.name: str = self.spec["name"]
        self.description: str = self.spec.get("description", "")
        self.graph: dict = json.loads(
            (yaml_path.parent / self.spec["graph"]).read_text(encoding="utf-8")
        )
        self.params: dict[str, dict] = self.spec["params"]
        self.outputs: list[dict] = self.spec.get("outputs", [])
        self._index = self._build_index()
        self._validate_targets()

    # --- 노드 탐색 ----------------------------------------------------
    def _build_index(self) -> dict[str, str]:
        """'_meta.title' 과 'class_type#n' 두 키 모두로 노드 ID를 찾을 수 있게 색인."""
        index: dict[str, str] = {}
        counter: dict[str, int] = {}
        for node_id, node in self.graph.items():
            cls = node["class_type"]
            n = counter.get(cls, 0)
            counter[cls] = n + 1
            index[f"{cls}#{n}"] = node_id
            title = node.get("_meta", {}).get("title")
            if title:
                index[title] = node_id
        return index

    def resolve(self, ref: str) -> str:
        try:
            return self._index[ref]
        except KeyError:
            raise TemplateError(
                f"노드 '{ref}' 를 찾을 수 없습니다. 사용 가능: {sorted(self._index)}"
            )

    def _validate_targets(self) -> None:
        """기동 시 매핑 오류를 즉시 드러낸다 (런타임이 아니라 서버 시작 시 실패)."""
        for name, p in self.params.items():
            node_id = self.resolve(p["target"]["node"])
            inp = p["target"]["input"]
            if inp not in self.graph[node_id]["inputs"]:
                raise TemplateError(f"{self.name}.{name}: 노드에 입력 '{inp}' 가 없습니다")

    # --- JSON Schema 생성 ---------------------------------------------
    def input_schema(self, choices: dict[str, list[str]] | None = None) -> dict:
        props, required = {}, []
        for name, p in self.params.items():
            prop: dict[str, Any] = {"type": p["type"]}
            for k in ("description", "default"):
                if k in p: prop[k] = p[k]
            if "min" in p: prop["minimum"] = p["min"]
            if "max" in p: prop["maximum"] = p["max"]
            if choices and name in choices:
                prop["enum"] = choices[name]
            props[name] = prop
            if p.get("required"): required.append(name)
        return {"type": "object", "properties": props, "required": required}

    # --- 치환 ---------------------------------------------------------
    def render(self, args: dict[str, Any]) -> dict:
        """파라미터를 적용한 새 그래프를 반환. 원본 템플릿은 변경하지 않는다."""
        graph = json.loads(json.dumps(self.graph))   # deep copy
        for name, p in self.params.items():
            value = args.get(name, p.get("default"))
            if value is None:
                if p.get("required"):
                    raise TemplateError(f"필수 파라미터 '{name}' 가 없습니다")
                continue
            value = self._coerce(name, p, value)
            node_id = self.resolve(p["target"]["node"])
            graph[node_id]["inputs"][p["target"]["input"]] = value
        return graph

    @staticmethod
    def _coerce(name: str, p: dict, value: Any) -> Any:
        if name == "seed" and value == -1:
            return random.randint(0, 2**32 - 1)
        if p["type"] == "integer":
            value = int(value)
            step = p.get("step")
            if step: value -= value % step          # 64 단위 정렬 등
        if "min" in p: value = max(p["min"], value)
        if "max" in p: value = min(p["max"], value)
        return value

    def output_node_ids(self) -> list[str]:
        return [self.resolve(o["node"]) for o in self.outputs]


def load_templates(folder: Path) -> dict[str, WorkflowTemplate]:
    return {t.name: t for t in (WorkflowTemplate(p) for p in sorted(folder.glob("*.yaml")))}
```

이 구조 덕분에 새 워크플로는 ComfyUI에서 API JSON 내보내기 → YAML 10줄 작성 → 서버 재시작, 세 단계로 추가됩니다.

## 5. WebSocket 진행률 연동

폴링 대신 ComfyUI의 WebSocket(`/ws?clientId=…`)을 구독해 샘플링 스텝 단위 진행률을 받고, 이를 MCP의 `notifications/progress`로 Claude에 전달합니다. 핵심은 큐잉 전에 WebSocket을 먼저 연결하고, `/prompt` 호출 시 같은 `client_id`를 넘겨 이벤트가 이 연결로 오게 만드는 순서입니다.

### 5.1 ComfyUI가 보내는 이벤트

| 이벤트 `type` | 주요 필드 | 의미 | 서버 처리 |
| --- | --- | --- | --- |
| `status` | `exec_info.queue_remaining` | 큐 대기 수 | 대기 중 메시지("앞에 2건") |
| `execution_start` | `prompt_id` | 실행 시작 | 진행률 0% 알림 |
| `executing` | `node`, `prompt_id` | 현재 실행 중인 노드 ID. `node: null`이면 전체 완료 | 노드 제목으로 단계 표시, null이면 완료 처리 |
| `progress` | `value`, `max`, `node` | KSampler 스텝 진행 (예: 12/25) | `value/max`를 progress notification으로 전달 |
| `executed` | `node`, `output.images[]` | 노드 출력 완료 (SaveImage의 파일명 포함) | 결과 파일명 수집 |
| `execution_error` | `exception_message`, `node_type` | 실행 실패 | 에러 텍스트로 변환해 반환 |
| `execution_cached` | `nodes[]` | 캐시 재사용 노드 | 무시 |
| 바이너리 프레임 | PNG 바이트 | 프리뷰 이미지 | 무시 (필요 시 중간 프리뷰로 활용 가능) |

### 5.2 Job Runner 구현 (`runner.py`)

```python
import asyncio, json, uuid, sys
from dataclasses import dataclass, field
from typing import Awaitable, Callable
import httpx, websockets

ProgressFn = Callable[[float, float, str], Awaitable[None]]   # (progress, total, message)

@dataclass
class JobResult:
    prompt_id: str
    images: list[dict] = field(default_factory=list)   # {filename, subfolder, type}
    error: str | None = None

class ComfyRunner:
    def __init__(self, base_url: str = "http://127.0.0.1:8188"):
        self.base_url = base_url.rstrip("/")
        self.ws_url = self.base_url.replace("http", "ws", 1) + "/ws"
        self.client_id = uuid.uuid4().hex

    async def run(
        self,
        graph: dict,
        output_node_ids: list[str],
        node_titles: dict[str, str],
        on_progress: ProgressFn | None = None,
        timeout: float = 600,
    ) -> JobResult:
        """그래프를 큐잉하고 WS 이벤트를 소비하며 완료까지 대기."""
        async with websockets.connect(
            f"{self.ws_url}?clientId={self.client_id}", max_size=None
        ) as ws:
            # 1) WS를 먼저 열고 → 2) 같은 client_id로 큐잉. 순서를 바꾸면 초기 이벤트를 놓친다.
            async with httpx.AsyncClient(timeout=30) as http:
                r = await http.post(
                    f"{self.base_url}/prompt",
                    json={"prompt": graph, "client_id": self.client_id},
                )
                if r.status_code != 200:
                    # ComfyUI는 검증 실패를 400 + node_errors로 돌려준다
                    return JobResult("", error=self._format_validation(r.json()))
                prompt_id = r.json()["prompt_id"]

            result = JobResult(prompt_id)
            try:
                await asyncio.wait_for(
                    self._consume(ws, result, output_node_ids, node_titles, on_progress),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                result.error = f"{timeout}초 내에 완료되지 않았습니다 (prompt_id={prompt_id})"
            return result

    async def _consume(self, ws, result, output_node_ids, node_titles, on_progress):
        total_nodes = max(len(node_titles), 1)
        done_nodes = 0
        async for raw in ws:
            if isinstance(raw, bytes):           # 프리뷰 PNG 프레임
                continue
            msg = json.loads(raw)
            t, d = msg.get("type"), msg.get("data", {})

            # 다른 클라이언트의 작업 이벤트는 무시
            if d.get("prompt_id") not in (None, result.prompt_id):
                continue

            if t == "status":
                remaining = d.get("status", {}).get("exec_info", {}).get("queue_remaining", 0)
                if remaining > 1 and on_progress:
                    await on_progress(0, 100, f"큐 대기 중 (앞에 {remaining - 1}건)")

            elif t == "executing":
                node = d.get("node")
                if node is None:                 # 전체 완료 신호
                    if on_progress:
                        await on_progress(100, 100, "완료")
                    return
                done_nodes += 1
                if on_progress:
                    pct = done_nodes / total_nodes * 100
                    await on_progress(pct, 100, f"{node_titles.get(node, node)} 실행 중")

            elif t == "progress":                # 샘플러 스텝: 가장 세밀한 진행률
                if on_progress and d.get("max"):
                    await on_progress(
                        d["value"], d["max"],
                        f"샘플링 {d['value']}/{d['max']}",
                    )

            elif t == "executed":
                if d.get("node") in output_node_ids:
                    result.images.extend(d.get("output", {}).get("images", []))

            elif t == "execution_error":
                result.error = (
                    f"{d.get('node_type')} 노드에서 오류: {d.get('exception_message')}"
                )
                return

    @staticmethod
    def _format_validation(body: dict) -> str:
        lines = [body.get("error", {}).get("message", "워크플로 검증 실패")]
        for node_id, info in body.get("node_errors", {}).items():
            for e in info.get("errors", []):
                lines.append(f"- 노드 {node_id} ({info.get('class_type')}): {e.get('message')} {e.get('details','')}")
        return "\n".join(lines)

    async def fetch_image(self, image: dict) -> bytes:
        async with httpx.AsyncClient(timeout=60) as http:
            r = await http.get(f"{self.base_url}/view", params=image)
            r.raise_for_status()
            return r.content
```

### 5.3 MCP progress notification으로 전달

FastMCP tool은 `Context`를 인자로 받으면 `ctx.report_progress(progress, total, message)`로 클라이언트에 진행률을 보낼 수 있습니다. 클라이언트가 `progressToken`을 보내지 않았으면 SDK가 조용히 무시하므로 tool 쪽은 신경 쓰지 않아도 됩니다.

```python
@mcp.tool()
async def generate_image(ctx: Context, prompt: str, width: int = 1024, ...) -> list:
    async def on_progress(value: float, total: float, message: str):
        await ctx.report_progress(progress=value, total=total, message=message)
        await ctx.info(message)        # 로그 채널에도 남김 (stderr 아님, MCP logging)

    result = await runner.run(graph, output_ids, titles, on_progress=on_progress)
    ...
```

주의한 점:

- `progress` 이벤트는 스텝마다 오므로 초당 수십 번 알림이 갈 수 있습니다. 직전 전송 후 0.5초 미만이면 건너뛰는 스로틀을 `on_progress` 래퍼에 두었습니다.
- WebSocket이 끊기면 `/history/{prompt_id}`를 한 번 조회해 이미 끝난 작업인지 확인하는 폴백을 두어, 네트워크 흔들림이 "실패"로 보고되지 않게 했습니다.
- `client_id`는 서버 프로세스당 하나로 고정해 ComfyUI 쪽 세션 누수를 막았습니다.

## 6. MCP 서버 구현

FastMCP 위에 Tool 5개, Resource 2개를 올렸습니다. 템플릿마다 tool을 하드코딩하지 않고, 기동 시 YAML을 읽어 `mcp.add_tool()`로 동적 등록하는 것이 핵심입니다.

### 6.1 프로젝트 구조

```
comfyui-mcp/
├── pyproject.toml
├── src/comfyui_mcp/
│   ├── __init__.py
│   ├── server.py      # FastMCP 인스턴스, tool/resource 등록, 엔트리포인트
│   ├── mapper.py      # WorkflowTemplate (4장)
│   ├── runner.py      # ComfyRunner (5장)
│   ├── client.py      # /object_info, /upload/image 래퍼
│   └── images.py      # 썸네일 생성
├── workflows/
│   ├── txt2img_sdxl.yaml / .api.json
│   └── img2img_sdxl.yaml / .api.json
└── tests/
    ├── test_mapper.py
    └── test_runner.py   # websockets 서버 목으로 이벤트 시퀀스 재현
```

### 6.2 Tool / Resource 목록

| 종류 | 이름 | 입력 | 출력 | 용도 |
| --- | --- | --- | --- | --- |
| Tool | `list_workflows` | 없음 | 템플릿 이름·설명·파라미터 요약 | Claude가 어떤 워크플로가 있는지 먼저 파악 |
| Tool | `generate_image` | `workflow` + 템플릿별 파라미터 | 썸네일 image + 원본 경로 텍스트 | 기본 생성 (동기, 진행률 알림) |
| Tool | `upload_image` | 로컬 파일 경로 또는 base64 | ComfyUI 내 파일명 | img2img / ControlNet 입력 준비 |
| Tool | `submit_job` / `get_job` | 생성과 동일 / `prompt_id` | `prompt_id` / 상태·결과 | 배치·장시간 작업용 비동기 경로 |
| Tool | `list_models` | `kind` (checkpoint, lora, vae) | 설치된 파일명 목록 | 모델 선택 전 조회 |
| Resource | `comfyui://workflows/{name}` | — | YAML 원문 | 매핑 설정 열람 |
| Resource | `comfyui://outputs/{filename}` | — | PNG 원본 | 생성 결과 원본 접근 |

### 6.3 서버 코드 (`server.py`)

```python
import base64, io, sys, time, logging
from pathlib import Path
from typing import Any
from mcp.server.fastmcp import FastMCP, Context, Image
from mcp.types import TextContent, ImageContent
from PIL import Image as PILImage

from .mapper import load_templates, TemplateError
from .runner import ComfyRunner
from .client import ComfyClient

logging.basicConfig(stream=sys.stderr, level=logging.INFO)   # stdout은 JSON-RPC 전용
log = logging.getLogger("comfyui-mcp")

COMFY_URL = "http://127.0.0.1:8188"
WORKFLOWS = Path(__file__).resolve().parents[2] / "workflows"
OUTPUT_DIR = Path.home() / "comfyui-mcp-outputs"

mcp = FastMCP(
    "comfyui",
    instructions=(
        "ComfyUI 이미지 생성 서버. 먼저 list_workflows로 사용 가능한 워크플로와 "
        "파라미터를 확인한 뒤 generate_image를 호출하세요. 결과는 썸네일이며 원본 경로가 함께 옵니다."
    ),
)
templates = load_templates(WORKFLOWS)
runner = ComfyRunner(COMFY_URL)
client = ComfyClient(COMFY_URL)


def _thumbnail(png: bytes, max_side: int = 512) -> bytes:
    im = PILImage.open(io.BytesIO(png))
    im.thumbnail((max_side, max_side))
    buf = io.BytesIO(); im.save(buf, "PNG", optimize=True)
    return buf.getvalue()


@mcp.tool()
async def list_workflows() -> str:
    """사용 가능한 ComfyUI 워크플로 템플릿과 각 파라미터를 나열합니다."""
    lines = []
    for t in templates.values():
        params = ", ".join(
            f"{k}({v['type']}{', 필수' if v.get('required') else ''})" for k, v in t.params.items()
        )
        lines.append(f"- {t.name}: {t.description}\n  파라미터: {params}")
    return "\n".join(lines)


@mcp.tool()
async def list_models(kind: str = "checkpoint") -> str:
    """설치된 모델 파일 목록. kind: checkpoint | lora | vae | controlnet"""
    names = await client.list_models(kind)
    return "\n".join(names) or f"{kind} 모델이 없습니다"


@mcp.tool()
async def generate_image(ctx: Context, workflow: str, **params: Any) -> list[TextContent | ImageContent]:
    """워크플로 템플릿으로 이미지를 생성합니다. 파라미터는 list_workflows 참고.
    seed를 -1로 두면 매번 다른 결과가 나옵니다."""
    if workflow not in templates:
        return [TextContent(type="text", text=f"알 수 없는 워크플로 '{workflow}'. 사용 가능: {list(templates)}")]
    t = templates[workflow]

    try:
        graph = t.render(params)
    except TemplateError as e:
        return [TextContent(type="text", text=f"파라미터 오류: {e}")]

    last_sent = 0.0
    async def on_progress(value, total, message):
        nonlocal last_sent
        now = time.monotonic()
        if now - last_sent < 0.5 and value < total:      # 0.5초 스로틀
            return
        last_sent = now
        await ctx.report_progress(progress=value, total=total, message=message)

    titles = {nid: n.get("_meta", {}).get("title", n["class_type"]) for nid, n in graph.items()}
    result = await runner.run(graph, t.output_node_ids(), titles, on_progress=on_progress)

    if result.error:
        return [TextContent(type="text", text=f"생성 실패: {result.error}")]
    if not result.images:
        return [TextContent(type="text", text="출력 노드에서 이미지를 받지 못했습니다. outputs 매핑을 확인하세요.")]

    OUTPUT_DIR.mkdir(exist_ok=True)
    out: list[TextContent | ImageContent] = []
    for img in result.images:
        png = await runner.fetch_image(img)
        path = OUTPUT_DIR / img["filename"]
        path.write_bytes(png)
        out.append(ImageContent(type="image", mimeType="image/png",
                                data=base64.b64encode(_thumbnail(png)).decode()))
        out.append(TextContent(type="text", text=f"원본: {path} (seed={graph[t.resolve(t.params['seed']['target']['node'])]['inputs']['seed']})"))
    return out


@mcp.tool()
async def upload_image(path: str) -> str:
    """로컬 이미지를 ComfyUI input 폴더에 업로드하고 파일명을 돌려줍니다 (img2img용)."""
    name = await client.upload(Path(path))
    return f"업로드 완료: {name}"


@mcp.resource("comfyui://workflows/{name}")
async def workflow_yaml(name: str) -> str:
    return (WORKFLOWS / f"{name}.yaml").read_text(encoding="utf-8")


def main():
    log.info("templates: %s", list(templates))
    mcp.run(transport="stdio")

if __name__ == "__main__":
    main()
```

`**params`로 받으면 JSON Schema가 비어 Claude가 인자를 모르게 되므로, 실제 구현에서는 템플릿마다 `t.input_schema()`로 만든 스키마를 `mcp.add_tool(fn, name=f"generate_{t.name}", ...)`에 넘겨 워크플로별 tool을 등록했습니다. 위 코드는 흐름을 보여주기 위해 단일 tool로 줄인 형태입니다.

### 6.4 `client.py` 요약

```python
class ComfyClient:
    KIND_MAP = {"checkpoint": ("CheckpointLoaderSimple", "ckpt_name"),
                "lora": ("LoraLoader", "lora_name"),
                "vae": ("VAELoader", "vae_name"),
                "controlnet": ("ControlNetLoader", "control_net_name")}

    async def list_models(self, kind: str) -> list[str]:
        cls, inp = self.KIND_MAP[kind]
        async with httpx.AsyncClient(timeout=30) as http:
            info = (await http.get(f"{self.base_url}/object_info/{cls}")).json()
        return info[cls]["input"]["required"][inp][0]      # [choices, {}] 구조

    async def upload(self, path: Path) -> str:
        async with httpx.AsyncClient(timeout=60) as http:
            r = await http.post(f"{self.base_url}/upload/image",
                                files={"image": (path.name, path.read_bytes())},
                                data={"overwrite": "true"})
        return r.json()["name"]
```

## 7. 테스트 및 배포

세 층으로 검증했습니다: 단위 테스트(매핑·이벤트 파싱) → MCP Inspector(프로토콜) → 실제 Claude 클라이언트(사용성).

### 7.1 테스트

| 층 | 도구 | 검증 내용 |
| --- | --- | --- |
| 단위 | `pytest` | `WorkflowTemplate.render()`가 올바른 노드에 값을 넣는지, `step` 정렬·범위 클램프, 잘못된 `target` 시 기동 실패 |
| 단위 | `pytest` + `websockets.serve` 목 서버 | `status → executing → progress ×N → executed → executing(null)` 시퀀스를 재생해 진행률 콜백 횟수와 최종 `images` 수집 확인, `execution_error` 분기 |
| 프로토콜 | `npx @modelcontextprotocol/inspector python -m comfyui_mcp.server` | tools/list 스키마, tool 호출, progress notification 수신, resource 읽기 |
| 통합 | Claude Desktop / Claude Code | "고양이 사진 1장 만들어줘" 같은 자연어로 end-to-end, 실패 메시지를 보고 재시도하는지 |

### 7.2 Claude 클라이언트 등록

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "comfyui": {
      "command": "uv",
      "args": ["--directory", "/path/to/comfyui-mcp", "run", "python", "-m", "comfyui_mcp.server"],
      "env": { "COMFY_URL": "http://127.0.0.1:8188" }
    }
  }
}
```

Claude Code:

```bash
claude mcp add comfyui -- uv --directory /path/to/comfyui-mcp run python -m comfyui_mcp.server
```

### 7.3 운영 시 주의점

- **stdout 오염 금지**: 의존 라이브러리가 stdout에 쓰는 경우도 있어 기동 직후 `sys.stdout = sys.stderr`로 리다이렉트하고, FastMCP가 쓰는 원래 스트림만 따로 보관했습니다.
- **타임아웃 계층**: HTTP 30초, WS 전체 600초, 클라이언트 쪽 tool 타임아웃보다 짧게 유지. 초과 시 `prompt_id`를 돌려줘 `get_job`으로 이어받을 수 있게 했습니다.
- **동시성**: ComfyUI는 단일 큐라 tool 동시 호출이 많아도 순차 처리됩니다. `status.queue_remaining`을 그대로 노출해 Claude가 대기 상황을 사용자에게 설명할 수 있게 했습니다.
- **원격 ComfyUI**: Streamable HTTP 전송으로 바꾸면 서버를 GPU 머신에 두고 여러 클라이언트가 공유할 수 있습니다. 이 경우 `OUTPUT_DIR` 대신 `/view` URL을 반환하도록 분기합니다.

## 8. 경력기술서용 요약

아래는 그대로 옮겨 쓸 수 있는 문제–해결–성과 형식입니다. 수치는 실제 측정값으로 교체하세요.

**프로젝트명** ComfyUI 이미지 생성 파이프라인 MCP 서버 설계·구현

**문제** LLM 에이전트(Claude)가 ComfyUI를 쓰려면 수백 줄의 노드 그래프 JSON을 직접 생성해야 했고, 실행 중 상태를 알 수 없어 긴 작업이 실패로 오인되거나 결과를 확인할 수 없었음.

**해결**

- MCP 서버를 설계해 ComfyUI를 Tool/Resource로 추상화. 워크플로 템플릿과 파라미터 매핑을 YAML로 분리해, 코드 수정 없이 워크플로를 추가하는 구조 구축.
- ComfyUI WebSocket 이벤트(`executing`, `progress`, `executed`, `execution_error`)를 파싱해 MCP progress notification으로 중계, 스텝 단위 진행률을 클라이언트에 실시간 전달.
- `/object_info` 동적 조회로 설치된 모델 목록을 JSON Schema `enum`에 반영, 존재하지 않는 모델 호출 실패를 사전 차단.
- 실패 원인을 구조화된 텍스트로 반환해 에이전트가 파라미터를 수정하고 자율 재시도하는 루프 구현.

**성과 (예시, 실측값으로 교체)**

- 자연어 1회 요청으로 이미지 생성 end-to-end 자동화, 워크플로 추가 소요 시간 수 시간 → 10분 내.
- tool 호출 성공률 (측정값)%, 썸네일 반환으로 응답당 컨텍스트 사용량 (측정값)% 절감.
- MCP Inspector·pytest 기반 테스트 (N)건, Claude Desktop/Claude Code 양쪽 연동 검증.

**핵심 역량 키워드** MCP(Model Context Protocol) 서버 설계, JSON-RPC/stdio·Streamable HTTP 전송, FastMCP, 비동기 Python(asyncio/httpx/websockets), WebSocket 이벤트 스트림 처리, LLM Tool 인터페이스 설계(스키마·설명·에러 설계), ComfyUI API, 설정 기반 아키텍처(YAML DSL), 에이전트 워크플로 자동화

**면접에서 설명할 만한 설계 판단 3가지**

1. 왜 노드 그래프가 아니라 템플릿+파라미터를 노출했는가 — LLM 호출 정확도와 토큰 비용.
2. 왜 동기 블로킹을 기본으로 하고 잡 방식을 옵션으로 뒀는가 — 단일 이미지 지연 시간과 모델의 호출 패턴.
3. 노드 ID 대신 `_meta.title`로 매핑한 이유 — 템플릿 재저장 시 안정성.
