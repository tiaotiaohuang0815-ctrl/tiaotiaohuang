"""Message carrier-type detection and incoming/outgoing bubble filtering."""

from __future__ import annotations

import re

from src.brain.models import CarrierType

SYSTEM_PATTERNS = [
    re.compile(r"邀请.+加入了群聊"),
    re.compile(r"加入了群聊"),
    re.compile(r"移出了群聊"),
    re.compile(r"退出了.{1,4}群聊"),
    re.compile(r"修改群名为"),
    re.compile(r"以上是打招呼的内容"),
    re.compile(r"你已添加了.+现在可以开始聊天了"),
    re.compile(r"^以下为新消息$"),
]

RECALL_PATTERNS = [
    re.compile(r"撤回了一条消息"),
]

CARRIER_MARKERS: list[tuple[re.Pattern[str], CarrierType]] = [
    (re.compile(r"^\[(图片|动画表情|Image)\]$", re.IGNORECASE), CarrierType.IMAGE),
    (re.compile(r"^\[(语音|Voice)\]", re.IGNORECASE), CarrierType.VOICE),
    (re.compile(r"^\[(文件|File)\]", re.IGNORECASE), CarrierType.FILE),
    (re.compile(r"^\[(链接|小程序|卡片|合并转发的聊天记录|名片)\]"), CarrierType.CARD),
]

PURE_EMOJI_RE = re.compile(r"^(\[[^\[\]]{1,8}\]|\s|[\U00010000-\U0010ffff\u2600-\u27bf])+$")


def detect_carrier_type(text: str, *, has_image_crop: bool = False) -> CarrierType:
    """Infer WeCom message carrier type from extracted text/markers and image presence."""
    cleaned = (text or "").strip()

    for pat in RECALL_PATTERNS:
        if pat.search(cleaned):
            return CarrierType.RECALL

    for pat in SYSTEM_PATTERNS:
        if pat.search(cleaned):
            return CarrierType.SYSTEM

    for pat, ctype in CARRIER_MARKERS:
        if pat.search(cleaned):
            return ctype

    if not cleaned:
        return CarrierType.IMAGE if has_image_crop else CarrierType.UNKNOWN

    if PURE_EMOJI_RE.match(cleaned):
        return CarrierType.EMOJI

    return CarrierType.TEXT


def is_outgoing_bubble(
    bubble_center_x: float,
    area_width: float,
    *,
    outgoing_x_ratio: float = 0.62,
) -> bool:
    """Determine if a message bubble is on the right side (sent by self)."""
    if area_width <= 0:
        return False
    return (bubble_center_x / area_width) >= outgoing_x_ratio
