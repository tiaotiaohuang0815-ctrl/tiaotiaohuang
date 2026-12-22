"""WeCom desktop listener supporting visual_roi (WeCom 5.x) with PrintWindow passive shadow scan."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from src.brain.colleague_duty import (
    ColleagueDutyConfig,
    is_colleague_done_reply,
    is_company_colleague,
    load_discovered_colleagues,
    normalize_duty_session_key,
    parse_company_members_from_ocr_lines,
    save_discovered_colleagues,
)
from src.brain.models import CarrierType, IncomingMessage, SessionType
from src.brain.store_resolver import is_ignored_sender
from src.config import Settings
from src.listener.message_types import detect_carrier_type, is_outgoing_bubble
from src.listener.ocr import OCRLine, RedDotCandidate, VisualInspector
from src.storage.db import StateStore

logger = logging.getLogger(__name__)

TIME_DIVIDER_RE = re.compile(r"^(?:\d{1,2}/\d{1,2}\s+)?\d{1,2}:\d{2}(?::\d{2})?$")
# Matches external WeCom/WeChat tags (@微信, @企微, @轻酷电竞, etc.) and internal staff prefixes
SENDER_NICK_RE = re.compile(
    r"@\s*[\u4e00-\u9fffA-Za-z0-9_·\-（）()]{1,24}$|TM\s*玩吧[-—_\s]|^A玩吧"
)
# UI chrome & diagonal watermark strings that must never be parsed as chat content
WECOM_UI_NOISE_RE = re.compile(
    r"^(?:.{0,2}问大圆[：:].*|.*[↑^人]?\s*\d+条新消息$|(?:TM)?玩吧[-—_\s]?.*@重庆玩吧.*|@?重?庆玩吧\d*$|TME?$)",
    re.IGNORECASE,
)
SESSION_TIME_RE = re.compile(
    r"^(?:刚刚|\d+分钟前|\d+小时前|昨天|前天|\d{1,2}:\d{2}|\d{1,2}/\d{1,2}|星期[一二三四五六日天])$"
)


def normalize_ocr_session_name(raw: str) -> str:
    """Repair common RapidOCR punctuation/lookalike glitches in WeCom group headers & list titles."""
    s = (raw or "").strip()
    if not s:
        return ""
    # Strip trailing '外部'/'外都' or clipped half-tag '外' shown next to external WeCom group titles
    s = re.sub(r"\s*(?:外[部都]|外)\s*$", "", s).strip()
    # Normalize mixed/missing brackets around '(不补网费)' prefix (e.g. '(不补网费】', '(不补网费【VIP】')
    s = re.sub(r"[(（]不补网费[)）\]】]*「?", "(不补网费)", s)
    # Repair OCR glitches on Hong Kong branch title '香港(旺角店】售后群' / '香港(旺角店售后群'
    s = re.sub(r"[(（]旺角店[)）\]】]*", "（旺角店）", s)
    # Collapse OCR double/mixed bracket artifacts like '【VIP]］【深圳BE电竞]】售后群'
    s = re.sub(r"[\[【]+", "【", s)
    s = re.sub(r"[\]］】]+", "】", s)
    s = s.replace("电竞竟", "电竞").replace("电竟", "电竞").replace("新霾", "新疆").replace("新缅", "新疆")
    s = s.replace("南宁能熊猫", "南宁熊猫").replace("能猫", "熊猫")
    s = s.replace("【星美电】", "【星美电竞】")
    s = s.replace("卜下电竞", "卜卜电竞").replace("江西喵电竞", "江西怒喵电竞").replace("江西忍喵电竞", "江西怒喵电竞")
    s = re.sub(r"矩阵\s*P[Il1]us", "矩阵Plus", s, flags=re.IGNORECASE)
    s = re.sub(r"银[香查否]\s*PLUS", "银杏PLUS", s)
    s = re.sub(r"银[香查否]\s*P[Il1]us", "银杏Plus", s, flags=re.IGNORECASE)
    s = re.sub(r"银[香查否]售后群", "银杏售后群", s)
    s = s.replace("双子电竞", "双子星电竞")
    s = s.replace("【西安酷娱电】", "【西安酷娱电竞】")
    s = s.replace("【新疆蓝签电竞】", "【新疆蓝淼电竞】")
    s = s.replace("【安徽族电竞连锁", "【安徽E族电竞连锁")
    s = re.sub(r"【VIP【", "【VIP】【", s)
    s = re.sub(r"【VIP\s+(?=[^\s】])", "【VIP】", s)
    s = re.sub(r"【VIP】新【新疆", "【VIP】【新疆", s)
    s = re.sub(r"【(?:新A爱|新AI爱|新骊AI爱)电竞", "【新疆AI爱电竞", s)
    s = re.sub(r"【新[通骊霾缅彌](?=[\u4e00-\u9fffA-Za-z]{2,8}电竞)", "【新疆", s)
    s = re.sub(r"【新趣丸电竞", "【新疆趣丸电竞", s)
    s = re.sub(r"【(?:深切切关|深切切天|深圳切天|深圳圳关)电竞", "【深圳圳天电竞", s)
    s = re.sub(r"售\s+售后群", "售后群", s)
    s = re.sub(r"】后群$", "】售后群", s)
    # Close missing '】' right before 售后群 (e.g. '【VIP】【深圳圳天电竞 售后群' / '【西安四季蒲公英 售后群')
    s = re.sub(r"(【[^【】\s]{2,20})\s+(旺旺吧售后群|售后群)$", r"\1】\2", s)
    s = re.sub(r"\s*【\s*", "【", s)
    s = re.sub(r"\s*】\s*", "】", s)
    # Run bracket deduplication again after space collapsing so '【 【' never survives as '【【'
    s = re.sub(r"【+", "【", s)
    s = re.sub(r"】+", "】", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def normalize_ocr_sender_name(raw: str) -> str:
    """Repair common RapidOCR lookalikes on WeCom sender nicknames (e.g. 轻醋/经醋 -> 轻酷, 电竟 -> 电竞)."""
    s = (raw or "").strip()
    if not s:
        return ""
    # Strip spurious leading unread-count digits that occasionally bleed into sender preview (e.g. '123 娜娜')
    s = re.sub(r"^\d{1,3}\s+(?=[\u4e00-\u9fffA-Za-z])", "", s)
    s = s.replace("电竞竟", "电竞").replace("电竟", "电竞").replace("新霾", "新疆").replace("新缅", "新疆")
    s = s.replace("南宁能熊猫", "南宁熊猫").replace("能猫", "熊猫")
    s = re.sub(r"售\s+售后群", "售后群", s)
    s = re.sub(r"】后群$", "】售后群", s)
    s = s.replace("轻醋", "轻酷").replace("经醋", "轻酷")
    s = s.replace("蜜葉", "蜜菓").replace("蜜業", "蜜菓").replace("蜜桌", "蜜菓")
    s = s.replace("干鸟电竞", "千鸟电竞").replace("博奔电竞", "博奕电竞").replace("南冷汇佳", "南岭汇佳").replace("音说", "吾悦")
    return s.strip()


@dataclass
class WindowRect:
    left: int
    top: int
    right: int
    bottom: int
    hwnd: int = 0

    @property
    def width(self) -> int:
        return max(1, self.right - self.left)

    @property
    def height(self) -> int:
        return max(1, self.bottom - self.top)

    def roi_pixels(self, norm: list[float]) -> tuple[int, int, int, int]:
        return (
            int(self.left + self.width * norm[0]),
            int(self.top + self.height * norm[1]),
            int(self.left + self.width * norm[2]),
            int(self.top + self.height * norm[3]),
        )

    def point_pixels(self, norm_xy: list[float]) -> tuple[int, int]:
        return (
            int(self.left + self.width * norm_xy[0]),
            int(self.top + self.height * norm_xy[1]),
        )


@dataclass
class SessionRowPreview:
    """One visible conversation row parsed from WeCom's left session_list ROI."""

    session_name: str
    sender_name: str
    preview_text: str
    has_red_dot: bool
    center_y: float
    raw_title: str = ""
    raw_preview: str = ""


