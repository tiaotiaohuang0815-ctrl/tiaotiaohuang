"""WeCom desktop listener supporting visual_roi (WeCom 5.x) with PrintWindow passive shadow scan."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from src.brain.models import IncomingMessage, SessionType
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
    s = s.replace("电竞竟", "电竞").replace("电竟", "电竞").replace("新霾", "新疆")
    s = s.replace("【星美电】", "【星美电竞】")
    s = s.replace("卜下电竞", "卜卜电竞").replace("江西喵电竞", "江西怒喵电竞").replace("江西忍喵电竞", "江西怒喵电竞")
    s = re.sub(r"矩阵\s*P[Il1]us", "矩阵Plus", s, flags=re.IGNORECASE)
    s = re.sub(r"银[香查]PLUS", "银杏PLUS", s, flags=re.IGNORECASE)
    s = re.sub(r"银[香查]售后群", "银杏售后群", s)
    s = s.replace("【安徽族电竞连锁", "【安徽E族电竞连锁")
    s = re.sub(r"【VIP【", "【VIP】【", s)
    s = re.sub(r"【VIP】新【新疆", "【VIP】【新疆", s)
    s = re.sub(r"【(?:新A爱|新AI爱|新骊AI爱)电竞", "【新疆AI爱电竞", s)
    s = re.sub(r"【新[通骊霾]智盈电竞", "【新疆智盈电竞", s)
    s = re.sub(r"【新[通骊霾]常青电竞", "【新疆常青电竞", s)
    s = re.sub(r"【新趣丸电竞", "【新疆趣丸电竞", s)
    s = re.sub(r"【(?:深切切关|深切切天|深圳切天|深圳圳关)电竞", "【深圳圳天电竞", s)
    s = re.sub(r"售\s+售后群", "售后群", s)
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
    s = s.replace("电竞竟", "电竞").replace("电竟", "电竞").replace("新霾", "新疆")
    s = re.sub(r"售\s+售后群", "售后群", s)
    s = s.replace("轻醋", "轻酷").replace("经醋", "轻酷")
    s = s.replace("蜜葉", "蜜菓").replace("蜜業", "蜜菓")
    s = s.replace("干鸟电竞", "千鸟电竞")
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
    ) -> None:
        self.debounce_seconds = debounce_seconds
        self.ignore_sender_patterns = list(ignore_sender_patterns or [])
        self._pending: dict[tuple[str, int], tuple[float, list[IncomingMessage]]] = {}
        self._next_bucket: int = 0

    def _same_sender_bucket(self, a: str, b: str) -> bool:
        from difflib import SequenceMatcher

        sa = (a or "").strip()
        sb = (b or "").strip()
        if sa == sb:
            return True
        # Never merge across colleague/bot vs customer boundary!
        if self.ignore_sender_patterns:
            if is_ignored_sender(sa, self.ignore_sender_patterns) != is_ignored_sender(
                sb, self.ignore_sender_patterns
            ):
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
        """Buffer incoming message; isolates different senders so colleagues never swallow customer requests."""
        ts = time.monotonic() if now is None else now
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
        merged_hash = StateStore.compute_message_hash(
            last.session_name, last.sender_name, merged_text, last.msg_time
        )
        return last.model_copy(
            update={
                "text": merged_text,
                "image_bytes": image_bytes,
                "is_at_me": any(m.is_at_me for m in msgs),
                "msg_hash": merged_hash,
            }
        )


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
        self.debounce = DebounceBuffer(
            settings.app.debounce_seconds,
            ignore_sender_patterns=list(settings.store_aliases.ignore_sender_patterns or []),
        )
        self._last_window_state: str = "unknown"
        self._last_window_warn_ts: float = 0.0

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

    def get_roi_norm(self, rect: WindowRect, name: str) -> list[float]:
        """Compute normalized [x1, y1, x2, y2] ROI with optional fixed-pixel vertical anchoring.

        WeCom 5.0's top search bar (~108px), chat header (~66px), and bottom toolbar+input (~230px)
        have fixed pixel heights regardless of total window height (e.g. 775px vs 1006px).
        """
        rois = self.selectors.get("rois", {})
        defaults = {
            "session_list": [0.05, 0.11, 0.445, 0.99],
            "chat_header": [0.455, 0.015, 0.865, 0.085],
            "message_area": [0.455, 0.085, 0.865, 0.715],
        }
        norm = list(rois.get(name, defaults.get(name, [0.0, 0.0, 1.0, 1.0])))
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

    def read_chat_header(self, rect: WindowRect, *, window_bgr: Any = None) -> str:
        header_norm = self.get_roi_norm(rect, "chat_header")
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
        # Guard against cross-row bleeding: never pair a second line that looks like a group title!
        rows: list[SessionRowPreview] = []
        i = 0
        while i < len(merged_lines):
            y1, _, raw_title = merged_lines[i]
            raw_preview = ""
            row_center_y = y1 + 10.0
            if i + 1 < len(merged_lines):
                y2, _, maybe_preview = merged_lines[i + 1]
                dy = y2 - y1
                looks_like_title = bool(
                    re.search(r"^(?:[【\[]|\(不补网费\)|（不补网费）)|售后群(?:\s*外?部?)?$", maybe_preview.strip())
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
                m_split = re.match(r"^([^:：]{1,30})[:：]\s*(.+)$", preview_text)
                if m_split:
                    sender_name = normalize_ocr_sender_name(m_split.group(1))
                    preview_text = m_split.group(2).strip()
                else:
                    # Recover colon-dropped sender + media/ack tag (e.g. '蜜葉网咖金州店收银-李彤[图片]',
                    # '丰盛电竞@银座吧台电话15662662837[图片]', '邮电大学 砚歌好的')
                    m_nocolon = re.match(
                        r"^([\u4e00-\u9fffA-Za-z0-9()（）\-_·@\s]{3,32}?)\s*(\[(?:图片|语音|文件|表情|视频|动画表情)\]|好的谢谢|谢谢|收到|好的|好了|改了)$",
                        preview_text,
                    )
                    if m_nocolon:
                        cand_sender = m_nocolon.group(1).strip()
                        if (
                            cand_sender
                            and not re.search(r"(?<!\d)\d{8}(?!\d)", cand_sender)
                            and not re.search(r"(?:补\d|扣\d|核销|作废|发券|网费)", cand_sender)
                        ):
                            sender_name = normalize_ocr_sender_name(cand_sender)
                            preview_text = m_nocolon.group(2).strip()

            has_dot = any(abs(d.y - y1) <= 24.0 for d in red_dots)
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

    def _poll_passive_shadow(self, rect: WindowRect) -> list[IncomingMessage]:
        """Zero-click background shadow scan via PrintWindow (never steals focus or clears unread dots)."""
        window_bgr = self.capture_window_bgr(rect, prefer_print_window=True)
        list_norm = self.get_roi_norm(rect, "session_list")

        # 1) Inspect currently open chat on the right pane (full message text + image crop)
        open_header = self.read_chat_header(rect, window_bgr=window_bgr)
        if open_header:
            matched_type = self.settings.whitelist.match_session(open_header)
            if matched_type is not None:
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

        # 2) Inspect all visible whitelisted rows in the left session_list without clicking
        list_bgr, _ = self.inspector.crop_bgr(window_bgr, list_norm)
        red_dots = self.inspector.detect_red_dots(list_bgr)
        list_lines = self.inspector.read_text_lines(list_bgr)
        rows = self.parse_session_list_rows(list_lines, float(list_bgr.shape[1]), red_dots)

        for row in rows:
            matched_type = self.settings.whitelist.match_session(row.session_name)
            if matched_type is None:
                continue
            # Avoid duplicating the exact chat currently open on the right (handled with full text above)
            if open_header and row.session_name == open_header:
                continue
            if not row.preview_text:
                continue
            carrier = detect_carrier_type(row.preview_text, has_image_crop=False)
            sender = row.session_name if matched_type == "direct" else row.sender_name
            stable_text = re.sub(r"[,，.。…!！?？\s]+$", "", row.preview_text).strip() or row.preview_text
            msg_hash = StateStore.compute_message_hash(row.session_name, sender, stable_text, "")
            if self.store.is_processed(msg_hash):
                continue
            pushed = self.debounce.push(
                IncomingMessage(
                    session_name=row.session_name,
                    session_type=SessionType(matched_type),
                    sender_name=sender,
                    carrier_type=carrier,
                    text=row.preview_text,
                    context_messages=[{"sender": sender, "text": row.preview_text}],
                    is_at_me="@" in row.preview_text,
                    msg_hash=msg_hash,
                )
            )
            if pushed:
                logger.info(
                    "[影子扫屏·会话列表] 捕获白名单群=%s 发送人=%s 内容=%s",
                    row.session_name,
                    sender,
                    row.preview_text[:80],
                )

        return self.debounce.pop_ready()

    def poll_once(self) -> list[IncomingMessage]:
        """Scan WeCom for new whitelisted messages.

        In shadow mode with ``shadow_passive_scan=True``, uses non-intrusive offscreen PrintWindow
        capture (zero clicks, zero focus theft). In active mode, verifies whitelist on session_list
        rows BEFORE clicking so non-whitelisted groups are never touched.
        """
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
        list_norm = self.get_roi_norm(rect, "session_list")
        sl, st, sr, sb = rect.roi_pixels(list_norm)

        window_bgr = self.capture_window_bgr(rect, prefer_print_window=True)
        list_bgr, _ = self.inspector.crop_bgr(window_bgr, list_norm)
        red_dots = self.inspector.detect_red_dots(list_bgr)
        if not red_dots:
            return self.debounce.pop_ready()

        # Pre-check row titles via OCR so we ONLY activate/click whitelisted groups!
        list_lines = self.inspector.read_text_lines(list_bgr)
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
        msg_norm = self.get_roi_norm(rect, "message_area")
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
        if is_ignored_sender(txt, ignore_patterns):
            return True
        # Internal WeCom colleague headers have no '@...' tag, sit slightly left of bubbles (left_x <= 12),
        # contain only short Chinese/English name chars without digits, and sit 18..42px above a bubble line.
        if (
            next_ln is not None
            and ln.left_x <= 13.0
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
            for idx, ln in enumerate(incoming_lines):
                txt = ln.text.strip()
                nxt = incoming_lines[idx + 1] if idx + 1 < len(incoming_lines) else None
                if self._is_sender_header_line(ln, nxt, ignore_patterns):
                    if cur_body:
                        blocks.append((cur_sender, cur_body))
                        cur_body = []
                    cur_sender = txt
                else:
                    cur_body.append(txt)
            if cur_body:
                blocks.append((cur_sender, cur_body))

            if not blocks:
                return None

            sender_name, latest_body_lines = blocks[-1]
            sender_name = normalize_ocr_sender_name(sender_name)
            latest_text = "\n".join(latest_body_lines[-4:]).strip()
            for b_sender, b_lines in blocks[-6:]:
                context_msgs.append({"sender": b_sender, "text": "\n".join(b_lines)})
        else:
            recent_texts = [ln.text for ln in incoming_lines[-8:]]
            latest_text = "\n".join(recent_texts[-3:]).strip()
            context_msgs = [{"sender": sender_name, "text": t} for t in recent_texts]

        if not latest_text:
            return None

        carrier = detect_carrier_type(latest_text, has_image_crop=image_bytes is not None)
        stable_text = re.sub(r"[,，.。…!！?？\s]+$", "", latest_text).strip() or latest_text
        msg_hash = StateStore.compute_message_hash(session_name, sender_name, stable_text, "")

        return IncomingMessage(
            session_name=session_name,
            session_type=session_type,
            sender_name=sender_name,
            carrier_type=carrier,
            text=latest_text,
            image_bytes=image_bytes if carrier.value in ("image", "card", "unknown") else None,
            context_messages=context_msgs,
            is_at_me="@" in latest_text,
            msg_hash=msg_hash,
        )
