"""Standalone watchdog: monitors main_loop heartbeat in SQLite and WXWork.exe process."""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import load_settings
from src.ops.runtime import AlertNotifier, check_heartbeat_stale
from src.storage.db import StateStore


def is_wecom_running() -> bool:
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", "(Get-Process -Name 'WXWork' -ErrorAction SilentlyContinue).Count"],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        return int((res.stdout or "0").strip() or "0") > 0
    except ValueError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Watchdog for WeCom Autopilot")
    parser.add_argument("--once", action="store_true", help="Run a single health check and exit")
    parser.add_argument("--interval", type=float, default=30.0, help="Check interval in seconds")
    args = parser.parse_args()

    settings = load_settings(PROJECT_ROOT)
    store = StateStore(PROJECT_ROOT / settings.app.db_path)
    alerter = AlertNotifier(
        webhook_url=settings.ops.alert_webhook_url,
        alert_log_path=PROJECT_ROOT / settings.app.log_dir / "alerts.jsonl",
    )

    try:
        while True:
            hb = store.read_heartbeat("main_loop")
            last_seen = hb["last_seen_epoch"] if hb else None
            stale = check_heartbeat_stale(last_seen, settings.ops.heartbeat_timeout_seconds)
            wx_ok = is_wecom_running()

            if stale:
                alerter.notify(
                    "主循环心跳超时",
                    f"main_loop 超过 {settings.ops.heartbeat_timeout_seconds}s 未上报心跳，请检查进程或由守护重启。",
                    level="ERROR",
                )
            if not wx_ok:
                alerter.notify(
                    "企业微信进程离线",
                    "未检测到 WXWork.exe 运行，请检查企微是否崩溃或退出登录。",
                    level="ERROR",
                )

            if args.once:
                print(f"heartbeat_stale={stale}, wecom_running={wx_ok}")
                return 0 if (not stale and wx_ok) else 1

            time.sleep(args.interval)
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
