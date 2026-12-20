"""Universal multi-API LLM provider layer with fallback chain and reserved local channel.

Supported protocols:
- openai_compatible: OpenAI, DeepSeek, Qwen/DashScope, Zhipu GLM, Kimi, Doubao, OpenRouter, SiliconFlow, etc.
- gemini: Google Gemini API (official google-genai SDK when installed, or Gemini REST API via httpx)
- anthropic: Anthropic Claude Messages API
- local_reserved: Reserved deployment channel for local Ollama / vLLM / LM Studio (disabled by default)
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

import httpx

from src.config import LLMConfig, ProviderConfig

logger = logging.getLogger(__name__)


def prepare_vision_image(
    image_bytes: bytes,
    mime_type: str = "image/png",
    *,
    max_edge: int = 1280,
) -> tuple[bytes, str]:
    """Downscale oversized photos (e.g. 4K phone screen captures) to <= max_edge px.

    Prevents 8GB VRAM KV-cache exhaustion on local VLMs (like Qwen2.5-VL-7B on RX 6650 XT)
    while preserving razor-sharp legibility on 8-digit member IDs.
    """
    if not image_bytes or max_edge <= 0:
        return image_bytes, mime_type
    try:
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(image_bytes)) as img:
            w, h = img.size
            longest = max(w, h)
            if longest <= max_edge and len(image_bytes) <= 600_000:
                return image_bytes, mime_type
            if longest > max_edge:
                scale = max_edge / float(longest)
                new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
                img = img.resize(new_size, Image.Resampling.LANCZOS)
            out = io.BytesIO()
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGB")
            img.save(out, format="JPEG", quality=92, optimize=True)
            return out.getvalue(), "image/jpeg"
    except Exception:
        return image_bytes, mime_type


class LLMError(RuntimeError):
    """Base error for LLM provider failures."""


class ProviderDisabledError(LLMError):
    """Raised when a disabled or reserved provider is invoked directly."""


class RetryableLLMError(LLMError):
    """Transient error (429 / 5xx / timeout / network) eligible for retry or fallback."""


@dataclass
class LLMRequest:
    system_prompt: str
    user_prompt: str
    expect_json: bool = True
    image_bytes: bytes | None = None
    image_mime_type: str = "image/png"
    temperature: float | None = None


@dataclass
class LLMResponse:
    provider_name: str
    protocol: str
    model: str
    raw_text: str
    parsed_json: dict[str, Any] | None = None


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from raw model output (supports ```json code fences)."""
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()

    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidate = cleaned[start : end + 1]
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError as exc:
            raise LLMError(f"Model output is not valid JSON: {exc}") from exc

    raise LLMError("No JSON object found in model output")


class BaseLLMProvider(ABC):
    def __init__(self, config: ProviderConfig, timeout_seconds: float = 30.0) -> None:
        self.config = config
        self.timeout_seconds = timeout_seconds

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def protocol(self) -> str:
        return self.config.protocol

    @property
    def supports_vision(self) -> bool:
        return self.config.supports_vision

    def is_ready(self) -> tuple[bool, str]:
        if not self.config.enabled:
            return False, "disabled"
        if self.config.protocol != "local_reserved" and not self.config.api_key.strip():
            return False, "missing_api_key"
        return True, "ready"

    @abstractmethod
    def complete(self, request: LLMRequest) -> LLMResponse:
        raise NotImplementedError


