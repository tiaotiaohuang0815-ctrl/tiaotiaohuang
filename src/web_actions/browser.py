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


def launch_persistent_chromium(
    playwright: Any,
    user_data_dir: str | Path,
    *,
    headless: bool = True,
    no_viewport: bool = False,
) -> tuple[Any, str]:
    """Launch persistent Chromium context, preferring bundled Chromium then system Chrome / Edge."""
    profile_path = Path(user_data_dir).resolve()
    profile_path.mkdir(parents=True, exist_ok=True)

    attempts: list[tuple[str, dict[str, Any]]] = []
    try:
        bundled_exe = getattr(playwright.chromium, "executable_path", "") or ""
        if bundled_exe and Path(bundled_exe).exists():
            attempts.append(("Playwright Chromium", {}))
    except Exception:
        pass
    # Fallback to system-installed Chrome / Edge on Windows (zero download, consistent profile engine)
    attempts.append(("Google Chrome", {"channel": "chrome"}))
    attempts.append(("Microsoft Edge", {"channel": "msedge"}))
    if not any(label == "Playwright Chromium" for label, _ in attempts):
        attempts.append(("Playwright Chromium", {}))

    errors: list[str] = []
    for label, extra_kwargs in attempts:
        try:
            kwargs: dict[str, Any] = {
                "user_data_dir": str(profile_path),
                "headless": headless,
                **extra_kwargs,
            }
            if no_viewport:
                kwargs["no_viewport"] = True
            ctx = playwright.chromium.launch_persistent_context(**kwargs)
            logger.info("Launched persistent browser via %s (headless=%s)", label, headless)
            return ctx, label
        except Exception as exc:
            errors.append(f"{label}: {exc}")
            logger.debug("Browser launch via %s failed: %s", label, exc)

    raise RuntimeError(
        "未能启动浏览器（请确认本机已安装 Chrome/Edge，或执行 .\\.venv\\Scripts\\playwright.exe install chromium）："
        + " | ".join(errors[:2])
    )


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
        self._context, _ = launch_persistent_chromium(
            self._playwright,
            profile_dir,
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

        # Dual-engine routing: try fast direct Yinxing HTTP API first when execution_engine == "api_first".
        # Only pre-write errors (FallbackToBrowserError) fall back to Playwright browser;
        # post-write timeouts/errors NEVER auto-retry in browser to guarantee zero double-credits!
        fallback_reason = ""
        if self.settings.web_actions.execution_engine == "api_first":
            from src.web_actions.yinxing_api_client import (
                SUPPORTED_YINXING_API_ACTIONS,
                FallbackToBrowserError,
                YinxingDirectApiClient,
            )

            if action_name in SUPPORTED_YINXING_API_ACTIONS:
                api_client = YinxingDirectApiClient(self.settings)
                is_dry = self.settings.web_actions.dry_run_writes and spec.risk_level == "write"
                try:
                    api_res = api_client.execute(action_name, fields, dry_run_writes=is_dry)
                    return api_res
                except FallbackToBrowserError as fb_exc:
                    fallback_reason = str(fb_exc)
                    logger.info("[API直连→浏览器兜底] action=%s reason=%s", action_name, fallback_reason)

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
                if isinstance(result.data, dict):
                    result.data.setdefault("_engine", "browser_fallback" if fallback_reason else "browser")
                    if fallback_reason:
                        result.data.setdefault("_fallback_reason", fallback_reason)
                if ctx.is_login_expired():
                    shot = ctx.save_screenshot(f"login_expired_{action_name}")
                    self.close()
                    return ActionResult(
                        success=False,
                        action_name=action_name,
                        login_expired=True,
                        screenshot_path=shot,
                        error="检测到 Web 工具登录状态已失效，请人工重新登录",
                    )
                # Release browser_profile lock in dry-run/confirmation mode (or on failure) so the Control Panel's
                # "确认无误 · 立即真提交" button or login window can immediately reuse browser_profile without lock conflict!
                if not result.data.get("_shadow_simulated") and (
                    result.dry_run or not result.success or self.settings.web_actions.dry_run_writes
                ):
                    if result.dry_run and not self.settings.web_actions.headless:
                        import time as _time
                        _time.sleep(1.5)
                    self.close()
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
                self.close()

        return ActionResult(
            success=False,
            action_name=action_name,
            error=last_error or "未知执行异常",
        )
