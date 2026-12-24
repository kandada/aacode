# Copyright (c) 2024-2026 xiefujin <490021684@qq.com>
# Licensed under GNU GPLv3, see LICENSE file for full license terms.

"""
消息处理工具函数

提供：
- estimate_tokens: 增强的 token 估算（含 tool_calls 等结构化字段）
- split_into_rounds: 按 round 拆分消息列表（尊重 tool_calls/tool_messages 边界）
- _find_latest_real_user_round: 找到最近一条真正用户消息所在的 round（排除伪 user）
- _find_last_n_real_user_round: 找到从末尾数第 N 条真正用户消息所在的 round
- build_compact_view: 构建 round-aware 的压缩视图（不修改原列表）
- validate_tool_call_integrity: 验证 tool_calls/tool_messages 配对完整性
"""

import json
import re
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from .token_usage import estimate_text_tokens
from .media_content import token_overhead as media_token_overhead


def estimate_tokens(encoding, messages: List[Dict], include_reasoning: bool = True) -> int:
    """
    估算消息列表的 token 数（含 tool_calls / tool_call_id / reasoning_content 等结构化字段）。

    Args:
        encoding: tiktoken encoding 对象，可以为 None（回退到 CJK-aware 估算）
        messages: 消息列表
        include_reasoning: 是否把 reasoning_content 计入 input。DeepSeek 对
            reasoning 不计 input，阈值判断应传 False。

    Returns:
        估算的 token 数
    """
    total_tokens = 0
    for msg in messages:
        fields = ["content"]
        if include_reasoning:
            fields.append("reasoning_content")
        for field in fields:
            val = msg.get(field, "")
            if val:
                if isinstance(val, str):
                    total_tokens += _encode_str(encoding, val)
                    total_tokens += media_token_overhead(val)
                elif isinstance(val, list):
                    for part in val:
                        if isinstance(part, dict):
                            total_tokens += _encode_str(encoding, str(part.get("text") or part.get("url") or ""))
                        else:
                            total_tokens += _encode_str(encoding, str(part))
                else:
                    total_tokens += _encode_str(encoding, str(val))

        tool_calls = msg.get("tool_calls")
        if tool_calls:
            tc_str = json.dumps(tool_calls, ensure_ascii=False)
            total_tokens += _encode_str(encoding, tc_str)

        tool_call_id = msg.get("tool_call_id")
        if tool_call_id:
            total_tokens += _encode_str(encoding, tool_call_id)

    return total_tokens


def estimate_input_tokens(encoding, messages: List[Dict]) -> int:
    """Prompt-side estimate: reasoning is output-side and excluded."""
    return estimate_tokens(encoding, messages, include_reasoning=False)


def _encode_str(encoding, text: str) -> int:
    """编码字符串为 token 数，失败时回退到 CJK-aware 估算。"""
    if not text:
        return 0
    return estimate_text_tokens(text, encoding)


def split_into_rounds(messages: List[Dict]) -> List[List[Dict]]:
    """
    将消息列表按 round 拆分。

    规则：
    - 任何非 tool 角色的消息开启一个新 round
    - 后续连续的 tool 消息属于同一 round
    - 确保 assistant(tool_calls) 和对应的 tool(tool_call_id) 永不分离

    Args:
        messages: 消息列表

    Returns:
        rounds 列表，每个 round 是一个消息子列表
    """
    rounds: List[List[Dict]] = []
    current: List[Dict] = []
    for msg in messages:
        role = msg.get("role", "")
        if role != "tool" and current:
            rounds.append(current)
            current = []
        current.append(msg)
    if current:
        rounds.append(current)
    return rounds


def _find_latest_real_user_round(rounds: List[List[Dict]]) -> Optional[int]:
    """找到最近一条真正用户消息所在的 round 索引（排除系统注入的伪 user 消息）。"""
    for i in range(len(rounds) - 1, -1, -1):
        for msg in rounds[i]:
            if msg.get("role") == "user" and not str(msg.get("content", "")).startswith("[System]"):
                return i
    return None


