"""Built-in sample actions showing how to register real Web tool workflows.

Replace or extend these with your actual Web business tool actions once you share
the target Web pages and action steps.
"""

from __future__ import annotations

from typing import Any

from src.brain.models import ActionResult
from src.web_actions.browser import ActionExecutionContext
from src.web_actions.registry import ActionRegistry


def register_default_actions(registry: ActionRegistry) -> ActionRegistry:
    @registry.register(
        name="echo_lookup",
        description="示例只读查询动作（用于端到端联调测试：验证客户单号/手机号提取与模板回复链路）",
        required_fields=["query_key"],
        optional_fields=["phone", "order_no"],
        risk_level="read",
        requires_browser=False,
    )
    def echo_lookup(fields: dict[str, Any], ctx: ActionExecutionContext) -> ActionResult:
        query_key = str(fields.get("query_key", "")).strip()
        return ActionResult(
            success=True,
            action_name="echo_lookup",
            summary=f"示例查询键 {query_key} 的模拟状态为【正常处理中】",
            data={"query_key": query_key, "status": "正常处理中"},
        )

    @registry.register(
        name="web_page_check",
        description="示例 Playwright 网页读取动作（打开指定 URL 并读取页面标题，演示持久化登录态复用）",
        required_fields=["url"],
        risk_level="read",
        requires_browser=True,
    )
    def web_page_check(fields: dict[str, Any], ctx: ActionExecutionContext) -> ActionResult:
        url = str(fields["url"]).strip()
        ctx.page.goto(url, wait_until="domcontentloaded")
        title = ctx.page.title()
        shot = ctx.save_screenshot("web_page_check")
        return ActionResult(
            success=True,
            action_name="web_page_check",
            summary=f"已访问页面「{title}」",
            data={"url": url, "title": title},
            screenshot_path=shot,
        )

    return registry
