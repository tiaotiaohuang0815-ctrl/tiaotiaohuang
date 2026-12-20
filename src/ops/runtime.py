"""Ops utilities: sliding-window rate limiter, alerts webhook, PAUSE switch, and watchdog."""

from __future__ import annotations

import json
import logging
import random
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from src.config import OpsConfig, SenderConfig

logger = logging.getLogger(__name__)


class RateLimiter:
    """Enforces per-session per-minute and global per-hour reply ceilings."""

    def __init__(self, ops_config: OpsConfig, sender_config: SenderConfig) -> None:
        self.max_per_session_min = ops_config.max_replies_per_session_per_minute
        self.max_global_hour = ops_config.max_replies_global_per_hour
        self.min_delay = sender_config.min_delay_seconds
        self.max_delay = sender_config.max_delay_seconds
        self._session_times: dict[str, deque[float]] = {}
        self._global_times: deque[float] = deque()

    def _prune(self, now: float) -> None:
        while self._global_times and now - self._global_times[0] >= 3600.0:
            self._global_times.popleft()
        for dq in self._session_times.values():
            while dq and now - dq[0] >= 60.0:
                dq.popleft()

    def allow(self, session_name: str, now: float | None = None) -> tuple[bool, str]:
        ts = time.time() if now is None else now
        self._prune(ts)

        if len(self._global_times) >= self.max_global_hour:
            return False, f"触发全局每小时上限 ({self.max_global_hour}/h)"

        dq = self._session_times.setdefault(session_name, deque())
        if len(dq) >= self.max_per_session_min:
            return False, f"触发会话 [{session_name}] 每分钟上限 ({self.max_per_session_min}/min)"

        return True, "ok"

    def record(self, session_name: str, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        self._prune(ts)
        self._global_times.append(ts)
        self._session_times.setdefault(session_name, deque()).append(ts)

    def random_human_delay(self) -> float:
        return random.uniform(self.min_delay, max(self.min_delay, self.max_delay))


class AlertNotifier:
    """Sends one-way alerts and shadow-mode drafts to an internal WeCom group robot webhook."""

    def __init__(
        self,
        webhook_url: str,
        alert_log_path: Path,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.webhook_url = (webhook_url or "").strip()
        self.alert_log_path = alert_log_path
        self.alert_log_path.parent.mkdir(parents=True, exist_ok=True)
        self._client = http_client

    def notify(self, title: str, body: str, level: str = "INFO") -> bool:
        entry = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "level": level,
            "title": title,
            "body": body,
        }
        with self.alert_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

        if not self.webhook_url:
            logger.info("[ALERT:%s] %s - %s", level, title, body)
            return False

        payload = {
            "msgtype": "markdown",
            "markdown": {"content": f"**[{level}] {title}**\n{body}"},
        }
        own_client = self._client is None
        client = self._client or httpx.Client(timeout=10.0)
        try:
            resp = client.post(self.webhook_url, json=payload)
            return resp.status_code == 200
        except Exception as exc:
            logger.warning("Failed to send webhook alert: %s", exc)
            return False
        finally:
            if own_client:
                client.close()


def is_paused(pause_file: Path) -> bool:
    return pause_file.exists()


def check_heartbeat_stale(last_seen_epoch: float | None, timeout_seconds: float, now: float | None = None) -> bool:
    if last_seen_epoch is None:
        return True
    ts = time.time() if now is None else now
    return (ts - last_seen_epoch) > timeout_seconds
