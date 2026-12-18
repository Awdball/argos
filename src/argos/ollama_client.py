"""Lightweight async Ollama OpenAI-compatible client with thinking-tag stripping."""

import asyncio
import json
import logging
import re
import time
from typing import Any, Optional

import httpx

from argos.ai_settings import (
    ACTIVE_AI_FEATURE,
    ResolvedAiEndpoint,
    resolve_ai_fallback_target,
    resolve_ai_target,
)
from argos.config import Settings

logger = logging.getLogger(__name__)


def strip_thinking(text: str) -> str:
    """Remove <think>...</think> blocks emitted by reasoning models like qwen3.8."""
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()


def extract_json_object(raw: str) -> Optional[dict[str, Any]]:
    """Parse a JSON object from model output, tolerating thinking blocks and code fences."""
    cleaned = strip_thinking(raw)
    if not cleaned:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.S).strip()
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(cleaned[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None
    return None


async def _post_chat_request(
    target: ResolvedAiEndpoint,
    system_prompt: str,
    user_prompt: str,
    timeout: float,
) -> Optional[dict[str, Any]]:
    base = target.base_url.rstrip("/")
    headers: dict[str, str] = {}
    if target.api_key:
        headers["Authorization"] = f"Bearer {target.api_key}"

    if target.api_format == "ollama":
        root = base[:-3] if base.endswith("/v1") else base
        url = f"{root}/api/chat"
        payload: dict[str, Any] = {
            "model": target.model,
            "stream": False,
            "think": False,
            "format": "json",
            "options": {"temperature": 0.2},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        content = data.get("message", {}).get("content", "")
        return extract_json_object(content)

    url = f"{base}/chat/completions"
    payload = {
        "model": target.model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = None
        for attempt in range(4):
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code == 400 and "response_format" in payload:
                # Retry once without response_format for strict OpenAI-compat servers.
                payload.pop("response_format", None)
                resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code in (429, 503) and attempt < 3:
                retry_hdr = resp.headers.get("Retry-After", "")
                try:
                    wait_s = min(20.0, max(2.0, float(retry_hdr)))
                except (TypeError, ValueError):
                    wait_s = 3.0 * (2**attempt)
                logger.info(
                    "AI endpoint %s returned %s; retrying in %.1fs (attempt %d/3)",
                    target.endpoint_id,
                    resp.status_code,
                    wait_s,
                    attempt + 1,
                )
                await asyncio.sleep(wait_s)
                continue
            break
        assert resp is not None
        resp.raise_for_status()
        data = resp.json()
    content = data["choices"][0]["message"]["content"]
    return extract_json_object(content)


async def chat_vision_json(
    system_prompt: str,
    user_prompt: str,
    png_bytes: bytes,
    settings: Settings,
    timeout_seconds: int = 25,
) -> Optional[dict[str, Any]]:
    """Send a PNG screenshot + prompt to an OpenAI-compatible multimodal endpoint for OCR/extraction."""
    import base64

    target = resolve_ai_target(settings, feature=ACTIVE_AI_FEATURE.get())
    if target is None or target.api_format == "ollama":
        fb = resolve_ai_fallback_target(
            settings,
            exclude_endpoint_id=target.endpoint_id if target else "",
            feature=ACTIVE_AI_FEATURE.get(),
        )
        if fb is not None:
            target = fb
    if target is None or not png_bytes:
        return None
    b64 = base64.b64encode(png_bytes).decode("ascii")
    base = target.base_url.rstrip("/")
    headers: dict[str, str] = {}
    if target.api_key:
        headers["Authorization"] = f"Bearer {target.api_key}"
    url = f"{base}/chat/completions"
    payload: dict[str, Any] = {
        "model": target.model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            },
        ],
    }
    try:
        async with httpx.AsyncClient(timeout=float(timeout_seconds)) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        content = data["choices"][0]["message"]["content"]
        return extract_json_object(content)
    except Exception as exc:
        logger.warning("AI chat_vision_json failed (%s): %s", target.model, exc)
        return None


async def chat_json(
    system_prompt: str,
    user_prompt: str,
    settings: Settings,
    timeout_seconds: Optional[int] = None,
    feature: Optional[str] = None,
    endpoint_override: Optional[ResolvedAiEndpoint] = None,
) -> Optional[dict[str, Any]]:
    """Send a JSON-oriented chat completion request to the configured AI endpoint."""
    effective_feature = feature if feature is not None else ACTIVE_AI_FEATURE.get()
    target = (
        endpoint_override
        if endpoint_override is not None
        else resolve_ai_target(settings, feature=effective_feature)
    )
    if target is None:
        return None
    timeout = float(timeout_seconds or settings.ollama_timeout_seconds)

    # Route long-context (>48K chars) prompts away from local GPU to cloud fallback if configured.
    prompt_chars = len(system_prompt or "") + len(user_prompt or "")
    if (
        endpoint_override is None
        and target.api_format == "ollama"
        and prompt_chars > 48000
    ):
        long_ctx_target = resolve_ai_fallback_target(
            settings, exclude_endpoint_id=target.endpoint_id, feature=effective_feature
        )
        if long_ctx_target is not None:
            logger.info(
                "Routing long prompt (%d chars) from %s to cloud fallback %s",
                prompt_chars,
                target.endpoint_id,
                long_ctx_target.endpoint_id,
            )
            target = long_ctx_target

    try:
        return await _post_chat_request(target, system_prompt, user_prompt, timeout)
    except Exception as exc:
        logger.warning("AI chat_json failed (%s via %s): %s", target.model, target.endpoint_id, exc)
        if endpoint_override is None:
            fallback = resolve_ai_fallback_target(
                settings, exclude_endpoint_id=target.endpoint_id, feature=effective_feature
            )
            if fallback is not None:
                logger.info(
                    "Falling back from %s to %s (%s)",
                    target.endpoint_id,
                    fallback.endpoint_id,
                    fallback.model,
                )
                try:
                    return await _post_chat_request(fallback, system_prompt, user_prompt, timeout)
                except Exception as fb_exc:
                    logger.warning(
                        "AI fallback failed (%s via %s): %s",
                        fallback.model,
                        fallback.endpoint_id,
                        fb_exc,
                    )
        return None


async def test_ai_endpoint(
    target: ResolvedAiEndpoint,
    settings: Settings,
) -> dict[str, Any]:
    """Verify connectivity and JSON response parsing for an admin-configured AI endpoint."""
    t0 = time.monotonic()
    try:
        parsed = await _post_chat_request(
            target,
            'Reply ONLY with JSON: {"ok": true}',
            "ping",
            min(float(settings.ollama_timeout_seconds), 30.0),
        )
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        if isinstance(parsed, dict):
            return {
                "ok": True,
                "latency_ms": latency_ms,
                "model": target.model,
                "api_format": target.api_format,
                "detail": f"Responded with valid JSON in {latency_ms}ms.",
            }
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "model": target.model,
            "api_format": target.api_format,
            "detail": "Endpoint responded, but output was not valid JSON.",
        }
    except Exception as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "model": target.model,
            "api_format": target.api_format,
            "detail": f"{type(exc).__name__}: {exc}",
        }
