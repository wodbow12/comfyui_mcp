"""Mock ComfyUI server for development and demos without a GPU.

Implements the subset of the ComfyUI API the MCP server uses, with the same
payload shapes and WebSocket event order as ComfyUI:

    POST /prompt  GET /history[/{id}]  GET /queue  GET /view  POST /upload/image
    GET /object_info[/{class}]  GET /system_stats  WS /ws?clientId=...

Behaviours worth demoing:
  * unknown model / missing input image -> HTTP 400 + node_errors (validation)
  * width*height > 1536*1536             -> execution_error "out of memory" mid-sampling
  * same checkpoint as previous job      -> execution_cached for the loader node

Run:  python -m mock_comfyui.server --port 8188
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import struct
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from PIL import Image
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from .art import badge, render_img2img, render_landscape

MODELS = {
    "CheckpointLoaderSimple": ("ckpt_name", ["sd_xl_base_1.0.safetensors", "juggernautXL_v9.safetensors",
                                             "dreamshaperXL_turbo.safetensors"]),
    "LoraLoader": ("lora_name", ["add-detail-xl.safetensors", "pixel-art-xl.safetensors"]),
    "VAELoader": ("vae_name", ["sdxl_vae.safetensors"]),
    "ControlNetLoader": ("control_net_name", ["controlnet-canny-sdxl-1.0.safetensors"]),
}
KNOWN_NODES = {"KSampler", "CheckpointLoaderSimple", "EmptyLatentImage", "CLIPTextEncode", "VAEDecode",
               "VAEEncode", "SaveImage", "LoadImage", "LoraLoader", "VAELoader", "ControlNetLoader"}
OOM_PIXELS = 1536 * 1536


class MockComfy:
    def __init__(self, root: Path, step_delay: float = 0.12):
        self.root = root
        self.out_dir = root / "output"
        self.in_dir = root / "input"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.in_dir.mkdir(parents=True, exist_ok=True)
        self.step_delay = step_delay
        self.sockets: dict[str, WebSocket] = {}
        self.queue: asyncio.Queue = asyncio.Queue()
        self.pending: list[tuple[int, str, dict, dict]] = []
        self.running: tuple[int, str, dict, dict] | None = None
        self.history: dict[str, dict] = {}
        self.number = 0
        self.counter = 0
        self.last_ckpt: str | None = None

    # --- websocket fan-out ------------------------------------------------
    async def send(self, client_id: str | None, type_: str, data: dict) -> None:
        targets = [self.sockets[client_id]] if client_id in self.sockets else []
        for ws in targets:
            try:
                await ws.send_text(json.dumps({"type": type_, "data": data}))
            except Exception:  # client went away
                self.sockets.pop(client_id, None)

    async def broadcast_status(self) -> None:
        remaining = len(self.pending) + (1 if self.running else 0)
        for cid in list(self.sockets):
            await self.send(cid, "status", {"status": {"exec_info": {"queue_remaining": remaining}}})

    # --- validation (mirrors ComfyUI's 400 response) ----------------------
    def validate(self, graph: dict) -> dict | None:
        node_errors = {}
        for nid, node in graph.items():
            cls = node.get("class_type")
            errs = []
            if cls not in KNOWN_NODES:
                errs.append({"type": "invalid_prompt", "message": f"Cannot execute because node {cls} does not exist.",
                             "details": f"Node ID '#{nid}'"})
            elif cls in MODELS:
                inp, choices = MODELS[cls]
                v = node["inputs"].get(inp)
                if v not in choices:
                    errs.append({"type": "value_not_in_list", "message": "Value not in list",
                                 "details": f"{inp}: '{v}' not in {choices}"})
            elif cls == "LoadImage":
                if not (self.in_dir / node["inputs"].get("image", "")).is_file():
                    errs.append({"type": "custom_validation_failed", "message": "Invalid image file",
                                 "details": f"image - Invalid image file: {node['inputs'].get('image')}"})
            if errs:
                node_errors[nid] = {"errors": errs, "dependent_outputs": [k for k, n in graph.items()
                                                                         if n["class_type"] == "SaveImage"],
                                    "class_type": cls}
        if not any(n.get("class_type") == "SaveImage" for n in graph.values()):
            return {"error": {"type": "prompt_no_outputs", "message": "Prompt has no outputs", "details": ""},
                    "node_errors": {}}
        if node_errors:
            return {"error": {"type": "prompt_outputs_failed_validation",
                              "message": "Prompt outputs failed validation", "details": "", "extra_info": {}},
                    "node_errors": node_errors}
        return None

    # --- execution ----------------------------------------------------------
    @staticmethod
    def topo_order(graph: dict) -> list[str]:
        order, seen = [], set()

        def visit(nid):
            if nid in seen:
                return
            seen.add(nid)
            for v in graph[nid]["inputs"].values():
                if isinstance(v, list) and len(v) == 2 and str(v[0]) in graph:
                    visit(str(v[0]))
            order.append(nid)

        for nid in graph:
            visit(nid)
        return order

    async def worker(self) -> None:
        while True:
            item = await self.queue.get()
            self.pending.remove(item)
            self.running = item
            try:
                await self.execute(*item)
            finally:
                self.running = None
                await self.broadcast_status()

    async def execute(self, number: int, prompt_id: str, graph: dict, extra: dict) -> None:
        cid = extra.get("client_id")
        messages = []

        async def emit(t, d):
            d = {**d, "prompt_id": prompt_id}
            messages.append([t, {**d, "timestamp": int(time.time() * 1000)}])
            await self.send(cid, t, d)

        await self.broadcast_status()
        await emit("execution_start", {})
        order = self.topo_order(graph)
        by_cls = lambda c: next((n for n in graph.values() if n["class_type"] == c), None)  # noqa: E731
        ckpt_node = next((k for k, n in graph.items() if n["class_type"] == "CheckpointLoaderSimple"), None)
        ckpt = graph[ckpt_node]["inputs"]["ckpt_name"] if ckpt_node else None
        cached = [ckpt_node] if ckpt_node and ckpt == self.last_ckpt else []
        await emit("execution_cached", {"nodes": cached})

        outputs: dict[str, dict] = {}
        latent = by_cls("EmptyLatentImage")
        sampler_inputs = by_cls("KSampler")["inputs"]
        for nid in order:
            if nid in cached:
                continue
            node = graph[nid]
            cls = node["class_type"]
            await self.send(cid, "executing", {"node": nid, "display_node": nid, "prompt_id": prompt_id})
            if cls == "CheckpointLoaderSimple":
                await asyncio.sleep(self.step_delay * 6)  # "loading model"
                self.last_ckpt = ckpt
            elif cls == "KSampler":
                steps = int(sampler_inputs["steps"])
                w, h = (latent["inputs"]["width"], latent["inputs"]["height"]) if latent else (1024, 1024)
                for i in range(1, steps + 1):
                    await asyncio.sleep(self.step_delay)
                    if w * h > OOM_PIXELS and i == min(3, steps):
                        err = {"node_id": nid, "node_type": cls, "executed": order[: order.index(nid)],
                               "exception_message": (
                                   f"Allocation on device 0 would exceed allowed memory. (out of memory)\n"
                                   f"Currently allocated     : 7.21 GiB\nRequested               : "
                                   f"{w * h / 2**20 * 2.25:.2f} GiB\nDevice limit            : 8.00 GiB"),
                               "exception_type": "torch.OutOfMemoryError", "traceback": [],
                               "current_inputs": {}, "current_outputs": {}}
                        await emit("execution_error", err)
                        self.history[prompt_id] = self._history_entry(number, prompt_id, graph, extra, {},
                                                                     "error", messages)
                        return
                    await self.send(cid, "progress", {"value": i, "max": steps, "prompt_id": prompt_id, "node": nid})
                    if i == steps // 2 and cid in self.sockets:
                        await self._send_preview(cid)
            elif cls == "SaveImage":
                image = await asyncio.to_thread(self._render, graph, sampler_inputs, latent)
                self.counter += 1
                fname = f"{node['inputs'].get('filename_prefix', 'ComfyUI')}_{self.counter:05d}_.png"
                image.save(self.out_dir / fname, "PNG")
                info = {"images": [{"filename": fname, "subfolder": "", "type": "output"}]}
                outputs[nid] = info
                await emit("executed", {"node": nid, "display_node": nid, "output": info})
            else:
                await asyncio.sleep(self.step_delay * 1.5)

        await emit("execution_success", {})
        await self.send(cid, "executing", {"node": None, "prompt_id": prompt_id})
        self.history[prompt_id] = self._history_entry(number, prompt_id, graph, extra, outputs, "success", messages)

    def _render(self, graph: dict, sampler: dict, latent: dict | None) -> Image.Image:
        texts = [n for n in graph.values() if n["class_type"] == "CLIPTextEncode"]
        positive = graph[str(sampler["positive"][0])]["inputs"]["text"] if sampler.get("positive") else texts[0]["inputs"]["text"]
        seed, steps, cfg = int(sampler["seed"]), int(sampler["steps"]), float(sampler["cfg"])
        loader = next((n for n in graph.values() if n["class_type"] == "LoadImage"), None)
        if loader:
            src = Image.open(self.in_dir / loader["inputs"]["image"])
            img = render_img2img(src, positive, seed, float(sampler.get("denoise", 0.6)), steps, cfg)
            label = f"ComfyUI mock · img2img · denoise {float(sampler.get('denoise', 0.6)):.2f} · seed {seed}"
        else:
            w, h = latent["inputs"]["width"], latent["inputs"]["height"]
            img = render_landscape(positive, seed, w, h, steps, cfg)
            label = f"ComfyUI mock · seed {seed} · {steps} steps · cfg {cfg:g}"
        return badge(img, label)

    async def _send_preview(self, cid: str) -> None:
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (40, 40, 60)).save(buf, "PNG")
        # ComfyUI binary frame: uint32 event type (1=PREVIEW_IMAGE), uint32 format (2=PNG), payload
        try:
            await self.sockets[cid].send_bytes(struct.pack(">II", 1, 2) + buf.getvalue())
        except Exception:
            pass

    @staticmethod
    def _history_entry(number, prompt_id, graph, extra, outputs, status, messages) -> dict:
        return {"prompt": [number, prompt_id, graph, extra, list(outputs)], "outputs": outputs,
                "status": {"status_str": status, "completed": status == "success", "messages": messages},
                "meta": {k: {"node_id": k, "display_node": k} for k in outputs}}


def create_app(root: Path, step_delay: float = 0.12) -> Starlette:
    state = MockComfy(root, step_delay)

    async def post_prompt(request: Request):
        body = await request.json()
        graph = body.get("prompt") or {}
        if err := state.validate(graph):
            return JSONResponse(err, status_code=400)
        state.number += 1
        prompt_id = str(uuid.uuid4())
        item = (state.number, prompt_id, graph, {"client_id": body.get("client_id")})
        state.pending.append(item)
        await state.queue.put(item)
        await state.broadcast_status()
        return JSONResponse({"prompt_id": prompt_id, "number": state.number, "node_errors": {}})

    async def get_history(request: Request):
        pid = request.path_params.get("prompt_id")
        if pid is None:
            return JSONResponse(state.history)
        return JSONResponse({pid: state.history[pid]} if pid in state.history else {})

    async def get_queue(request: Request):
        fmt = lambda it: [it[0], it[1], it[2], it[3], []]  # noqa: E731
        return JSONResponse({"queue_running": [fmt(state.running)] if state.running else [],
                             "queue_pending": [fmt(i) for i in state.pending]})

    async def view(request: Request):
        q = request.query_params
        folder = {"output": state.out_dir, "input": state.in_dir}.get(q.get("type", "output"), state.out_dir)
        p = (folder / q.get("subfolder", "") / q.get("filename", "")).resolve()
        if folder.resolve() not in p.parents or not p.is_file():
            return Response(status_code=404)
        return Response(p.read_bytes(), media_type="image/png")

    async def upload_image(request: Request):
        form = await request.form()
        f = form.get("image")
        if f is None:
            return Response("no image", status_code=400)
        name = Path(f.filename).name
        data = await f.read()
        try:
            Image.open(io.BytesIO(data)).verify()
        except Exception:
            return Response("invalid image", status_code=400)
        (state.in_dir / name).write_bytes(data)
        return JSONResponse({"name": name, "subfolder": "", "type": "input"})

    def _object_info(cls: str) -> dict:
        if cls in MODELS:
            inp, choices = MODELS[cls]
            return {cls: {"input": {"required": {inp: [choices, {}]}}, "output": ["MODEL"], "name": cls,
                          "display_name": cls, "category": "loaders"}}
        if cls in KNOWN_NODES:
            return {cls: {"input": {"required": {}}, "name": cls, "display_name": cls}}
        return {}

    async def object_info(request: Request):
        cls = request.path_params.get("node_class")
        if cls:
            return JSONResponse(_object_info(cls))
        out = {}
        for c in KNOWN_NODES:
            out.update(_object_info(c))
        return JSONResponse(out)

    async def system_stats(request: Request):
        return JSONResponse({"system": {"os": os.name, "comfyui_version": "mock-0.3", "python_version": "3.x"},
                             "devices": [{"name": "mock:0 (no GPU)", "type": "cpu", "vram_total": 8 * 2**30}]})

    async def ws_endpoint(ws: WebSocket):
        await ws.accept()
        cid = ws.query_params.get("clientId") or uuid.uuid4().hex
        state.sockets[cid] = ws
        remaining = len(state.pending) + (1 if state.running else 0)
        await ws.send_text(json.dumps({"type": "status", "data": {
            "status": {"exec_info": {"queue_remaining": remaining}}, "sid": cid}}))
        try:
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            if state.sockets.get(cid) is ws:
                state.sockets.pop(cid, None)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(state.worker())
        yield
        task.cancel()

    app = Starlette(
        routes=[
            Route("/prompt", post_prompt, methods=["POST"]),
            Route("/history", get_history),
            Route("/history/{prompt_id}", get_history),
            Route("/queue", get_queue),
            Route("/view", view),
            Route("/upload/image", upload_image, methods=["POST"]),
            Route("/object_info", object_info),
            Route("/object_info/{node_class}", object_info),
            Route("/system_stats", system_stats),
            WebSocketRoute("/ws", ws_endpoint),
        ],
        lifespan=lifespan,
    )
    app.state.mock = state
    return app


def main() -> None:
    import uvicorn

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8188)
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parent / "data")
    ap.add_argument("--step-delay", type=float, default=float(os.environ.get("MOCK_STEP_DELAY", 0.12)))
    a = ap.parse_args()
    uvicorn.run(create_app(a.root, a.step_delay), host=a.host, port=a.port, log_level="info")


if __name__ == "__main__":
    main()
