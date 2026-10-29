import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from mock_comfyui.server import create_app

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / "workflows"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def mock_comfy(tmp_path_factory):
    """Mock ComfyUI on a real port (HTTP + WebSocket) in a background thread."""
    root = tmp_path_factory.mktemp("comfy")
    port = _free_port()
    app = create_app(root, step_delay=0.01)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("mock ComfyUI did not start")
        time.sleep(0.05)
    yield {"url": f"http://127.0.0.1:{port}", "root": root, "state": app.state.mock}
    server.should_exit = True
    th.join(5)