class OpenAICompatibleProvider(BaseLLMProvider):
    """Covers OpenAI, DeepSeek, Qwen, Zhipu GLM, Kimi, Doubao, OpenRouter, SiliconFlow, etc."""

    def __init__(
        self,
        config: ProviderConfig,
        timeout_seconds: float = 30.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        super().__init__(config, timeout_seconds)
        self._client = http_client

    def _endpoint(self) -> str:
        base = (self.config.base_url or "https://api.openai.com/v1").rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def _build_user_content(self, request: LLMRequest) -> Any:
        if request.image_bytes and self.config.supports_vision:
            img_bytes, img_mime = prepare_vision_image(
                request.image_bytes,
                request.image_mime_type,
                max_edge=1280,
            )
            b64 = base64.b64encode(img_bytes).decode("ascii")
            return [
                {"type": "text", "text": request.user_prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{img_mime};base64,{b64}"},
                },
            ]
        return request.user_prompt

    def complete(self, request: LLMRequest) -> LLMResponse:
        headers = {
            "Content-Type": "application/json",
            **self.config.extra_headers,
        }
        if self.config.api_key.strip():
            headers["Authorization"] = f"Bearer {self.config.api_key.strip()}"

        payload: dict[str, Any] = {
            "model": self.config.model,
            "temperature": (
                request.temperature
                if request.temperature is not None
                else self.config.temperature
            ),
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {"role": "user", "content": self._build_user_content(request)},
            ],
        }
        if request.expect_json and self.protocol != "local_reserved":
            payload["response_format"] = {"type": "json_object"}

        own_client = self._client is None
        endpoint = self._endpoint()
        is_local = any(h in endpoint.lower() for h in ("://127.0.0.1", "://localhost", "://[::1]"))
        client = self._client or httpx.Client(timeout=self.timeout_seconds, trust_env=not is_local)
        try:
            resp = client.post(endpoint, headers=headers, json=payload)
            # Some OpenAI-compatible gateways (e.g. LM Studio) reject json_object response_format; retry once without it.
            if resp.status_code in (400, 422) and "response_format" in payload:
                payload.pop("response_format", None)
                resp = client.post(endpoint, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise RetryableLLMError(f"{self.name} timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise RetryableLLMError(f"{self.name} network error: {exc}") from exc
        finally:
            if own_client:
                client.close()

        if resp.status_code in (429, 500, 502, 503, 504):
            raise RetryableLLMError(f"{self.name} HTTP {resp.status_code}: {resp.text[:300]}")
        if resp.status_code >= 400:
            raise LLMError(f"{self.name} HTTP {resp.status_code}: {resp.text[:300]}")

        data = resp.json()
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"{self.name} unexpected response structure: {data}") from exc

        if isinstance(content, list):
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )

        parsed = extract_json_object(content) if request.expect_json else None
        return LLMResponse(
            provider_name=self.name,
            protocol=self.protocol,
            model=self.config.model,
            raw_text=content,
            parsed_json=parsed,
        )


