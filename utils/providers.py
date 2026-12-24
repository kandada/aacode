# Copyright (c) 2024-2026 xiefujin <490021684@qq.com>
# Licensed under GNU GPLv3, see LICENSE file for full license terms.

"""Provider-level model discovery for OpenAI-compatible and Anthropic endpoints."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import yaml

_PACKAGE_CATALOG: Optional[Dict[str, Any]] = None


class ProviderDiscoveryError(RuntimeError):
    """The provider's model endpoint could not be queried."""


def _package_catalog_models() -> Dict[str, Any]:
    global _PACKAGE_CATALOG
    if _PACKAGE_CATALOG is None:
        path = Path(__file__).parent.parent / "model_catalog.yaml"
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            _PACKAGE_CATALOG = data.get("models") or (data.get("model") or {}).get("models") or {}
        except Exception:
            _PACKAGE_CATALOG = {}
    return _PACKAGE_CATALOG


def _catalog_metadata(model_id: str, display_name: str = "", provider_id: str = "") -> Dict[str, Any]:
    models = _package_catalog_models()
    ids = {str(model_id).lower(), str(display_name).lower()}
    candidates = []
    for entry in models.values():
        if not isinstance(entry, dict):
            continue
        entry_provider = str(entry.get("provider") or "").lower()
        if provider_id and entry_provider == str(provider_id).lower():
            candidates.append(entry)
    if not candidates:
        # Keep legacy catalogs usable only when no provider-specific entry exists.
        candidates = [e for e in models.values() if isinstance(e, dict) and not e.get("provider")]
    for entry in candidates:
        if str(entry.get("name") or "").lower() in ids or str(entry.get("key") or "").lower() in ids:
            return {
                "context_window": entry.get("context_window"),
                "max_output_tokens": entry.get("max_output_tokens"),
                "pricing": entry.get("pricing"),
                "gateway": entry.get("gateway"),
                "multimodal": bool(entry.get("multimodal", False)),
                "video": bool(entry.get("video", False)),
                "audio": bool(entry.get("audio", False)),
                "pdf": bool(entry.get("pdf", False)),
                "multimodal_source": "catalog",
            }
    return {}


def _extract_modalities(item: Dict[str, Any]) -> Optional[List[str]]:
    raw = item.get("input_modalities")
    if isinstance(raw, list):
        return [str(v).lower() for v in raw]
    raw = item.get("modalities")
    if isinstance(raw, dict) and isinstance(raw.get("input"), list):
        return [str(v).lower() for v in raw["input"]]
    if isinstance(raw, list):
        return [str(v).lower() for v in raw]
    arch = item.get("architecture")
    if isinstance(arch, dict):
        raw = arch.get("input_modalities")
        if isinstance(raw, list):
            return [str(v).lower() for v in raw]
        modality = arch.get("modality")
        if isinstance(modality, str):
            left = modality.split("->", 1)[0]
            return [v.strip().lower() for v in left.split("+") if v.strip()]
    return None


def _provider_type(provider: Dict[str, Any]) -> str:
    raw = str(provider.get("type") or provider.get("gateway") or "openai_compatible").lower()
    return "anthropic" if "anthropic" in raw else "openai_compatible"


def _provider_key(provider: Dict[str, Any]) -> str:
    key = provider.get("api_key") or ""
    if key:
        return str(key)
    env_key = provider.get("env_key")
    if env_key:
        value = os.getenv(str(env_key))
        if value:
            return value
    return os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY") or ""


def discover_provider_models(
    provider: Dict[str, Any],
    *,
    provider_id: str = "",
    timeout: float = 20.0,
    transport: Optional[httpx.BaseTransport] = None,
) -> List[Dict[str, Any]]:
    """Query a provider's models endpoint and return normalized candidates.

    Discovery is best-effort: metadata not returned by the endpoint is filled
    from the packaged catalog. Callers should still allow manual model IDs when
    a proxy does not implement a models endpoint.
    """
    base_url = str(provider.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise ProviderDiscoveryError("provider base_url is empty")
    ptype = _provider_type(provider)
    api_key = _provider_key(provider)

    if ptype == "anthropic":
        url = f"{base_url}/v1/models" if not base_url.endswith("/v1") else f"{base_url}/models"
        headers = {"anthropic-version": "2023-06-01", "Accept": "application/json"}
        if api_key:
            headers["x-api-key"] = api_key
    else:
        url = f"{base_url}/models"
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

    try:
        with httpx.Client(timeout=timeout, transport=transport) as client:
            response = client.get(url, headers=headers)
    except Exception as exc:
        raise ProviderDiscoveryError(f"request failed: {type(exc).__name__}: {exc}") from exc

    if response.status_code >= 400:
        raise ProviderDiscoveryError(
            f"models endpoint returned HTTP {response.status_code}: {response.text[:300]}"
        )
    try:
        payload = response.json()
    except Exception as exc:
        raise ProviderDiscoveryError(f"models endpoint returned invalid JSON: {exc}") from exc

    raw_items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(raw_items, list):
        raise ProviderDiscoveryError("models endpoint response has no data list")

    candidates: List[Dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id") or item.get("model") or item.get("name")
        if not model_id:
            continue
        model_id = str(model_id)
        display = str(item.get("display_name") or item.get("name") or model_id)
        meta = _catalog_metadata(model_id, display, provider_id)
        limit = item.get("limit") if isinstance(item.get("limit"), dict) else {}
        context_window = (
            item.get("context_window")
            or item.get("context_length")
            or limit.get("context")
            or meta.get("context_window")
        )
        max_output = (
            item.get("max_output_tokens")
            or limit.get("output")
            or meta.get("max_output_tokens")
        )
        pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) and item.get("pricing") else None
        if not isinstance(pricing, dict):
            pricing = meta.get("pricing") if isinstance(meta.get("pricing"), dict) else {}
        modalities = _extract_modalities(item)
        if modalities is not None:
            image_cap = any(m in ("image", "vision") for m in modalities)
            video_cap = "video" in modalities
            audio_cap = "audio" in modalities
            pdf_cap = "pdf" in modalities
            multimodal = image_cap or video_cap
            capability_source = "api"
        else:
            if item.get("attachment") is True:
                multimodal = True
                video_cap = False
                audio_cap = False
                pdf_cap = False
                capability_source = "api"
            else:
                multimodal = bool(meta.get("multimodal", False))
                video_cap = bool(meta.get("video", False))
                audio_cap = bool(meta.get("audio", False))
                pdf_cap = bool(meta.get("pdf", False))
                capability_source = str(meta.get("multimodal_source") or ("catalog" if meta else "unknown"))
        candidates.append({
            "id": model_id,
            "name": display,
            "provider": provider_id,
            "context_window": context_window,
            "max_output_tokens": max_output,
            "pricing": pricing,
            "gateway": meta.get("gateway") or ("anthropic" if ptype == "anthropic" else "openai"),
            "multimodal": multimodal,
            "video": bool(video_cap),
            "audio": bool(audio_cap),
            "pdf": bool(pdf_cap),
            "multimodal_source": capability_source,
        })

    candidates.sort(key=lambda item: item["id"].lower())
    return candidates
