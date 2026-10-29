import json

import pytest

from comfyui_mcp.client import ComfyClient
from comfyui_mcp.mapper import WorkflowTemplate
from comfyui_mcp.runner import ComfyRunner, JobResult

from .conftest import WORKFLOWS


class FakeWS:
    """Replays a scripted ComfyUI event sequence."""

    def __init__(self, events):
        self.events = events

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for e in self.events:
            yield e if isinstance(e, bytes) else json.dumps(e)


def ev(t, **data):
    return {"type": t, "data": data}


PID = "p-1"
SEQUENCE = [
    ev("status", status={"exec_info": {"queue_remaining": 3}}),
    ev("execution_start", prompt_id=PID),
    ev("executing", node="4", prompt_id=PID),
    ev("executing", node="3", prompt_id=PID),
    ev("progress", value=1, max=3, node="3", prompt_id=PID),
    ev("progress", value=99, max=99, node="3", prompt_id="someone-else"),  # other client's job
    b"\x00\x00\x00\x01\x00\x00\x00\x02\x89PNG...",  # binary preview frame
    ev("progress", value=2, max=3, node="3", prompt_id=PID),
    ev("progress", value=3, max=3, node="3", prompt_id=PID),
    ev("executed", node="9", output={"images": [{"filename": "a.png", "subfolder": "", "type": "output"}]},
       prompt_id=PID),
    ev("executed", node="77", output={"images": [{"filename": "not-mine.png"}]}, prompt_id=PID),
    ev("executing", node=None, prompt_id=PID),
    ev("progress", value=1, max=1, prompt_id=PID),  # after completion: must not be consumed
]


async def test_consume_event_sequence():
    runner = ComfyRunner(ComfyClient("http://x"))
    calls = []

    async def on_progress(v, total, msg):
        calls.append((v, total, msg))

    result = JobResult(PID)
    await runner._consume(FakeWS(SEQUENCE), result, ["9"], {"4": "Load Checkpoint", "3": "KSampler"}, on_progress)

    assert result.images == [{"filename": "a.png", "subfolder": "", "type": "output"}]
    assert result.error is None
    msgs = [m for _, _, m in calls]
    assert msgs[0] == "큐 대기 중 (앞에 2건)"
    assert "Load Checkpoint 실행 중" in msgs and "KSampler 실행 중" in msgs
    # sampler steps occupy the 10..90 band of one 0..100 scale
    assert [c for c in calls if c[2].startswith("샘플링")] == [
        (36.7, 100, "샘플링 1/3"), (63.3, 100, "샘플링 2/3"), (90.0, 100, "샘플링 3/3")
    ]
    assert calls[-1] == (100, 100, "완료")
    values = [v for v, _, _ in calls]
    assert values == sorted(values), "MCP progress must never decrease"
    assert all(total == 100 for _, total, _ in calls)


async def test_consume_execution_error():
    runner = ComfyRunner(ComfyClient("http://x"))
    result = JobResult(PID)
    await runner._consume(
        FakeWS([ev("execution_start", prompt_id=PID),
                ev("execution_error", prompt_id=PID, node_type="KSampler",
                   exception_message="CUDA out of memory")]),
        result, ["9"], {}, None,
    )
    assert result.error == "KSampler 노드에서 오류: CUDA out of memory"


def test_format_validation():
    body = {
        "error": {"message": "Prompt outputs failed validation"},
        "node_errors": {"4": {"class_type": "CheckpointLoaderSimple",
                              "errors": [{"message": "Value not in list", "details": "ckpt_name: 'x' not in [...]"}]}},
    }
    assert ComfyRunner._format_validation(body) == (
        "Prompt outputs failed validation\n"
        "- 노드 4 (CheckpointLoaderSimple): Value not in list ckpt_name: 'x' not in [...]"
    )


# --- against the mock ComfyUI over real HTTP + WebSocket --------------------

@pytest.fixture
def tmpl():
    return WorkflowTemplate(WORKFLOWS / "txt2img_sdxl.yaml")


async def test_run_end_to_end(mock_comfy, tmpl):
    runner = ComfyRunner(ComfyClient(mock_comfy["url"]))
    calls = []

    async def on_progress(v, t, m):
        calls.append((v, t, m))

    graph = tmpl.render({"prompt": "sunset over mountains", "steps": 5, "width": 512, "height": 512, "seed": 7})
    result = await runner.run(graph, tmpl.output_node_ids(), tmpl.node_titles(), on_progress)

    assert result.error is None, result.error
    assert len(result.images) == 1 and result.images[0]["filename"].startswith("mcp_txt2img_")
    assert [m for _, _, m in calls if m.startswith("샘플링")] == [f"샘플링 {i}/5" for i in range(1, 6)]
    assert calls[-1] == (100, 100, "완료")
    assert [v for v, _, _ in calls] == sorted(v for v, _, _ in calls)
    png = await runner.client.view(result.images[0])
    assert png[:8] == b"\x89PNG\r\n\x1a\n"


async def test_run_validation_error(mock_comfy, tmpl):
    runner = ComfyRunner(ComfyClient(mock_comfy["url"]))
    graph = tmpl.render({"prompt": "x", "checkpoint": "missing.safetensors"})
    result = await runner.run(graph, tmpl.output_node_ids(), tmpl.node_titles())
    assert "Value not in list" in result.error and "CheckpointLoaderSimple" in result.error


async def test_run_out_of_memory(mock_comfy, tmpl):
    runner = ComfyRunner(ComfyClient(mock_comfy["url"]))
    graph = tmpl.render({"prompt": "x", "width": 2048, "height": 2048, "steps": 5})
    result = await runner.run(graph, tmpl.output_node_ids(), tmpl.node_titles())
    assert result.error.startswith("KSampler 노드에서 오류") and "out of memory" in result.error


async def test_timeout_returns_prompt_id(mock_comfy, tmpl):
    runner = ComfyRunner(ComfyClient(mock_comfy["url"]))
    graph = tmpl.render({"prompt": "x", "steps": 60, "width": 512, "height": 512})
    result = await runner.run(graph, tmpl.output_node_ids(), tmpl.node_titles(), timeout=0.2)
    assert result.timed_out and result.prompt_id in result.error and "get_job" in result.error


async def test_ws_drop_falls_back_to_history(mock_comfy, tmpl, monkeypatch):
    """A WebSocket drop mid-job must not be reported as a failed generation."""
    runner = ComfyRunner(ComfyClient(mock_comfy["url"]), history_poll_interval=0.05)
    real_consume = runner._consume

    async def consume_then_drop(ws, *a, **kw):
        await ws.recv()  # take one event, then the network "breaks"
        await ws.close()
        return await real_consume(ws, *a, **kw)

    monkeypatch.setattr(runner, "_consume", consume_then_drop)
    calls = []

    async def on_progress(v, t, m):
        calls.append(m)

    graph = tmpl.render({"prompt": "ocean", "steps": 8, "width": 512, "height": 512})
    result = await runner.run(graph, tmpl.output_node_ids(), tmpl.node_titles(), on_progress, timeout=20)
    assert result.error is None, result.error
    assert len(result.images) == 1
    assert any("/history" in m for m in calls)


async def test_unreachable_comfyui():
    runner = ComfyRunner(ComfyClient("http://127.0.0.1:9"))
    result = await runner.run({}, [], {})
    assert "연결 실패" in result.error
