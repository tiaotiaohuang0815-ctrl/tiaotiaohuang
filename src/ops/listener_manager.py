"""Process manager for the WeCom listener worker, ROI live preview, and one-click Yinxing login."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from src.config import load_settings
from src.listener.wecom_uia import WeComListener
from src.storage.db import StateStore

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == _STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class ListenerProcessManager:
    """Starts, stops, and inspects the background WeCom listener subprocess from the Control Panel."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.state_file = self.project_root / "data" / "listener_state.json"
        self.log_file = self.project_root / "logs" / "listener_worker.log"
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[Any] | None = None

    def _read_state(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_state(self, data: dict[str, Any]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _clear_state(self) -> None:
        if self.state_file.exists():
            try:
                self.state_file.unlink()
            except OSError:
                pass

    def _active_pid_and_meta(self) -> tuple[int | None, dict[str, Any]]:
        if self._proc is not None and self._proc.poll() is None:
            meta = self._read_state()
            return int(self._proc.pid), meta
        self._proc = None
        meta = self._read_state()
        pid = int(meta.get("pid") or 0)
        if pid > 0 and _is_pid_running(pid):
            return pid, meta
        if meta:
            self._clear_state()
        return None, {}

    def get_recent_logs(self, max_lines: int = 35) -> list[str]:
        if not self.log_file.exists():
            return []
        try:
            text = self.log_file.read_text(encoding="utf-8", errors="replace")
            lines = [ln for ln in text.splitlines() if ln.strip()]
            return lines[-max_lines:]
        except Exception:
            return []

    def get_status(self, *, check_window: bool = False, max_log_lines: int = 25) -> dict[str, Any]:
        with self._lock:
            pid, meta = self._active_pid_and_meta()
        running = pid is not None
        result: dict[str, Any] = {
            "running": running,
            "pid": pid,
            "mode": str(meta.get("mode") or "") if running else "",
            "started_at": str(meta.get("started_at") or "") if running else "",
            "log_path": str(self.log_file),
            "recent_logs": self.get_recent_logs(max_log_lines) if max_log_lines > 0 else [],
        }
        if check_window:
            try:
                settings = load_settings(self.project_root)
                store = StateStore(self.project_root / settings.app.db_path)
                try:
                    found = WeComListener(settings, store).find_window(activate=False)
                finally:
                    store.close()
                if found:
                    _, rect = found
                    result["wecom_window_found"] = True
                    result["wecom_rect"] = {
                        "left": rect.left,
                        "top": rect.top,
                        "width": rect.width,
                        "height": rect.height,
                    }
                else:
                    result["wecom_window_found"] = False
                    result["wecom_rect"] = None
            except Exception as exc:
                result["wecom_window_found"] = False
                result["wecom_error"] = str(exc)
        return result

    def start(self, mode: Literal["shadow", "run"] = "shadow") -> dict[str, Any]:
        with self._lock:
            existing_pid, meta = self._active_pid_and_meta()
            if existing_pid is not None:
                if meta.get("mode") == mode:
                    return {
                        "ok": True,
                        "already_running": True,
                        "pid": existing_pid,
                        "mode": mode,
                        "message": f"企微监听进程已在运行中（PID={existing_pid}，模式={mode}）",
                    }
                # Restart with requested mode
                self._stop_locked()

            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            log_fh = open(self.log_file, "a", encoding="utf-8")
            log_fh.write(
                f"\n=== [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Starting WeCom listener (--mode {mode}) ===\n"
            )
            log_fh.flush()

            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUNBUFFERED"] = "1"

            creationflags = 0
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            cmd = [sys.executable, "-m", "src.main", "--mode", mode]
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.project_root),
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=creationflags,
            )
            self._proc = proc
            started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._write_state({"pid": proc.pid, "mode": mode, "started_at": started_at})

        # Brief wait to verify the process did not immediately crash on startup
        time.sleep(0.8)
        with self._lock:
            if proc.poll() is not None:
                self._proc = None
                self._clear_state()
                tail = "\n".join(self.get_recent_logs(10))
                return {
                    "ok": False,
                    "reason": f"监听进程启动后立即退出 (code={proc.returncode})：\n{tail}",
                }

        mode_cn = "影子试跑监听（绝不发企微消息）" if mode == "shadow" else "正式监听回复"
        return {
            "ok": True,
            "pid": proc.pid,
            "mode": mode,
            "started_at": started_at,
            "message": f"已启动{mode_cn}（PID={proc.pid}）",
        }

    def _stop_locked(self) -> tuple[bool, int | None]:
        pid, _ = self._active_pid_and_meta()
        if pid is None:
            self._proc = None
            self._clear_state()
            return False, None

        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        else:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    check=False,
                )
            else:
                try:
                    os.kill(pid, 15)
                except OSError:
                    pass

        self._clear_state()
        return True, pid

    def stop(self) -> dict[str, Any]:
        with self._lock:
            stopped, pid = self._stop_locked()
        if not stopped:
            return {"ok": True, "was_running": False, "message": "企微监听当前未运行"}
        return {"ok": True, "was_running": True, "pid": pid, "message": f"已停止企微监听进程（PID={pid}）"}

    def capture_roi_preview(self) -> dict[str, Any]:
        from tools.calibrate_roi import render_calibration_image

        out_path = self.project_root / "logs" / "calibration" / "latest_roi_preview.png"
        return render_calibration_image(self.project_root, out_path=out_path)

    def open_yinxing_login(self, base_url: str, user_data_dir: str = "browser_profile") -> dict[str, Any]:
        """Spawn a visible Chrome/Edge/Chromium window sharing browser_profile so the user can log into Yinxing once."""
        profile_path = (self.project_root / user_data_dir).resolve()
        profile_path.mkdir(parents=True, exist_ok=True)
        login_log = self.project_root / "logs" / "yinxing_login_browser.log"
        login_log.parent.mkdir(parents=True, exist_ok=True)

        cookie_file = (self.project_root / "data" / "yinxing_session_cookies.json").resolve()
        script = (
            "import json, sys, time, traceback\n"
            "from pathlib import Path\n"
            "from playwright.sync_api import sync_playwright\n"
            "from src.web_actions.browser import launch_persistent_chromium\n"
            f"url = {base_url!r}\n"
            f"profile = {str(profile_path)!r}\n"
            f"cookie_file = Path({str(cookie_file)!r})\n"
            "def _dump_cookies(ctx):\n"
            "    try:\n"
            "        raw = ctx.cookies([url])\n"
            "        d = {c['name']: c['value'] for c in raw if isinstance(c, dict) and c.get('name') and c.get('value') is not None}\n"
            "        if d:\n"
            "            cookie_file.parent.mkdir(parents=True, exist_ok=True)\n"
            "            cookie_file.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding='utf-8')\n"
            "    except Exception:\n"
            "        pass\n"
            "try:\n"
            "    with sync_playwright() as p:\n"
            "        ctx, label = launch_persistent_chromium(p, profile, headless=False, no_viewport=True)\n"
            "        print(f'LAUNCHED:{label}', flush=True)\n"
            "        page = ctx.pages[0] if ctx.pages else ctx.new_page()\n"
            "        try:\n"
            "            page.goto(url, wait_until='domcontentloaded', timeout=25000)\n"
            "        except Exception as nav_exc:\n"
            "            print(f'NAV_WARN:{nav_exc}', flush=True)\n"
            "        ticks = 0\n"
            "        while ctx.pages:\n"
            "            if ticks % 6 == 0:\n"
            "                _dump_cookies(ctx)\n"
            "            ticks += 1\n"
            "            time.sleep(0.5)\n"
            "        _dump_cookies(ctx)\n"
            "except Exception:\n"
            "    traceback.print_exc()\n"
            "    sys.exit(1)\n"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        log_fp = open(login_log, "w", encoding="utf-8", errors="replace")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-c", script],
                cwd=str(self.project_root),
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
        finally:
            log_fp.close()

        # Verify the helper didn't immediately fail (e.g. missing browser or locked profile)
        launched_via = ""
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if proc.poll() is not None:
                err_txt = ""
                try:
                    err_txt = login_log.read_text(encoding="utf-8", errors="replace").strip()
                except Exception:
                    pass
                short_err = err_txt.splitlines()[-1] if err_txt else f"退出码 {proc.returncode}"
                return {
                    "ok": False,
                    "reason": f"未能打开登录浏览器：{short_err}（详细日志：{login_log.name}）",
                }
            try:
                content = login_log.read_text(encoding="utf-8", errors="replace")
                for ln in content.splitlines():
                    if ln.startswith("LAUNCHED:"):
                        launched_via = ln.split(":", 1)[1].strip()
                        break
                if launched_via:
                    break
            except Exception:
                pass
            time.sleep(0.2)

        via_note = f"（通过 {launched_via}）" if launched_via else ""
        return {
            "ok": True,
            "pid": proc.pid,
            "url": base_url,
            "browser": launched_via,
            "profile_dir": str(profile_path),
            "message": f"已弹出独立浏览器{via_note}打开 {base_url}，登录完成后直接关闭该窗口即可自动保存登录态",
        }