def _find_last_n_real_user_round(rounds: List[List[Dict]], n: int = 2) -> Optional[int]:
    """找到从末尾数第 n 条真正用户消息所在的 round 索引（排除系统注入的伪 user 消息）。

    保护边界 = 该 round 及之后所有消息均完整保留。
    n=1 等价于 _find_latest_real_user_round；n=2 保护最后 2 条用户消息。

    Args:
        rounds: 按 round 拆分的消息列表
        n: 从末尾往前数第 n 条真实用户消息

    Returns:
        第 n 条用户消息所在 round 的索引；不足 n 条时返回最早用户消息的索引；无用户返回 None
    """
    real_user_indices = []
    for i, r in enumerate(rounds):
        for msg in r:
            if msg.get("role") == "user" and not str(msg.get("content", "")).startswith("[System]"):
                real_user_indices.append(i)
                break
    if not real_user_indices:
        return None
    if len(real_user_indices) >= n:
        return real_user_indices[-n]
    return real_user_indices[0]


def _build_fallback_compact_view(
    encoding,
    rounds: List[List[Dict]],
    protect_first_rounds: int,
    keep_last_rounds: int,
    cached_summary: Optional[str],
) -> Tuple[List[Dict], bool, int]:
    """旧版压缩逻辑：protect_first + summary + keep_last。用于无 user 消息的退化场景。"""
    result: List[Dict] = []

    for r in rounds[:protect_first_rounds]:
        result.extend(r)

    if cached_summary:
        summary_content = cached_summary
    else:
        middle_count = len(rounds) - protect_first_rounds - keep_last_rounds
        compact_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        summary_content = (
            f"## Context Summary\n\n"
            f"**Compaction Time**: {compact_time}\n\n"
            f"*Intermediate {max(0, middle_count)} rounds were omitted to stay within the context limit.*\n\n"
            f"Please continue based on the most recent context below."
        )

    result.append({"role": "system", "content": summary_content})

    for r in rounds[-keep_last_rounds:]:
        result.extend(r)

    validate_tool_call_integrity(result)
    token_count = estimate_tokens(encoding, result)
    return result, True, token_count


def build_compact_view(
    encoding,
    messages: List[Dict],
    max_tokens: int,
    protect_first_rounds: int = 1,
    keep_last_rounds: int = 10,
    cached_summary: Optional[str] = None,
    protect_latest_user_round: bool = True,
    protect_last_user_rounds: int = 2,
) -> Tuple[List[Dict], bool, int]:
    """
    构建可传入模型的 round-aware 压缩视图。

    核心原则：
    - 不修改原始 messages 列表
    - 只在 round 边界处切割，确保 tool_calls/tool_messages 完整性
    - 找到末尾数第 N 条真实用户消息（排除系统注入的伪 user），**该消息及其之后的所有轮次绝不压缩**
    - 仅在用户消息之前的轮次进行压缩：保留前 N 轮 + AI 摘要
    - 持久化的全量消息和内存中的全量消息均不受影响

    Args:
        encoding: tiktoken encoding 对象
        messages: 全量消息列表
        max_tokens: 模型最大上下文长度
        protect_first_rounds: 用户消息之前，保留前 N 个 round
        keep_last_rounds: protect_latest_user_round=False 退化时，保留后 N 个 round
        cached_summary: 预生成的中间轮次摘要（None 表示尚未生成）
        protect_latest_user_round: 是否启用用户消息保护
        protect_last_user_rounds: 保护末尾数第 N 条用户消息及之后所有轮次（默认 2）

    Returns:
        (compact_view, was_compacted, token_count): 压缩后的消息列表, 是否实际压缩, token 数
    """
    full_tokens = estimate_tokens(encoding, messages)

    if full_tokens <= max_tokens:
        result = list(messages)
        return result, False, estimate_tokens(encoding, result)

    rounds = split_into_rounds(messages)

    if protect_latest_user_round and protect_last_user_rounds > 0:
        latest_user_round_idx = _find_last_n_real_user_round(rounds, protect_last_user_rounds)
    else:
        latest_user_round_idx = None

    if latest_user_round_idx is None:
        if len(rounds) <= protect_first_rounds + keep_last_rounds:
            result = list(messages)
            return result, False, estimate_tokens(encoding, result)
        return _build_fallback_compact_view(
            encoding, rounds, protect_first_rounds, keep_last_rounds, cached_summary
        )

    pre_user_rounds = rounds[:latest_user_round_idx]
    post_user_rounds = rounds[latest_user_round_idx:]

    keep_first = min(protect_first_rounds, len(pre_user_rounds))

    result: List[Dict] = []
    for i in range(keep_first):
        result.extend(pre_user_rounds[i])

    skipped = len(pre_user_rounds) - keep_first
    if skipped > 0 and not cached_summary:
        compact_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        summary_content = (
            f"## Context Summary\n\n"
            f"**Compaction Time**: {compact_time}\n\n"
            f"*{skipped} earlier rounds were omitted to stay within the context limit.*\n\n"
            f"Please continue based on the most recent context below."
        )
        result.append({"role": "system", "content": summary_content})

    for r in post_user_rounds:
        result.extend(r)

    validate_tool_call_integrity(result)
    token_count = estimate_tokens(encoding, result)
    return result, skipped > 0, token_count