class DebounceBuffer:
    """Buffers rapidly arriving consecutive messages per (session, sender-bucket) for debounce_seconds.

    Isolating distinct senders prevents a fast colleague reply (e.g. 'TM玩吧-张珂: 好了' arriving 2s after
    a customer's netfee request) from merging into and overwriting the customer's sender_name & swallowing
    the customer's message!
    """

    def __init__(
        self,
        debounce_seconds: float,
        *,
        ignore_sender_patterns: list[str] | None = None,
        colleague_duty: ColleagueDutyConfig | None = None,
        discovered_colleagues: set[str] | None = None,
    ) -> None:
        self.debounce_seconds = debounce_seconds
        self.ignore_sender_patterns = list(ignore_sender_patterns or [])
        self.colleague_duty = colleague_duty
        self.discovered_colleagues: set[str] = discovered_colleagues if discovered_colleagues is not None else set()
        self._pending: dict[tuple[str, int], tuple[float, list[IncomingMessage]]] = {}
        self._next_bucket: int = 0
        # norm_session_key -> (mono_ts, colleague_name, reply_text)
        self._colleague_done_by_session: dict[str, tuple[float, str, str]] = {}

    def _is_internal_or_ignored(self, sender_name: str) -> bool:
        if self.ignore_sender_patterns and is_ignored_sender(sender_name, self.ignore_sender_patterns):
            return True
        if self.colleague_duty is not None and self.colleague_duty.enabled:
            if is_company_colleague(
                sender_name,
                self.colleague_duty,
                discovered_names=self.discovered_colleagues,
                ignore_sender_patterns=self.ignore_sender_patterns,
            ):
                return True
        return False

    def record_colleague_done(
        self,
        session_name: str,
        colleague_name: str,
        reply_text: str,
        now: float | None = None,
    ) -> int:
        """Record that a company colleague replied '好了' in session_name and purge pending customer messages."""
        ts = time.monotonic() if now is None else now
        norm_key = normalize_duty_session_key(session_name)
        if not norm_key:
            return 0
        self._colleague_done_by_session[norm_key] = (ts, colleague_name, reply_text)

        purged = 0
        for key, (_, msgs) in list(self._pending.items()):
            if normalize_duty_session_key(key[0]) != norm_key:
                continue
            if msgs and not self._is_internal_or_ignored(msgs[-1].sender_name):
                self._pending.pop(key, None)
                purged += len(msgs)
        if purged:
            company = (self.colleague_duty.company_name if self.colleague_duty else "") or "重庆玩吧"
            logger.info(
                "[值班协同·取消重复处理] 归属「%s」同事「%s」已在「%s」回复「%s」，已自动取消 %d 条待处理客户消息",
                company,
                colleague_name,
                session_name,
                reply_text[:40],
                purged,
            )
        return purged

    def get_recent_colleague_done(
        self,
        session_name: str,
        since_mono: float,
        now: float | None = None,
    ) -> dict[str, str] | None:
        """Return colleague completion info if a colleague replied '好了' in this session after since_mono."""
        if self.colleague_duty is not None and not self.colleague_duty.enabled:
            return None
        norm_key = normalize_duty_session_key(session_name)
        hit = self._colleague_done_by_session.get(norm_key)
        if not hit:
            return None
        done_ts, colleague, reply_txt = hit
        cur = time.monotonic() if now is None else now
        win = float(self.colleague_duty.suppress_window_seconds if self.colleague_duty else 120)
        if done_ts >= since_mono - 2.0 and (cur - done_ts) <= max(10.0, win):
            company = (self.colleague_duty.company_name if self.colleague_duty else "") or "重庆玩吧"
            return {"colleague": colleague, "reply": reply_txt, "company": company}
        return None

    def _same_sender_bucket(self, a: str, b: str) -> bool:
        from difflib import SequenceMatcher

        sa = (a or "").strip()
        sb = (b or "").strip()
        if sa == sb:
            return True
        # Never merge across colleague/bot vs customer boundary!
        if self._is_internal_or_ignored(sa) != self._is_internal_or_ignored(sb):
            return False
        # Also block merging known internal colleague prefixes with external store nicknames even without patterns
        internal_re = re.compile(r"^(?:TM\s*玩吧|A玩吧|许太仁|李建文|李博文|李浩翔)")
        if bool(internal_re.search(sa)) != bool(internal_re.search(sb)):
            return False
        # Allow minor OCR 1-char jitter on the same sender nickname (e.g. '丰盛电竞-蒸幼' vs '丰盛电竞-幼')
        if sa and sb and sa != "群成员" and sb != "群成员":
            return SequenceMatcher(None, sa, sb).ratio() >= 0.65
        return False

    def push(self, msg: IncomingMessage, now: float | None = None) -> bool:
        """Buffer incoming message; isolates different senders and auto-cancels pending customer tasks when a colleague replies '好了'."""
        ts = time.monotonic() if now is None else now

        # Multi-staff duty coordination: if a colleague belonging to the configured company (e.g. 重庆玩吧)
        # replies a completion phrase ('好了', '已补', '已发', 'OK'...), immediately cancel all pending
        # customer requests buffered in the same group so the bot will NEVER double-handle!
        if (
            self.colleague_duty is not None
            and self.colleague_duty.enabled
            and is_company_colleague(
                msg.sender_name,
                self.colleague_duty,
                discovered_names=self.discovered_colleagues,
                ignore_sender_patterns=self.ignore_sender_patterns,
            )
            and is_colleague_done_reply(msg.text, self.colleague_duty)
        ):
            self.record_colleague_done(msg.session_name, msg.sender_name, msg.text, now=ts)

        for key, (_, msgs) in list(self._pending.items()):
            if key[0] != msg.session_name:
                continue
            if self._same_sender_bucket(msgs[-1].sender_name, msg.sender_name):
                if msg.msg_hash and any(m.msg_hash == msg.msg_hash for m in msgs):
                    return False
                msgs.append(msg)
                self._pending[key] = (ts, msgs)
                return True

        self._next_bucket += 1
        self._pending[(msg.session_name, self._next_bucket)] = (ts, [msg])
        return True

    def pop_ready(self, now: float | None = None) -> list[IncomingMessage]:
        ts = time.monotonic() if now is None else now
        ready: list[IncomingMessage] = []
        done_keys: list[tuple[str, int]] = []
        for key, (last_ts, msgs) in self._pending.items():
            if ts - last_ts >= self.debounce_seconds:
                ready.append(self._merge_messages(msgs))
                done_keys.append(key)
        for k in done_keys:
            self._pending.pop(k, None)
        return ready

    @staticmethod
    def _collapse_ocr_jitter_lines(raw_lines: list[str]) -> list[str]:
        """Collapse OCR-jitter duplicate lines inside one debounce window (e.g. '@张珂25880892补200' vs '@张25880892补200',
        or '26480418补10网费' vs '2648041810网费') while NEVER collapsing distinct multi-UID rows."""
        from difflib import SequenceMatcher
        from src.brain.composite import strip_at_mentions

        uid8_re = re.compile(r"(?<!\d)\d{8}(?!\d)")

        def _norm_core(line: str) -> str:
            s = strip_at_mentions(line)
            return re.sub(r"[\s.。,，!！?？:：;；~～\-—·…]+", "", s).lower()

        def _quality_score(line: str) -> tuple[int, int, int]:
            # Prefer lines with more Chinese chars (so '26480418补10网费' beats '2648041810网费'),
            # valid 8-digit UID tokens, and longer non-ellipsis body
            hanzi = len(re.findall(r"[\u4e00-\u9fff]", strip_at_mentions(line)))
            has_uid8 = 1 if uid8_re.search(line) else 0
            no_trunc = 0 if line.rstrip().endswith(("..", "…")) else 1
            return (hanzi, has_uid8, no_trunc + len(line))

        kept: list[str] = []
        for raw in raw_lines:
            line = raw.strip()
            if not line:
                continue
            core = _norm_core(line)
            digits = "".join(re.findall(r"\d", strip_at_mentions(line)))
            uids = set(uid8_re.findall(line))

            replaced_or_dup = False
            for idx, prev in enumerate(kept):
                p_core = _norm_core(prev)
                if not core or not p_core:
                    continue
                p_uids = set(uid8_re.findall(prev))
                # Hard safety: NEVER collapse two lines that explicitly carry DIFFERENT 8-digit UIDs!
                if uids and p_uids and uids != p_uids:
                    continue
                p_digits = "".join(re.findall(r"\d", strip_at_mentions(prev)))

                is_exact_core = core == p_core
                is_prefix_trunc = (
                    min(len(core), len(p_core)) >= 6
                    and (core.startswith(p_core) or p_core.startswith(core))
                    and (prev.rstrip().endswith((".", "…")) or line.rstrip().endswith((".", "…")))
                )
                ratio = SequenceMatcher(None, core, p_core).ratio()
                is_digit_locked_jitter = bool(digits and digits == p_digits and ratio >= 0.72)
                is_high_sim_jitter = ratio >= 0.86 and (not digits or digits == p_digits)

                if is_exact_core or is_prefix_trunc or is_digit_locked_jitter or is_high_sim_jitter:
                    if _quality_score(line) > _quality_score(prev):
                        kept[idx] = line
                    replaced_or_dup = True
                    break

            if not replaced_or_dup:
                kept.append(line)
        return kept

    @staticmethod
    def _merge_messages(msgs: list[IncomingMessage]) -> IncomingMessage:
        if len(msgs) == 1:
            return msgs[0]
        last = msgs[-1]
        raw_lines: list[str] = []
        for m in msgs:
            for ln in (m.text or "").splitlines():
                if ln.strip():
                    raw_lines.append(ln.strip())
        deduped_lines = DebounceBuffer._collapse_ocr_jitter_lines(raw_lines)
        merged_text = "\n".join(deduped_lines)
        image_bytes = next((m.image_bytes for m in reversed(msgs) if m.image_bytes), None)
        merged_context: list[dict[str, str]] = []
        for m in msgs:
            for cm in m.context_messages or []:
                if cm not in merged_context:
                    merged_context.append(cm)
        merged_hash = StateStore.compute_message_hash(
            last.session_name, last.sender_name, merged_text, last.msg_time
        )
        return last.model_copy(
            update={
                "text": merged_text,
                "image_bytes": image_bytes,
                "context_messages": merged_context[-8:] if merged_context else last.context_messages,
                "is_at_me": any(m.is_at_me for m in msgs),
                "msg_hash": merged_hash,
            }
        )


_SCAN_SYSTEM_TITLES = {
    "文件传输助手",
    "企业微信团队",
    "工作台",
    "日程",
    "邮件",
    "微盘",
    "客户联系",
    "群发助手",
    "审批",
    "打卡",
    "通知",
    "文档",
    "会议",
    "微文档",
    "企业邮箱",
    "全部消息",
}

