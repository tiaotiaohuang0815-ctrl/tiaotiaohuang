"""Web actions package."""

from src.web_actions.browser import ActionExecutionContext, PlaywrightExecutor
from src.web_actions.registry import ActionRegistry, ActionSpec
from src.web_actions.sample_actions import register_default_actions

__all__ = [
    "ActionExecutionContext",
    "ActionRegistry",
    "ActionSpec",
    "PlaywrightExecutor",
    "register_default_actions",
]
