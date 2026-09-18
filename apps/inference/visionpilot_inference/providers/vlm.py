"""Stage 3 vision-language providers.

All three are called over plain HTTP with httpx rather than through vendor SDKs. Three
SDKs would be three dependency trees and three auth conventions for what is, in each
case, one POST with a base64 image. It also keeps the JSON-extraction and error handling
visible in one place.

Every provider returns the same ``VlmVerdict``. The prompt already instructs JSON-only
output, but models occasionally wrap it in prose or a code fence, so ``extract_verdict``
is deliberately tolerant — see its docstring.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from typing import Any

import httpx
from visionpilot_contracts import VlmVerdict

from ..config import settings
from .base import ProviderError

log = logging.getLogger(__name__)

_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


def extract_verdict(text: str) -> VlmVerdict:
    """Pull a verdict out of a model response.

    Three fallbacks, in order of preference: the whole response as JSON, the contents of
    a fenced code block, then the first balanced ``{...}`` span. Being strict here would
    mean discarding an otherwise-valid judgement because a model added "Here's my
    analysis:" — a real and recurring behaviour, and an expensive call to throw away.

    A response that yields no parseable object raises, and the cascade records it as a
    stage error rather than inventing a verdict.
    """
    candidates: list[str] = [text.strip()]

    fenced = _FENCE.search(text)
    if fenced:
        candidates.append(fenced.group(1))

    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])

    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(payload, dict) or "matches" not in payload:
            continue

        try:
            return VlmVerdict(
                matches=bool(payload["matches"]),
                # Clamp rather than reject: models sometimes emit 1.2 or a percentage.
                confidence=max(0.0, min(1.0, float(payload.get("confidence", 0.5)))),
                explanation=str(payload.get("explanation", "")).strip()
                or "Reviewed by VisionPilot AI.",
            )
        except (TypeError, ValueError):
            continue

    raise ProviderError(f"could not parse a verdict from response: {text[:200]!r}")


class AnthropicVlm:
    def __init__(self, model_ref: str) -> None:
        self.model_ref = model_ref

    async def judge(
        self, frame_jpeg: bytes, prompt: str, params: dict[str, Any]
    ) -> VlmVerdict:
        if not settings.ANTHROPIC_API_KEY:
            raise ProviderError("ANTHROPIC_API_KEY is not configured")

        body = {
            "model": self.model_ref,
            "max_tokens": int(params.get("maxTokens", 512)),
            "temperature": float(params.get("temperature", 0)),
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/jpeg",
                                "data": base64.b64encode(frame_jpeg).decode(),
                            },
                        },
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        }

        async with httpx.AsyncClient(timeout=settings.VLM_TIMEOUT_SECONDS) as client:
            try:
                response = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={
                        "x-api-key": settings.ANTHROPIC_API_KEY,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json=body,
                )
            except httpx.HTTPError as exc:
                raise ProviderError(f"request failed: {exc}") from exc

        if response.status_code >= 400:
            raise ProviderError(f"HTTP {response.status_code}: {response.text[:200]}")

        payload = response.json()
        blocks = payload.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        return extract_verdict(text)


class OpenAiVlm:
    def __init__(self, model_ref: str) -> None:
        self.model_ref = model_ref

    async def judge(
        self, frame_jpeg: bytes, prompt: str, params: dict[str, Any]
    ) -> VlmVerdict:
        if not settings.OPENAI_API_KEY:
            raise ProviderError("OPENAI_API_KEY is not configured")

        encoded = base64.b64encode(frame_jpeg).decode()
        body = {
            "model": self.model_ref,
            "max_tokens": int(params.get("maxTokens", 512)),
            "temperature": float(params.get("temperature", 0)),
            # Ask for a JSON object natively where the model supports it; extract_verdict
            # still runs as a safety net.
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
                        },
                    ],
                }
            ],
        }

        async with httpx.AsyncClient(timeout=settings.VLM_TIMEOUT_SECONDS) as client:
            try:
                response = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {settings.OPENAI_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json=body,
                )
            except httpx.HTTPError as exc:
                raise ProviderError(f"request failed: {exc}") from exc

        if response.status_code >= 400:
            raise ProviderError(f"HTTP {response.status_code}: {response.text[:200]}")

        payload = response.json()
        choices = payload.get("choices") or []
        text = choices[0]["message"]["content"] if choices else ""
        return extract_verdict(text or "")


class GoogleVlm:
    def __init__(self, model_ref: str) -> None:
        self.model_ref = model_ref

    async def judge(
        self, frame_jpeg: bytes, prompt: str, params: dict[str, Any]
    ) -> VlmVerdict:
        if not settings.GOOGLE_API_KEY:
            raise ProviderError("GOOGLE_API_KEY is not configured")

        body = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {
                            "inline_data": {
                                "mime_type": "image/jpeg",
                                "data": base64.b64encode(frame_jpeg).decode(),
                            }
                        },
                    ]
                }
            ],
            "generationConfig": {
                "temperature": float(params.get("temperature", 0)),
                "maxOutputTokens": int(params.get("maxTokens", 512)),
                "responseMimeType": "application/json",
            },
        }

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model_ref}:generateContent"
        )

        async with httpx.AsyncClient(timeout=settings.VLM_TIMEOUT_SECONDS) as client:
            try:
                response = await client.post(
                    url,
                    headers={"Content-Type": "application/json"},
                    params={"key": settings.GOOGLE_API_KEY},
                    json=body,
                )
            except httpx.HTTPError as exc:
                raise ProviderError(f"request failed: {exc}") from exc

        if response.status_code >= 400:
            raise ProviderError(f"HTTP {response.status_code}: {response.text[:200]}")

        payload = response.json()
        candidates = payload.get("candidates") or []
        text = ""
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            text = "".join(p.get("text", "") for p in parts)
        return extract_verdict(text)
