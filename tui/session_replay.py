# Copyright (c) 2024-2026 xiefujin <490021684@qq.com>
# Licensed under GNU GPLv3, see LICENSE file for full license terms.

"""Load persisted session messages into TUI-renderable history entries.

The TUI worker only emits live events for the current task. Resuming a session
must therefore replay the persisted session JSON so previous user/assistant/
tool messages are visible immediately, while the backend continues to use the
full persisted history as context.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

MAX_HISTORY_TOOL_CHARS = 8000


@dataclass
class ReplayResult:
    session_id: str
    entries: List[Dict[str, Any]] = field(default_factory=list)
    total_messages: int = 0
    title: str = ""
    error: Optional[str] = None


def is_safe_session_id(session_id: Any) -> bool:
    if not isinstance(session_id, str) or not session_id:
        return False
    return not any(token in session_id for token in ("/", "\\", "\x00", ".."))


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False)
        except Exception:
            return str(value)
    return str(value)


def _trim_tool_output(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[:max_chars] + "\n… (older tool output truncated in TUI; full output remains in the session file)"


def load_session_replay(
    project_path: Path,
    session_id: str,
    *,
    max_tool_chars: int = MAX_HISTORY_TOOL_CHARS,
) -> ReplayResult:
    project = Path(project_path)
    if not is_safe_session_id(session_id):
        return ReplayResult(session_id=str(session_id or ""), error="invalid session id")
    path = project / ".aacode" / "sessions" / f"{session_id}.json"
    if not path.is_file():
        return ReplayResult(session_id=session_id, error=f"session file not found: {path.name}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return ReplayResult(session_id=session_id, error=f"could not read session: {exc}")
    if not isinstance(data, dict):
        return ReplayResult(session_id=session_id, error="invalid session file")

    raw_messages = data.get("structured_messages") or data.get("messages") or []
    if not isinstance(raw_messages, list):
        raw_messages = []

    entries: List[Dict[str, Any]] = []
    tools_by_id: Dict[str, Dict[str, Any]] = {}

    for message in raw_messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").strip()
        content = _text(message.get("content"))
        if role == "system":
            # Session files may contain legacy system prompts or internal
            # compaction summaries. They are model plumbing, not visible chat.
            continue
        if role == "user":
            if content.strip():
                entries.append({"kind": "user", "text": content})
            continue
        if role == "assistant":
            reasoning = _text(message.get("reasoning_content"))
            if reasoning.strip():
                entries.append({"kind": "thinking", "text": reasoning})
            if content.strip():
                entries.append({"kind": "assistant", "text": content})
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list):
                for index, call in enumerate(tool_calls):
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                    name = str(fn.get("name") or call.get("name") or "tool")
                    arguments = _text(fn.get("arguments") or call.get("arguments") or "")
                    call_id = str(call.get("id") or call.get("call_id") or f"history_{len(entries)}_{index}")
                    tool_entry = {
                        "kind": "tool",
                        "tool": name,
                        "call_id": call_id,
                        "arguments": arguments,
                        "text": "",
                        "status": "success",
                    }
                    entries.append(tool_entry)
                    tools_by_id[call_id] = tool_entry
            continue
        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            output = _trim_tool_output(content, max_tool_chars)
            existing = tools_by_id.get(call_id)
            if existing is not None:
                existing["text"] = output
                existing["status"] = "success"
            else:
                tool_entry = {
                    "kind": "tool",
                    "tool": call_id or "tool",
                    "call_id": call_id or f"history_{len(entries)}",
                    "arguments": "",
                    "text": output,
                    "status": "success",
                }
                entries.append(tool_entry)
                tools_by_id[tool_entry["call_id"]] = tool_entry

    return ReplayResult(
        session_id=session_id,
        entries=entries,
        total_messages=len(raw_messages),
        title=str(data.get("title") or ""),
    )