def validate_tool_call_integrity(messages: List[Dict]) -> None:
    """
    验证 tool_calls/tool_messages 配对完整性。

    规则：
    - 每个 assistant(tool_calls) 的每个 tool_call.id 必须有对应的 tool(tool_call_id)
    - 每个 tool(tool_call_id) 必须有对应的 assistant(tool_calls) 中的 id

    不满足时抛出 ValueError，调用方可以回退到更保守的策略。

    Args:
        messages: 待验证的消息列表

    Raises:
        ValueError: 存在未配对的 tool_calls 或 tool_messages
    """
    pending_ids: set = set()

    for msg in messages:
        tool_calls = msg.get("tool_calls")
        if tool_calls:
            for tc in tool_calls:
                tc_id = tc.get("id", "")
                if tc_id:
                    pending_ids.add(tc_id)

        if msg.get("role") == "tool":
            tid = msg.get("tool_call_id", "")
            if tid in pending_ids:
                pending_ids.discard(tid)
            elif tid:
                raise ValueError(
                    f"Orphaned tool message: tool_call_id={tid} has no matching "
                    f"assistant with tool_calls in the compact view"
                )

    if pending_ids:
        raise ValueError(
            f"Orphaned tool_calls: {pending_ids} have no matching tool messages "
            f"in the compact view"
        )


def _message_text(message: Dict) -> str:
    content = message.get("content") or ""
    if not isinstance(content, str):
        return json.dumps(content, ensure_ascii=False)
    return content


def is_real_user_message(message: Dict) -> bool:
    """用户消息，排除系统注入和检索 checkpoint。"""
    if message.get("role") != "user":
        return False
    text = _message_text(message)
    return not text.startswith("[System]") and not text.startswith("<conversation-checkpoint>") and not text.startswith("[SYSTEM")


def _real_user_indices(messages: List[Dict]) -> List[int]:
    return [i for i, message in enumerate(messages) if is_real_user_message(message)]


def _round_start_indices(messages: List[Dict]) -> List[int]:
    """A round starts at the system prompt or any non-tool message."""
    return [i for i, message in enumerate(messages) if i == 0 or message.get("role") != "tool"]


def _next_index(indices: List[int], value: int) -> Optional[int]:
    for index in indices:
        if index > value:
            return index
    return None


def estimate_retrieval_view_tokens(
    encoding,
    messages: List[Dict],
    cutoff: int,
    latest_user_index: int,
    stub_tokens: int = 0,
) -> int:
    """Estimate the tokens of the model view after applying a cutoff."""
    if cutoff <= 0:
        return estimate_tokens(encoding, messages)

    view: List[Dict] = []
    if messages:
        view.append(messages[0])
    if stub_tokens:
        view.append({"role": "user", "content": "x" * (stub_tokens * 4)})
    if latest_user_index >= 0 and cutoff > latest_user_index:
        view.append(messages[latest_user_index])
        index = latest_user_index + 1
        while index < cutoff and messages[index].get("role") == "system":
            view.append(messages[index])
            index += 1
    view.extend(messages[cutoff:])
    return estimate_input_tokens(encoding, view)


