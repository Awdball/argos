"""Runtime-configurable AI endpoint registry stored in AppSetting."""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional

from argos.config import Settings
from argos.db import get_session
from argos.models import AppSetting

ACTIVE_AI_FEATURE: ContextVar[Optional[str]] = ContextVar("argos_ai_feature", default=None)


@contextmanager
def ai_feature_scope(feature: str) -> Iterator[None]:
    """Bind the active AI feature name across async chat_json calls without changing signatures."""
    token = ACTIVE_AI_FEATURE.set(feature)
    try:
        yield
    finally:
        ACTIVE_AI_FEATURE.reset(token)

AI_ENDPOINTS_SETTING_KEY = "ai_endpoints_config"
DISABLED_ENDPOINT_ID = "disabled"

AI_FEATURE_LABELS: Dict[str, str] = {
    "induction": "Watch Induction & Research",
    "deal_vetting": "Deal Sanity Vetting",
}

AI_ENDPOINT_PRESETS: List[Dict[str, Any]] = [
    {
        "preset_id": "local-ollama",
        "name": "Local Ollama (Cluster GPU)",
        "base_url": "http://ollama:11434",
        "model": "qwen3.8:27b",
        "api_format": "ollama",
        "requires_api_key": False,
    },
    {
        "preset_id": "google-gemini",
        "name": "Google Gemini (OpenAI Compat)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-3-flash-preview",
        "api_format": "openai",
        "requires_api_key": True,
    },
    {
        "preset_id": "openai",
        "name": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4.1-mini",
        "api_format": "openai",
        "requires_api_key": True,
    },
    {
        "preset_id": "custom-openai",
        "name": "Custom OpenAI-Compatible",
        "base_url": "",
        "model": "",
        "api_format": "openai",
        "requires_api_key": True,
    },
]


@dataclass
class ResolvedAiEndpoint:
    """Concrete endpoint settings used by ollama_client.chat_json()."""

    endpoint_id: str
    name: str
    base_url: str
    model: str
    api_key: str
    api_format: str  # "ollama" | "openai"


def _default_features(val: Any = None) -> Dict[str, bool]:
    src = val if isinstance(val, dict) else {}
    return {
        key: bool(src.get(key, True))
        for key in AI_FEATURE_LABELS
    }


def _default_local_endpoint(settings: Settings) -> Dict[str, Any]:
    return {
        "id": "local-ollama",
        "name": "Local Ollama (Cluster GPU)",
        "base_url": settings.ollama_base_url,
        "model": settings.ollama_model,
        "api_key": "",
        "api_format": "auto",
        "authorized_features": _default_features(),
    }


def _normalize_config(raw: Any, settings: Settings) -> Dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    raw_eps = data.get("endpoints")
    endpoints: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    if isinstance(raw_eps, list):
        for ep in raw_eps:
            if not isinstance(ep, dict):
                continue
            ep_id = str(ep.get("id") or "").strip() or f"ep-{uuid.uuid4().hex[:8]}"
            if ep_id in seen_ids or ep_id == DISABLED_ENDPOINT_ID:
                continue
            seen_ids.add(ep_id)
            fmt = str(ep.get("api_format") or "auto").strip().lower()
            if fmt not in ("auto", "ollama", "openai"):
                fmt = "auto"
            endpoints.append(
                {
                    "id": ep_id[:64],
                    "name": str(ep.get("name") or ep_id).strip()[:100] or ep_id,
                    "base_url": str(ep.get("base_url") or "").strip().rstrip("/")[:500],
                    "model": str(ep.get("model") or "").strip()[:120],
                    "api_key": str(ep.get("api_key") or "").strip(),
                    "api_format": fmt,
                    "authorized_features": _default_features(ep.get("authorized_features")),
                }
            )
    if not endpoints:
        endpoints = [_default_local_endpoint(settings)]

    active_id = str(data.get("active_endpoint_id") or "").strip()
    valid_ids = {ep["id"] for ep in endpoints} | {DISABLED_ENDPOINT_ID}
    if active_id not in valid_ids:
        active_id = endpoints[0]["id"]
    return {
        "active_endpoint_id": active_id,
        "endpoints": endpoints,
    }


def load_ai_endpoints_config(settings: Settings) -> Dict[str, Any]:
    """Load persisted AI endpoint config, falling back to env-configured Ollama."""
    try:
        with get_session() as session:
            row = session.get(AppSetting, AI_ENDPOINTS_SETTING_KEY)
            raw = json.loads(row.value) if row and row.value else None
            return _normalize_config(raw, settings)
    except Exception:
        return _normalize_config(None, settings)


