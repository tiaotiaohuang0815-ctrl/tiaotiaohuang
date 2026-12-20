"""Reversible local PII masking so sensitive customer data is protected before cloud API calls."""

from __future__ import annotations

import re
from typing import Any

PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
ID_CARD_RE = re.compile(r"(?<!\d)(\d{17}[\dXx])(?!\d)")
EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})(?![A-Za-z0-9.-])"
)


class PIIMasker:
    def __init__(self) -> None:
        self._token_to_raw: dict[str, str] = {}
        self._raw_to_token: dict[str, str] = {}
        self._counters = {"PHONE": 0, "ID": 0, "EMAIL": 0}

    def _replace(self, kind: str, match: re.Match[str]) -> str:
        raw = match.group(1)
        if raw in self._raw_to_token:
            return self._raw_to_token[raw]
        self._counters[kind] += 1
        token = f"[{kind}_{self._counters[kind]}]"
        self._raw_to_token[raw] = token
        self._token_to_raw[token] = raw
        return token

    def mask_text(self, text: str) -> str:
        if not text:
            return text
        text = ID_CARD_RE.sub(lambda m: self._replace("ID", m), text)
        text = PHONE_RE.sub(lambda m: self._replace("PHONE", m), text)
        text = EMAIL_RE.sub(lambda m: self._replace("EMAIL", m), text)
        return text

    def unmask_text(self, text: str) -> str:
        if not text or not self._token_to_raw:
            return text
        out = text
        for token, raw in self._token_to_raw.items():
            out = out.replace(token, raw)
        return out

    def unmask_obj(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.unmask_text(obj)
        if isinstance(obj, list):
            return [self.unmask_obj(v) for v in obj]
        if isinstance(obj, dict):
            return {k: self.unmask_obj(v) for k, v in obj.items()}
        return obj
