# comfyui-mcp

> ComfyUI 이미지 생성 파이프라인을 **MCP(Model Context Protocol) 서버**로 감싸, Claude 같은 LLM 에이전트가 자연어 요청 한 번으로 이미지를 생성하고, 결과를 보고, 실패하면 스스로 파라미터를 고쳐 재시도하게 만든 프로젝트입니다.

![python](https://img.shields.io/badge/python-3.11%2B-3776AB) ![mcp](https://img.shields.io/badge/mcp-FastMCP%201.x-6E56CF) ![tests](https://img.shields.io/badge/pytest-28%20passed-2ea44f) ![transport](https://img.shields.io/badge/transport-stdio-555)

![demo](docs/screenshots/04_stdio_demo_progress_retry.png)

---

## 목차

1. [왜 만들었나](#1-왜-만들었나)
2. [핵심 기능](#2-핵심-기능)
3. [빠른 시작](#3-빠른-시작)
4. [아키텍처](#4-아키텍처)
5. [Tool / Resource 레퍼런스](#5-tool--resource-레퍼런스)
6. [워크플로 템플릿 (YAML DSL)](#6-워크플로-템플릿-yaml-dsl)
7. [진행률 중계 설계](#7-진행률-중계-설계)
8. [에러 설계: 모델이 스스로 고칠 수 있는 실패](#8-에러-설계-모델이-스스로-고칠-수-있는-실패)
9. [Mock ComfyUI](#9-mock-comfyui)
10. [테스트](#10-테스트)
11. [스크린샷](#11-스크린샷)
12. [핵심 설계 결정](#12-핵심-설계-결정)
13. [설계 문서 대비 구현에서 보완한 점](#13-설계-문서-대비-구현에서-보완한-점)
14. [설정과 운영](#14-설정과-운영)
15. [트러블슈팅](#15-트러블슈팅)
16. [디렉터리 구조](#16-디렉터리-구조)
17. [로드맵](#17-로드맵)

---

## 1. 왜 만들었나

ComfyUI는 강력하지만, 프로그램에서 쓰려면 **수백 줄짜리 노드 그래프 JSON**을 만들어 `/prompt`에 보내야 합니다. LLM 에이전트에게 이걸 직접 시키면 세 가지 문제가 생깁니다.

| 문제 | 결과 |
| --- | --- |
| 그래프를 모델이 직접 조립 | 링크 누락이나 잘못된 노드 ID로 실패하기 쉽고, 입력이 길어짐 |
| 실행 중 상태를 모름 | 20~60초 걸리는 작업이 "멈춤"이나 "실패"로 오인됨 |
| 실패 원인이 예외/스택트레이스로만 나옴 | 모델이 무엇을 바꿔야 할지 판단 불가 |

이 프로젝트는 ComfyUI와 Claude 사이에 **어댑터 서버**를 두어 이 문제를 풉니다. Claude는 노드 그래프를 모르고, ComfyUI는 MCP를 모릅니다. 변환, 중계, 상태 추적은 전부 서버 안에서 처리합니다.

```text
사용자: "눈 덮인 산 위 노을 사진 한 장 만들어줘"
Claude → generate_txt2img_sdxl(prompt="sunset over snowy mountains, golden hour")
서버   → 템플릿 치환 → /prompt 큐잉 → WebSocket 진행률 중계 → 썸네일 + 원본 경로 반환
```

## 2. 핵심 기능

- **템플릿 + 의미 파라미터 추상화.** `generate_txt2img_sdxl(prompt, width, seed, …)`처럼 사람이 읽을 수 있는 인자만 노출합니다. 그래프는 서버가 조립합니다.
- **YAML 기반 워크플로 등록.** 워크플로마다 YAML 한 장이 곧 MCP tool입니다. 서버를 기동할 때 tool 목록과 JSON Schema가 자동으로 생성되고, **코드는 한 줄도 바꾸지 않습니다**.
- **설치 모델 동적 enum.** 기동 시 `/object_info`를 조회해 실제 설치된 체크포인트를 스키마 `enum`에 넣습니다. 없는 모델은 호출 전에 차단됩니다.
- **실시간 진행률.** ComfyUI WebSocket 이벤트를 MCP `notifications/progress`로 중계합니다. 값은 0→100으로 단조 증가하도록 정규화하고, 초당 2회로 스로틀합니다.
- **컨텍스트 절약형 결과.** 512px JPEG 썸네일(원본 대비 −98%)만 image 콘텐츠로 돌려주고, 원본은 디스크 경로와 `comfyui://outputs/…` resource로 제공합니다.
- **읽을 수 있는 실패.** 모든 실패를 `isError=true` 텍스트와 **재시도 힌트**로 돌려줘, 모델이 파라미터를 바꿔 스스로 다시 시도합니다.
- **장시간, 배치 작업.** `submit_job` / `get_job` 비동기 경로를 제공합니다. 동기 생성이 타임아웃되어도 `prompt_id`로 이어받을 수 있습니다.
- **네트워크 복원력.** WebSocket이 끊기면 `/history` 폴링으로 전환해, 일시적인 끊김이 "생성 실패"로 보고되지 않습니다.
- **GPU 없이 개발.** API 호환 mock ComfyUI를 포함해 로컬과 CI 어디서든 end-to-end로 실행할 수 있습니다.

## 3. 빠른 시작

### 3.1 설치

```bash
git clone https://github.com/wodbow12/comfyui_mcp.git
cd comfyui_mcp
python -m venv .venv

# Windows
.venv\Scripts\pip install -e ".[dev]"
# macOS / Linux
.venv/bin/pip install -e ".[dev]"
```

### 3.2 ComfyUI 준비

- **실제 ComfyUI:** 평소처럼 실행합니다(기본 `http://127.0.0.1:8188`). SDXL 체크포인트(`sd_xl_base_1.0.safetensors` 등)가 설치되어 있어야 합니다.
- **GPU가 없다면 mock:**

```bash
python -m mock_comfyui.server --port 8188
```

### 3.3 동작 확인

```bash
pytest                                  # 28 passed
python scripts/demo_client.py           # 실제 stdio 전송으로 end-to-end 데모
npx @modelcontextprotocol/inspector -e COMFY_URL=http://127.0.0.1:8188 python -m comfyui_mcp.server
```

### 3.4 Claude에 연결

**Claude Code**

```bash
claude mcp add comfyui -e COMFY_URL=http://127.0.0.1:8188 -- /절대경로/comfyui_mcp/.venv/Scripts/python -m comfyui_mcp.server
```

**Claude Desktop** (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "comfyui": {
      "command": "/절대경로/comfyui_mcp/.venv/Scripts/python",
      "args": ["-m", "comfyui_mcp.server"],
      "env": { "COMFY_URL": "http://127.0.0.1:8188" }
    }
  }
}
```

연결한 뒤 "고양이 사진 한 장 만들어줘"처럼 요청하면 Claude가 `list_workflows` → `generate_txt2img_sdxl` 순서로 호출합니다.

## 4. 아키텍처

```mermaid
flowchart LR
    C["Claude Desktop /<br/>Claude Code"] -- "JSON-RPC over stdio<br/>tools/call" --> S
    S -- "notifications/progress<br/>image + text content" --> C
    subgraph S["comfyui-mcp"]
        direction TB
        T["server.py<br/>Tool·Resource 등록<br/>YAML→JSON Schema"] --> M["mapper.py<br/>템플릿 로드·노드 탐색·치환"]
        T --> R["runner.py<br/>WS 구독·진행률·/history 폴백"]
        R --> H["client.py<br/>HTTP 래퍼"]
        T --> I["images.py<br/>썸네일"]
    end
    H -- "POST /prompt · GET /history /view /object_info<br/>POST /upload/image" --> U["ComfyUI<br/>(or mock_comfyui)"]
    R -- "WS /ws?clientId=…" --> U
```

### 4.1 요청 처리 흐름

```mermaid
sequenceDiagram
    autonumber
    participant Cl as Claude
    participant Sv as comfyui-mcp
    participant Cu as ComfyUI
    Cl->>Sv: tools/call generate_txt2img_sdxl {prompt, seed…}
    Sv->>Sv: pydantic 검증 (범위·enum) → YAML 매핑으로 그래프 치환
    Sv->>Cu: WS 연결 /ws?clientId=X  (먼저!)
    Sv->>Cu: POST /prompt {prompt: graph, client_id: X}
    Cu-->>Sv: {prompt_id}
    loop 실행 중
        Cu-->>Sv: executing / progress / executed
        Sv-->>Cl: notifications/progress (0→100, 0.5s 스로틀)
    end
    Cu-->>Sv: execution_success / executing(node=null)
    Sv->>Cu: GET /view?filename=…
    Sv->>Sv: 원본 저장 + 512px JPEG 썸네일
    Sv-->>Cl: [ImageContent(thumbnail), TextContent(원본 경로·seed·resource URI)]
```

**순서가 중요한 이유:** WebSocket을 먼저 열고 같은 `client_id`로 큐잉해야 합니다. 순서가 바뀌면 큐가 비어 있을 때 `execution_start`와 첫 `executing` 이벤트를 놓칩니다.

### 4.2 모듈 책임

| 모듈 | 책임 | 비고 |
| --- | --- | --- |
| `server.py` | tool/resource 등록, 동적 시그니처 생성, 결과 포장, 에러 힌트, stdio 보호 | `ComfyMCP` 클래스가 런타임 상태 보유 |
| `mapper.py` | YAML 로드, `_meta.title` / `class_type#n` 색인, 값 치환, 형변환, 정렬, 클램프, JSON Schema | 순수 로직(I/O는 파일 읽기뿐), 단위 테스트 대상 |
| `runner.py` | WS 선연결 → 큐잉, 이벤트 소비, 진행률 정규화, 타임아웃, `/history` 폴백 | `JobResult` 반환 |
| `client.py` | `/prompt` `/history` `/queue` `/view` `/upload/image` `/object_info` 래퍼 | 호출마다 `httpx.AsyncClient`를 새로 생성(이벤트 루프 독립) |
| `images.py` | 썸네일 생성 (RGBA → RGB 합성, JPEG q85) | |

## 5. Tool / Resource 레퍼런스

### 5.1 Tools

| Tool | 입력 | 출력 | 용도 |
| --- | --- | --- | --- |
| `generate_txt2img_sdxl` | `prompt`*, `negative_prompt`, `width`, `height`, `seed`, `steps`, `cfg`, `checkpoint` | 썸네일 image + 원본 경로, seed, `prompt_id` | 텍스트 → 이미지 (동기, 진행률 알림) |
| `generate_img2img_sdxl` | `image`*, `prompt`*, `negative_prompt`, `denoise`, `seed`, `steps`, `cfg`, `checkpoint` | 동일 | 이미지 → 이미지 |
| `list_workflows` | — | 템플릿, tool 이름, 파라미터(타입, 기본값, 범위) | 모델이 가장 먼저 호출 |
| `list_models` | `kind`: `checkpoint` \| `lora` \| `vae` \| `controlnet` | 설치 파일명 목록 | 모델 선택 전 조회 |
| `upload_image` | `path` 또는 `data_base64` (+`filename`) | ComfyUI input 파일명 | img2img 입력 준비 |
| `submit_job` | `workflow`, `params` | `prompt_id`, 실제 seed | 배치, 장시간 작업 큐잉 |
| `get_job` | `prompt_id` | `pending (n번째)` / `running` / 완료 시 썸네일 | 비동기 결과 조회, 타임아웃된 작업 이어받기 |

`*` 필수. `generate_*` tool은 `workflows/*.yaml`마다 하나씩 자동 생성됩니다.

### 5.2 Resources

| URI 템플릿 | MIME | 내용 |
| --- | --- | --- |
| `comfyui://workflows/{name}` | `application/yaml` | 매핑 설정 원문 |
| `comfyui://outputs/{filename}` | `image/png` | 생성 원본 (출력 폴더 밖 경로 접근 차단) |

### 5.3 응답 예시

```text
[image/jpeg thumbnail 15KB]
원본: C:\Users\me\comfyui-mcp-outputs\mcp_txt2img_00011_.png (1024x1024, 767KB → 썸네일 15KB)
resource: comfyui://outputs/mcp_txt2img_00011_.png
prompt_id=ff91f99d-…, seed=20261029, width=1024, height=1024, steps=20
```

`seed=-1`(랜덤)으로 호출해도 실제로 사용된 seed를 돌려주므로, 마음에 드는 결과는 같은 seed로 재현할 수 있습니다.

## 6. 워크플로 템플릿 (YAML DSL)

워크플로 하나는 파일 두 개로 이뤄집니다.

```text
workflows/
├── txt2img_sdxl.api.json   # ComfyUI "Save (API Format)"으로 내보낸 그래프
└── txt2img_sdxl.yaml       # 어떤 파라미터가 어느 노드의 어느 입력인지
```

### 6.1 스키마

```yaml
name: txt2img_sdxl                       # tool 이름: generate_<name>
description: SDXL 기반 텍스트→이미지 생성. # tool 설명 = 모델이 읽는 문서
graph: txt2img_sdxl.api.json

params:
  prompt:
    type: string                         # string | integer | number | boolean
    required: true
    description: 긍정 프롬프트 (영문 권장)
    target: { node: "Positive Prompt", input: text }
  width:
    type: integer
    default: 1024
    min: 512                             # JSON Schema minimum + 서버 측 클램프
    max: 2048
    step: 64                             # 64 단위로 내림 정렬
    target: { node: "Empty Latent Image", input: width }
  seed:
    type: integer
    default: -1                          # -1 → 서버가 랜덤 생성 후 실제 값을 응답에 포함
    target: { node: "KSampler", input: seed }
  checkpoint:
    type: string
    default: sd_xl_base_1.0.safetensors
    choices_from: { node_class: CheckpointLoaderSimple, input: ckpt_name }  # /object_info → enum
    target: { node: "Load Checkpoint", input: ckpt_name }

outputs:
  - node: "Save Image"
    kind: image
```

| 키 | 의미 |
| --- | --- |
| `target.node` | 노드의 `_meta.title`. 제목이 없으면 `class_type#순번`(예: `CLIPTextEncode#1`) |
| `type` / `min` / `max` / `default` / `description` | 그대로 MCP JSON Schema와 pydantic 검증 규칙이 됨 |
| `step` | 정수 값을 해당 배수로 내림 정렬 |
| `choices_from` | 기동 시 `/object_info/{node_class}`에서 `input` 선택지를 읽어 `enum`으로 설정. 기본값이 목록에 없으면 첫 항목으로 대체 |
| `outputs` | 결과 이미지를 수집할 노드 |

### 6.2 새 워크플로 추가 (코드 변경 없음)

1. ComfyUI에서 그래프를 만들고, 바꿀 노드에 제목을 붙입니다(예: "Positive Prompt").
2. **Workflow → Export (API)** 로 `workflows/<name>.api.json`을 저장합니다.
3. `workflows/<name>.yaml`에 노출할 파라미터만 적습니다.
4. 서버를 재시작하면 `generate_<name>` tool이 나타납니다.

매핑이 잘못되면(없는 노드, 없는 입력, 지원하지 않는 type, 빈 outputs) **첫 호출 때가 아니라 서버 기동 시점에** 사용 가능한 노드 목록과 함께 실패합니다.

### 6.3 왜 노드 ID가 아니라 제목인가

ComfyUI에서 노드를 추가, 삭제하고 다시 저장하면 노드 ID가 다시 매겨집니다. ID를 하드코딩한 매핑은 그때마다 깨지지만, 제목 기반 매핑은 그대로 동작합니다. `test_title_mapping_survives_node_renumbering`이 모든 ID를 +100 한 그래프로 이를 검증합니다.

## 7. 진행률 중계 설계

ComfyUI는 진행 상황을 서로 다른 척도로 보냅니다.

| 이벤트 | 의미 | 서버 처리 |
| --- | --- | --- |
| `status` | `queue_remaining` | "큐 대기 중 (앞에 N건)" |
| `execution_start` | 실행 시작 | 0% |
| `execution_cached` | 캐시 재사용 노드 | 완료 노드 수에 합산 |
| `executing {node}` | 현재 노드 (`null`이면 전체 완료) | 노드 제목으로 단계 표시 |
| `progress {value,max}` | 샘플러 스텝 | 가장 세밀한 진행률 |
| `executed {output.images}` | 출력 노드 완료 | 결과 파일명 수집 |
| `execution_success` / `execution_error` | 종료 | 완료 / 에러 텍스트 |
| 바이너리 프레임 | 프리뷰 PNG | 무시 |

이 값을 그대로 넘기면 노드 기준으로 71%였던 진행률이 샘플링 1/20 시점에 5%로 **되돌아갑니다**. MCP 스펙은 진행률이 알림마다 증가해야 한다고 요구하므로, 하나의 0~100 척도로 정규화했습니다.

```text
 0 ──── 10 ─────────────────────────────── 90 ──── 99  100
 │ 샘플링 전 노드 │        샘플러 스텝 (10 + v/max·80)       │ 후처리 │ 완료
```

- 실행 시간 대부분을 차지하는 샘플링에 구간의 80%를 배정해, 진행 바가 실제 경과 시간에 가깝게 움직입니다.
- 마지막으로 보고한 값보다 작은 값은 보내지 않습니다(단조 증가 보장).
- 직전 전송 후 0.5초가 지나지 않았으면 건너뜁니다. 완료(100%) 알림은 항상 전송합니다.
- 다른 클라이언트의 `prompt_id` 이벤트는 걸러냅니다.

## 8. 에러 설계: 모델이 스스로 고칠 수 있는 실패

예외를 그대로 전파하지 않고, 모든 실패를 `isError=true`인 **사람과 모델 모두가 읽을 수 있는 텍스트**로 돌려줍니다. 원인별로 다음 행동 힌트를 덧붙입니다.

| 실패 | 감지 위치 | 응답 예 |
| --- | --- | --- |
| 범위 밖 값 / 없는 모델명 | MCP 인자 검증 (호출 전) | `checkpoint: Input should be 'sd_xl_base_1.0.safetensors', …` |
| 필수값 누락 / 모르는 파라미터 | `mapper.render` | `파라미터 오류: 알 수 없는 파라미터 ['sampler']. 사용 가능: […]` |
| 그래프 검증 실패 (HTTP 400) | `/prompt` 응답의 `node_errors` | `- 노드 4 (CheckpointLoaderSimple): Value not in list …` + `list_models` 힌트 |
| 실행 중 VRAM 부족 | WS `execution_error` | `KSampler 노드에서 오류: … (out of memory)` + "width/height를 1024 이하로…" |
| ComfyUI 미기동 | WS 연결 / HTTP | `ComfyUI WebSocket(…) 연결 실패` + `COMFY_URL` 확인 힌트 |
| 타임아웃 | `asyncio.wait_for` | "`get_job(prompt_id='…')`로 이어서 확인할 수 있습니다" |

데모(스크린샷 04, mock ComfyUI의 VRAM 한도 재현)에서는 2048×2048 요청이 OOM으로 실패하자, 힌트를 따라 1024×1024로 재시도해 성공하는 흐름을 보여줍니다.

## 9. Mock ComfyUI

`mock_comfyui/`는 GPU 없이 개발, 테스트, 데모하기 위한 **API 호환 mock**입니다. 서버 코드와 테스트는 실제 ComfyUI와 똑같은 프로토콜로 mock과 통신합니다.

- **엔드포인트:** `POST /prompt`, `GET /history[/{id}]`, `GET /queue`, `GET /view`, `POST /upload/image`, `GET /object_info[/{class}]`, `GET /system_stats`, `WS /ws?clientId=`
- **이벤트 순서와 페이로드 형식:** ComfyUI와 같습니다(`status` → `execution_start` → `execution_cached` → `executing` × N → `progress` × steps → 바이너리 프리뷰 → `executed` → `execution_success` → `executing(null)`).
- **재현하는 시나리오**

| 조건 | 동작 |
| --- | --- |
| 설치되지 않은 체크포인트 | HTTP 400 + `node_errors` (`value_not_in_list`) |
| 업로드되지 않은 입력 이미지 | HTTP 400 (`Invalid image file`) |
| `width × height > 1536²` | 샘플링 3스텝째에 `execution_error` (`torch.OutOfMemoryError`) |
| 직전 작업과 같은 체크포인트 | 로더 노드가 `execution_cached`로 보고됨 |
| 여러 작업 동시 요청 | 단일 큐로 순차 처리, `queue_remaining` 브로드캐스트 |

- **이미지:** 프롬프트 키워드(sunset, night, ocean, forest, desert, snow, cyberpunk 등)로 팔레트를 고르고, seed로 지형을 결정하는 절차적 풍경입니다. 같은 seed면 같은 이미지가 나오고, `cfg`, `steps`가 대비, 선명도에 반영됩니다. 왼쪽 아래에 `ComfyUI mock` 표시가 들어갑니다.

```bash
python -m mock_comfyui.server --port 8188 --step-delay 0.12   # 스텝당 지연(초)
```

## 10. 테스트

설계 문서에서 정한 세 층으로 검증합니다.

| 층 | 파일 | 개수 | 내용 |
| --- | --- | --- | --- |
| 단위 | `tests/test_mapper.py` | 11 | 제목, `class#n` 색인, 값 치환, 원본 불변, 64 정렬, 클램프, 랜덤 seed, 필수/미지 파라미터, 스키마, 잘못된 target의 기동 실패, ID 재번호 내성 |
| 단위 + 통합 | `tests/test_runner.py` | 9 | 스크립트된 이벤트 시퀀스(타 클라이언트 이벤트, 바이너리 프레임 포함), 진행률 단조성, 실행 에러, 검증 에러 포맷, mock 대상 end-to-end, 400 검증 실패, OOM, 타임아웃, **WS 끊김 → /history 폴백**, ComfyUI 미기동 |
| 프로토콜 | `tests/test_server.py` | 8 | 인메모리 MCP 클라이언트로 tools/list 스키마(범위, enum, `ctx` 비노출), 썸네일 크기, 진행률 알림, 범위 위반 거부, OOM 힌트, 업로드 → img2img, submit/get_job, resources |

```bash
pytest -v
```

통합 테스트는 세션 픽스처로 mock ComfyUI를 빈 포트에 띄워(uvicorn, 실제 HTTP와 WebSocket 사용) 진행합니다. 외부 의존성이 없어 CI에서도 그대로 돌아갑니다.

이 밖에 MCP Inspector와 `scripts/demo_client.py`(실제 stdio 서브프로세스)로 프로토콜 수준 동작을 확인했습니다.

## 11. 스크린샷

> 모두 mock ComfyUI를 대상으로 촬영했습니다. MCP 서버, 프로토콜, Inspector는 모두 실제 구성 요소입니다.

### Inspector: YAML이 tool 폼이 된다

YAML의 `description`이 placeholder로, `default`가 초깃값으로 표시되고, 필수 항목에는 `*`가 붙습니다.

![tools](docs/screenshots/01_inspector_tools_schema.png)

### 설치된 모델이 enum으로

`choices_from`가 `/object_info`로 채운 선택지입니다. 목록에 없는 모델은 호출 전에 거부됩니다.

![enum](docs/screenshots/02_checkpoint_enum_from_object_info.png)

### 생성 결과

썸네일(image 콘텐츠)과 원본 경로, 해상도, 용량, seed, resource URI입니다.

![result](docs/screenshots/03_generate_result_thumbnail.png)

### 실패 + 재시도 힌트

![oom](docs/screenshots/05_oom_error_with_hint.png)

### 실제 stdio 세션 (자연어 에이전트 흐름 재현)

initialize → tools/list → 진행률이 0→100으로 증가하며 생성 → OOM 실패 → 힌트대로 재시도 성공 → enum 위반 사전 차단.

![demo](docs/screenshots/04_stdio_demo_progress_retry.png)

### Resource 읽기 / 테스트 / 결과물

![resource](docs/screenshots/06_resource_workflow_yaml.png)

![pytest](docs/screenshots/07_pytest_28_passed.png)

![gallery](docs/screenshots/08_output_gallery.png)

### 측정값 (이 저장소에서 실측, mock ComfyUI 기준)

| 항목 | 값 | 근거 |
| --- | --- | --- |
| 응답당 이미지 크기 | 원본 PNG 767KB → 썸네일 **15KB (−98%)** | [`docs/demo_session.log`](docs/demo_session.log) |
| 자동 테스트 | **28건 통과** | [`docs/pytest_output.log`](docs/pytest_output.log) |
| 워크플로 추가 비용 | API JSON + YAML 1장, **코드 변경 0줄** | `workflows/` |

## 12. 핵심 설계 결정

| 결정 | 선택 | 기각한 대안 | 이유 |
| --- | --- | --- | --- |
| Tool 추상화 수준 | 템플릿 + 의미 파라미터 | `queue_prompt(workflow_json)` 하나 | LLM이 그래프를 조립하면 링크 누락이나 잘못된 노드 ID로 실패하기 쉽고 입력이 길어집니다. 파라미터만 노출하면 모델이 다룰 입력이 줄고 설명도 짧아집니다 |
| 실행 방식 | 동기 블로킹 + progress 알림 (기본), 잡 방식은 옵션 | 폴링 전용 잡 방식 | 이미지 한 장은 20~60초라 한 번의 호출로 끝내는 편이 모델과 사용자 모두 편합니다 |
| 결과 형태 | 512px 썸네일 + 원본 경로/resource | 원본 PNG 전체 base64 | 1024² PNG는 약 800KB로 컨텍스트를 낭비합니다. 모델은 썸네일로 판단합니다 |
| 노드 식별 | `_meta.title` → `class_type#n` | 노드 ID 하드코딩 | ComfyUI에서 다시 저장해도 매핑이 유지됩니다 |
| 에러 처리 | `isError=true` 텍스트 + 힌트 | 예외 전파 | 모델이 원인을 보고 파라미터를 바꿔 재시도할 수 있어야 합니다 |
| 스키마 생성 | YAML → 동적 함수 시그니처 → FastMCP | 스키마 수동 작성 / `**kwargs` | 스키마와 런타임 검증이 한곳에서 나오고, 둘이 어긋날 일이 없습니다 |
| 로깅 | stderr + 파일, stdout은 JSON-RPC 전용 | `print` | stdio 전송에서 stdout에 한 줄만 섞여도 프로토콜이 깨집니다 |

## 13. 설계 문서 대비 구현에서 보완한 점

설계 문서([`doc/`](doc/))의 결정은 모두 그대로 구현했고, 구현하고 검증하는 과정에서 드러난 문제를 아래처럼 보완했습니다.

1. **워크플로별 tool의 타입 시그니처를 동적으로 생성.** 문서 §6.3의 `**params` 방식은 스키마가 비어 모델이 인자를 알 수 없습니다. YAML `params`로 `inspect.Signature`와 `Annotated[type, Field(ge, le, description)]`를 만들어 FastMCP에 등록했습니다. enum은 `Literal[...]`로 표현합니다.
2. **진행률 단조 증가 정규화.** [7장](#7-진행률-중계-설계) 참고.
3. **WebSocket 정상 종료 버그 수정.** 테스트 중 발견했습니다. close frame을 받고 닫힌 소켓은 예외 없이 `async for`를 끝내기 때문에, 미완료 작업을 "완료, 이미지 0장"으로 보고하고 있었습니다. 이제 `_consume`이 종료 이벤트를 받았는지 반환하고, 받지 못했으면 `/history` 폴링으로 넘어갑니다.
4. **썸네일 PNG → JPEG q85.** 확산 모델 출력은 노이즈가 많아 512px PNG도 약 170KB였습니다. JPEG로 바꿔 약 15KB가 됐습니다.
5. **stdout 보호 구현.** 원래 stdout을 `stdio_server(stdout=…)`에 직접 넘기고 `sys.stdout`은 stderr로 돌렸습니다. 의존 라이브러리의 `print()`가 JSON-RPC 스트림을 오염시킬 수 없습니다.
6. **에러 → 행동 힌트 매핑, 알 수 없는 파라미터 거부, `outputs` 기동 검증, resource 경로 탈출 차단**을 추가했습니다.
7. **`get_job`의 `/queue` 조회.** 미완료 작업이 대기열 몇 번째인지, 실행 중인지 알려줍니다.
8. **SDK 버전 고정.** `mcp` 2.x에서 `FastMCP`가 `MCPServer`로 바뀌어 `mcp>=1.20,<2`로 고정했습니다.

## 14. 설정과 운영

| 환경변수 | 기본값 | 설명 |
| --- | --- | --- |
| `COMFY_URL` | `http://127.0.0.1:8188` | ComfyUI 주소 (원격 GPU 서버 가능) |
| `COMFYUI_MCP_WORKFLOWS` | `<repo>/workflows` | 템플릿 폴더 |
| `COMFYUI_MCP_OUTPUT_DIR` | `~/comfyui-mcp-outputs` | 원본 PNG와 `comfyui-mcp.log` 저장 위치 |
| `COMFYUI_MCP_TIMEOUT` | `600` | 동기 생성 최대 대기 시간(초). 초과 시 `get_job`으로 이어받기 |

운영상 주의점:

- **타임아웃 계층:** HTTP 30초(`/view` 60초) < WS 전체 600초 < 클라이언트 tool 타임아웃 순으로 유지합니다.
- **동시성:** ComfyUI는 단일 큐라 동시에 호출해도 순차 처리됩니다. 대기 순번은 진행률 메시지와 `get_job`으로 노출됩니다.
- **세션 관리:** `client_id`는 서버 프로세스당 하나로 고정해, ComfyUI 쪽 세션이 쌓이지 않게 합니다.
- **원격 ComfyUI:** `COMFY_URL`만 바꾸면 됩니다. 여러 클라이언트가 공유하는 구성(Streamable HTTP 전송)은 [로드맵](#17-로드맵)에 있습니다.

## 15. 트러블슈팅

| 증상 | 원인 / 해결 |
| --- | --- |
| `ComfyUI WebSocket(...) 연결 실패` | ComfyUI가 실행 중인지, `COMFY_URL`이 맞는지 확인하세요. 개발 중이라면 `python -m mock_comfyui.server` |
| `checkpoint`에 enum이 없음 | 서버 기동 시 ComfyUI가 꺼져 있으면 enum 없이 시작합니다(경고 로그만 남김). ComfyUI를 켠 뒤 서버를 재시작하세요 |
| `Value not in list` | 설치되지 않은 모델입니다. `list_models`로 파일명을 확인하세요 |
| 클라이언트에서 프로토콜 파싱 오류 | 커스텀 코드가 stdout에 쓰고 있는지 확인하세요. 서버는 `sys.stdout`을 stderr로 돌리지만, C 확장이 fd 1에 직접 쓰는 경우는 막지 못합니다 |
| `ModuleNotFoundError: mcp.server.fastmcp` | `mcp` 2.x가 설치된 경우입니다. `pip install "mcp<2"` |
| 서버 로그 | `~/comfyui-mcp-outputs/comfyui-mcp.log` (또는 `COMFYUI_MCP_OUTPUT_DIR`) |

## 16. 디렉터리 구조

```text
comfyui_mcp/
├── src/comfyui_mcp/
│   ├── server.py        # FastMCP 인스턴스, 동적 tool 등록, 결과/에러 포장, stdio 보호, 엔트리포인트
│   ├── mapper.py        # WorkflowTemplate: 색인·치환·스키마
│   ├── runner.py        # ComfyRunner: WS 이벤트 소비·진행률·/history 폴백
│   ├── client.py        # ComfyClient: HTTP API 래퍼
│   └── images.py        # 썸네일
├── workflows/           # *.yaml (매핑) + *.api.json (ComfyUI API 그래프)
├── mock_comfyui/        # API 호환 mock 서버 + 절차적 렌더러
├── tests/               # test_mapper · test_runner · test_server (+ conftest: mock 픽스처)
├── scripts/
│   ├── demo_client.py       # 실제 stdio 전송 end-to-end 데모
│   ├── capture_inspector.py # Playwright로 Inspector 스크린샷
│   ├── render_terminal.py   # ANSI 로그 → 터미널 PNG
│   └── make_gallery.py      # 결과물 갤러리
├── docs/
│   ├── screenshots/     # 포트폴리오 스크린샷 8장
│   ├── gallery_src/     # 갤러리 원본
│   ├── demo_session.log
│   └── pytest_output.log
├── doc/                 # 설계 문서
└── pyproject.toml
```

### 스크린샷 재생성

```bash
python -m mock_comfyui.server --port 8188 &
DANGEROUSLY_OMIT_AUTH=true MCP_AUTO_OPEN_ENABLED=false \
  npx @modelcontextprotocol/inspector -e COMFY_URL=http://127.0.0.1:8188 python -m comfyui_mcp.server &
python -m playwright install chromium
python scripts/capture_inspector.py --out docs/screenshots          # 01–03, 05, 06
python scripts/demo_client.py --log docs/demo_session.log
python scripts/render_terminal.py docs/demo_session.log docs/screenshots/04_stdio_demo_progress_retry.png
pytest -v --color=yes > docs/pytest_output.log
python scripts/render_terminal.py docs/pytest_output.log docs/screenshots/07_pytest_28_passed.png --title "pytest -v"
python scripts/make_gallery.py docs/gallery_src docs/screenshots/08_output_gallery.png
```

## 17. 로드맵

- [ ] Streamable HTTP 전송: GPU 서버에 두고 여러 클라이언트가 공유, `OUTPUT_DIR` 대신 `/view` URL 반환
- [ ] LoRA / ControlNet 템플릿 (`list_models`는 이미 지원)
- [ ] 실제 GPU 환경에서 tool 호출 성공률, 재시도 횟수 측정
- [ ] 실제 GPU 환경에서 썸네일 크기와 생성 시간 측정
- [ ] 중간 프리뷰(바이너리 프레임)를 진행률 알림에 첨부
- [ ] 생성 취소 tool (`/interrupt`)

---

**Author** Dongwon Lee, [wodbow12](https://github.com/wodbow12)  
**License** [MIT](LICENSE)
