"""Chọn LLM provider từ ``.env`` và cắm vào ``LLMGateway`` có sẵn (không sửa llm_gateway.py).

``LLM_PROVIDER``:
- ``openai``    -> ``OpenAIProvider`` (key: ``OPENAI_API_KEY`` trong ``.env``, không commit)
- ``anthropic`` -> ``AnthropicProvider`` có sẵn trong llm_gateway.py
- bỏ trống      -> không có provider: mọi lời gọi đi thẳng vào rule fallback

``LLM_MODEL`` là model chính, ``LLM_SECONDARY_MODEL`` (tuỳ chọn) là model dự phòng cho failover.
Các lớp kiểm soát (timeout, validate, failover, circuit breaker, cache, rule fallback bắt buộc)
nằm ở ``LLMGateway``; module này chỉ nói chuyện với API.
"""

from __future__ import annotations

import os
from typing import Any

from .llm_gateway import AnthropicProvider, LLMError, LLMGateway, LLMProvider

DEFAULT_OPENAI_MODEL = "gpt-4o-mini"


class OpenAIProvider:
    """OpenAI Chat Completions qua SDK chính thức. Key đọc từ biến ``OPENAI_API_KEY``."""

    def __init__(
        self,
        model: str = DEFAULT_OPENAI_MODEL,
        *,
        max_tokens: int = 1000,
        client: Any = None,
    ) -> None:
        if client is None:
            import openai  # pip install openai

            # Retry của SDK tắt: gateway đã lo timeout, failover và circuit breaker,
            # để số liệu kiểm soát (provider_failures, rule_fallbacks) đếm đúng.
            client = openai.AsyncOpenAI(max_retries=0)
        self._client = client
        self.model = model
        self.max_tokens = max_tokens
        self.name = f"openai:{model}"

    async def complete(self, *, system: str, prompt: str) -> str:
        response = await self._client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            response_format={"type": "json_object"},
            max_completion_tokens=self.max_tokens,
        )
        choice = response.choices[0]
        if getattr(choice.message, "refusal", None):
            raise LLMError("model refused the request")
        if choice.finish_reason == "length":
            raise LLMError("response truncated at max_tokens")
        text = choice.message.content or ""
        if not text.strip():
            raise LLMError("empty response")
        return text


def build_llm_gateway() -> LLMGateway:
    """Tạo gateway một lần cho cả lần chạy, theo ``LLM_PROVIDER`` trong ``.env``."""
    kind = os.getenv("LLM_PROVIDER", "").strip().lower()
    timeout = float(os.getenv("LLM_TIMEOUT_SECONDS", "120"))
    models = [os.getenv("LLM_MODEL", "").strip()]
    secondary = os.getenv("LLM_SECONDARY_MODEL", "").strip()
    if secondary:
        models.append(secondary)

    providers: list[LLMProvider] = []
    if kind == "openai" and os.getenv("OPENAI_API_KEY", "").strip():
        providers = [OpenAIProvider(m or DEFAULT_OPENAI_MODEL) for m in models]
    elif kind == "anthropic":
        providers = [AnthropicProvider(m or "claude-opus-5-5") for m in models]
    # kind rỗng, hoặc openai mà thiếu key: không provider -> rule fallback cho mọi lời gọi.
    return LLMGateway(providers, timeout=timeout)
