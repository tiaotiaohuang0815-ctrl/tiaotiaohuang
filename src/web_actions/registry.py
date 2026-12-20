"""Whitelisted Web action registry (LLM can only invoke explicitly registered actions)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from src.brain.models import ActionResult

ActionHandler = Callable[[dict[str, Any], Any], ActionResult]


@dataclass
class ActionSpec:
    name: str
    description: str
    required_fields: list[str] = field(default_factory=list)
    optional_fields: list[str] = field(default_factory=list)
    risk_level: Literal["read", "write"] = "read"
    requires_browser: bool = True
    handler: ActionHandler | None = None

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "required_fields": self.required_fields,
            "optional_fields": self.optional_fields,
            "risk_level": self.risk_level,
            "requires_browser": self.requires_browser,
        }


class ActionRegistry:
    def __init__(self) -> None:
        self._actions: dict[str, ActionSpec] = {}

    def register(
        self,
        *,
        name: str,
        description: str,
        required_fields: list[str] | None = None,
        optional_fields: list[str] | None = None,
        risk_level: Literal["read", "write"] = "read",
        requires_browser: bool = True,
    ) -> Callable[[ActionHandler], ActionHandler]:
        def decorator(fn: ActionHandler) -> ActionHandler:
            self._actions[name] = ActionSpec(
                name=name,
                description=description,
                required_fields=required_fields or [],
                optional_fields=optional_fields or [],
                risk_level=risk_level,
                requires_browser=requires_browser,
                handler=fn,
            )
            return fn

        return decorator

    def add(self, spec: ActionSpec) -> None:
        self._actions[spec.name] = spec

    def get(self, name: str) -> ActionSpec | None:
        return self._actions.get(name)

    def has(self, name: str) -> bool:
        return name in self._actions

    def list_specs(self) -> list[dict[str, Any]]:
        return [spec.to_prompt_dict() for spec in self._actions.values()]
