"""Core data models for messages, decisions, and action results."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class SessionType(str, Enum):
    DIRECT = "direct"
    GROUP = "group"


class CarrierType(str, Enum):
    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    CARD = "card"
    VOICE = "voice"
    EMOJI = "emoji"
    SYSTEM = "system"
    RECALL = "recall"
    UNKNOWN = "unknown"


class MessageCategory(str, Enum):
    ACTIONABLE = "actionable"
    IGNORE = "ignore"
    NEED_HUMAN = "need_human"


class IncomingMessage(BaseModel):
    session_name: str
    session_type: SessionType
    sender_name: str
    carrier_type: CarrierType = CarrierType.TEXT
    text: str = ""
    msg_time: str = ""
    image_bytes: bytes | None = None
    image_mime_type: str = "image/png"
    context_messages: list[dict[str, str]] = Field(default_factory=list)
    is_at_me: bool = False
    msg_hash: str = ""


class PlannedAction(BaseModel):
    """Single executable action inside a single or composite (multi-step) workflow plan."""

    intent: str
    fields: dict[str, Any] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)
    note: str = ""


class BrainDecision(BaseModel):
    message_category: MessageCategory
    intent: str | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    fields: dict[str, Any] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)
    actions: list[PlannedAction] = Field(default_factory=list)
    need_human: bool = False
    reason: str = ""
    suggested_reply: str | None = None


class ActionResult(BaseModel):
    success: bool
    action_name: str
    summary: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    dry_run: bool = False
    screenshot_path: str | None = None
    login_expired: bool = False


class PipelineOutcome(BaseModel):
    status: str
    msg_hash: str
    session_name: str
    decision: BrainDecision | None = None
    action_result: ActionResult | None = None
    action_results: list[ActionResult] = Field(default_factory=list)
    reply_text: str | None = None
    provider_used: str | None = None
    reason: str = ""
