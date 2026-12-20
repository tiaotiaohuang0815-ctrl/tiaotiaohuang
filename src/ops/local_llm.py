"""Local LM Studio (Plan B) lifecycle controller for instant load / Eject / Stop Server.

Wraps LM Studio's official `lms` CLI and local OpenAI-compatible HTTP endpoint (`http://127.0.0.1:1234/v1`)
so the Visual Control Panel can:
  - Inspect server state, downloaded models, and currently loaded VRAM models
  - Start the local server & load Qwen2.5-VL-7B onto Vulkan GPU (`--gpu max --context-length 4096`)
  - Eject all models from VRAM in 1 second (`lms unload --all`)
  - Stop the local server completely (`lms unload --all` + `lms server stop`)
  - Open the LM Studio desktop GUI window directly
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx


def _find_lms_executable() -> str:
    candidates = [
        Path.home() / ".lmstudio" / "bin" / "lms.exe",
        Path(os.getenv("LOCALAPPDATA", "")) / "Programs" / "LM Studio" / "resources" / "app" / ".webpack" / "lms.exe",
        Path(os.getenv("LOCALAPPDATA", "")) / "LM-Studio" / "resources" / "app" / ".webpack" / "lms.exe",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    found = shutil.which("lms")
    return found or ""


def _find_gui_executable() -> str:
    candidates = [
        Path(os.getenv("LOCALAPPDATA", "")) / "Programs" / "LM Studio" / "LM Studio.exe",
        Path(os.getenv("LOCALAPPDATA", "")) / "LM-Studio" / "LM Studio.exe",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return ""


class LMStudioController:
    """Manages local LM Studio server & model VRAM lifecycle cleanly on Windows."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:1234/v1",
        *,
        lms_path: str | None = None,
        gui_path: str | None = None,
    ) -> None:
        self.base_url = (base_url or "http://127.0.0.1:1234/v1").rstrip("/")
        self.lms_path = lms_path if lms_path is not None else _find_lms_executable()
        self.gui_path = gui_path if gui_path is not None else _find_gui_executable()

    def _run_lms(self, args: list[str], *, timeout: float = 30.0) -> tuple[bool, str]:
        if not self.lms_path:
            return False, "未检测到 LM Studio CLI (lms.exe)，请确认已安装 LM Studio"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [self.lms_path, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=creationflags,
            )
            combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            return proc.returncode == 0, combined
        except subprocess.TimeoutExpired:
            return False, f"执行 lms {' '.join(args)} 超时（>{timeout:.0f}s）"
        except Exception as exc:
            return False, f"执行 lms 失败: {exc}"

    def _probe_http_models(self, timeout: float = 1.5) -> tuple[bool, list[str]]:
        url = f"{self.base_url}/models"
        try:
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                r = client.get(url)
                if r.status_code == 200:
                    data = r.json()
                    ids = [str(m.get("id") or "") for m in (data.get("data") or []) if isinstance(m, dict) and m.get("id")]
                    return True, ids
        except Exception:
            pass
        return False, []

    def _parse_json_output(self, raw: str) -> Any:
        text = (raw or "").strip()
        if not text:
            return None
        for opener, closer in (("[", "]"), ("{", "}")):
            s = text.find(opener)
            e = text.rfind(closer)
            if s != -1 and e != -1 and e > s:
                try:
                    return json.loads(text[s : e + 1])
                except json.JSONDecodeError:
                    pass
        return None

    def list_downloaded_models(self) -> list[dict[str, Any]]:
        ok, raw = self._run_lms(["ls", "--llm", "--json"], timeout=12.0)
        if not ok:
            ok, raw = self._run_lms(["ls", "--json"], timeout=12.0)
        parsed = self._parse_json_output(raw) if ok else None
        if not isinstance(parsed, list):
            return []
        models: list[dict[str, Any]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            mtype = str(item.get("type") or "").lower()
            if mtype == "embedding":
                continue
            size_bytes = float(item.get("sizeBytes") or 0)
            model_key = str(item.get("modelKey") or item.get("path") or item.get("id") or "").strip()
            if not model_key:
                continue
            models.append(
                {
                    "model_key": model_key,
                    "display_name": str(item.get("displayName") or model_key),
                    "architecture": str(item.get("architecture") or ""),
                    "vision": bool(item.get("vision") or "vl" in model_key.lower()),
                    "size_gb": round(size_bytes / (1024**3), 2) if size_bytes > 0 else 0.0,
                    "max_context_length": int(item.get("maxContextLength") or 0),
                }
            )
        return models

    def list_loaded_models(self) -> tuple[bool, list[dict[str, Any]]]:
        ok, raw = self._run_lms(["ps", "--json"], timeout=10.0)
        parsed = self._parse_json_output(raw) if ok else None
        if not isinstance(parsed, list):
            return False, []
        loaded: list[dict[str, Any]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            loaded.append(
                {
                    "identifier": str(item.get("identifier") or item.get("modelKey") or ""),
                    "model_key": str(item.get("modelKey") or item.get("identifier") or ""),
                    "architecture": str(item.get("architecture") or ""),
                    "vision": bool(item.get("vision") or "vl" in str(item.get("modelKey") or "").lower()),
                    "context_length": int(item.get("contextLength") or 0),
                    "status": str(item.get("status") or "loaded"),
                }
            )
        return True, loaded

    def get_status(self, *, include_downloaded: bool = True) -> dict[str, Any]:
        server_running, _http_models = self._probe_http_models()
        loaded: list[dict[str, Any]] = []
        if self.lms_path and server_running:
            ps_ok, ps_loaded = self.list_loaded_models()
            if ps_ok:
                loaded = ps_loaded
        downloaded = self.list_downloaded_models() if (include_downloaded and self.lms_path) else []
        recommended = ""
        for m in downloaded:
            if "qwen2.5-vl" in m["model_key"].lower() or "qwen2.5vl" in m["model_key"].lower():
                recommended = m["model_key"]
                break
        if not recommended and downloaded:
            recommended = downloaded[0]["model_key"]

        return {
            "installed": bool(self.lms_path or self.gui_path),
            "lms_path": self.lms_path,
            "gui_path": self.gui_path,
            "base_url": self.base_url,
            "server_running": server_running,
            "loaded_models": loaded,
            "loaded_count": len(loaded),
            "downloaded_models": downloaded,
            "recommended_model": recommended,
        }

    def start_and_load(
        self,
        model_key: str,
        *,
        context_length: int = 4096,
        gpu: str = "max",
        ttl_seconds: int = 0,
    ) -> dict[str, Any]:
        if not self.lms_path:
            return {"ok": False, "reason": "未安装 LM Studio，请先安装 LM Studio"}
        model_key = (model_key or "").strip()
        if not model_key:
            st = self.get_status(include_downloaded=True)
            model_key = st.get("recommended_model") or ""
        if not model_key:
            return {"ok": False, "reason": "本机 LM Studio 尚未下载任何对话/多模态模型，请先下载 Qwen2.5-VL-7B"}

        # Ensure persistent LM Studio background daemon (`llmster`) is up before starting HTTP server
        self._run_lms(["daemon", "up"], timeout=25.0)

        ok_srv, out_srv = self._run_lms(["server", "start"], timeout=25.0)
        if not ok_srv and "already running" not in out_srv.lower():
            # Verify via HTTP in case CLI returned non-zero even though server is up
            running, _ = self._probe_http_models()
            if not running:
                return {"ok": False, "reason": f"启动 LM Studio 服务失败：{out_srv}"}

        # If this exact model is already loaded, skip reloading
        _ps_ok, already = self.list_loaded_models()
        if any(m["model_key"].lower() == model_key.lower() or m["identifier"].lower() == model_key.lower() for m in already):
            return {
                "ok": True,
                "message": f"模型 {model_key} 已在显存中就绪",
                "status": self.get_status(include_downloaded=True),
            }

        load_args = [
            "load",
            model_key,
            "--gpu",
            str(gpu),
            "--context-length",
            str(context_length),
            "--yes",
        ]
        if ttl_seconds and ttl_seconds > 0:
            load_args.extend(["--ttl", str(int(ttl_seconds))])

        ok_load, out_load = self._run_lms(load_args, timeout=120.0)
        if not ok_load:
            return {"ok": False, "reason": f"加载模型失败：{out_load}"}

        return {
            "ok": True,
            "message": f"已启动 LM Studio 并加载 {model_key}（GPU={gpu}, 上下文={context_length}）",
            "status": self.get_status(include_downloaded=True),
        }

    def unload_all(self) -> dict[str, Any]:
        if not self.lms_path:
            return {"ok": False, "reason": "未检测到 LM Studio CLI"}
        ok, out = self._run_lms(["unload", "--all"], timeout=25.0)
        if not ok and "no models" not in out.lower() and "not running" not in out.lower():
            return {"ok": False, "reason": f"卸载模型失败：{out}"}
        return {
            "ok": True,
            "message": "已一键卸载全部本地模型（Eject），显存已释放",
            "status": self.get_status(include_downloaded=True),
        }

    def stop_server(self) -> dict[str, Any]:
        if not self.lms_path:
            return {"ok": False, "reason": "未检测到 LM Studio CLI"}
        # Eject models from VRAM first, then shut down server and background daemon (0 VRAM / 0 RAM)
        self._run_lms(["unload", "--all"], timeout=20.0)
        ok, out = self._run_lms(["server", "stop"], timeout=20.0)
        self._run_lms(["daemon", "down"], timeout=15.0)
        if not ok and "not running" not in out.lower() and "already stopped" not in out.lower():
            running, _ = self._probe_http_models()
            if running:
                return {"ok": False, "reason": f"停止 LM Studio 服务失败：{out}"}
        return {
            "ok": True,
            "message": "已释放全部显存并彻底关闭 LM Studio 本地服务（0 显存占用）",
            "status": self.get_status(include_downloaded=True),
        }

    def open_gui(self) -> dict[str, Any]:
        if not self.gui_path or not Path(self.gui_path).exists():
            return {"ok": False, "reason": "未找到 LM Studio.exe"}
        try:
            subprocess.Popen([self.gui_path], close_fds=True)
            return {"ok": True, "message": "已打开 LM Studio 桌面窗口"}
        except Exception as exc:
            return {"ok": False, "reason": f"打开 LM Studio 失败：{exc}"}
