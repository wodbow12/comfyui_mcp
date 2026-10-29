"""Thin async wrapper around the ComfyUI HTTP API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx


class ComfyAPIError(RuntimeError):
    pass


class ComfyClient:
    KIND_MAP = {
        "checkpoint": ("CheckpointLoaderSimple", "ckpt_name"),
        "lora": ("LoraLoader", "lora_name"),
        "vae": ("VAELoader", "vae_name"),
        "controlnet": ("ControlNetLoader", "control_net_name"),
    }

    def __init__(self, base_url: str = "http://127.0.0.1:8188", timeout: float = 30):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _http(self, timeout: float | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.base_url, timeout=timeout or self.timeout)

    # --- queue / history ------------------------------------------------
    async def queue_prompt(self, graph: dict, client_id: str) -> httpx.Response:
        async with self._http() as http:
            return await http.post("/prompt", json={"prompt": graph, "client_id": client_id})

    async def history(self, prompt_id: str) -> dict | None:
        """Return the history entry for prompt_id, or None if it has not finished."""
        async with self._http() as http:
            r = await http.get(f"/history/{prompt_id}")
            r.raise_for_status()
            return r.json().get(prompt_id)

    async def queue_status(self) -> dict:
        async with self._http() as http:
            r = await http.get("/queue")
            r.raise_for_status()
            return r.json()

    async def view(self, image: dict) -> bytes:
        params = {k: image.get(k, "") for k in ("filename", "subfolder", "type")}
        async with self._http(60) as http:
            r = await http.get("/view", params=params)
            r.raise_for_status()
            return r.content

    # --- models / uploads -----------------------------------------------
    async def list_models(self, kind: str) -> list[str]:
        if kind not in self.KIND_MAP:
            raise ComfyAPIError(f"kind 는 {list(self.KIND_MAP)} 중 하나여야 합니다")
        cls, inp = self.KIND_MAP[kind]
        return await self.input_choices(cls, inp)

    async def input_choices(self, node_class: str, input_name: str) -> list[str]:
        async with self._http() as http:
            r = await http.get(f"/object_info/{node_class}")
            r.raise_for_status()
            info: dict[str, Any] = r.json()
        if node_class not in info:
            return []  # custom node not installed
        inputs = info[node_class]["input"]
        spec = inputs.get("required", {}).get(input_name) or inputs.get("optional", {}).get(input_name)
        if not spec or not isinstance(spec[0], list):
            return []
        return spec[0]  # [choices, {options}] layout

    async def upload(self, filename: str, data: bytes) -> str:
        async with self._http(60) as http:
            r = await http.post(
                "/upload/image",
                files={"image": (filename, data)},
                data={"overwrite": "true"},
            )
        if r.status_code != 200:
            raise ComfyAPIError(f"업로드 실패 (HTTP {r.status_code}): {r.text[:200]}")
        body = r.json()
        return f"{body['subfolder']}/{body['name']}" if body.get("subfolder") else body["name"]

    async def upload_file(self, path: Path) -> str:
        return await self.upload(path.name, path.read_bytes())