class GeminiProvider(BaseLLMProvider):
    """Google Gemini API provider (official google-genai SDK or direct REST fallback)."""

    def __init__(
        self,
        config: ProviderConfig,
        timeout_seconds: float = 30.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        super().__init__(config, timeout_seconds)
        self._client = http_client

    def _endpoint(self) -> str:
        base = (
            self.config.base_url or "https://generativelanguage.googleapis.com/v1beta"
        ).rstrip("/")
        model = self.config.model
        if not model.startswith("models/"):
            model = f"models/{model}"
        return f"{base}/{model}:generateContent"

    def complete(self, request: LLMRequest) -> LLMResponse:
        # Use direct REST call when a custom httpx client is injected (e.g. unit tests) or SDK absent.
        if self._client is None and not self.config.base_url:
            sdk_resp = self._try_google_genai_sdk(request)
            if sdk_resp is not None:
                return sdk_resp
        return self._complete_via_rest(request)

    def _try_google_genai_sdk(self, request: LLMRequest) -> LLMResponse | None:
        try:
            from google import genai  # type: ignore
            from google.genai import types  # type: ignore
        except ImportError:
            return None

        try:
            client = genai.Client(api_key=self.config.api_key.strip())
            parts: list[Any] = [request.user_prompt]
            if request.image_bytes and self.config.supports_vision:
                parts.append(
                    types.Part.from_bytes(
                        data=request.image_bytes,
                        mime_type=request.image_mime_type,
                    )
                )
            cfg_kwargs: dict[str, Any] = {
                "system_instruction": request.system_prompt,
                "temperature": (
                    request.temperature
                    if request.temperature is not None
                    else self.config.temperature
                ),
            }
            if request.expect_json:
                cfg_kwargs["response_mime_type"] = "application/json"

            result = client.models.generate_content(
                model=self.config.model,
                contents=parts,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            text = (result.text or "").strip()
            parsed = extract_json_object(text) if request.expect_json else None
            return LLMResponse(
                provider_name=self.name,
                protocol=self.protocol,
                model=self.config.model,
                raw_text=text,
                parsed_json=parsed,
            )
        except Exception as exc:
            msg = str(exc)
            if any(code in msg for code in ("429", "503", "500", "RESOURCE_EXHAUSTED", "timeout")):
                raise RetryableLLMError(f"{self.name} SDK transient error: {msg}") from exc
            raise LLMError(f"{self.name} SDK error: {msg}") from exc

    def _complete_via_rest(self, request: LLMRequest) -> LLMResponse:
        parts: list[dict[str, Any]] = [{"text": request.user_prompt}]
        if request.image_bytes and self.config.supports_vision:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": request.image_mime_type,
                        "data": base64.b64encode(request.image_bytes).decode("ascii"),
                    }
                }
            )

        gen_config: dict[str, Any] = {
            "temperature": (
                request.temperature
                if request.temperature is not None
                else self.config.temperature
            ),
        }
        if request.expect_json:
            gen_config["responseMimeType"] = "application/json"

        payload: dict[str, Any] = {
            "system_instruction": {"parts": [{"text": request.system_prompt}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": gen_config,
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.config.api_key.strip(),
            **self.config.extra_headers,
        }

        own_client = self._client is None
        client = self._client or httpx.Client(timeout=self.timeout_seconds)
        try:
            resp = client.post(self._endpoint(), headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise RetryableLLMError(f"{self.name} timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise RetryableLLMError(f"{self.name} network error: {exc}") from exc
        finally:
            if own_client:
                client.close()

        if resp.status_code in (429, 500, 502, 503, 504):
            raise RetryableLLMError(f"{self.name} HTTP {resp.status_code}: {resp.text[:300]}")
        if resp.status_code >= 400:
            raise LLMError(f"{self.name} HTTP {resp.status_code}: {resp.text[:300]}")

        data = resp.json()
        try:
            resp_parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in resp_parts if isinstance(p, dict)).strip()
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"{self.name} unexpected response structure: {data}") from exc

        parsed = extract_json_object(text) if request.expect_json else None
        return LLMResponse(
            provider_name=self.name,
            protocol=self.protocol,
            model=self.config.model,
            raw_text=text,
            parsed_json=parsed,
        )


class AnthropicProvider(BaseLLMProvider):
    """Anthropic Claude Messages API provider."""

    def __init__(
        self,
        config: ProviderConfig,
        timeout_seconds: float = 30.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        super().__init__(config, timeout_seconds)
        self._client = http_client

    def _endpoint(self) -> str:
        base = (self.config.base_url or "https://api.anthropic.com").rstrip("/")
        if base.endswith("/v1/messages"):
            return base
        return f"{base}/v1/messages"

    def complete(self, request: LLMRequest) -> LLMResponse:
        content: list[dict[str, Any]] = []
        if request.image_bytes and self.config.supports_vision:
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": request.image_mime_type,
                        "data": base64.b64encode(request.image_bytes).decode("ascii"),
                    },
                }
            )
        content.append({"type": "text", "text": request.user_prompt})

        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.config.api_key.strip(),
            "anthropic-version": "2023-06-01",
            **self.config.extra_headers,
        }
        payload = {
            "model": self.config.model,
            "max_tokens": 1024,
            "temperature": (
                request.temperature
                if request.temperature is not None
                else self.config.temperature
            ),
            "system": request.system_prompt,
            "messages": [{"role": "user", "content": content}],
        }

        own_client = self._client is None
        client = self._client or httpx.Client(timeout=self.timeout_seconds)
        try:
            resp = client.post(self._endpoint(), headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise RetryableLLMError(f"{self.name} timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise RetryableLLMError(f"{self.name} network error: {exc}") from exc
        finally:
            if own_client:
                client.close()

        if resp.status_code in (429, 500, 502, 503, 504, 529):
            raise RetryableLLMError(f"{self.name} HTTP {resp.status_code}: {resp.text[:300]}")
        if resp.status_code >= 400:
            raise LLMError(f"{self.name} HTTP {resp.status_code}: {resp.text[:300]}")

        data = resp.json()
        blocks = data.get("content", [])
        text = "".join(
            b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
        parsed = extract_json_object(text) if request.expect_json else None
        return LLMResponse(
            provider_name=self.name,
            protocol=self.protocol,
            model=self.config.model,
            raw_text=text,
            parsed_json=parsed,
        )


class LocalReservedProvider(OpenAICompatibleProvider):
    """Reserved channel for future local model deployment (Ollama / vLLM / LM Studio).

    Disabled by default. Once a local OpenAI-compatible runtime is deployed, set
    `enabled: true`, `base_url` (e.g. http://127.0.0.1:11434/v1), and `model` in settings.yaml.
    """

    def is_ready(self) -> tuple[bool, str]:
        if not self.config.enabled:
            return False, "reserved_not_deployed"
        if not self.config.base_url.strip():
            return False, "missing_local_base_url"
        return True, "ready"

    def complete(self, request: LLMRequest) -> LLMResponse:
        if not self.config.enabled:
            raise ProviderDisabledError(
                f"Local provider '{self.name}' is reserved and not yet deployed."
            )
        return super().complete(request)


def build_provider(
    config: ProviderConfig,
    timeout_seconds: float = 30.0,
    http_client: httpx.Client | None = None,
) -> BaseLLMProvider:
    if config.protocol == "openai_compatible":
        return OpenAICompatibleProvider(config, timeout_seconds, http_client)
    if config.protocol == "gemini":
        return GeminiProvider(config, timeout_seconds, http_client)
    if config.protocol == "anthropic":
        return AnthropicProvider(config, timeout_seconds, http_client)
    if config.protocol == "local_reserved":
        return LocalReservedProvider(config, timeout_seconds, http_client)
    raise ValueError(f"Unsupported provider protocol: {config.protocol}")


class LLMRouter:
    """Routes LLM calls across all configured API providers with automatic fallback."""

    def __init__(
        self,
        llm_config: LLMConfig,
        providers: list[BaseLLMProvider] | None = None,
    ) -> None:
        self.config = llm_config
        self.providers: list[BaseLLMProvider] = (
            providers
            if providers is not None
            else [
                build_provider(p, timeout_seconds=llm_config.timeout_seconds)
                for p in llm_config.providers
            ]
        )

    def list_provider_status(self) -> list[dict[str, Any]]:
        statuses = []
        for p in self.providers:
            ready, reason = p.is_ready()
            statuses.append(
                {
                    "name": p.name,
                    "protocol": p.protocol,
                    "model": p.config.model,
                    "supports_vision": p.supports_vision,
                    "ready": ready,
                    "status": reason,
                }
            )
        return statuses

    def complete(self, request: LLMRequest) -> LLMResponse:
        ready_providers = [p for p in self.providers if p.is_ready()[0]]
        if not ready_providers:
            raise LLMError(
                "No ready LLM providers configured. Please set at least one API key in .env "
                "and enable the provider in config/settings.yaml."
            )

        # Prefer vision-capable providers first when an image is attached
        if request.image_bytes is not None:
            vision = [p for p in ready_providers if p.supports_vision]
            non_vision = [p for p in ready_providers if not p.supports_vision]
            ordered = vision + non_vision
        else:
            ordered = ready_providers

        errors: list[str] = []
        max_attempts = max(1, self.config.max_retries_per_provider)

        for provider in ordered:
            for attempt in range(1, max_attempts + 1):
                try:
                    return provider.complete(request)
                except RetryableLLMError as exc:
                    errors.append(f"{provider.name}(attempt {attempt}): {exc}")
                    logger.warning("Retryable error on %s (attempt %d/%d): %s", provider.name, attempt, max_attempts, exc)
                    if attempt < max_attempts:
                        time.sleep(min(1.5 * attempt, 3.0))
                except LLMError as exc:
                    errors.append(f"{provider.name}: {exc}")
                    logger.warning("Provider %s failed, falling back to next provider: %s", provider.name, exc)
                    break

        raise LLMError("All LLM providers failed: " + " | ".join(errors))