_SCAN_NOISE_PREFIX_RE = re.compile(
    r"^(?:[\[【](?:群公告|有人@我|有新公告|新消息|图片|语音|视频|文件|动画表情|表情|链接|小程序|聊天记录|位置|草稿)[\]】]|"
    r"群公告|有人@我|TM\s*玩吧|A玩吧|@|尊敬的业主|早上好|下午好|晚上好|很高兴为您服务)",
    re.IGNORECASE,
)

_SCAN_PURE_TIME_RE = re.compile(
    r"^(?:\d{1,2}[.:：/]\d{1,2}(?:[.:：]\d{1,2})?|\d{1,2}月\d{1,2}日|\d+\s*(?:分钟|小时|天)前|"
    r"刚刚|昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|\d+)$"
)


def is_valid_scanned_session_title(title: str) -> bool:
    """Filter out clipped preview fragments, timestamps, announcements, and WeCom system chats."""
    t = (title or "").strip()
    if len(t) < 2:
        return False
    if t in _SCAN_SYSTEM_TITLES:
        return False
    if _SCAN_PURE_TIME_RE.fullmatch(t):
        return False
    if _SCAN_NOISE_PREFIX_RE.match(t):
        return False
    if any(k in t for k in ("尊敬的业主", "今日在线技术服务", "很高兴为您服务", "您可以@我了解")):
        return False
    # Reject clipped sender:message lines like '许太仁：好了' or '李博文: 发了'
    if re.search(r"[:：]", t):
        if re.match(r"^[\u4e00-\u9fffA-Za-z0-9_\-·()（）\s]{1,18}[:：]", t):
            return False
        if not re.search(r"(?:VIP|售后|群|电竞|网咖|网吧|酒店|联盟|Plus|银杏|矩阵|【|\[)", t, re.IGNORECASE):
            return False
    return True


def normalize_scroll_roi(roi: list[float] | None) -> list[float] | None:
    """Validate and clamp normalized [x1, y1, x2, y2] scroll ROI."""
    if not roi or len(roi) != 4:
        return None
    try:
        x1, y1, x2, y2 = [max(0.0, min(1.0, float(v))) for v in roi]
    except (TypeError, ValueError):
        return None
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    if (x2 - x1) < 0.05 or (y2 - y1) < 0.08:
        return None
    return [round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)]


