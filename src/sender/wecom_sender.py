"""WeCom reply sender with shadow-mode safety and mandatory pre-send header verification."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from src.brain.composite import strip_at_mentions
from src.config import Settings
from src.listener.message_types import is_outgoing_bubble
from src.listener.ocr import OCRLine
from src.listener.wecom_uia import TIME_DIVIDER_RE, WECOM_UI_NOISE_RE, WeComListener, WindowRect
from src.ops.runtime import AlertNotifier, RateLimiter

logger = logging.getLogger(__name__)

_UID8_RE = re.compile(r"(?<!\d)(\d{8})(?!\d)")


def headers_match_safely(expected: str, actual: str) -> bool:
    """Strictly verify that the open WeCom chat header matches target session_name.

    Empty/blank OCR headers ALWAYS return False (preventing Python's `"" in expected` bypass).
    Tolerates minor OCR bracket/space differences and trailing member count suffixes like `(56)`.
    """
    exp_raw = (expected or "").strip()
    act_raw = (actual or "").strip()
    if not exp_raw or not act_raw:
        return False

    def _norm(s: str) -> str:
        s = re.sub(r"[（(]\s*\d+\s*[)）]\s*$", "", s)
        s = re.sub(r"\s*外[部都]?\s*$", "", s)
        return re.sub(r"[\s【】\[\]()（）·\-_]+", "", s).lower()

    exp_n = _norm(exp_raw)
    act_n = _norm(act_raw)
    if len(act_n) < 2 or len(exp_n) < 2:
        return False
    return exp_n == act_n or exp_n in act_n or act_n in exp_n


def _norm_quote_str(text: str) -> str:
    s = strip_at_mentions(text or "")
    s = re.sub(r"[\[【]?(?:图片|语音|视频|文件|表情)[\]】]?", "", s)
    return re.sub(r"[\s,，.。!！?？:：;；~～\-—·…()（）【】\[\]]+", "", s).lower()


def find_quote_target_line(
    lines: list[OCRLine],
    *,
    area_width: float,
    quote_text: str,
    quote_sender: str = "",
    outgoing_x_ratio: float = 0.62,
) -> OCRLine | None:
    """Locate the bottom-most incoming bubble OCR line matching `quote_text` for WeCom right-click quoting."""
    if not lines or not (quote_text or "").strip():
        return None

    target_uids = set(_UID8_RE.findall(quote_text))
    raw_parts = [ln.strip() for ln in (quote_text or "").splitlines() if ln.strip()]
    # Prefer the last meaningful line (e.g. the command text after a barcode/image line)
    target_norms = [_norm_quote_str(p) for p in raw_parts]
    target_norms = [t for t in target_norms if len(t) >= 2]
    full_norm = _norm_quote_str(quote_text)
    if full_norm and full_norm not in target_norms:
        target_norms.append(full_norm)
    sender_norm = re.sub(r"[\s@微信企微（）()\-—_·]+", "", (quote_sender or "")).lower()

    incoming: list[OCRLine] = []
    for ln in lines:
        txt = ln.text.strip()
        if not txt or ln.tilt_ratio > 0.12:
            continue
        if WECOM_UI_NOISE_RE.match(txt) or TIME_DIVIDER_RE.fullmatch(txt):
            continue
        if is_outgoing_bubble(ln.center_x, area_width, outgoing_x_ratio=outgoing_x_ratio):
            continue
        incoming.append(ln)

    if not incoming:
        return None

    best_line: OCRLine | None = None
    best_score = 0.0
    last_sender_norm = ""

    for ln in incoming:
        txt = ln.text.strip()
        # Track sender header lines so matching sender gives a tie-breaker bonus
        if "@" in txt and (txt.endswith("微信") or txt.endswith("企微") or "店" in txt):
            last_sender_norm = re.sub(r"[\s@微信企微（）()\-—_·]+", "", txt).lower()
            continue

        ln_norm = _norm_quote_str(txt)
        if len(ln_norm) < 2:
            continue

        score = 0.0
        ln_uids = set(_UID8_RE.findall(txt))
        if target_uids and ln_uids and (target_uids & ln_uids):
            score += 100.0

        best_txt_score = 0.0
        for tn in target_norms:
            if tn == ln_norm:
                best_txt_score = max(best_txt_score, 95.0)
            elif len(tn) >= 3 and (tn in ln_norm or ln_norm in tn):
                best_txt_score = max(best_txt_score, 80.0)
            else:
                ratio = SequenceMatcher(None, tn, ln_norm).ratio()
                if ratio >= 0.55:
                    best_txt_score = max(best_txt_score, ratio * 72.0)
        score += best_txt_score

        if score < 45.0:
            continue

        if sender_norm and last_sender_norm and (sender_norm in last_sender_norm or last_sender_norm in sender_norm):
            score += 25.0
        # Slight recency bonus so bottom-most matching bubble wins on duplicate phrases
        score += ln.center_y / 10000.0

        if score > best_score:
            best_score = score
            best_line = ln

    return best_line


def find_quote_menu_item(menu_lines: list[OCRLine]) -> OCRLine | None:
    """Locate the 「引用」 action inside WeCom's right-click bubble context menu."""
    for ln in menu_lines:
        txt = re.sub(r"\s+", "", ln.text or "")
        if txt in ("引用", "引用消息", "引用回复"):
            return ln
    return None


@dataclass
class SendResult:
    sent: bool
    shadow: bool
    reason: str
    quoted: bool = False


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

    def _try_quote_message(
        self,
        rect: WindowRect,
        *,
        quote_text: str,
        quote_sender: str = "",
    ) -> bool:
        """Right-click the matching incoming bubble in WeCom's message_area and click 「引用」."""
        if not quote_text or not self.settings.sender.quote_original_message:
            return False
        try:
            import uiautomation as auto  # type: ignore

            msg_norm = self.listener.get_roi_norm(rect, "message_area")
            ml, mt, mr, mb = rect.roi_pixels(msg_norm)
            msg_bgr, _ = self.listener.inspector.capture_region(ml, mt, mr, mb)
            lines = self.listener.inspector.read_text_lines(msg_bgr, min_score=0.50)
            outgoing_ratio = float(
                self.settings.uia_selectors.get("ocr_fallback", {}).get("outgoing_bubble_x_ratio", 0.62)
            )
            target = find_quote_target_line(
                lines,
                area_width=float(mr - ml),
                quote_text=quote_text,
                quote_sender=quote_sender,
                outgoing_x_ratio=outgoing_ratio,
            )
            if target is None:
                logger.info("Quote target bubble not visible on screen (text=%r), falling back to normal send", quote_text[:40])
                return False

            bx = ml + int(target.center_x)
            by = mt + int(target.center_y)
            auto.RightClick(bx, by)
            time.sleep(0.28)

            # Capture popup menu around right-click point (Qt menus are separate top-level HWNDs -> use mss)
            cap_l = max(0, bx - 40)
            cap_t = max(0, by - 260)
            cap_r = bx + 260
            cap_b = by + 340
            menu_bgr, _ = self.listener.inspector.capture_region(cap_l, cap_t, cap_r, cap_b)
            menu_lines = self.listener.inspector.read_text_lines(menu_bgr, min_score=0.50)
            quote_btn = find_quote_menu_item(menu_lines)
            if quote_btn is None:
                auto.SendKeys("{Esc}")
                time.sleep(0.12)
                logger.info("Context menu did not expose 「引用」 item, dismissed menu cleanly")
                return False

            qx = cap_l + int(quote_btn.center_x)
            qy = cap_t + int(quote_btn.center_y)
            auto.Click(qx, qy)
            time.sleep(0.22)
            return True
        except Exception as exc:
            logger.warning("Failed to quote original WeCom message (falling back to normal send): %s", exc)
            return False

    def send_reply(
        self,
        session_name: str,
        reply_text: str,
        *,
        quote_text: str = "",
        quote_sender: str = "",
    ) -> SendResult:
        allowed, limit_reason = self.rate_limiter.allow(session_name)
        if not allowed:
            self.alerter.notify("触发频率限流", f"会话：{session_name}\n原因：{limit_reason}", level="WARN")
            return SendResult(sent=False, shadow=self.settings.app.shadow_mode, reason=limit_reason)

        # Shadow mode: NEVER touch the real WeCom input box!
        if self.settings.app.shadow_mode:
            self.rate_limiter.record(session_name)
            want_quote = bool(self.settings.sender.quote_original_message and quote_text)
            quote_note = f"\n拟引用原消息：「{quote_text[:60]}」" if want_quote else ""
            self.alerter.notify(
                "影子模式拟回复（未实际发送）",
                f"目标会话：`{session_name}`{quote_note}\n拟回复内容：\n> {reply_text}",
                level="SHADOW",
            )
            return SendResult(sent=False, shadow=True, reason="shadow_mode_logged", quoted=want_quote)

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
            if not headers_match_safely(session_name, actual_header):
                msg = f"目标会话 [{session_name}] 与当前窗口标题 [{actual_header or '<空>'}] 不一致，已中止发送"
                logger.error(msg)
                self.alerter.notify("防发错人拦截", msg, level="ERROR")
                self.listener.switch_to_standby(rect)
                return SendResult(sent=False, shadow=False, reason="header_mismatch")

        # Try quoting the exact original customer bubble first; if not found, click input box directly
        quoted = self._try_quote_message(rect, quote_text=quote_text, quote_sender=quote_sender)
        if not quoted:
            input_pt = self.listener.get_input_point_norm(rect)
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
        return SendResult(sent=True, shadow=False, reason="sent_ok", quoted=quoted)
