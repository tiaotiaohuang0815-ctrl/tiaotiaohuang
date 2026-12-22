"""Multi-staff duty coordination: identify internal company colleagues (e.g. 重庆玩吧)
and detect when a colleague has already replied '好了/已补/已发' so the bot aborts immediately
without double-operating Yinxing or double-replying in WeCom groups.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

from pydantic import BaseModel, Field

DEFAULT_COLLEAGUE_NAMES: list[str] = [
    "许太仁",
    "李博文",
    "李建文",
    "李浩翔",
    "会咬人的兔",
    "谭伟",
    "陈睿",
    "黄龙",
    "柯云枫",
    "李柏林",
    "刘林",
    "向航",
    "夏申奥",
    "张珂",
    "张坤",
    "赵淇",
    "郑郝",
    "小齐-15823245716",
    "谢继-18580096622",
]

DEFAULT_DONE_REPLY_PATTERNS: list[str] = [
    "好了",
    "好啦",
    "好咯",
    "已补",
    "已发",
    "已核销",
    "已作废",
    "已取消",
    "已改",
    "改好了",
    "补好了",
    "发好了",
    "已处理",
    "处理好了",
    "已清空",
    "已清零",
    "已解绑",
    "已重置",
    "已清除",
    "已退",
    "补了",
    "发了",
    "作废了",
    "取消了",
    "改了",
    "清了",
    "消了",
    "解绑了",
    "重置了",
    "弄好了",
    "搞定",
    "完成",
    "可以了",
    "ok",
    "OK",
]


class ColleagueDutyConfig(BaseModel):
    """Configuration for multi-colleague shift coordination under the user's enterprise."""

    enabled: bool = True
    company_name: str = "重庆玩吧"
    colleague_names: list[str] = Field(default_factory=lambda: list(DEFAULT_COLLEAGUE_NAMES))
    done_reply_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_DONE_REPLY_PATTERNS))
    auto_discover_from_member_pane: bool = True
    suppress_window_seconds: int = 120
    auto_resolve_human_queue: bool = True