class WeComListener:
    """Polls the desktop WeCom window for unread messages in whitelisted sessions."""

    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        inspector: VisualInspector | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.selectors = settings.uia_selectors or {}
        self.inspector = inspector or VisualInspector(self.selectors.get("ocr_fallback", {}))
        self._discovered_colleagues_path = settings.project_root / "data" / "discovered_colleagues.json"
        self.discovered_colleagues: set[str] = set(load_discovered_colleagues(self._discovered_colleagues_path))
        self.debounce = DebounceBuffer(
            settings.app.debounce_seconds,
            ignore_sender_patterns=list(settings.store_aliases.ignore_sender_patterns or []),
            colleague_duty=settings.store_aliases.colleague_duty,
            discovered_colleagues=self.discovered_colleagues,
        )
        self._last_window_state: str = "unknown"
        self._last_window_warn_ts: float = 0.0
        self._last_member_scan_ts: float = 0.0
        self._recent_sidebar_images: dict[tuple[str, str], float] = {}
        # Pixel-diff incremental OCR cache (drops idle poll from ~5.9s -> ~0.15s!)
        self._prev_hdr_thumb: Any = None
        self._cached_open_header: str = ""
        self._prev_msg_thumb: Any = None
        self._prev_list_thumb: Any = None
        self._last_full_ocr_mono: float = 0.0
        self._has_live_polled: bool = False

    def get_discovered_colleagues(self) -> list[str]:
        return sorted(self.discovered_colleagues)

    def _discover_colleagues_from_member_pane(self, window_bgr: Any) -> list[str]:
        """Auto-discover internal company colleagues (e.g. under '重庆玩吧 >') from WeCom's right-side member list."""
        duty = self.settings.store_aliases.colleague_duty
        if not duty.enabled or not duty.auto_discover_from_member_pane or window_bgr is None:
            return []
        now = time.monotonic()
        if (now - self._last_member_scan_ts) < 30.0:
            return []
        self._last_member_scan_ts = now

        try:
            _, right_div = self._detect_vertical_pane_dividers(window_bgr)
            if right_div is None or not (0.70 <= right_div <= 0.94):
                return []
            w_px = float(max(400, int(window_bgr.shape[1])))
            pane_norm = [min(0.95, right_div + 3.0 / w_px), 0.015, 0.998, 0.985]
            pane_bgr, _ = self.inspector.crop_bgr(window_bgr, pane_norm)
            if pane_bgr is None or pane_bgr.size == 0:
                return []
            lines = self.inspector.read_text_lines(pane_bgr)
            found_names = parse_company_members_from_ocr_lines(lines, company_name=duty.company_name)
            # Filter out names already covered by TM玩吧-* / configured colleague_names (or 1-char OCR typos thereof)
            from difflib import SequenceMatcher as _SM

            known_pool = list(duty.colleague_names or []) + list(self.discovered_colleagues)
            newly_added: list[str] = []
            for n in found_names:
                if n in self.discovered_colleagues:
                    continue
                if is_company_colleague(
                    n,
                    duty,
                    discovered_names=None,
                    ignore_sender_patterns=self.settings.store_aliases.ignore_sender_patterns,
                ):
                    continue
                if any(_SM(None, n.lower(), k.lower()).ratio() >= 0.65 for k in known_pool if k):
                    continue
                newly_added.append(n)
            if newly_added:
                self.discovered_colleagues.update(newly_added)
                save_discovered_colleagues(self._discovered_colleagues_path, sorted(self.discovered_colleagues))
                logger.info(
                    "[值班协同·自动识别成员] 从企微群成员栏「%s >」新发现 %d 位同事：%s",
                    duty.company_name,
                    len(newly_added),
                    ", ".join(newly_added),
                )
            return newly_added
        except Exception as exc:
            logger.debug("Member pane colleague discovery skipped: %s", exc)
            return []

    def check_colleague_handled_live(self, session_name: str, since_mono: float) -> dict[str, str] | None:
        """Fast pre-execution / pre-send guard: check if a company colleague already replied '好了' in session_name.

        1) Instant 0ms check against DebounceBuffer's recorded colleague completions.
        2) Offscreen PrintWindow live scan (~150ms, zero focus theft) of WeCom's open chat + left session list,
           catching colleagues who replied while local 7B was running inference (8-14s)!
        """
        duty = self.settings.store_aliases.colleague_duty
        if not duty.enabled:
            return None

        cached = self.debounce.get_recent_colleague_done(session_name, since_mono)
        if cached is not None:
            return cached

        # Only capture the live WeCom desktop window when this listener is actively polling live WeCom
        # (prevents offline unit tests / API reprocess runs from reading unrelated open WeCom windows).
        if not self._has_live_polled:
            return None

        try:
            found = self.find_window(activate=False)
            if not found:
                return None
            _, rect = found
            window_bgr = self.capture_window_bgr(rect, prefer_print_window=True)
            if window_bgr is None or window_bgr.size == 0:
                return None

            target_key = normalize_duty_session_key(session_name)
            if not target_key:
                return None

            # Also refresh member list if open (throttled)
            self._discover_colleagues_from_member_pane(window_bgr)

            # Check 1: Currently open chat pane
            open_header = self.read_chat_header(rect, window_bgr=window_bgr)
            if open_header and normalize_duty_session_key(open_header) == target_key:
                msg = self._extract_latest_incoming(
                    rect,
                    session_name=open_header,
                    session_type=SessionType.GROUP,
                    window_bgr=window_bgr,
                )
                if (
                    msg is not None
                    and is_company_colleague(
                        msg.sender_name,
                        duty,
                        discovered_names=self.discovered_colleagues,
                        ignore_sender_patterns=self.settings.store_aliases.ignore_sender_patterns,
                    )
                    and is_colleague_done_reply(msg.text, duty)
                ):
                    self.debounce.record_colleague_done(session_name, msg.sender_name, msg.text)
                    return {"colleague": msg.sender_name, "reply": msg.text, "company": duty.company_name}

            # Check 2: Left session list row preview (only trust fresh replies: 刚刚 / <=4分钟前, never 30分钟前/昨天!)
            list_norm = self.get_roi_norm(rect, "session_list", window_bgr=window_bgr)
            list_bgr, _ = self.inspector.crop_bgr(window_bgr, list_norm)
            list_lines = self.read_session_list_text_lines(list_bgr)
            # Map row approximate y -> right-side timestamp token to reject stale colleague replies (e.g. '31分钟前')
            time_tokens = [
                (ln.center_y, ln.text.strip())
                for ln in list_lines
                if ln.left_x > float(list_bgr.shape[1]) * 0.72 and SESSION_TIME_RE.match(ln.text.strip())
            ]
            rows = self.parse_session_list_rows(list_lines, float(list_bgr.shape[1]), [])
            for row in rows:
                r_key = normalize_duty_session_key(row.session_name)
                if not r_key:
                    continue
                if r_key == target_key or r_key in target_key or target_key in r_key:
                    # Reject stale sidebar preview timestamps (>=5分钟前, 小时前, 昨天, 前天, 星期, dates)
                    nearest_time = ""
                    best_dy = 999.0
                    for ty, ttxt in time_tokens:
                        dy = abs(ty - row.center_y)
                        if dy < best_dy and dy <= 24.0:
                            best_dy = dy
                            nearest_time = ttxt
                    if nearest_time and nearest_time != "刚刚":
                        m_min = re.fullmatch(r"(\d+)分钟前", nearest_time)
                        if not m_min or int(m_min.group(1)) > 4:
                            continue
                    if (
                        row.sender_name
                        and is_company_colleague(
                            row.sender_name,
                            duty,
                            discovered_names=self.discovered_colleagues,
                            ignore_sender_patterns=self.settings.store_aliases.ignore_sender_patterns,
                        )
                        and is_colleague_done_reply(row.preview_text, duty)
                    ):
                        self.debounce.record_colleague_done(session_name, row.sender_name, row.preview_text)
                        return {"colleague": row.sender_name, "reply": row.preview_text, "company": duty.company_name}
        except Exception as exc:
            logger.debug("Live colleague-handled check skipped: %s", exc)
        return None

    def _warn_window_state(self, state: str, message: str, *, interval_seconds: float = 60.0) -> None:
        now = time.monotonic()
        if state != self._last_window_state or (now - self._last_window_warn_ts) >= interval_seconds:
            logger.warning("%s", message)
            self._last_window_warn_ts = now
        self._last_window_state = state

    def find_window(self, activate: bool = True) -> tuple[Any, WindowRect] | None:
        import ctypes
        import ctypes.wintypes as wt

        win_cfg = self.selectors.get("window", {})
        target_cls = win_cfg.get("class_name", "WeWorkWindow")

        # Fast Win32 FindWindowW path (immune to transient COMError when unrelated desktop windows close)
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            try:
                user32.SetProcessDPIAware()
            except Exception:
                pass
            user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
            user32.FindWindowW.restype = wt.HWND
            user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
            user32.GetWindowRect.restype = wt.BOOL
            user32.IsIconic.argtypes = [wt.HWND]
            user32.IsIconic.restype = wt.BOOL
            user32.IsWindowVisible.argtypes = [wt.HWND]
            user32.IsWindowVisible.restype = wt.BOOL

            hwnd = int(user32.FindWindowW(target_cls, None) or 0)
            if hwnd:
                is_vis = bool(user32.IsWindowVisible(hwnd))
                is_ico = bool(user32.IsIconic(hwnd))
                if not is_vis or is_ico:
                    # Do NOT fall through to UIA fallback (which returns -32000,-32000 & spams blank PrintWindow)!
                    state = "minimized" if is_ico else "hidden_tray"
                    state_cn = "最小化到任务栏" if is_ico else "隐藏在系统托盘"
                    self._warn_window_state(
                        state,
                        f"企业微信主窗口当前处于「{state_cn}」状态（hwnd={hwnd}），Windows 不会渲染画面；"
                        "请从任务栏点开还原企微窗口（无需置顶，放其他窗口后面即可后台静默抓屏）。",
                    )
                    return None
                rc = wt.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    w, h = rc.right - rc.left, rc.bottom - rc.top
                    if rc.left > -10000 and rc.top > -10000 and w > 200 and h > 200:
                        if self._last_window_state in ("minimized", "hidden_tray", "not_found"):
                            logger.info("企业微信主窗口已恢复可见（hwnd=%s, %dx%d），恢复实时抓屏。", hwnd, w, h)
                        self._last_window_state = "visible"
                        if activate:
                            try:
                                user32.SetForegroundWindow.argtypes = [wt.HWND]
                                user32.SetForegroundWindow.restype = wt.BOOL
                                user32.SetForegroundWindow(hwnd)
                                time.sleep(0.15)
                            except Exception:
                                pass
                        return hwnd, WindowRect(rc.left, rc.top, rc.right, rc.bottom, hwnd=hwnd)
        except Exception as exc:
            logger.debug("Win32 FindWindowW fallback triggered: %s", exc)

        # UIA fallback with per-child COMError resilience
        import uiautomation as auto  # type: ignore

        try:
            root = auto.GetRootControl()
            children = root.GetChildren()
        except Exception as exc:
            logger.warning("UIA GetRootControl failed: %s", exc)
            return None

        for child in children:
            try:
                cls_name = child.ClassName or ""
                win_name = child.Name or ""
                if cls_name == target_cls or "企业微信" in win_name:
                    r = child.BoundingRectangle
                    w, h = r.right - r.left, r.bottom - r.top
                    if r.left <= -10000 or r.top <= -10000 or w <= 200 or h <= 200:
                        self._warn_window_state(
                            "minimized",
                            "企业微信主窗口当前处于最小化状态，请从任务栏点开还原（无需置顶）以恢复后台抓屏。",
                        )
                        return None
                    if activate:
                        try:
                            child.SetActive()
                            time.sleep(0.15)
                        except Exception:
                            pass
                    hwnd = int(getattr(child, "NativeWindowHandle", 0) or 0)
                    self._last_window_state = "visible"
                    return child, WindowRect(r.left, r.top, r.right, r.bottom, hwnd=hwnd)
            except Exception:
                continue
        self._warn_window_state("not_found", "未检测到企业微信主窗口，请确认企业微信已登录并打开。")
        return None

    def capture_window_bgr(self, rect: WindowRect, *, prefer_print_window: bool = True) -> Any:
        """Capture full WeCom window image (offscreen PrintWindow first, fallback to mss)."""
        if prefer_print_window and rect.hwnd:
            pw = self.inspector.capture_window(rect.hwnd, rect.width, rect.height)
            if pw is not None:
                return pw[0]
        bgr, _ = self.inspector.capture_region(rect.left, rect.top, rect.right, rect.bottom)
        return bgr

    @staticmethod
    def _detect_vertical_pane_dividers(window_bgr: Any) -> tuple[float | None, float | None]:
        """Auto-detect WeCom's crisp 1px vertical pane borders (session_list | chat | optional right sidebar).

        Eliminates left-edge text clipping (e.g. '万象店' -> '象店', '天河新天地店' -> '河新天地店')
        even when the user resizes WeCom, drags the session-list splitter, or toggles the right panel.
        """
        if window_bgr is None or not hasattr(window_bgr, "shape") or len(window_bgr.shape) < 3:
            return None, None
        h, w = int(window_bgr.shape[0]), int(window_bgr.shape[1])
        if w < 400 or h < 300:
            return None, None
        band = window_bgr[int(h * 0.15) : int(h * 0.85), :, :].astype(float)
        col_mean = band.mean(axis=(0, 2))
        col_std = band.std(axis=0).mean(axis=1)

        left_div: float | None = None
        best_left_score = 0.0
        for x in range(int(w * 0.20), int(w * 0.55)):
            if col_std[x] < 8.0 and 165.0 < col_mean[x] < 238.0:
                right_contrast = float(col_mean[min(w - 1, x + 3)] - col_mean[x])
                left_contrast = float(col_mean[max(0, x - 3)] - col_mean[x])
                contrast = max(right_contrast, left_contrast)
                if contrast >= 4.0 and right_contrast >= 3.0:
                    score = contrast - col_std[x] * 0.5
                    if score > best_left_score:
                        best_left_score = score
                        left_div = x / float(w)

        right_div: float | None = None
        best_right_score = 0.0
        for x in range(int(w * 0.72), int(w * 0.94)):
            if col_std[x] < 8.0 and 165.0 < col_mean[x] < 238.0:
                left_contrast = float(col_mean[max(0, x - 3)] - col_mean[x])
                right_contrast = float(col_mean[min(w - 1, x + 3)] - col_mean[x])
                contrast = max(left_contrast, right_contrast)
                if contrast >= 4.0 and left_contrast >= 3.0:
                    score = contrast - col_std[x] * 0.5
                    if score > best_right_score:
                        best_right_score = score
                        right_div = x / float(w)

        return left_div, right_div

    def get_roi_norm(self, rect: WindowRect, name: str, *, window_bgr: Any = None) -> list[float]:
        """Compute normalized [x1, y1, x2, y2] ROI with auto horizontal divider + fixed-pixel vertical anchoring.

        WeCom 5.0's vertical pane splitter can be dragged by the user, while its top search bar (~108px),
        chat header (~66px), and bottom toolbar+input (~230px) have fixed pixel heights.
        """
        rois = self.selectors.get("rois", {})
        defaults = {
            "session_list": [0.05, 0.11, 0.430, 0.99],
            "chat_header": [0.434, 0.015, 0.866, 0.085],
            "message_area": [0.434, 0.085, 0.866, 0.715],
        }
        norm = list(rois.get(name, defaults.get(name, [0.0, 0.0, 1.0, 1.0])))

        # Dynamically snap horizontal bounds to the actual 1px vertical pane borders when window_bgr is available
        if window_bgr is not None and name in ("session_list", "chat_header", "message_area"):
            left_div, right_div = self._detect_vertical_pane_dividers(window_bgr)
            w_px = float(max(400, int(window_bgr.shape[1])))
            if left_div is not None:
                if name == "session_list":
                    norm[2] = round(max(norm[0] + 0.15, left_div - 2.0 / w_px), 4)
                else:
                    norm[0] = round(min(norm[2] - 0.15, left_div + 3.0 / w_px), 4)
            if right_div is not None and name in ("chat_header", "message_area"):
                norm[2] = round(max(norm[0] + 0.15, right_div - 2.0 / w_px), 4)

        px_cfg = self.selectors.get("adaptive_vertical_px") or {}
        if not px_cfg.get("enabled"):
            return norm

        h = float(max(300, rect.height))
        if name == "session_list":
            y1 = min(0.35, float(px_cfg.get("session_list_top_px", 110)) / h)
            return [norm[0], round(y1, 4), norm[2], norm[3]]
        if name == "chat_header":
            y1 = max(0.0, float(px_cfg.get("header_top_px", 8)) / h)
            y2 = min(0.25, float(px_cfg.get("header_bottom_px", 68)) / h)
            return [norm[0], round(y1, 4), norm[2], round(max(y1 + 0.04, y2), 4)]
        if name == "message_area":
            y1 = min(0.25, float(px_cfg.get("message_top_px", 70)) / h)
            bottom_inset = float(px_cfg.get("message_bottom_inset_px", 232))
            y2 = max(y1 + 0.20, min(0.92, (h - bottom_inset) / h))
            return [norm[0], round(y1, 4), norm[2], round(y2, 4)]
        return norm

    def get_input_point_norm(self, rect: WindowRect) -> list[float]:
        rois = self.selectors.get("rois", {})
        pt = list(rois.get("input_box_point", [0.58, 0.82]))
        px_cfg = self.selectors.get("adaptive_vertical_px") or {}
        if not px_cfg.get("enabled"):
            return pt
        h = float(max(300, rect.height))
        inset = float(px_cfg.get("input_bottom_inset_px", 120))
        y = max(0.50, min(0.95, (h - inset) / h))
        return [pt[0], round(y, 4)]

    def get_session_avatar_skip_px(self, list_bgr: Any) -> int:
        """Left pixel width of WeCom's group avatar column to exclude from session-list OCR."""
        ocr_cfg = self.selectors.get("ocr_fallback") or {}
        skip = int(ocr_cfg.get("session_avatar_skip_px", 60))
        w = int(getattr(list_bgr, "shape", (0, 0))[1])
        if w < 180 or skip <= 0:
            return 0
        return min(skip, int(w * 0.22))

    def read_session_list_text_lines(self, list_bgr: Any, min_score: float = 0.55) -> list[OCRLine]:
        """Run RapidOCR ONLY on the message text column of session_list (skipping the avatar column)."""
        if isinstance(self.inspector, VisualInspector):
            return self.inspector.read_text_lines(
                list_bgr,
                min_score=min_score,
                crop_left_px=self.get_session_avatar_skip_px(list_bgr),
            )
        return self.inspector.read_text_lines(list_bgr)

    def read_chat_header(self, rect: WindowRect, *, window_bgr: Any = None) -> str:
        header_norm = self.get_roi_norm(rect, "chat_header", window_bgr=window_bgr)
        if window_bgr is not None:
            bgr, _ = self.inspector.crop_bgr(window_bgr, header_norm)
        else:
            l, t, r, b = rect.roi_pixels(header_norm)
            bgr, _ = self.inspector.capture_region(l, t, r, b)
        lines = self.inspector.read_text_lines(bgr)
        return self.parse_header_from_ocr_lines(lines)

    @staticmethod
    def parse_header_from_ocr_lines(lines: list[OCRLine]) -> str:
        """Merge split OCR fragments on the topmost title line and normalize bracket glitches."""
        if not lines:
            return ""
        clean = [ln for ln in lines if ln.tilt_ratio <= 0.12]
        if not clean:
            clean = lines
        top_y = min(ln.center_y for ln in clean)
        top_row = sorted(
            (ln for ln in clean if abs(ln.center_y - top_y) <= 14.0),
            key=lambda ln: ln.left_x,
        )
        merged = " ".join(ln.text.strip() for ln in top_row if ln.text.strip())
        return normalize_ocr_session_name(merged)

    @staticmethod
    def parse_session_list_rows(
        lines: list[OCRLine],
        area_width: float,
        red_dots: list[RedDotCandidate] | None = None,
    ) -> list[SessionRowPreview]:
        """Group session_list OCR lines into structured (group_name, sender, preview, has_red_dot) rows."""
        red_dots = red_dots or []
        content_lines: list[OCRLine] = []
        for ln in lines:
            if ln.tilt_ratio > 0.12:
                continue
            txt = ln.text.strip()
            if not txt:
                continue
            # Skip avatar red-dot counts on the far left (x < 13% width) and right-side timestamps
            if ln.right_x < area_width * 0.145:
                continue
            if ln.left_x > area_width * 0.78 and SESSION_TIME_RE.match(txt):
                continue
            if txt in ("外部", "企微", "微信") and ln.left_x > area_width * 0.45:
                continue
            content_lines.append(ln)

        if not content_lines:
            return []

        # Cluster OCR fragments sitting on the same horizontal text line (|dy| <= 8px),
        # then sort EACH horizontal cluster strictly left-to-right by left_x so a right-side
        # fragment that sits 0.5px higher can NEVER jump ahead of the left-side sender prefix!
        content_lines.sort(key=lambda ln: ln.center_y)
        row_clusters: list[list[OCRLine]] = []
        for ln in content_lines:
            if row_clusters:
                avg_y = sum(x.center_y for x in row_clusters[-1]) / len(row_clusters[-1])
                if abs(ln.center_y - avg_y) <= 8.0:
                    row_clusters[-1].append(ln)
                    continue
            row_clusters.append([ln])

        merged_lines: list[tuple[float, float, str]] = []  # (y, left_x, text)
        for cluster in row_clusters:
            cluster.sort(key=lambda x: x.left_x)
            avg_y = sum(x.center_y for x in cluster) / len(cluster)
            min_x = min(x.left_x for x in cluster)
            joined = " ".join(x.text.strip() for x in cluster if x.text.strip())
            merged_lines.append((avg_y, min_x, joined))

        # Pair consecutive (title, preview) lines separated by 12..29 px vertically.
        # Guard against cross-row bleeding:
        # 1) Never let a clipped preview line at top edge (e.g. '许太仁：好了', '【有人@我】...') swallow the NEXT real group title!
        # 2) Never swallow a second line that looks like a group/store title (even single-store groups without 【VIP】)!
        rows: list[SessionRowPreview] = []
        i = 0
        while i < len(merged_lines):
            y1, _, raw_title = merged_lines[i]
            raw_preview = ""
            row_center_y = y1 + 10.0
            first_is_clipped_preview = bool(
                _SCAN_NOISE_PREFIX_RE.match(raw_title.strip())
                or _SCAN_PURE_TIME_RE.fullmatch(raw_title.strip())
                or re.match(r"^[\u4e00-\u9fffA-Za-z0-9_\-·()（）\s]{1,18}[:：]", raw_title.strip())
            )
            if not first_is_clipped_preview and i + 1 < len(merged_lines):
                y2, _, maybe_preview = merged_lines[i + 1]
                dy = y2 - y1
                mp = maybe_preview.strip()
                looks_like_title = bool(
                    re.search(r"^(?:[【\[]|\(不补网费\)|（不补网费）)|售后群(?:\s*外?部?)?$", mp)
                    or (
                        not re.search(r"[:：@]|\[(?:图片|语音|视频|文件|表情|动画表情)\]|\d{7,}|收银|前台|吧台|客服", mp)
                        and not _SCAN_NOISE_PREFIX_RE.match(mp)
                        and re.search(r"(?:电竞|网咖|网吧|俱乐部|联盟|Plus|VIP)$", mp, re.IGNORECASE)
                    )
                )
                if 12.0 <= dy <= 29.0 and not looks_like_title:
                    raw_preview = maybe_preview
                    row_center_y = (y1 + y2) / 2.0
                    i += 2
                else:
                    i += 1
            else:
                i += 1

            session_name = normalize_ocr_session_name(raw_title)
            if not session_name or len(session_name) < 2:
                continue

            # Clean trailing OCR timestamp fragments that occasionally stick onto long preview lines
            preview_clean = re.sub(
                r"\s*(?:刚刚|\d+分钟前|\d+小时前|昨天|前天)\s*$",
                "",
                raw_preview.strip(),
            ).strip()

            sender_name = "群成员"
            preview_text = preview_clean
            if preview_text:
                m_split = re.match(r"^([^:：;；]{1,30})[:：]\s*(.+)$", preview_text)
                if not m_split:
                    # Also recover OCR colon->semicolon glitch like '李博文;好了' when prefix looks like a sender name
                    m_semi = re.match(r"^([\u4e00-\u9fffA-Za-z0-9()（）\-_·@\s]{2,24})[;；]\s*(.+)$", preview_text)
                    if m_semi and not re.search(r"\d{6,}", m_semi.group(1)):
                        m_split = m_semi
                if m_split:
                    sender_name = normalize_ocr_sender_name(m_split.group(1))
                    preview_text = m_split.group(2).strip()
                else:
                    # Recover colon-dropped sender + media/ack tag (e.g. '蜜葉网咖金州店收银-李彤[图片]',
                    # '丰盛电竞@银座吧台电话15662662837[图片]', '尚阳[图片]', '邮电大学 砚歌好的')
                    norm_media_preview = re.sub(r"[\[【]?图片[\]】]|[\[【]图片[\]】]?", "[图片]", preview_text)
                    m_nocolon = re.match(
                        r"^([\u4e00-\u9fffA-Za-z0-9()（）\-_·@\s]{2,32}?)\s*(\[(?:图片|语音|文件|表情|视频|动画表情)\]|好的谢谢|谢谢|收到|好的|好了|改了)$",
                        norm_media_preview,
                    )
                    if m_nocolon:
                        cand_sender = m_nocolon.group(1).strip()
                        if (
                            cand_sender
                            and not re.fullmatch(r"[\d\s]+", cand_sender)
                            and not re.search(r"(?<!\d)\d{8}(?!\d)", cand_sender)
                            and not re.search(r"(?:补\d|扣\d|核销|作废|发券|网费)", cand_sender)
                        ):
                            sender_name = normalize_ocr_sender_name(cand_sender)
                            preview_text = m_nocolon.group(2).strip()

            # Real WeCom unread red badge always sits on the avatar's TOP-RIGHT corner
            # (d.y - y1 ≈ -9.5px, strictly above or level with the title line; NEVER down in the avatar body!)
            has_dot = any(-18.0 <= (d.y - y1) <= 8.0 for d in red_dots)
            rows.append(
                SessionRowPreview(
                    session_name=session_name,
                    sender_name=sender_name,
                    preview_text=preview_text,
                    has_red_dot=has_dot,
                    center_y=row_center_y,
                    raw_title=raw_title,
                    raw_preview=raw_preview,
                )
            )
        return rows

    def switch_to_standby(self, rect: WindowRect) -> None:
        """Return focus to standby session (e.g. 文件传输助手) so future customer messages trigger unread badges."""
        import pyperclip  # type: ignore
        import uiautomation as auto  # type: ignore

        standby = self.settings.app.standby_session
        if not standby:
            return
        try:
            auto.SendKeys("{Ctrl}f")
            time.sleep(0.25)
            pyperclip.copy(standby)
            auto.SendKeys("{Ctrl}v")
            time.sleep(0.4)
            auto.SendKeys("{Enter}")
            time.sleep(0.25)
        except Exception as exc:
            logger.warning("Failed to switch back to standby session %s: %s", standby, exc)

    @staticmethod
    def _post_wheel_scroll(hwnd: int, screen_x: int, screen_y: int, *, notches: int) -> None:
        """Send background WM_MOUSEWHEEL to WeWorkWindow at screen (x, y) — zero click, zero focus steal."""
        if not hwnd or notches == 0:
            return
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.PostMessageW.restype = wt.BOOL

        WM_MOUSEWHEEL = 0x020A
        sign = 1 if notches > 0 else -1
        remaining = abs(int(notches))
        lparam = ((int(screen_y) & 0xFFFF) << 16) | (int(screen_x) & 0xFFFF)
        # Send in smooth 6-notch bursts so Qt's scroll viewport processes every step cleanly
        while remaining > 0:
            step = min(6, remaining)
            delta = sign * 120 * step
            wparam = ((delta & 0xFFFF) << 16)
            user32.PostMessageW(hwnd, WM_MOUSEWHEEL, wparam, lparam)
            remaining -= step
            time.sleep(0.035)

    def capture_session_list_preview(self) -> dict[str, Any]:
        """Capture clean offscreen WeCom screenshot + detected session_list ROI for visual range selection."""
        found = self.find_window(activate=False)
        if not found:
            return {
                "ok": False,
                "reason": "未读取到企业微信画面（请确认企业微信已打开且未最小化到任务栏，无需置顶）",
            }
        _, rect = found
        window_bgr = self.capture_window_bgr(rect, prefer_print_window=True)
        if window_bgr is None or window_bgr.size == 0:
            return {"ok": False, "reason": "后台抓取企业微信窗口画面失败"}
        default_roi = self.get_roi_norm(rect, "session_list", window_bgr=window_bgr)
        h, w = window_bgr.shape[:2]
        return {
            "ok": True,
            "window_bgr": window_bgr,
            "width": int(w),
            "height": int(h),
            "default_roi": [round(float(v), 4) for v in default_roi],
        }

    @staticmethod
    def _scanned_title_key(title: str) -> str:
        """Exact normalized dedup key after OCR typo repair (NEVER fuzzy-collapses distinct branches like 一店 vs 二店!)."""
        return re.sub(r"[\s【】\[\]()（）·\-_]+", "", (title or "").strip()).lower()

    def scan_single_frame_titles(
        self,
        *,
        scroll_roi: list[float] | None = None,
        include_open_header: bool = False,
    ) -> dict[str, Any]:
        """Capture one offscreen PrintWindow frame and extract all valid session titles inside ROI."""
        found = self.find_window(activate=False)
        if not found:
            return {
                "ok": False,
                "reason": "未读取到企业微信可见会话列表（请确认企业微信窗口已打开且未最小化到任务栏）",
                "titles": [],
                "roi_used": [],
            }
        _, rect = found
        window_bgr = self.capture_window_bgr(rect, prefer_print_window=True)
        if window_bgr is None or window_bgr.size == 0:
            return {"ok": False, "reason": "后台抓取企业微信窗口画面失败", "titles": [], "roi_used": []}

        custom_roi = normalize_scroll_roi(scroll_roi)
        active_roi = custom_roi or [round(float(v), 4) for v in self.get_roi_norm(rect, "session_list", window_bgr=window_bgr)]
        list_bgr, _ = self.inspector.crop_bgr(window_bgr, active_roi)
        list_lines = self.read_session_list_text_lines(list_bgr)
        rows = self.parse_session_list_rows(list_lines, float(list_bgr.shape[1]), [])

        titles: list[str] = []
        seen: set[str] = set()
        for row in rows:
            t = (row.session_name or "").strip()
            if not is_valid_scanned_session_title(t):
                continue
            k = self._scanned_title_key(t)
            if k and k not in seen:
                seen.add(k)
                titles.append(t)

        if include_open_header and custom_roi is None:
            try:
                open_header = self.read_chat_header(rect, window_bgr=window_bgr)
                if open_header and is_valid_scanned_session_title(open_header):
                    k = self._scanned_title_key(open_header)
                    if k and k not in seen:
                        seen.add(k)
                        titles.append(open_header)
            except Exception:
                pass

        return {"ok": True, "titles": titles, "roi_used": active_roi}

    def scan_session_list_with_scroll(
        self,
        *,
        scroll_pages: int = 0,
        scroll_roi: list[float] | None = None,
        notches_per_page: int = 10,
        step_delay_seconds: float = 0.28,
        return_to_start: bool = True,
    ) -> dict[str, Any]:
        """Offscreen PrintWindow + background WM_MOUSEWHEEL multi-page scan of WeCom's session list.

        Never clicks any row, never steals focus, never clears unread red dots.
        Uses gentle default 10-notch overlap steps and exact normalized key dedup (never drops distinct
        branches like 一店/二店!). Stops early when 2 consecutive scroll steps hit the bottom.
        """
        found = self.find_window(activate=False)
        if not found:
            return {
                "ok": False,
                "reason": "未读取到企业微信可见会话列表（请确认企业微信窗口已打开且未最小化到任务栏）",
                "titles": [],
                "pages_scanned": 0,
                "scroll_steps": 0,
                "reached_bottom": False,
                "roi_used": [],
            }
        _, rect = found
        window_bgr = self.capture_window_bgr(rect, prefer_print_window=True)
        if window_bgr is None or window_bgr.size == 0:
            return {
                "ok": False,
                "reason": "后台抓取企业微信窗口画面失败",
                "titles": [],
                "pages_scanned": 0,
                "scroll_steps": 0,
                "reached_bottom": False,
                "roi_used": [],
            }

        custom_roi = normalize_scroll_roi(scroll_roi)
        active_roi = custom_roi or [round(float(v), 4) for v in self.get_roi_norm(rect, "session_list", window_bgr=window_bgr)]
        x1, y1, x2, y2 = rect.roi_pixels(active_roi)
        scroll_cx = (x1 + x2) // 2
        scroll_cy = (y1 + y2) // 2

        max_scrolls = max(0, min(40, int(scroll_pages)))
        notches = max(3, min(60, int(notches_per_page)))
        names: list[str] = []
        seen_keys: set[str] = set()

        def _add(title: str) -> bool:
            t = (title or "").strip()
            if not is_valid_scanned_session_title(t):
                return False
            key = self._scanned_title_key(t)
            if not key or key in seen_keys:
                return False
            seen_keys.add(key)
            names.append(t)
            return True

        def _scan_frame(frame_bgr: Any) -> tuple[int, tuple[str, ...]]:
            list_bgr, _ = self.inspector.crop_bgr(frame_bgr, active_roi)
            list_lines = self.read_session_list_text_lines(list_bgr)
            rows = self.parse_session_list_rows(list_lines, float(list_bgr.shape[1]), [])
            added_here = 0
            frame_keys: list[str] = []
            for row in rows:
                t = (row.session_name or "").strip()
                if is_valid_scanned_session_title(t):
                    frame_keys.append(self._scanned_title_key(t))
                if _add(t):
                    added_here += 1
            return added_here, tuple(frame_keys)

        pages_scanned = 0
        actual_scrolls = 0
        reached_bottom = False
        stale_pages = 0
        prev_sig: tuple[str, ...] = ()

        try:
            _, prev_sig = _scan_frame(window_bgr)
            pages_scanned = 1
            if custom_roi is None:
                try:
                    open_header = self.read_chat_header(rect, window_bgr=window_bgr)
                    if open_header:
                        _add(open_header)
                except Exception:
                    pass

            for _ in range(max_scrolls):
                self._post_wheel_scroll(rect.hwnd, scroll_cx, scroll_cy, notches=-notches)
                actual_scrolls += 1
                time.sleep(max(0.12, float(step_delay_seconds)))
                next_bgr = self.capture_window_bgr(rect, prefer_print_window=True)
                if next_bgr is None or next_bgr.size == 0:
                    break
                added_here, cur_sig = _scan_frame(next_bgr)
                pages_scanned += 1
                if added_here == 0 and (not cur_sig or cur_sig == prev_sig):
                    stale_pages += 1
                    if stale_pages >= 2:
                        reached_bottom = True
                        break
                else:
                    stale_pages = 0
                prev_sig = cur_sig
        finally:
            if return_to_start and actual_scrolls > 0 and rect.hwnd:
                try:
                    self._post_wheel_scroll(rect.hwnd, scroll_cx, scroll_cy, notches=notches * actual_scrolls)
                except Exception as exc:
                    logger.debug("Scroll back to start skipped: %s", exc)

        return {
            "ok": True,
            "titles": names,
            "pages_scanned": pages_scanned,
            "scroll_steps": actual_scrolls,
            "reached_bottom": reached_bottom,
            "roi_used": active_roi,
        }

    def scan_visible_session_names(self) -> list[str]:
        """Offscreen PrintWindow scan of currently visible WeCom session titles (zero click, zero focus steal)."""
        res = self.scan_session_list_with_scroll(scroll_pages=0, return_to_start=False)
        return list(res.get("titles") or [])

    @staticmethod
    def _region_changed(prev_thumb: Any, cur_bgr: Any, *, threshold: float = 0.6) -> tuple[bool, Any]:
        """Fast (~0.2ms) downsampled grayscale L1 pixel diff to skip redundant RapidOCR on static frames."""
        import numpy as np

        if cur_bgr is None or getattr(cur_bgr, "size", 0) == 0:
            return True, None
        cur_thumb = cur_bgr[::4, ::4].mean(axis=2).astype(np.int16)
        if prev_thumb is None or prev_thumb.shape != cur_thumb.shape:
            return True, cur_thumb
        diff = float(np.abs(cur_thumb - prev_thumb).mean())
        return diff >= threshold, cur_thumb

    def _poll_passive_shadow(self, rect: WindowRect) -> list[IncomingMessage]:
        """Zero-click background shadow scan via PrintWindow with pixel-diff incremental OCR."""
        window_bgr = self.capture_window_bgr(rect, prefer_print_window=True)
        self._discover_colleagues_from_member_pane(window_bgr)
        list_norm = self.get_roi_norm(rect, "session_list", window_bgr=window_bgr)

        now_mono = time.monotonic()
        force_full = (now_mono - self._last_full_ocr_mono) >= 30.0
        if force_full:
            self._last_full_ocr_mono = now_mono

        # 1) Inspect currently open chat on the right pane (ONLY run OCR when header or message pixels changed!)
        hdr_norm = self.get_roi_norm(rect, "chat_header", window_bgr=window_bgr)
        hdr_bgr, _ = self.inspector.crop_bgr(window_bgr, hdr_norm)
        hdr_changed, next_hdr_thumb = self._region_changed(None if force_full else self._prev_hdr_thumb, hdr_bgr)
        if hdr_changed:
            self._prev_hdr_thumb = next_hdr_thumb
            open_header = self.read_chat_header(rect, window_bgr=window_bgr)
            self._cached_open_header = open_header
        else:
            open_header = self._cached_open_header

        if open_header:
            matched_type = self.settings.whitelist.match_session(open_header)
            if matched_type is not None:
                msg_norm = self.get_roi_norm(rect, "message_area", window_bgr=window_bgr)
                msg_bgr, _ = self.inspector.crop_bgr(window_bgr, msg_norm)
                msg_changed, next_msg_thumb = self._region_changed(
                    None if (force_full or hdr_changed) else self._prev_msg_thumb, msg_bgr
                )
                if msg_changed:
                    self._prev_msg_thumb = next_msg_thumb
                    msg = self._extract_latest_incoming(
                        rect,
                        session_name=open_header,
                        session_type=SessionType(matched_type),
                        window_bgr=window_bgr,
                    )
                    if msg is not None and not self.store.is_processed(msg.msg_hash):
                        if self.debounce.push(msg):
                            logger.info(
                                "[影子扫屏·当前窗口] 捕获白名单群=%s 发送人=%s 内容=%s",
                                open_header,
                                msg.sender_name,
                                msg.text[:80],
                            )

        # 2) Inspect all visible whitelisted rows in the left session_list (skip OCR if pixels unchanged!)
        list_bgr, _ = self.inspector.crop_bgr(window_bgr, list_norm)
        list_changed, next_list_thumb = self._region_changed(None if force_full else self._prev_list_thumb, list_bgr)
        if not list_changed:
            return self.debounce.pop_ready()
        self._prev_list_thumb = next_list_thumb

        red_dots = self.inspector.detect_red_dots(list_bgr)
        list_lines = self.read_session_list_text_lines(list_bgr)
        rows = self.parse_session_list_rows(list_lines, float(list_bgr.shape[1]), red_dots)

        def _core_session_key(name: str) -> str:
            s = re.sub(r"[【\[（(](?:VIP|重要客户|不补网费|银杏Plus|银杏PLUS|矩阵Plus|矩阵PLUS)[】\]）)]", "", name or "", flags=re.IGNORECASE)
            return re.sub(r"[\s【】\[\]()（）·\-_]+", "", s).lower()

        open_header_core = _core_session_key(open_header) if open_header else ""

        for row in rows:
            matched_type = self.settings.whitelist.match_session(row.session_name)
            if matched_type is None:
                continue
            # Avoid duplicating the exact chat currently open on the right (even if OCR dropped leading 【VIP】 on header)
            if open_header_core:
                row_core = _core_session_key(row.session_name)
                if row_core and (row_core == open_header_core or row_core in open_header_core or open_header_core in row_core):
                    continue
            if not row.preview_text:
                continue
            cleaned_preview = re.sub(r"(\d+)\s*人\s*小时", r"\1个小时", row.preview_text)
            # Repair broken OCR media brackets like '图片】' / '[图片】' so pure-media lines never burn 7B GPU!
            cleaned_preview = re.sub(r"[\[【]?图片[\]】]|[\[【]图片[\]】]?", "[图片]", cleaned_preview)
            carrier = detect_carrier_type(cleaned_preview, has_image_crop=False)
            sender = row.session_name if matched_type == "direct" else row.sender_name
            now_mono = time.monotonic()
            # Prune stale sidebar image sightings (>180s)
            self._recent_sidebar_images = {
                k: ts for k, ts in self._recent_sidebar_images.items() if now_mono - ts <= 180.0
            }
            img_key = (
                re.sub(r"[\s\[\]【】()（）]+", "", row.session_name).lower(),
                re.sub(r"\s*@(?:微信|企业微信|企微).*$", "", sender or "").strip().lower(),
            )
            if carrier == CarrierType.IMAGE or "[图片]" in cleaned_preview:
                self._recent_sidebar_images[img_key] = now_mono

            has_recent_img = (
                img_key in self._recent_sidebar_images
                and not re.search(r"(?<!\d)\d{8}(?!\d)", cleaned_preview)
            )
            # Detect sidebar-width truncation where preview cuts right after a dangling verb (e.g. '@A玩吧旋转牛马28702185补')
            is_sidebar_truncated = bool(
                cleaned_preview.rstrip().endswith(("..", "…"))
                or re.search(r"\d{8}\s*(?:各?补发?|各?扣除?|核销|作废|发放?|修改?|改|送|返还?|反)$", cleaned_preview.strip())
            )
            ctx_list = [{"sender": sender, "text": cleaned_preview}]
            if has_recent_img and carrier != CarrierType.IMAGE:
                ctx_list.append(
                    {
                        "sender": "__system_hint__",
                        "text": "[sidebar_recent_image] 该发送人刚刚发送过图片（无打扰被动扫屏未点进会话，未获取图片画面）",
                    }
                )
            if is_sidebar_truncated:
                ctx_list.append(
                    {
                        "sender": "__system_hint__",
                        "text": "[sidebar_truncated_preview] 左侧会话列表预览宽度有限被截断，未显示完整金额/参数",
                    }
                )
            stable_text = re.sub(r"[,，.。…!！?？\s]+$", "", cleaned_preview).strip() or cleaned_preview
            msg_hash = StateStore.compute_message_hash(row.session_name, sender, stable_text, "")
            if self.store.is_processed(msg_hash):
                continue
            pushed = self.debounce.push(
                IncomingMessage(
                    session_name=row.session_name,
                    session_type=SessionType(matched_type),
                    sender_name=sender,
                    carrier_type=carrier,
                    text=cleaned_preview,
                    context_messages=ctx_list,
                    is_at_me="@" in cleaned_preview,
                    msg_hash=msg_hash,
                )
            )
            if pushed:
                logger.info(
                    "[影子扫屏·会话列表] 捕获白名单群=%s 发送人=%s 内容=%s",
                    row.session_name,
                    sender,
                    cleaned_preview[:80],
                )

        return self.debounce.pop_ready()

    def poll_once(self) -> list[IncomingMessage]:
        """Scan WeCom for new whitelisted messages.

        In shadow mode with ``shadow_passive_scan=True``, uses non-intrusive offscreen PrintWindow
        capture (zero clicks, zero focus theft). In active mode, verifies whitelist on session_list
        rows BEFORE clicking so non-whitelisted groups are never touched.
        """
        self._has_live_polled = True
        if self.settings.app.shadow_mode and self.settings.app.shadow_passive_scan:
            found = self.find_window(activate=False)
            if not found:
                return self.debounce.pop_ready()
            _, rect = found
            return self._poll_passive_shadow(rect)

        import uiautomation as auto  # type: ignore

        found = self.find_window(activate=False)
        if not found:
            return self.debounce.pop_ready()

        _, rect = found
        window_bgr = self.capture_window_bgr(rect, prefer_print_window=True)
        self._discover_colleagues_from_member_pane(window_bgr)
        list_norm = self.get_roi_norm(rect, "session_list", window_bgr=window_bgr)
        sl, st, sr, sb = rect.roi_pixels(list_norm)

        list_bgr, _ = self.inspector.crop_bgr(window_bgr, list_norm)
        red_dots = self.inspector.detect_red_dots(list_bgr)
        if not red_dots:
            return self.debounce.pop_ready()

        # Pre-check row titles via OCR so we ONLY activate/click whitelisted groups!
        list_lines = self.read_session_list_text_lines(list_bgr)
        rows = self.parse_session_list_rows(list_lines, float(list_bgr.shape[1]), red_dots)
        target_rows = [
            r for r in rows if r.has_red_dot and self.settings.whitelist.match_session(r.session_name) is not None
        ]
        if not target_rows:
            return self.debounce.pop_ready()

        found_active = self.find_window(activate=True)
        if not found_active:
            return self.debounce.pop_ready()
        _, rect = found_active
        sl, st, sr, sb = rect.roi_pixels(list_norm)

        for row in target_rows:
            click_x = sl + int((sr - sl) * 0.45)
            click_y = st + int(row.center_y)
            auto.Click(click_x, click_y)
            time.sleep(0.35)

            session_name = self.read_chat_header(rect)
            if not session_name:
                continue

            matched_type = self.settings.whitelist.match_session(session_name)
            if matched_type is None:
                logger.debug("Session '%s' not in whitelist after click, skipping.", session_name)
                continue

            msg = self._extract_latest_incoming(
                rect,
                session_name=session_name,
                session_type=SessionType(matched_type),
            )
            if msg is not None and not self.store.is_processed(msg.msg_hash):
                self.debounce.push(msg)

            self.switch_to_standby(rect)

        return self.debounce.pop_ready()

    def _extract_latest_incoming(
        self,
        rect: WindowRect,
        *,
        session_name: str,
        session_type: SessionType,
        window_bgr: Any = None,
    ) -> IncomingMessage | None:
        msg_norm = self.get_roi_norm(rect, "message_area", window_bgr=window_bgr)
        if window_bgr is not None:
            msg_bgr, msg_png = self.inspector.crop_bgr(window_bgr, msg_norm)
            area_width = float(msg_bgr.shape[1])
        else:
            ml, mt, mr, mb = rect.roi_pixels(msg_norm)
            area_width = float(mr - ml)
            msg_bgr, msg_png = self.inspector.capture_region(ml, mt, mr, mb)

        lines = self.inspector.read_text_lines(msg_bgr)
        return self.build_message_from_ocr_lines(
            lines,
            area_width=area_width,
            session_name=session_name,
            session_type=session_type,
            image_bytes=msg_png,
        )

    def _is_sender_header_line(
        self,
        ln: OCRLine,
        next_ln: OCRLine | None,
        ignore_patterns: list[str],
    ) -> bool:
        txt = ln.text.strip()
        if not txt or len(txt) > 42:
            return False
        if SENDER_NICK_RE.search(txt):
            return True
        if re.match(r"^T?M玩吧[-—]", txt):
            return True
        if is_ignored_sender(txt, ignore_patterns):
            return True
        # Internal WeCom colleague headers have no '@...' tag, sit slightly left of bubbles (left_x <= 32),
        # contain only short Chinese/English name chars without digits, and sit 16..44px above a bubble line.
        if (
            next_ln is not None
            and ln.left_x <= 32.0
            and next_ln.left_x >= ln.left_x + 5.0
            and 16.0 <= (next_ln.center_y - ln.center_y) <= 44.0
            and re.fullmatch(r"[\u4e00-\u9fffA-Za-z·()（）_-]{2,14}", txt)
            and not any(k in txt for k in ("好了", "收到", "谢谢", "好的", "麻烦", "补", "扣", "发券", "网费"))
        ):
            return True
        return False

    def build_message_from_ocr_lines(
        self,
        lines: list[OCRLine],
        *,
        area_width: float,
        session_name: str,
        session_type: SessionType,
        image_bytes: bytes | None = None,
    ) -> IncomingMessage | None:
        """Filter out diagonal watermarks, UI chrome, right-side self bubbles & timestamps,
        and pair sender nickname with latest bubble.
        """
        outgoing_ratio = float(
            self.selectors.get("ocr_fallback", {}).get("outgoing_bubble_x_ratio", 0.62)
        )
        incoming_lines: list[OCRLine] = []
        for ln in lines:
            txt = ln.text.strip()
            if not txt:
                continue
            if ln.tilt_ratio > 0.12:
                continue
            if WECOM_UI_NOISE_RE.match(txt):
                continue
            if TIME_DIVIDER_RE.fullmatch(txt):
                continue
            if is_outgoing_bubble(ln.center_x, area_width, outgoing_x_ratio=outgoing_ratio):
                continue
            incoming_lines.append(ln)

        if not incoming_lines:
            return None

        sender_name = session_name if session_type == SessionType.DIRECT else "群成员"
        context_msgs: list[dict[str, str]] = []
        ignore_patterns = list(self.settings.store_aliases.ignore_sender_patterns or [])

        if session_type == SessionType.GROUP:
            blocks: list[tuple[str, list[str]]] = []
            cur_sender = "群成员"
            cur_body: list[str] = []
            last_body_y: float | None = None
            for idx, ln in enumerate(incoming_lines):
                txt = ln.text.strip()
                nxt = incoming_lines[idx + 1] if idx + 1 < len(incoming_lines) else None
                if self._is_sender_header_line(ln, nxt, ignore_patterns):
                    if cur_body:
                        blocks.append((cur_sender, cur_body))
                        cur_body = []
                    cur_sender = txt
                    last_body_y = None
                else:
                    # A >=54px vertical gap between two bubbles indicates a NEW sender whose faint gray header
                    # OCR missed (e.g. colleague replying '好了' 70px below a customer's message)!
                    if cur_body and last_body_y is not None and (ln.center_y - last_body_y) >= 54.0:
                        blocks.append((cur_sender, cur_body))
                        cur_sender = "群成员"
                        cur_body = []
                    cur_body.append(txt)
                    last_body_y = ln.center_y
            if cur_body:
                blocks.append((cur_sender, cur_body))

            if not blocks:
                return None

            sender_name, latest_body_lines = blocks[-1]
            sender_name = normalize_ocr_sender_name(sender_name)
            # Collect up to 3 recent bubbles from the SAME sender across the last 6 visible blocks
            # (tolerates interleaved bot/other-store messages like 'A玩吧旋转牛马' between a customer's image and text,
            # while stopping immediately if an internal colleague already replied '好了'!)
            selected_indices: list[int] = [len(blocks) - 1]
            duty_cfg = self.settings.store_aliases.colleague_duty
            for b_idx in range(len(blocks) - 2, max(-1, len(blocks) - 7), -1):
                prev_sender = normalize_ocr_sender_name(blocks[b_idx][0])
                prev_joined = " ".join(blocks[b_idx][1])
                if (
                    duty_cfg.enabled
                    and is_company_colleague(
                        prev_sender,
                        duty_cfg,
                        discovered_names=self.discovered_colleagues,
                        ignore_sender_patterns=ignore_patterns,
                    )
                    and is_colleague_done_reply(prev_joined, duty_cfg)
                ):
                    break
                if self.debounce._same_sender_bucket(prev_sender, sender_name):
                    selected_indices.append(b_idx)
                    if len(selected_indices) >= 3:
                        break
            selected_indices.sort()

            merged_body_lines: list[str] = []
            for b_idx in selected_indices:
                for ln_txt in blocks[b_idx][1]:
                    cleaned_ln = re.sub(r"(\d+)\s*人\s*小时", r"\1个小时", ln_txt).strip()
                    if not cleaned_ln:
                        continue
                    # Drop member-card barcode boilerplate caption while keeping the 8-digit UID itself
                    if cleaned_ln in ("请出示会员码给服务员", "出示会员码给服务员"):
                        continue
                    merged_body_lines.append(cleaned_ln)

            latest_text = "\n".join(merged_body_lines[-6:]).strip()
            for b_sender, b_lines in blocks[-8:]:
                context_msgs.append({"sender": b_sender, "text": "\n".join(b_lines)})
        else:
            recent_texts = [re.sub(r"(\d+)\s*人\s*小时", r"\1个小时", ln.text) for ln in incoming_lines[-8:]]
            latest_text = "\n".join(recent_texts[-4:]).strip()
            context_msgs = [{"sender": sender_name, "text": t} for t in recent_texts]

        if not latest_text:
            return None

        carrier = detect_carrier_type(latest_text, has_image_crop=image_bytes is not None)
        stable_text = re.sub(r"[,，.。…!！?？\s]+$", "", latest_text).strip() or latest_text
        msg_hash = StateStore.compute_message_hash(session_name, sender_name, stable_text, "")
        # Attach chat-pane screenshot whenever carrier is image/card/unknown, an 8-digit UID is missing,
        # OR the text is a short/context follow-up ('帮补一下', '这个', '如图') so Vision can combine image + text!
        has_uid8 = bool(re.search(r"(?<!\d)\d{8}(?!\d)", latest_text))
        is_followup_ref = bool(
            len(re.sub(r"\s+", "", latest_text)) <= 18
            or re.search(r"(?:如图|看图|截图|上面|这个|这张|那个|那张|帮补一下|帮忙补一下|补一下)", latest_text)
        )
        attach_vision = image_bytes is not None and (
            carrier.value in ("image", "card", "unknown") or not has_uid8 or is_followup_ref
        )

        return IncomingMessage(
            session_name=session_name,
            session_type=session_type,
            sender_name=sender_name,
            carrier_type=carrier,
            text=latest_text,
            image_bytes=image_bytes if attach_vision else None,
            context_messages=context_msgs,
            is_at_me="@" in latest_text,
            msg_hash=msg_hash,
        )
