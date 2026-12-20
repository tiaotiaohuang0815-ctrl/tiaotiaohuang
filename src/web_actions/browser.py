"""Playwright persistent-profile action executor with retry, login check, and dry-run writes."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from src.brain.models import ActionResult
from src.config import Settings
from src.web_actions.registry import ActionRegistry

logger = logging.getLogger(__name__)


@dataclass
class ActionExecutionContext:
    page: Any
    settings: Settings
    session_name: str
    dry_run_writes: bool
    screenshot_dir: Path

    def save_screenshot(self, label: str) -> str | None:
        if self.page is None:
            return None
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_label = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in label)[:40]
        path = self.screenshot_dir / f"{ts}_{safe_label}.png"
        try:
            self.page.screenshot(path=str(path), full_page=False)
            return str(path)
        except Exception as exc:
            logger.warning("Failed to save screenshot %s: %s", path, exc)
            return None

    def is_login_expired(self) -> bool:
        if self.page is None:
            return False
        url = (getattr(self.page, "url", "") or "").lower()
        return any(kw.lower() in url for kw in self.settings.web_actions.login_expired_url_keywords)


class PlaywrightExecutor:
    """Manages persistent Playwright browser context and executes registered Web actions."""

    def __init__(self, settings: Settings, registry: ActionRegistry) -> None:
        self.settings = settings
        self.registry = registry
        self._playwright: Any = None
        self._context: Any = None
        self._page: Any = None

    def has_action(self, name: str) -> bool:
        return self.registry.has(name)

    def list_action_specs(self) -> list[dict[str, Any]]:
        return self.registry.list_specs()

    def _ensure_page(self) -> Any:
        if self._page is not None:
            return self._page
        from playwright.sync_api import sync_playwright  # type: ignore

        profile_dir = self.settings.project_root / self.settings.web_actions.user_data_dir
        profile_dir.mkdir(parents=True, exist_ok=True)

        self._playwright = sync_playwright().start()
        self._context = self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=self.settings.web_actions.headless,
        )
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        self._page.set_default_timeout(self.settings.web_actions.action_timeout_ms)
        return self._page

    def close(self) -> None:
        try:
            if self._context is not None:
                self._context.close()
            if self._playwright is not None:
                self._playwright.stop()
        finally:
            self._page = None
            self._context = None
            self._playwright = None

    def execute(
        self,
        action_name: str,
        fields: dict[str, Any],
        *,
        session_name: str = "",
        max_retries: int = 2,
    ) -> ActionResult:
        spec = self.registry.get(action_name)
        if spec is None or spec.handler is None:
            return ActionResult(
                success=False,
                action_name=action_name,
                error=f"未注册动作: {action_name}",
            )

        missing = [f for f in spec.required_fields if not fields.get(f)]
        if missing:
            return ActionResult(
                success=False,
                action_name=action_name,
                error=f"缺少必填字段: {', '.join(missing)}",
            )

        screenshot_dir = self.settings.project_root / self.settings.app.screenshot_dir
        last_error = ""

        for attempt in range(1, max_retries + 1):
            page = self._ensure_page() if spec.requires_browser else None
            ctx = ActionExecutionContext(
                page=page,
                settings=self.settings,
                session_name=session_name,
                dry_run_writes=self.settings.web_actions.dry_run_writes and spec.risk_level == "write",
                screenshot_dir=screenshot_dir,
            )
            try:
                result = spec.handler(fields, ctx)
                if ctx.is_login_expired():
                    shot = ctx.save_screenshot(f"login_expired_{action_name}")
                    return ActionResult(
                        success=False,
                        action_name=action_name,
                        login_expired=True,
                        screenshot_path=shot,
                        error="检测到 Web 工具登录状态已失效，请人工重新登录",
                    )
                return result
            except Exception as exc:
                last_error = str(exc)
                logger.warning(
                    "Web action %s failed (attempt %d/%d): %s",
                    action_name,
                    attempt,
                    max_retries,
                    exc,
                )
                ctx.save_screenshot(f"err_{action_name}_try{attempt}")

        return ActionResult(
            success=False,
            action_name=action_name,
            error=last_error or "未知执行异常",
        )
