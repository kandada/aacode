# Copyright (c) 2024-2026 xiefujin <490021684@qq.com>
# Licensed under GNU GPLv3, see LICENSE file for full terms.

"""Read-only parent context snapshot and tools for sub-agents."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_-]{12,}"), "sk-***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._-]{8,}"), r"\1***"),
    (re.compile(r"(?i)((?:api[_-]?key|token|password|secret)\s*[:=]\s*)\S+"), r"\1***"),
]


def redact_secrets(text: Any) -> str:
    value = str(text or "")
    for pattern, replacement in SECRET_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def _message_dict(message: Any, index: int) -> Dict[str, Any]:
    if isinstance(message, dict):
        raw = message
    else:
        raw = {
            "role": getattr(message, "role", ""),
            "content": getattr(message, "content", ""),
            "timestamp": getattr(message, "timestamp", ""),
            "tool_calls": getattr(message, "tool_calls", None),
            "tool_call_id": getattr(message, "tool_call_id", None),
        }
    return {
        "index": index,
        "role": str(raw.get("role") or ""),
        "content": _content_text(raw.get("content")),
        "timestamp": str(raw.get("timestamp") or ""),
        "tool_calls": raw.get("tool_calls"),
        "tool_call_id": raw.get("tool_call_id"),
    }


def _content_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _snippet(text: str, query: str, radius: int = 320) -> str:
    text = text.replace("\n", " ")
    if not text:
        return ""
    match = re.search(re.escape(query), text, re.IGNORECASE)
    if not match:
        return text[: radius * 2]
    start = max(0, match.start() - radius)
    end = min(len(text), match.end() + radius)
    return ("..." if start > 0 else "") + text[start:end] + ("..." if end < len(text) else "")


class ParentContextReader:
    """Immutable, read-only view of the parent session at child spawn time."""

    def __init__(self, parent_session_id: str, messages: List[Dict[str, Any]], workspace: str = ""):
        self.parent_session_id = str(parent_session_id or "")
        self.workspace = str(workspace or "")
        self._messages = [
            item for item in messages
            if item.get("role") != "system"
        ]

    def _summary_data(self) -> Dict[str, Any]:
        users = [m for m in self._messages if m.get("role") == "user"]
        assistants = [m for m in self._messages if m.get("role") == "assistant" and str(m.get("content") or "").strip()]
        return {
            "parent_session_id": self.parent_session_id,
            "workspace": self.workspace,
            "message_count": len(self._messages),
            "objective": redact_secrets(users[-1]["content"][:3000]) if users else "",
            "recent_user_messages": [
                {"index": m["index"], "content": redact_secrets(m["content"][:1000])}
                for m in users[-3:]
            ],
            "parent_notes": [
                {"index": m["index"], "content": redact_secrets(m["content"][:800])}
                for m in assistants[-4:]
            ],
        }

    def get_parent_summary(self) -> str:
        data = self._summary_data()
        lines = [
            "## Parent Context Brief",
            f"- parent_session_id: {data['parent_session_id'] or 'unknown'}",
            f"- workspace: {data['workspace'] or 'unknown'}",
            f"- snapshot_messages: {data['message_count']}",
        ]
        if data["objective"]:
            lines += ["", "### Objective", data["objective"]]
        if data["recent_user_messages"]:
            lines += ["", "### Recent user messages"]
            for item in data["recent_user_messages"]:
                lines.append(f"[{item['index']}] {item['content']}")
        if data["parent_notes"]:
            lines += ["", "### Parent notes"]
            for item in data["parent_notes"]:
                lines.append(f"[{item['index']}] {item['content']}")
        lines += [
            "",
            "Parent history is read-only. Use search_parent_history / read_parent_history for more detail.",
        ]
        return "\n".join(lines)

    def search_parent_history(
        self,
        query: str,
        role: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> str:
        query = str(query or "").strip()
        if not query:
            return "search_parent_history requires a non-empty query."
        limit = max(1, min(int(limit or 20), 50))
        offset = max(0, int(offset or 0))
        role = str(role or "").strip().lower() or None
        matches = []
        for message in self._messages:
            if role and message["role"] != role:
                continue
            calls = ""
            if message.get("tool_calls"):
                calls = json.dumps(message["tool_calls"], ensure_ascii=False)
            haystack = redact_secrets(message["content"] + "\n" + calls)
            if query.lower() not in haystack.lower():
                continue
            matches.append((message, haystack))
        if not matches:
            return f"No matches for {query!r} in parent session."
        sliced = matches[offset: offset + limit]
        lines = [f"Parent matches ({len(matches)} total, showing {offset + 1}-{offset + len(sliced)}):"]
        for message, haystack in sliced:
            lines.append(
                f"[{message['index']}] "
                f"{message['role']} {message['timestamp']}: {_snippet(haystack, query)}"
            )
        if len(matches) > offset + limit:
            lines.append(f"[More matches: offset={offset + limit}]")
        return "\n".join(lines)

    def read_parent_history(
        self,
        start_index: int = 0,
        max_messages: int = 20,
        max_chars: int = 12000,
    ) -> str:
        start_index = max(0, int(start_index or 0))
        max_messages = max(1, min(int(max_messages or 20), 50))
        max_chars = max(1000, min(int(max_chars or 12000), 30000))
        selected = [m for m in self._messages if m["index"] >= start_index][:max_messages]
        if not selected:
            return f"No parent messages at or after index {start_index}."
        lines = [f"Parent session {self.parent_session_id} | read-only snapshot"]
        used = len(lines[0])
        for message in selected:
            content = redact_secrets(message["content"])
            cap = max(500, max_chars // max(1, max_messages))
            if len(content) > cap:
                content = content[:cap] + f"... [{len(content)} chars total]"
            block = [f"[{message['index']}] {message['role']} {message['timestamp']}", content]
            text = "\n".join(block)
            if used + len(text) > max_chars and len(lines) > 1:
                break
            lines.append(text)
            used += len(text)
        return "\n".join(lines)


def build_parent_context_reader(parent_agent: Any) -> ParentContextReader:
    """Create an immutable parent-session snapshot for one child task."""
    manager = getattr(parent_agent, "session_manager", None)
    session_id = str(getattr(manager, "current_session_id", "") or "")
    raw_messages = list(getattr(manager, "current_messages", None) or [])
    messages = [_message_dict(message, index) for index, message in enumerate(raw_messages)]
    workspace = str(getattr(parent_agent, "project_path", "") or "")
    return ParentContextReader(session_id, messages, workspace=workspace)