def compute_retrieval_cutoff(
    encoding,
    messages: List[Dict],
    current_cutoff: int = 0,
    keep_tokens: int = 20000,
    keep_recent_user_messages: int = 2,
    keep_min_rounds: int = 4,
    stub_tokens: int = 2000,
) -> Tuple[int, int]:
    """Choose where the model view should start.

    Rules:
    - never move the cutoff backwards;
    - keep the newest N user messages when possible;
    - keep at least `keep_min_rounds` recent rounds when possible;
    - cap the view at `keep_tokens` by dropping whole user rounds first;
    - if the current task alone is too large, keep the newest user message
      and the newest rounds, omitting the middle.

    Returns `(cutoff, latest_user_index)`.
    """
    if not messages:
        return 0, -1

    count = len(messages)
    current_cutoff = max(0, min(int(current_cutoff or 0), count))
    users = _real_user_indices(messages)
    starts = _round_start_indices(messages)
    latest_user = users[-1] if users else -1

    if latest_user < 0:
        if len(starts) >= keep_min_rounds:
            candidate = starts[-keep_min_rounds]
        else:
            candidate = 0
        return max(current_cutoff, candidate), latest_user

    if len(users) >= keep_recent_user_messages:
        candidate = users[-keep_recent_user_messages]
    else:
        candidate = users[0]

    candidate = max(candidate, current_cutoff)

    # Keep at least the most recent rounds. Do not move backwards past a
    # previously persisted cutoff.
    if len(starts) >= keep_min_rounds:
        candidate = max(current_cutoff, min(candidate, starts[-keep_min_rounds]))

    # Drop whole older user rounds until the view fits the budget.
    while candidate < latest_user:
        tokens = estimate_retrieval_view_tokens(
            encoding, messages, candidate, latest_user, stub_tokens
        )
        if tokens <= keep_tokens:
            break
        next_user = _next_index(users, candidate)
        candidate = next_user if next_user is not None else latest_user

    if candidate < latest_user:
        tokens = estimate_retrieval_view_tokens(
            encoding, messages, candidate, latest_user, stub_tokens
        )
        if tokens <= keep_tokens:
            return candidate, latest_user

    # The current task is still too large. Keep the latest user request plus
    # the newest rounds; messages between them become retrievable history.
    candidate = max(candidate, latest_user)
    tail_starts = [index for index in starts if index > latest_user]
    chosen_tail = latest_user
    for start in reversed(tail_starts):
        tokens = estimate_retrieval_view_tokens(
            encoding, messages, start, latest_user, stub_tokens
        )
        if tokens <= keep_tokens:
            chosen_tail = start
        else:
            break

    if len(starts) >= keep_min_rounds and starts[-keep_min_rounds] > latest_user:
        chosen_tail = min(chosen_tail, starts[-keep_min_rounds]) if chosen_tail > latest_user else chosen_tail

    return max(candidate, chosen_tail), latest_user


def render_retrieval_view(
    messages: List[Dict],
    cutoff: int,
    latest_user_index: int,
    checkpoint_stub: str,
) -> List[Dict]:
    """Render the model view without modifying the stored messages."""
    if cutoff <= 0:
        return list(messages)

    # Never start a view with an orphaned tool result.
    while cutoff < len(messages) and messages[cutoff].get("role") == "tool":
        cutoff += 1

    view: List[Dict] = [messages[0]]
    view.append({"role": "user", "content": checkpoint_stub})

    # If trimming inside the current task, keep the latest user request
    # explicitly; the older part of that task is retrievable history.
    if latest_user_index >= 0 and cutoff > latest_user_index:
        view.append(messages[latest_user_index])
        index = latest_user_index + 1
        while index < cutoff and messages[index].get("role") == "system":
            view.append(messages[index])
            index += 1

    view.extend(messages[cutoff:])
    return view


def canonical_json_value(value):
    """Deep key-sorted JSON for stable tool-call comparison and hashing."""
    def _sort(item):
        if isinstance(item, list):
            return [_sort(x) for x in item]
        if isinstance(item, dict):
            return {k: _sort(item[k]) for k in sorted(item)}
        return item
    return json.dumps(_sort(value), ensure_ascii=False, sort_keys=True, default=str)


def tool_repeat_key(name: str, arguments) -> str:
    """Stable key for consecutive repeat-call detection."""
    return f"{name}:{canonical_json_value(arguments)}"


def message_text(message: Dict) -> str:
    content = message.get("content") or ""
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, ensure_ascii=False)
    except Exception:
        return str(content)


CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def contains_cjk(text: str) -> bool:
    return bool(CJK_RE.search(text or ""))