def save_ai_endpoints_config(
    payload: Dict[str, Any],
    settings: Settings,
) -> Dict[str, Any]:
    """Merge secret keys cleanly and persist updated AI endpoint config."""
    existing = load_ai_endpoints_config(settings)
    existing_keys = {ep["id"]: ep.get("api_key", "") for ep in existing["endpoints"]}

    incoming_eps = payload.get("endpoints")
    merged_eps: List[Dict[str, Any]] = []
    if isinstance(incoming_eps, list):
        for ep in incoming_eps:
            if not isinstance(ep, dict):
                continue
            ep_id = str(ep.get("id") or "").strip() or f"ep-{uuid.uuid4().hex[:8]}"
            clear_key = bool(ep.get("clear_api_key", False))
            provided_key = str(ep.get("api_key") or "").strip()
            clone_from = str(ep.get("clone_key_from_id") or "").strip()
            if clear_key:
                final_key = ""
            elif provided_key:
                final_key = provided_key
            elif clone_from and clone_from in existing_keys:
                final_key = existing_keys.get(clone_from, "")
            else:
                final_key = existing_keys.get(ep_id, "")
            merged_eps.append({**ep, "id": ep_id, "api_key": final_key})

    normalized = _normalize_config(
        {
            "active_endpoint_id": payload.get("active_endpoint_id"),
            "endpoints": merged_eps,
        },
        settings,
    )
    with get_session() as session:
        row = session.get(AppSetting, AI_ENDPOINTS_SETTING_KEY)
        serialized = json.dumps(normalized)
        if row is None:
            session.add(AppSetting(key=AI_ENDPOINTS_SETTING_KEY, value=serialized))
        else:
            row.value = serialized
        session.flush()
    return normalized


def sanitize_ai_endpoints_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Return UI-safe config with api_key stripped and replaced by has_api_key."""
    safe_eps = []
    for ep in cfg.get("endpoints", []):
        safe_eps.append(
            {
                "id": ep["id"],
                "name": ep["name"],
                "base_url": ep["base_url"],
                "model": ep["model"],
                "api_format": ep["api_format"],
                "has_api_key": bool(ep.get("api_key")),
                "authorized_features": dict(ep.get("authorized_features") or {}),
            }
        )
    return {
        "active_endpoint_id": cfg.get("active_endpoint_id", "local-ollama"),
        "endpoints": safe_eps,
        "presets": AI_ENDPOINT_PRESETS,
        "feature_labels": AI_FEATURE_LABELS,
    }


def resolve_ai_format(base_url: str, api_key: str, requested_format: str = "auto") -> str:
    """Resolve whether an endpoint speaks native Ollama /api/chat or OpenAI /chat/completions."""
    fmt = (requested_format or "auto").strip().lower()
    if fmt in ("ollama", "openai"):
        return fmt
    lower = (base_url or "").strip().lower()
    if api_key:
        return "openai"
    if ":11434" in lower or "ollama" in lower:
        return "ollama"
    return "openai"


def resolve_ai_target(
    settings: Settings,
    feature: Optional[str] = None,
) -> Optional[ResolvedAiEndpoint]:
    """Return active AI endpoint if enabled and authorized for `feature`, else None."""
    cfg = load_ai_endpoints_config(settings)
    active_id = cfg.get("active_endpoint_id")
    if active_id == DISABLED_ENDPOINT_ID:
        return None
    ep = next((e for e in cfg["endpoints"] if e["id"] == active_id), None)
    if ep is None:
        return None
    if feature and not (ep.get("authorized_features") or {}).get(feature, True):
        return None

    base_url = (ep.get("base_url") or settings.ollama_base_url).strip().rstrip("/")
    model = (ep.get("model") or settings.ollama_model).strip()
    api_key = str(ep.get("api_key") or "").strip()
    if not base_url or not model:
        return None
    api_format = resolve_ai_format(base_url, api_key, ep.get("api_format", "auto"))
    return ResolvedAiEndpoint(
        endpoint_id=ep["id"],
        name=ep["name"],
        base_url=base_url,
        model=model,
        api_key=api_key,
        api_format=api_format,
    )


def resolve_ai_fallback_target(
    settings: Settings,
    exclude_endpoint_id: str = "",
    feature: Optional[str] = None,
) -> Optional[ResolvedAiEndpoint]:
    """Return a configured cloud fallback AI endpoint (e.g. google-gemini) if available."""
    cfg = load_ai_endpoints_config(settings)
    if cfg.get("active_endpoint_id") == DISABLED_ENDPOINT_ID:
        return None
    candidates = [
        ep
        for ep in cfg.get("endpoints", [])
        if ep.get("id") != exclude_endpoint_id
        and str(ep.get("base_url") or "").strip()
        and str(ep.get("model") or "").strip()
        and (not feature or (ep.get("authorized_features") or {}).get(feature, True))
    ]
    if not candidates:
        return None
    candidates.sort(
        key=lambda e: (
            0 if "gemini" in str(e.get("id", "")).lower() else 1,
            0 if str(e.get("api_key") or "").strip() else 1,
            e.get("id", ""),
        )
    )
    ep = candidates[0]
    base_url = str(ep.get("base_url") or "").strip().rstrip("/")
    model = str(ep.get("model") or "").strip()
    api_key = str(ep.get("api_key") or "").strip()
    if not base_url or not model:
        return None
    api_format = resolve_ai_format(base_url, api_key, ep.get("api_format", "auto"))
    return ResolvedAiEndpoint(
        endpoint_id=ep["id"],
        name=ep["name"],
        base_url=base_url,
        model=model,
        api_key=api_key,
        api_format=api_format,
    )
