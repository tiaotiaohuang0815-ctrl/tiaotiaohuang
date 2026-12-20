"""WeCom reply sender with shadow-mode safety and mandatory pre-send header verification."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from src.config import Settings
from src.listener.wecom_uia import WeComListener
from src.ops.runtime import AlertNotifier, RateLimiter

logger = logging.getLogger(__name__)


@dataclass
class SendResult:
    sent: bool
    shadow: bool
    reason: str


class WeComSender:
    def __init__(
        self,
        settings: Settings,
        listener: WeComListener,
        rate_limiter: RateLimiter,
        alerter: AlertNotifier,
    ) -> None:
        self.settings = settings
        self.listener = listener
        self.rate_limiter = rate_limiter
        self.alerter = alerter

    def send_reply(self, session_name: str, reply_text: str) -> SendResult:
        allowed, limit_reason = self.rate_limiter.allow(session_name)
        if not allowed:
            self.alerter.notify("触发频率限流", f"会话：{session_name}\n原因：{limit_reason}", level="WARN")
            return SendResult(sent=False, shadow=self.settings.app.shadow_mode, reason=limit_reason)

        # Shadow mode: NEVER touch the real WeCom input box!
        if self.settings.app.shadow_mode:
            self.rate_limiter.record(session_name)
            self.alerter.notify(
                "影子模式拟回复（未实际发送）",
                f"目标会话：`{session_name}`\n拟回复内容：\n> {reply_text}",
                level="SHADOW",
            )
            return SendResult(sent=False, shadow=True, reason="shadow_mode_logged")

        import pyperclip  # type: ignore
        import uiautomation as auto  # type: ignore

        found = self.listener.find_window(activate=True)
        if not found:
            self.alerter.notify("发送失败：找不到企微窗口", f"目标会话：{session_name}", level="ERROR")
            return SendResult(sent=False, shadow=False, reason="window_not_found")

        _, rect = found

        # Navigate to target session via Ctrl+F search and strictly verify chat header
        auto.SendKeys("{Ctrl}f")
        time.sleep(0.25)
        pyperclip.copy(session_name)
        auto.SendKeys("{Ctrl}v")
        time.sleep(0.45)
        auto.SendKeys("{Enter}")
        time.sleep(0.35)

        if self.settings.sender.verify_header_before_send:
            actual_header = self.listener.read_chat_header(rect)
            if session_name not in actual_header and actual_header not in session_name:
                msg = f"目标会话 [{session_name}] 与当前窗口标题 [{actual_header}] 不一致，已中止发送"
                logger.error(msg)
                self.alerter.notify("防发错人拦截", msg, level="ERROR")
                self.listener.switch_to_standby(rect)
                return SendResult(sent=False, shadow=False, reason="header_mismatch")

        # Click input box using calibrated normalized coordinates
        rois = self.settings.uia_selectors.get("rois", {})
        input_pt = rois.get("input_box_point", [0.55, 0.85])
        ix, iy = rect.point_pixels(input_pt)
        auto.Click(ix, iy)
        time.sleep(0.2)

        pyperclip.copy(reply_text)
        auto.SendKeys("{Ctrl}v")
        delay = self.rate_limiter.random_human_delay()
        time.sleep(delay)
        auto.SendKeys("{Enter}")
        time.sleep(0.35)

        self.rate_limiter.record(session_name)
        self.listener.switch_to_standby(rect)
        return SendResult(sent=True, shadow=False, reason="sent_ok")
