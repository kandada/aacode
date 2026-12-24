# Copyright (c) 2024-2026 xiefujin <490021684@qq.com>
# Licensed under GNU GPLv3, see LICENSE file for full terms.

"""String-safe multimodal attachment markers and provider materialization.

Default React behavior (`render_messages_for_model`) turns markers into neutral
text references only; the model autonomously decides whether to call multimodal
tools. ``materialize_content``/``materialize_messages`` remain as explicit
low-level helpers for callers that opt into native provider parts; the default
ReAct path does not inject image/base64 payloads into requests.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

MARKER_RE = re.compile(r"\[\[aacode-attachment:(image|video|audio|pdf):([^\[\]\n]+)\]\]")
READ_IMAGE_RE = re.compile(r"\[\[aacode-read-image:([^\[\]\n]+)\]\]")
KINDS = ("image", "video", "audio", "pdf")
MAX_BYTES = {
    "image": 10 * 1024 * 1024,
    "video": 100 * 1024 * 1024,
    "audio": 50 * 1024 * 1024,
    "pdf": 50 * 1024 * 1024,
}
# Default model view is text-only (`[Attached kind: path]`); no native image
# payload is sent, so do not charge image/video token budgets for markers.
TOKEN_OVERHEAD = {"image": 0, "video": 0, "audio": 0, "pdf": 0}

MIME_BY_EXT = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".ogg": "audio/ogg", ".pdf": "application/pdf",
}


def make_marker(kind: str, path: str | Path) -> str:
    kind = str(kind or "").lower()
    if kind not in KINDS:
        raise ValueError(f"Unsupported attachment kind: {kind}")
    raw = str(path).replace("\n", "").replace("\r", "")
    if not raw or "]]" in raw or "[[" in raw:
        raise ValueError("Invalid attachment path")
    return f"[[aacode-attachment:{kind}:{raw}]]"


def make_read_image_marker(path: str | Path) -> str:
    raw = str(path)
    if not raw or any(ch in raw for ch in "[]\n\r"):
        raise ValueError("Invalid image path")
    return f"[[aacode-read-image:{raw}]]"


def image_max_bytes_for(model_config: Optional[Dict[str, Any]]) -> int:
    """Resolve the effective image byte limit from a model config."""
    try:
        value = int((model_config or {}).get("max_image_size") or 0)
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else MAX_BYTES["image"]


def main_model_image_capable(model_config: Optional[Dict[str, Any]]) -> bool:
    """Explicit capability wins: model_config.multimodal > model_config.image."""
    if not isinstance(model_config, dict):
        return False
    if model_config.get("multimodal") is not None:
        return bool(model_config.get("multimodal"))
    if model_config.get("image") is not None:
        return bool(model_config.get("image"))
    return False


def _trusted_read_image_tool_call_ids(messages: List[Dict[str, Any]]) -> set[str]:
    """Only a read_image (or call_tool(name=read_image)) result may carry media."""
    trusted: set[str] = set()
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for tool_call in message.get("tool_calls") or []:
            if not isinstance(tool_call, dict):
                continue
            fn = tool_call.get("function") if isinstance(tool_call.get("function"), dict) else {}
            name = fn.get("name") or tool_call.get("name") or ""
            call_id = tool_call.get("id")
            if not call_id:
                continue
            if name == "read_image":
                trusted.add(str(call_id))
                continue
            if name == "call_tool":
                raw_args = fn.get("arguments", tool_call.get("arguments", {}))
                if isinstance(raw_args, str):
                    try:
                        raw_args = json.loads(raw_args) if raw_args.strip() else {}
                    except (TypeError, ValueError):
                        raw_args = {}
                if isinstance(raw_args, dict) and raw_args.get("name") == "read_image":
                    trusted.add(str(call_id))
    return trusted


def expand_tool_media_messages(
    messages: List[Dict[str, Any]],
    provider: str,
    *,
    project_path: Optional[str | Path] = None,
    capabilities: Optional[Dict[str, Any]] = None,
    max_image_bytes: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Lower read_image tool-result markers into provider-compatible media.

    Persisted messages stay marker strings. OpenAI cannot place images inside
    tool messages, so synthetic user image messages are emitted only *after*
    the whole contiguous tool-result group (preserving tool_call pairing).
    Anthropic embeds image blocks inside tool_result content.
    """
    caps = _capabilities(capabilities)
    trusted_ids = _trusted_read_image_tool_call_ids(messages)
    out: List[Dict[str, Any]] = []
    pending_images: List[Dict[str, str]] = []

    def flush_images() -> None:
        for img in pending_images:
            out.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": "[Image loaded by read_image]"},
                    {"type": "image_url", "image_url": {"url": f"data:{img['mime']};base64,{img['data']}"}},
                ],
            })
        pending_images.clear()

    for msg in messages:
        content = msg.get("content", "")
        if msg.get("role") != "tool":
            # A non-tool message ends the contiguous tool-result group.
            if provider != "anthropic":
                flush_images()
            out.append(msg)
            continue
        if (
            not isinstance(content, str)
            or not READ_IMAGE_RE.search(content)
            or str(msg.get("tool_call_id") or "") not in trusted_ids
        ):
            out.append(msg)
            continue
        images: List[Dict[str, str]] = []
        def repl(match):
            path = match.group(1).strip()
            placeholder = f"[Image loaded by read_image: {path}]"
            if caps.get("image", False):
                raw = _read_attachment(
                    path, "image", project_path, max_bytes=max_image_bytes
                )
                if raw is not None:
                    images.append({"path": path, "mime": raw["mime"], "data": raw["data"]})
            return placeholder
        text = READ_IMAGE_RE.sub(repl, content)
        if provider == "anthropic":
            copied = dict(msg)
            if images:
                blocks = [{"type": "text", "text": text}]
                for img in images:
                    blocks.append({"type": "image", "source": {"type": "base64", "media_type": img["mime"], "data": img["data"]}})
                copied["content"] = blocks
            else:
                copied["content"] = text
            out.append(copied)
        else:
            copied = dict(msg); copied["content"] = text; out.append(copied)
            pending_images.extend(images)
    if provider != "anthropic":
        flush_images()
    return out


