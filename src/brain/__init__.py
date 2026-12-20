"""Brain package: universal multi-API providers, message-type classification, and routing.

Uses lazy re-exports (PEP 562) so importing lightweight submodules like
``src.brain.store_catalog`` from ``src.config`` never triggers circular imports.
"""

from __future__ import annotations

from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "MessageClassifier": ("src.brain.classifier", "MessageClassifier"),
    "ActionResult": ("src.brain.models", "ActionResult"),
    "BrainDecision": ("src.brain.models", "BrainDecision"),
    "CarrierType": ("src.brain.models", "CarrierType"),
    "IncomingMessage": ("src.brain.models", "IncomingMessage"),
    "MessageCategory": ("src.brain.models", "MessageCategory"),
    "PipelineOutcome": ("src.brain.models", "PipelineOutcome"),
    "SessionType": ("src.brain.models", "SessionType"),
    "PIIMasker": ("src.brain.pii", "PIIMasker"),
    "LLMError": ("src.brain.providers", "LLMError"),
    "LLMRequest": ("src.brain.providers", "LLMRequest"),
    "LLMResponse": ("src.brain.providers", "LLMResponse"),
    "LLMRouter": ("src.brain.providers", "LLMRouter"),
    "BusinessBrain": ("src.brain.router", "BusinessBrain"),
}

__all__ = list(_LAZY_EXPORTS.keys())


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = __import__(module_name, fromlist=[attr_name])
    return getattr(module, attr_name)
