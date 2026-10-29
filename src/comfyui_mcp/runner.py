"""Job runner (design doc §5): queue a graph, follow WebSocket events, collect outputs."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import httpx
import websockets

from .client import ComfyClient

log = logging.getLogger("comfyui-mcp.runner")

ProgressFn = Callable[[float, float, str], Awaitable[None]]  # (progress, total, message)


@dataclass
class JobResult:
    prompt_id: str
    images: list[dict] = field(default_factory=list)  # {filename, subfolder, type}
    error: str | None = None
    timed_out: bool = False
    progress: float = 0.0  # last reported value on the 0..100 scale


class ComfyRunner:
    def __init__(self, client: ComfyClient, history_poll_interval: float = 1.0):
        self.client = client
        self.ws_url = client.base_url.replace("http", "ws", 1) + "/ws"
        # One client_id per server process so ComfyUI does not accumulate sessions.
        self.client_id = uuid.uuid4().hex
        self.history_poll_interval = history_poll_interval

    # --- queueing ---------------------------------------------------------
    async def queue(self, graph: dict) -> tuple[str | None, str | None]:
        """POST /prompt. Returns (prompt_id, error_text)."""
        try:
            r = await self.client.queue_prompt(graph, self.client_id)
        except httpx.HTTPError as e:
            return None, f"ComfyUI({self.client.base_url})에 연결할 수 없습니다: {e!r}"
        if r.status_code != 200:
            # ComfyUI reports validation failures as 400 + node_errors
            try:
                return None, self._format_validation(r.json())
            except ValueError:
                return None, f"/prompt 실패 (HTTP {r.status_code}): {r.text[:300]}"
        return r.json()["prompt_id"], None

    async def run(
        self,
        graph: dict,
        output_node_ids: list[str],
        node_titles: dict[str, str],
        on_progress: ProgressFn | None = None,
        timeout: float = 600,
    ) -> JobResult:
        """Queue the graph and consume WS events until completion."""
        try:
            ws = await websockets.connect(f"{self.ws_url}?clientId={self.client_id}", max_size=None)
        except (OSError, websockets.WebSocketException) as e:
            return JobResult("", error=f"ComfyUI WebSocket({self.ws_url}) 연결 실패: {e!r}")

        async with ws:
            # 1) open WS first, 2) then queue with the same client_id.
            #    Reversing the order loses the first events.
            prompt_id, err = await self.queue(graph)
            if err:
                return JobResult("", error=err)
            result = JobResult(prompt_id)
            try:
                await asyncio.wait_for(
                    self._follow(ws, result, output_node_ids, node_titles, on_progress),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                result.timed_out = True
                result.error = (
                    f"{timeout:g}초 내에 완료되지 않았습니다. 작업은 ComfyUI에서 계속 진행 중이며 "
                    f"get_job(prompt_id='{prompt_id}')로 이어서 확인할 수 있습니다."
                )
            return result

    async def _follow(self, ws, result, output_node_ids, node_titles, on_progress):
        try:
            finished = await self._consume(ws, result, output_node_ids, node_titles, on_progress)
        except websockets.ConnectionClosed:
            finished = False
        if not finished:
            # The socket dropped (with or without a close frame) before a terminal event.
            # A network hiccup must not be reported as a failed generation: follow /history instead.
            log.warning("WebSocket closed during %s; falling back to /history", result.prompt_id)
            if on_progress:
                await on_progress(result.progress, 100, "WebSocket 끊김 — /history로 결과 확인 중")
            await self._wait_history(result, output_node_ids)
            return
        if not result.error and not result.images:
            # e.g. every output node was served from cache: images only live in history
            await self._collect_from_history(result, output_node_ids)

    async def _consume(self, ws, result, output_node_ids, node_titles, on_progress) -> bool:
        """Consume events until a terminal one. Returns False if the stream ended first.

        Progress is mapped onto a single monotonic 0..100 scale: MCP requires progress to
        increase with every notification, but ComfyUI reports node order and sampler steps
        on different scales. Sampling dominates wall time, so it gets the 10..90 band;
        nodes before it share 0..10 and nodes after it 90..99.
        """
        total_nodes = max(len(node_titles), 1)
        done_nodes = 0
        sampling_done = False

        async def report(pct: float, message: str) -> None:
            result.progress = round(max(result.progress, min(pct, 100.0)), 1)
            if on_progress:
                await on_progress(result.progress, 100, message)

        async for raw in ws:
            if isinstance(raw, bytes):  # preview PNG frame
                continue
            msg = json.loads(raw)
            t, d = msg.get("type"), msg.get("data", {}) or {}

            # Ignore events that belong to other clients' jobs
            if d.get("prompt_id") not in (None, result.prompt_id):
                continue

            if t == "status":
                remaining = d.get("status", {}).get("exec_info", {}).get("queue_remaining", 0)
                if remaining > 1:
                    await report(0, f"큐 대기 중 (앞에 {remaining - 1}건)")

            elif t == "execution_start":
                await report(0, "실행 시작")

            elif t == "execution_cached":
                done_nodes += len(d.get("nodes", []))

            elif t == "executing":
                node = d.get("node")
                if node is None:  # whole graph finished
                    await report(100, "완료")
                    return True
                done_nodes += 1
                frac = done_nodes / total_nodes
                pct = 90 + frac * 9 if sampling_done else frac * 10
                await report(pct, f"{node_titles.get(node, node)} 실행 중")

            elif t == "progress":  # sampler steps: finest-grained progress
                if d.get("max"):
                    value, mx = d["value"], d["max"]
                    sampling_done = value >= mx
                    await report(10 + value / mx * 80, f"샘플링 {value}/{mx}")

            elif t == "executed":
                if d.get("node") in output_node_ids:
                    result.images.extend((d.get("output") or {}).get("images", []))

            elif t == "execution_success":
                await report(100, "완료")
                return True

            elif t in ("execution_error", "execution_interrupted"):
                result.error = (
                    f"{d.get('node_type', '?')} 노드에서 오류: "
                    f"{d.get('exception_message', '실행이 중단되었습니다')}".strip()
                )
                return True
        return False

    # --- /history fallback ----------------------------------------------
    async def _wait_history(self, result: JobResult, output_node_ids: list[str]) -> None:
        while True:
            if await self._collect_from_history(result, output_node_ids):
                return
            await asyncio.sleep(self.history_poll_interval)

    async def _collect_from_history(self, result: JobResult, output_node_ids: list[str]) -> bool:
        """Fill result from /history. Returns True when the job has finished."""
        entry = await self.client.history(result.prompt_id)
        if entry is None:
            return False
        status = entry.get("status", {})
        if status.get("status_str") == "error":
            result.error = self._format_history_error(status)
            return True
        for node_id in output_node_ids:
            result.images.extend(entry.get("outputs", {}).get(node_id, {}).get("images", []))
        return True

    @staticmethod
    def _format_history_error(status: dict) -> str:
        for name, data in status.get("messages", []):
            if name == "execution_error":
                return f"{data.get('node_type')} 노드에서 오류: {data.get('exception_message')}"
        return "실행 중 오류가 발생했습니다 (/history status=error)"

    @staticmethod
    def _format_validation(body: dict) -> str:
        lines = [body.get("error", {}).get("message", "워크플로 검증 실패")]
        for node_id, info in body.get("node_errors", {}).items():
            for e in info.get("errors", []):
                lines.append(
                    f"- 노드 {node_id} ({info.get('class_type')}): {e.get('message')} {e.get('details', '')}".rstrip()
                )
        return "\n".join(lines)