def parse_markers(content: str) -> List[Dict[str, Any]]:
    if not isinstance(content, str) or "[[aacode-attachment:" not in content:
        return []
    return [
        {"kind": match.group(1), "path": match.group(2).strip(), "start": match.start(), "end": match.end()}
        for match in MARKER_RE.finditer(content)
    ]


def token_overhead(content: str) -> int:
    return sum(TOKEN_OVERHEAD.get(m["kind"], 1000) for m in parse_markers(content))


def display_text(content: str) -> str:
    if not isinstance(content, str) or not parse_markers(content):
        return content if isinstance(content, str) else str(content)
    return MARKER_RE.sub(lambda m: f"[Attached {m.group(1)}: {m.group(2).strip()}]", content)


def render_messages_for_model(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return a request copy with attachment markers rendered as neutral text.

    Default React behavior is tool-driven: no native image/base64 is injected
    into model requests. The model sees a readable attachment reference and
    decides whether to call multimodal tools.
    """
    out: List[Dict[str, Any]] = []
    for message in messages:
        content = message.get("content", "")
        if message.get("role") == "user" and isinstance(content, str) and parse_markers(content):
            copied = dict(message)
            copied["content"] = display_text(content)
            out.append(copied)
        else:
            out.append(message)
    return out


def _resolve_path(path: str, project_path: Optional[str | Path]) -> Optional[Path]:
    if not project_path:
        return None
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = Path(project_path) / candidate
    try:
        resolved = candidate.resolve()
        root = Path(project_path).resolve()
        if resolved != root and root not in resolved.parents:
            return None
        return resolved if resolved.is_file() else None
    except (OSError, RuntimeError):
        return None


def _mime_for(path: Path) -> str:
    return MIME_BY_EXT.get(path.suffix.lower()) or mimetypes.guess_type(str(path))[0] or "application/octet-stream"


def _read_attachment(
    path: str,
    kind: str,
    project_path: Optional[str | Path],
    *,
    max_bytes: Optional[int] = None,
) -> Optional[Dict[str, str]]:
    resolved = _resolve_path(path, project_path)
    if resolved is None:
        return None
    try:
        size = resolved.stat().st_size
        limit = max_bytes if isinstance(max_bytes, int) and max_bytes > 0 else MAX_BYTES.get(kind, 10 * 1024 * 1024)
        if size <= 0 or size > limit:
            return None
        data = base64.b64encode(resolved.read_bytes()).decode("ascii")
    except OSError:
        return None
    return {"path": str(resolved), "mime": _mime_for(resolved), "data": data}


def _capabilities(capabilities: Optional[Dict[str, Any]]) -> Dict[str, bool]:
    caps = capabilities or {}
    image = bool(caps.get("image", caps.get("multimodal", False)))
    return {
        "image": image,
        "video": bool(caps.get("video", False)),
        "audio": bool(caps.get("audio", False)),
        "pdf": bool(caps.get("pdf", False)),
    }


def materialize_content(
    content: str,
    provider: str,
    *,
    project_path: Optional[str | Path] = None,
    capabilities: Optional[Dict[str, Any]] = None,
) -> Any:
    """Convert markers in one content string to native provider parts."""
    markers = parse_markers(content)
    if not markers:
        return content
    caps = _capabilities(capabilities)
    provider = str(provider or "openai").lower()
    parts: List[Any] = []
    cursor = 0
    changed = False
    for marker in markers:
        text = content[cursor:marker["start"]]
        if text:
            parts.append({"type": "text", "text": text})
        kind = marker["kind"]
        marker_path = marker["path"]
        placeholder = f"[Attached {kind}: {marker_path}]"
        if not caps.get(kind, False):
            parts.append({"type": "text", "text": placeholder})
            cursor = marker["end"]
            continue
        raw = _read_attachment(marker_path, kind, project_path)
        if raw is None:
            parts.append({"type": "text", "text": placeholder})
            cursor = marker["end"]
            continue
        if provider == "anthropic":
            if kind == "image":
                parts.append({"type": "image", "source": {"type": "base64", "media_type": raw["mime"], "data": raw["data"]}})
                changed = True
            elif kind == "pdf":
                parts.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": raw["data"]}})
                changed = True
            else:
                parts.append({"type": "text", "text": placeholder})
        else:
            data_uri = f"data:{raw['mime']};base64,{raw['data']}"
            if kind == "image":
                parts.append({"type": "image_url", "image_url": {"url": data_uri}})
                changed = True
            elif kind == "video":
                parts.append({"type": "video_url", "video_url": {"url": data_uri}})
                changed = True
            else:
                parts.append({"type": "text", "text": placeholder})
        cursor = marker["end"]
    tail = content[cursor:]
    if tail:
        parts.append({"type": "text", "text": tail})
    coalesced: List[Any] = []
    for part in parts:
        if part.get("type") == "text" and coalesced and coalesced[-1].get("type") == "text":
            coalesced[-1]["text"] = coalesced[-1].get("text", "") + part.get("text", "")
        else:
            coalesced.append(part)
    parts = coalesced
    if not changed:
        return "".join(str(p.get("text") or "") for p in parts)
    return parts


def materialize_messages(
    messages: List[Dict[str, Any]],
    provider: str,
    *,
    project_path: Optional[str | Path] = None,
    capabilities: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Return a request copy; persisted messages/content strings are untouched."""
    out: List[Dict[str, Any]] = []
    for message in messages:
        content = message.get("content", "")
        if message.get("role") == "user" and isinstance(content, str) and parse_markers(content):
            copied = dict(message)
            copied["content"] = materialize_content(
                content, provider, project_path=project_path, capabilities=capabilities
            )
            out.append(copied)
        else:
            out.append(message)
    return out