def normalize_duty_session_key(session_name: str) -> str:
    """Normalize group titles so '【VIP】【深圳星美电竞】售后群' and '【深圳星美电竞】售后群' share one lock."""
    s = re.sub(
        r"[【\[（(](?:VIP|重要客户|不补网费|银杏Plus|银杏PLUS|矩阵Plus|矩阵PLUS)[】\]）)]",
        "",
        session_name or "",
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\s*(?:外[部都]|外)\s*$", "", s)
    return re.sub(r"[\s【】\[\]()（）·\-_]+", "", s).lower()


def _clean_member_entry(raw: str) -> str:
    """Clean one colleague name from config or right-pane member OCR (strip badges/ellipsis)."""
    s = (raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"\s*(?:群主|管理员|外部|企业微信|企微)\s*$", "", s).strip()
    s = re.sub(r"[.。…]+$", "", s).strip()
    return s


def _sender_matches_colleague_token(sender: str, token: str) -> bool:
    """Safely check whether a WeCom sender name matches a configured/discovered colleague entry."""
    s = (sender or "").strip()
    t = _clean_member_entry(token)
    if not s or not t or len(t) < 2:
        return False

    s_low = s.lower()
    t_low = t.lower()
    if s_low == t_low:
        return True

    # Strip parenthesized display alias on sender: '李博文(TM玩吧-李博文)' -> base='李博文', inner='TM玩吧-李博文'
    m_paren = re.match(r"^([^（(]+)[（(]([^）)]*)[）)]?$", s)
    s_base = m_paren.group(1).strip().lower() if m_paren else s_low
    s_inner = m_paren.group(2).strip().lower() if m_paren else ""

    # Also strip parenthesized suffix on token (e.g. truncated OCR '李博文(TM玩吧-李')
    m_tp = re.match(r"^([^（(]+)[（(]([^）)]*)[）)]?$", t)
    t_base = m_tp.group(1).strip().lower() if m_tp else t_low

    if s_base == t_low or s_base == t_base:
        return True

    # Truncated prefix match for longer nicknames (e.g. '会咬人的兔' matches '会咬人的兔子')
    if len(t_base) >= 4 and (s_base.startswith(t_base) or t_base.startswith(s_base) and len(s_base) >= 4):
        return True

    # '小齐-15823245716' -> exact full match or phone/prefix match ('小齐-1582...')
    if "-" in t_base:
        parts = [p.strip() for p in t_base.split("-") if p.strip()]
        if len(parts) >= 2 and re.fullmatch(r"\d{7,11}", parts[-1]):
            if parts[-1] in s_low:
                return True
            if s_base == parts[0] or s_base.startswith(f"{parts[0]}-"):
                return True

    # Colleague branded prefix forms: 'TM玩吧-张珂', 'TM 玩吧-谭伟', 'Tm玩吧-李柏林'
    if re.search(rf"(?:TM\s*玩吧[-—_\s]+|玩吧[-—_\s]+){re.escape(t_base)}(?:$|\b|[（(\s])", s, re.IGNORECASE):
        return True
    if s_inner and (s_inner == t_low or t_base in s_inner and "玩吧" in s_inner):
        return True

    return False


def is_company_colleague(
    sender_name: str,
    cfg: ColleagueDutyConfig | None = None,
    *,
    discovered_names: Iterable[str] | None = None,
    ignore_sender_patterns: Iterable[str] | None = None,
) -> bool:
    """Return True if sender belongs to the configured internal company (default: 重庆玩吧)."""
    name = (sender_name or "").strip()
    if not name or name == "群成员":
        return False

    # External WeChat customers in open-chat view always carry '@微信' — never an internal 重庆玩吧 colleague!
    if re.search(r"@\s*微信\s*$", name):
        return False

    # Exclude rival group robots (they are ignored, NOT human colleagues completing tasks)
    if re.search(r"旋转牛马|^A玩吧|^小助手$", name, re.IGNORECASE):
        return False

    duty = cfg or ColleagueDutyConfig()
    company = (duty.company_name or "").strip()
    if company and re.search(rf"@\s*{re.escape(company)}", name, re.IGNORECASE):
        return True

    # Standard internal naming convention: 'TM玩吧-xxx', 'TM 玩吧-xxx', '李博文(TM玩吧-李博文)'
    if re.search(r"TM\s*玩吧[-—_\s]", name, re.IGNORECASE):
        return True

    for tok in duty.colleague_names:
        if _sender_matches_colleague_token(name, tok):
            return True

    if discovered_names:
        for tok in discovered_names:
            if _sender_matches_colleague_token(name, tok):
                return True

    # Also honor explicit human colleague patterns in ignore_sender_patterns (excluding bots)
    if ignore_sender_patterns:
        for pat in ignore_sender_patterns:
            if not pat or any(bot in pat for bot in ("旋转牛马", "A玩吧", "小助手")):
                continue
            try:
                if re.search(pat, name, re.IGNORECASE):
                    return True
            except re.error:
                pass

    return False


def is_colleague_done_reply(text: str, cfg: ColleagueDutyConfig | None = None) -> bool:
    """Return True when a colleague's reply clearly indicates the request is already done (e.g. '好了', '已补')."""
    raw = (text or "").strip()
    if not raw:
        return False

    # Strip leading/trailing @mentions like '@万达店-小琳 好了' -> '好了'
    cleaned = re.sub(r"@[\u4e00-\u9fffA-Za-z0-9_·\-（）()]{1,24}(?:\s+|\u2005)?", " ", raw).strip()
    # Strip trailing punctuation and digits like '好了1', '好了！', 'ok~'
    cleaned = re.sub(r"^[，,。\.!！~～\s]+|[，,。\.!！~～\s]+$", "", cleaned).strip()
    if not cleaned:
        return False

    # Questions or requests from colleagues are NOT completion confirmations
    if re.search(r"[?？]|(?:吗|嘛|呢|哪个店|哪家店|会员号|会员ID|发一下|截图)$", cleaned):
        return False

    # Very long explanations (> 24 chars) are usually troubleshooting rather than a quick 'done' ack
    if len(cleaned) > 24:
        return False

    duty = cfg or ColleagueDutyConfig()
    patterns = [p.strip() for p in (duty.done_reply_patterns or DEFAULT_DONE_REPLY_PATTERNS) if p and p.strip()]
    norm = re.sub(r"[\s，,。\.!！~～]+", "", cleaned)
    norm_low = norm.lower()

    for pat in patterns:
        p_low = pat.lower()
        if norm_low == p_low:
            return True
        # Allow short natural suffixes: '好了1', '好了哈', '已补好了', '改好了哦', '已补20'
        if len(p_low) >= 2 and norm_low.startswith(p_low) and len(norm_low) <= len(p_low) + 6:
            return True

    # Also catch natural action-done phrasing like '补好了20' / '20补好了' / '券发好了' / '都好了'
    if re.fullmatch(
        r"(?:都|已经|全部|两个都|均)?(?:补|发|改|扣|核销|作废|取消|清|清空|清零|重置|解绑|处理|弄)?(?:好|完|完成|搞定)(?:了|啦|咯|哦|哈)?\d{0,3}",
        norm,
    ):
        return True

    return False


def parse_company_members_from_ocr_lines(
    lines: list[Any],
    *,
    company_name: str = "重庆玩吧",
) -> list[str]:
    """Extract colleague names listed directly under '<company_name> >' in WeCom's right-side member panel."""
    company = (company_name or "").strip()
    if not lines or not company:
        return []

    # Sort top-to-bottom, left-to-right
    ordered = sorted(lines, key=lambda ln: (getattr(ln, "center_y", 0.0), getattr(ln, "left_x", 0.0)))

    # Cluster fragments on the same horizontal row (e.g. '会咬人的兔...' + '群主' on same y)
    rows: list[list[Any]] = []
    for ln in ordered:
        txt = (getattr(ln, "text", "") or "").strip()
        if not txt:
            continue
        cy = float(getattr(ln, "center_y", 0.0))
        if rows and abs(cy - float(getattr(rows[-1][0], "center_y", 0.0))) <= 9.0:
            rows[-1].append(ln)
        else:
            rows.append([ln])

    in_company_section = False
    discovered: list[str] = []
    for row in rows:
        row.sort(key=lambda x: float(getattr(x, "left_x", 0.0)))
        texts = [(getattr(x, "text", "") or "").strip() for x in row]
        full = " ".join(texts).strip()
        if not full:
            continue

        # Detect start of our company section ('重庆玩吧 >' / '重庆玩吧>')
        if company in full:
            in_company_section = True
            continue

        if not in_company_section:
            continue

        # Stop when another company/external group section header begins (e.g. '微信 >', '外部联系人', 'xxx电竞 >')
        if re.search(r"[>›》]\s*$", full) or full.startswith(("微信", "外部", "群成员", "群公告", "搜索")):
            break

        # Drop right-aligned role badges ('群主', '管理员') and keep the member name fragment
        name_parts = [t for t in texts if t not in ("群主", "管理员", "我")]
        raw_name = " ".join(name_parts).strip()
        cleaned = _clean_member_entry(raw_name)
        # Skip noise / pure numbers / robot names
        if not cleaned or len(cleaned) < 2 or len(cleaned) > 28:
            continue
        if re.fullmatch(r"[\d\W]+", cleaned):
            continue
        if re.search(r"旋转牛马|^A玩吧", cleaned, re.IGNORECASE):
            continue
        if cleaned not in discovered:
            discovered.append(cleaned)

    return discovered


def load_discovered_colleagues(path: Path) -> list[str]:
    try:
        if not path.exists():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(x).strip() for x in data if str(x).strip()]
        if isinstance(data, dict) and isinstance(data.get("names"), list):
            return [str(x).strip() for x in data["names"] if str(x).strip()]
    except Exception:
        pass
    return []


def save_discovered_colleagues(path: Path, names: Iterable[str]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        unique = list(dict.fromkeys(str(x).strip() for x in names if str(x).strip()))
        path.write_text(
            json.dumps({"names": unique}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass
