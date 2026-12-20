"""Tests for 4K vision image downscaling guard and LM Studio (Plan B) lifecycle controller + APIs."""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image

from src.brain.providers import prepare_vision_image
from src.ops.local_llm import LMStudioController
from src.web_ui.server import create_app


def test_prepare_vision_image_downscales_4k_and_preserves_small_images() -> None:
    # 4K phone photo (3840x2160) -> downscaled to max edge 1280px JPEG
    buf_4k = io.BytesIO()
    Image.new("RGB", (3840, 2160), color=(240, 240, 240)).save(buf_4k, format="PNG")
    out_bytes, out_mime = prepare_vision_image(buf_4k.getvalue(), "image/png", max_edge=1280)
    assert out_mime == "image/jpeg"
    with Image.open(io.BytesIO(out_bytes)) as resized:
        assert max(resized.size) == 1280
        assert resized.size == (1280, 720)

    # Small crisp screenshot (640x480) -> kept untouched
    buf_small = io.BytesIO()
    Image.new("RGB", (640, 480), color=(255, 255, 255)).save(buf_small, format="PNG")
    raw_small = buf_small.getvalue()
    out_s, mime_s = prepare_vision_image(raw_small, "image/png", max_edge=1280)
    assert out_s == raw_small
    assert mime_s == "image/png"


def test_lm_studio_controller_load_eject_and_stop_lifecycle(monkeypatch: Any) -> None:
    state = {"server": False, "loaded": False}

    def fake_run_lms(self: LMStudioController, args: list[str], *, timeout: float = 30.0) -> tuple[bool, str]:
        cmd = " ".join(args)
        if cmd == "daemon up":
            return True, "LM Studio started"
        if cmd == "server start":
            state["server"] = True
            return True, "Success! Server is now running on port 1234"
        if args[0] == "load":
            state["loaded"] = True
            return True, "Loaded qwen/qwen2.5-vl-7b"
        if cmd == "unload --all":
            state["loaded"] = False
            return True, "Unloaded all models"
        if cmd == "server stop":
            state["server"] = False
            return True, "Stopped"
        if cmd == "daemon down":
            return True, "Daemon stopped"
        if args[:2] == ["ps", "--json"]:
            if state["loaded"]:
                return True, json.dumps(
                    [
                        {
                            "identifier": "qwen/qwen2.5-vl-7b",
                            "modelKey": "qwen/qwen2.5-vl-7b",
                            "architecture": "qwen2vl",
                            "vision": True,
                            "contextLength": 4096,
                        }
                    ]
                )
            return True, "[]"
        if args[0] == "ls":
            return True, json.dumps(
                [
                    {
                        "type": "llm",
                        "modelKey": "qwen/qwen2.5-vl-7b",
                        "displayName": "Qwen2.5 VL 7B",
                        "vision": True,
                        "sizeBytes": 6037411994,
                    },
                    {"type": "embedding", "modelKey": "text-embedding-nomic-embed-text-v1.5"},
                ]
            )
        return True, ""

    def fake_probe(self: LMStudioController, timeout: float = 1.5) -> tuple[bool, list[str]]:
        # Notice LM Studio's /v1/models lists downloaded models even when unloaded!
        return state["server"], ["qwen/qwen2.5-vl-7b"] if state["server"] else []

    monkeypatch.setattr(LMStudioController, "_run_lms", fake_run_lms)
    monkeypatch.setattr(LMStudioController, "_probe_http_models", fake_probe)

    ctrl = LMStudioController("http://127.0.0.1:1234/v1", lms_path="C:\\fake\\lms.exe", gui_path="C:\\fake\\LM Studio.exe")

    # 1) Start & load Qwen2.5-VL-7B
    r_load = ctrl.start_and_load("qwen/qwen2.5-vl-7b", context_length=4096, gpu="max")
    assert r_load["ok"] is True
    assert r_load["status"]["server_running"] is True
    assert r_load["status"]["loaded_count"] == 1
    assert r_load["status"]["loaded_models"][0]["vision"] is True

    # 2) Eject (unload) -> loaded_count MUST drop to 0 even though /v1/models still lists downloaded models!
    r_un = ctrl.unload_all()
    assert r_un["ok"] is True
    assert r_un["status"]["server_running"] is True
    assert r_un["status"]["loaded_count"] == 0

    # 3) Stop server -> server_running drops to False
    r_stop = ctrl.stop_server()
    assert r_stop["ok"] is True
    assert r_stop["status"]["server_running"] is False
    assert r_stop["status"]["loaded_count"] == 0


def test_local_llm_web_ui_endpoints_sync_settings_yaml(tmp_path: Path, monkeypatch: Any) -> None:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")

    state = {"server": False, "loaded": False}

    def fake_status(self: LMStudioController, *, include_downloaded: bool = True) -> dict[str, Any]:
        return {
            "installed": True,
            "lms_path": "C:\\fake\\lms.exe",
            "gui_path": "C:\\fake\\LM Studio.exe",
            "base_url": self.base_url,
            "server_running": state["server"],
            "loaded_models": (
                [{"identifier": "qwen/qwen2.5-vl-7b", "model_key": "qwen/qwen2.5-vl-7b", "vision": True, "context_length": 4096}]
                if state["loaded"]
                else []
            ),
            "loaded_count": 1 if state["loaded"] else 0,
            "downloaded_models": [{"model_key": "qwen/qwen2.5-vl-7b", "display_name": "Qwen2.5 VL 7B", "vision": True, "size_gb": 5.62}],
            "recommended_model": "qwen/qwen2.5-vl-7b",
        }

    def fake_load(self: LMStudioController, model_key: str, **_kwargs: Any) -> dict[str, Any]:
        state["server"] = True
        state["loaded"] = True
        return {"ok": True, "message": "ok", "status": self.get_status()}

    def fake_stop(self: LMStudioController) -> dict[str, Any]:
        state["server"] = False
        state["loaded"] = False
        return {"ok": True, "message": "stopped", "status": self.get_status()}

    monkeypatch.setattr(LMStudioController, "get_status", fake_status)
    monkeypatch.setattr(LMStudioController, "start_and_load", fake_load)
    monkeypatch.setattr(LMStudioController, "stop_server", fake_stop)

    client = TestClient(create_app(project_root=tmp_path))

    # Load + move_to_top -> enables local channel and puts it #1
    r1 = client.post(
        "/api/local-llm/load",
        json={"model_key": "qwen/qwen2.5-vl-7b", "enable_channel": True, "move_to_top": True},
    )
    assert r1.status_code == 200 and r1.json()["ok"] is True
    provs = client.get("/api/providers").json()["providers"]
    assert provs[0]["protocol"] == "local_reserved"
    assert provs[0]["enabled"] is True
    assert provs[0]["supports_vision"] is True

    # Stop -> disables local channel so router cleanly falls back to cloud APIs
    r2 = client.post("/api/local-llm/stop", json={"disable_channel": True})
    assert r2.status_code == 200 and r2.json()["ok"] is True
    provs_after = client.get("/api/providers").json()["providers"]
    assert provs_after[0]["enabled"] is False
