# Copyright (c) 2024-2026 xiefujin <490021684@qq.com>
# Licensed under GNU GPLv3, see LICENSE file for full license terms.

# ReAct循环
# core/react_loop.py
"""
轻量化ReAct循环实现
支持异步工具调 with 和上下文管理
"""

from __future__ import annotations

import asyncio
import time
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Dict, List, Any, Optional, Callable, Awaitable, Tuple
from dataclasses import dataclass
from datetime import datetime

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from ..utils.agent_logger import AgentLogger
    from ..utils.tool_registry import get_global_registry
    from ..config import settings
else:
    from ..utils.agent_logger import AgentLogger
    from ..utils.tool_registry import get_global_registry
    from ..config import settings
from aacode.i18n import t
from aacode.utils.colors import style, RED, GREEN, BLUE
from aacode.utils.message_utils import (
    estimate_tokens as _util_estimate_tokens,
    estimate_input_tokens as _util_estimate_input_tokens,
    split_into_rounds,
    build_compact_view,
    _find_last_n_real_user_round,
    compute_retrieval_cutoff,
    render_retrieval_view,
    is_real_user_message,
    tool_repeat_key,
)
from aacode.utils.usage_tracker import UsageTracker
from aacode.utils.token_usage import (
    cache_hit_rate,
    ensure_canonical_usage,
    empty_usage,
    estimate_messages_tokens,
    format_cost,
    format_tokens,
    merge_usage,
    prefix_diagnostics,
    prefix_state,
    usage_cost,
)
from aacode.utils.context_policy import (
    ContextPolicy,
    RouteContext,
    SUMMARY_INSTRUCTION,
    SUMMARY_MODE_ADAPTIVE,
    SUMMARY_MODE_ALWAYS,
    SUMMARY_MODE_OFF,
    build_summary_messages,
    describe_policy,
    frame_summary,
    prune_text_middle,
    resolve_context_policy,
    select_prunable_indices,
    should_inline_spill,
    spill_preview,
    validate_summary,
)


class ContextOverflowError(RuntimeError):
    """Provider-confirmed context-window overflow; recoverable by compaction."""


class ModelSwitchError(RuntimeError):
    """The history cannot fit the destination model even after compaction."""


class EmptyModelResponseError(RuntimeError):
    """The provider returned neither text nor tool calls.

    Treating this as "task completed" produced a blank UI and a misleading
    ``✅ Task completed`` marker.  It is normally transient (stream truncation,
    proxy error, thinking-only response), so the model caller retries it; if it
    persists, the task must surface as an error.
    """


def _is_tty_for_events() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        return True


def _error_extra(result: Dict, error_msg: Any) -> str:
    """把结构化错误线索（detail/hint）拼到错误展示里，便于模型/用户定位根因。

    以前只输出 result['error']，导致像 browser backend 这类工具的真实原因
    （依赖未装、无 Chromium、init 失败）被丢弃，模型只能瞎猜。
    """
    extra = ""
    detail = result.get("detail")
    if detail and str(detail) != str(error_msg):
        extra += f"\n\nDetails: {detail}"
    hint = result.get("hint")
    if hint:
        extra += f"\n\n💡 {hint}"
    return extra


# 浏览器/DOM/AX 工具名：它们的错误里也常含 "not found"/"permission"
# （元素未找到、辅助功能权限），此时给文件系统提示会误导模型。
_BROWSER_ACTIONS = ("browser_call", "browser_tools", "fetch_rendered", "ax_act")


def _format_error_result(action: str, result: Dict) -> Optional[str]:
    """把工具的错误 dict 格式化为可读错误字符串；非错误返回 None。"""
    if result.get("error"):
        error_msg = result["error"]
        extra = _error_extra(result, error_msg)
        low = str(error_msg).lower()
        if action in _BROWSER_ACTIONS:
            return f"❌ Error: {error_msg}{extra}"
        if "permission" in low:
            return f"🔒 Permission Error\n\n{error_msg}{extra}\n\n💡 Tips:\n- Check file/directory permissions\n- May need to modify permissions or use another path\n- Use run_shell to execute chmod commands"
        if "not found" in low:
            return f"🔍 Not Found Error\n\n{error_msg}{extra}\n\n💡 Tips:\n- Check if file/directory exists\n- Verify the path is correct\n- Use run_shell + find/ls to view available files"
        if "timeout" in low:
            return f"⏱️ Timeout Error\n\n{error_msg}{extra}\n\n💡 Tips:\n- Network request or operation timed out\n- Try retrying or check network connection\n- Consider increasing timeout"
        return f"❌ Error: {error_msg}{extra}"
    if "success" in result and not result["success"]:
        reason = result.get("message") or result.get("reason") or "Unknown reason"
        return f"❌ Execution failed: {reason}{_error_extra(result, reason)}"
    return None


@dataclass
class ActionItem:
    """单个Action项"""

    action: str
    action_input: Dict
    observation: Optional[str] = None
    call_id: Optional[str] = None


@dataclass
class ReActStep:
    """ReAct单步记录"""

    thought: str
    raw_response: str = ""  # 模型完整响应（含 thinking），  forSave 会话历史
    actions: Optional[List[ActionItem]] = None
    timestamp: float = 0.0

    def __post_init__(self):
        if self.actions is None:
            self.actions = []


class AsyncReActLoop:
    """异步ReAct循环"""

    def __init__(
        self,
        model_caller: Callable[[List[Dict]], Awaitable[str]],
        tools: Dict[str, Callable],
        context_manager: Any,
        max_iterations: int = 50,
        project_path: Optional[Path] = None,
        todo_manager: Optional[Any] = None,
        context_config: Optional[Any] = None,
        route_context: Optional[Dict[str, Any]] = None,
        event_callback: Optional[Callable[[Dict[str, Any]], Any]] = None,
        summary_caller: Optional[Callable[..., Awaitable[Any]]] = None,
    ):
        """
        initializedReAct循环

        Args:
            model_caller: 异步模型调 with 函数
            tools: 工具字典
            context_manager: 上下文管理器
            max_iterations: 最大迭代次数
            project_path: 项目路径（  for日志记录）
            todo_manager: 待办管理器
            context_config: 上下文配置
        """
        self.model_caller = model_caller
        self.tools = tools
        self.context_manager = context_manager
        self.max_iterations = max_iterations
        self.project_path = project_path
        self.todo_manager = todo_manager

        self.steps: List[ReActStep] = []
        self.current_context: str = ""
        # Each ReActLoop (including every parallel sub-agent) owns its logger.
        # Sharing a project-level singleton caused concurrent finish_task calls
        # to close each other's file handle and overwrite the same log file.
        self.logger = AgentLogger(project_path) if project_path else None

        # 上下文配置
        self.context_config = context_config
        self.route_context = route_context or {}
        self.event_callback = event_callback
        self.summary_caller = summary_caller
        self.subagent_report_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None
        self.subagent_wait_provider: Optional[Callable[[], Awaitable[List[Dict[str, Any]]]]] = None

        # Token计数器（  for智能缩减）
        from ..utils.session_manager import _load_tiktoken_encoding

        self.encoding = _load_tiktoken_encoding()

        # Usage telemetry (token counts only; never prompt/response text)
        self._usage_tracker = UsageTracker(project_path) if project_path else None
        self.usage_meta: Optional[Dict[str, Any]] = None

        # Retrieval-style context checkpoint (optional summary; no message deletion)
        self.context_checkpoint: Optional[Dict[str, Any]] = None
        self.on_checkpoint: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None

        # 上下文压缩摘要缓存
        self._compact_summary: Optional[str] = None
        self._compact_summary_msg_count: int = 0
        self._post_compact_tokens: int = 0  # 压缩后的 compact view token 基准值

        # ── Provider-anchored usage / prefix / policy state ──
        self.session_id: Optional[str] = None
        self._policy: Optional[ContextPolicy] = None
        self._task_usage: Dict[str, Any] = empty_usage()
        self._last_usage: Optional[Dict[str, Any]] = None
        self._last_context_tokens: int = 0
        self._prefix_previous: Optional[Dict[str, Any]] = None
        self._last_prefix: Dict[str, Any] = {}
        self._repeat_chain: Optional[Dict[str, Any]] = None
        self._repeat_counts: Dict[str, int] = {}
        self._read_cache: Dict[str, str] = {}
        self._read_cache_order: List[str] = []
        self._overflow_retries_used = 0
        self._force_compact = False
        self._prune_state: Dict[str, Any] = {}
        self._last_summary: Optional[str] = None
        self._last_summary_usage: Optional[Dict[str, Any]] = None
        self._system_prompt_for_hash: Optional[str] = None
        self._tools_hash: Optional[str] = None
        self._task_input_tokens = 0
        self._task_output_tokens = 0
        self._budget_exceeded = False
        self._last_was_compacted = False
        self._model_switch_check = False
        self._spill_session_id: Optional[str] = None
        self._full_messages_for_anchor: List[Dict] = []
        self.active_tool_names: Optional[set] = None

        # Stale loop detection: tracks fetch_url results per domain to detect
        # when the model repeatedly hits pages that return no readable content
        # (e.g. JS-rendered pages, redirect walls, CSS-only garbage).
        #
        # Design rationale:
        # - We do NOT track "consecutive same tool" — run_shell is the universal
        #   tool used for 80%+ of all operations (reading files, running tests,
        #   git, etc.) and consecutive calls are normal productive workflow.
        #   Tracking tool name alone produces massive false positives.
        # - We ONLY detect fetch_url stale domains because the signal is clear:
        #   3+ returns from the same domain with zero readable text means the
        #   model really is wasting iterations and should switch to search_web.
        #
        # Performance: O(actions * unique_domains) per iteration, where both
        # are bounded (actions ≤ ~5, unique_domains ≤ ~20). Negligible overhead.
        self._stale_tracker: Dict[str, Any] = {
            "fetch_url_by_domain": {},
        }
        self._stale_warnings_issued: set = set()

    def _route(self) -> RouteContext:
        route = self.route_context or {}
        fallback_window = int(getattr(self.context_config, "max_context_length", 1_000_000) or 1_000_000)
        return RouteContext(
            provider=str(route.get("provider") or ""),
            model=str(route.get("model") or ""),
            context_window=int(route.get("context_window") or fallback_window),
            max_output_tokens=int(route.get("max_output_tokens") or route.get("max_tokens") or 0),
            pricing=route.get("pricing") if isinstance(route.get("pricing"), dict) else None,
        )

    @staticmethod
    def _format_subagent_report(report: Dict[str, Any]) -> str:
        try:
            payload = json.dumps(report, ensure_ascii=False, default=str)
        except Exception:
            payload = str(report)
        return "[Subagent report]\n" + payload[:16000]

    def _emit_event(self, event: Dict[str, Any]) -> None:
        """Publish a structured event to the host (TUI/desktop) and JSON stdout."""
        if self.event_callback is not None:
            try:
                result = self.event_callback(event)
                if asyncio.iscoroutine(result):
                    asyncio.create_task(result)
            except Exception:
                pass
        # The desktop bridge reads JSON lines from a non-TTY stdout. Keep the
        # event on one line and never let telemetry break a task.
        if not _is_tty_for_events() and self.event_callback is None:
            try:
                print(json.dumps(event, ensure_ascii=False, default=str), flush=True)
            except Exception:
                pass

    async def _call_model(self, messages: List[Dict], purpose: str = "chat") -> Any:
        """Call the model, supporting the optional purpose-aware caller."""
        caller = self.summary_caller if purpose == "summary" and self.summary_caller else self.model_caller
        try:
            return await caller(messages, purpose=purpose)
        except TypeError:
            # Test doubles and older callers accept one argument only.
            return await caller(messages)

    def _estimate_input_tokens(self, messages: List[Dict]) -> int:
        return _util_estimate_input_tokens(self.encoding, messages)

    async def run(
        self,
        initial_prompt: str,
        task_description: str,
        todo_manager: Optional[Any] = None,
        history_messages: Optional[List[Dict]] = None,
        dynamic_system_messages: Optional[List[Dict]] = None,
        on_new_messages: Optional[Callable[[List[Dict]], Awaitable[None]]] = None,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        运 linesReAct循环

        Args:
            initial_prompt: 静态系统提示（不含动态 todo/analysis 等上下文）
            task_description: 任务描述
            todo_manager: to-do-list管理器（用于运行中错误时追加 todo 项，不影响初始 prompt）
            history_messages: 同一会话的历史对话消息（含动态 system 消息，用于多轮任务上下文衔接）
            dynamic_system_messages: 本轮任务的动态上下文 system 消息（追加在 user task 之后）
            session_id: 当前会话ID（用于多会话并发时的 todo 隔离）

        Returns:
            execute结果
        """
        # 清除上一轮的 last_messages，确保失败时不残留旧数据
        self.last_messages = None
        run_id = uuid.uuid4().hex[:12]
        if session_id:
            self.session_id = session_id
        self._spill_session_id = self.session_id
        self._system_prompt_for_hash = initial_prompt
        self._task_usage = empty_usage()
        self._task_input_tokens = 0
        self._task_output_tokens = 0
        self._budget_exceeded = False
        self._overflow_retries_used = 0
        self._repeat_chain = None
        self._repeat_counts = {}
        self._read_cache = {}
        self._read_cache_order = []
        self._prefix_previous = None
        self._force_compact = False
        self._policy = resolve_context_policy(self.context_config, self._route())
        self._tools_hash = (self.usage_meta or {}).get("tools_hash")
        if not isinstance(self.context_checkpoint, dict):
            self.context_checkpoint = {
                "version": 2,
                "cutoff_index": 0,
                "omitted_messages": 0,
                "anchor": None,
            }
        self._emit_event({
            "type": "task_start",
            "task": task_description,
            "session_id": self.session_id,
            "policy": describe_policy(self._policy),
        })

        # Reset stale loop detector for this run — each react_loop.run() call
        # starts with a clean tracker (fresh fetch_url domain history).
        self._stale_tracker = {
            "fetch_url_by_domain": {},
        }
        self._stale_warnings_issued = set()

        # 开始日志记录
        if self.logger:
            task_id = await self.logger.start_task(task_description)

        print(style(f"🚀 Starting ReAct loop, max {self.max_iterations} iterations", fg=BLUE))

        # initial_prompt 已是静态 system prompt（不含动态 todo/analysis/context）
        # dynamic_system_messages 由调用方作为独立消息传入
        messages = [
            {
                "role": "system",
                "content": f"""{initial_prompt}

Important - Planning in Thought:
During each thought, naturally plan:
- For complex tasks (involving applications, systems, projects, architecture, etc.), analyze requirements, check the environment, and formulate a plan in the first few thoughts
- If the task contains keywords like "plan", "analyze", "check", "redesign", "strategy", "requirements", proactively plan in your thoughts
- Keep thinking natural, treating planning as part of the thought process, not a separate task

""",
            },
        ]

        # ─── 多轮任务上下文衔接 ───────────────────────────────────
        if history_messages:
            for msg in history_messages:
                role = msg.get("role", "")
                content = msg.get("content", "")
                has_tool_info = msg.get("tool_calls") or msg.get("tool_call_id")
                if role in ("user", "assistant", "tool", "system") and (content or has_tool_info):
                    if role == "tool":
                        messages.append({
                            "role": "tool",
                            "tool_call_id": msg.get("tool_call_id", ""),
                            "content": content,
                        })
                    else:
                        messages.append({
                            "role": role,
                            "content": content,
                            **({"tool_calls": msg["tool_calls"]} if msg.get("tool_calls") else {}),
                            **({"reasoning_content": msg["reasoning_content"]} if msg.get("reasoning_content") else {}),
                        })
            if len(history_messages) > 0:
                print(f"📜 Loaded {len(history_messages)}  history messages into context")

        # Keep the user message byte-identical to what is persisted in the session.
        # The native-tool-call instruction already lives in the system prompt, and
        # rewriting this message breaks the provider's prefix cache on the next task.
        messages.append(
            {
                "role": "user",
                "content": task_description,
            },
        )

        # ─── 追加动态上下文 system 消息（todo/analysis/init_instructions）───
        if dynamic_system_messages:
            for dsm in dynamic_system_messages:
                messages.append({
                    "role": "system",
                    "content": dsm["content"],
                })

        start_time = asyncio.get_event_loop().time()

        for iteration in range(self.max_iterations):
            iteration_start = asyncio.get_event_loop().time()
            print(style(f"\n🔄 Iteration {iteration + 1}/{self.max_iterations}", fg=BLUE, bold=True))

            # 记录本轮开始前的消息总数，用于增量持久化
            msg_count_before = len(messages)
            if callable(getattr(self, "subagent_report_provider", None)):
                try:
                    reports = self.subagent_report_provider() or []
                except Exception:
                    reports = []
                for report in reports:
                    messages.append({
                        "role": "system",
                        "content": self._format_subagent_report(report),
                    })

            # 调 with 模型Get 思考（使用 round-aware 压缩视图）
            # 同时缓存 compact view 和 token 数，供后续自适应截断复用，避免重复 split_into_rounds
            model_start = asyncio.get_event_loop().time()
            while True:
                self._full_messages_for_anchor = messages
                effective_msgs, was_compacted, compact_tokens = await self._build_model_view(
                    messages, session_id,
                    force=self._force_compact,
                    aggressive=self._force_compact,
                )
                self._force_compact = False
                self._model_switch_check = False
                self._cached_compact_view = effective_msgs
                self._cached_compact_tokens = compact_tokens
                self._cached_compact_msg_count = len(messages)
                self._last_request_messages = effective_msgs
                try:
                    response = await self._call_model(effective_msgs)
                    break
                except ContextOverflowError:
                    policy = self._policy or resolve_context_policy(self.context_config, self._route())
                    if self._overflow_retries_used >= policy.overflow_retries:
                        raise
                    self._overflow_retries_used += 1
                    self._force_compact = True
                    self._emit_event({
                        "type": "context_overflow_recovery",
                        "attempt": self._overflow_retries_used,
                        "session_id": session_id,
                    })
                    print(style("📦 Context overflow detected; compacting and retrying once", fg=BLUE))
                    continue
            model_time = asyncio.get_event_loop().time() - model_start

            self._record_usage(
                response=response,
                run_id=run_id,
                iteration=iteration + 1,
                session_id=session_id,
                context_tokens=compact_tokens,
                messages_count=len(effective_msgs),
                compacted=was_compacted,
            )
            if self.on_checkpoint and isinstance(self.context_checkpoint, dict):
                try:
                    await self.on_checkpoint(self.context_checkpoint)
                except Exception:
                    pass
            if self._budget_exceeded:
                self.last_messages = messages
                self._emit_event({
                    "type": "task_end",
                    "status": "budget_exceeded",
                    "session_id": session_id,
                    "iterations": iteration + 1,
                    "usage": self._task_usage,
                })
                return {
                    "status": "budget_exceeded",
                    "final_thought": "Task token budget exceeded. Continue in a new task or raise the budget.",
                    "iterations": iteration + 1,
                    "steps": self.steps,
                    "usage": self._task_usage,
                }

            # 提取文本和 tool_calls（兼容旧版返回字符串）
            if isinstance(response, dict):
                response_text = response.get("text", "")
                native_tool_calls = response.get("tool_calls", [])
                reasoning_content = response.get("reasoning_content", None)
            else:
                response_text = response
                native_tool_calls = []
                reasoning_content = None

            # Log model call
            if self.logger:
                await self.logger.log_model_call(
                    messages=messages,
                    response=response_text,
                    response_time=model_time,
                    model_info={"iteration": iteration + 1},
                )

            # 解析响应
            if native_tool_calls:
                # ─── 原生 Tool Calling 路径 ───
                thought = response_text
                actions = []
                for tc in native_tool_calls:
                    arguments = tc["arguments"]
                    if isinstance(arguments, str):
                        try:
                            arguments = json.loads(arguments)
                        except json.JSONDecodeError:
                            arguments = {}
                    actions.append(ActionItem(
                        action=tc["name"],
                        action_input=arguments,
                        call_id=tc.get("id"),
                    ))
            else:
                # ─── 文本解析路径（回退） ───
                thought, actions = self._parse_response(response_text)

            # 自动更新待办清单（已简化：不再自动记录思考过程）
            # if todo_manager:
            #     await self._update_todo_from_thought(thought, todo_manager)

            # 记录步骤（raw_response 保留完整模型响应，含 thinking，  for会话历史Save ）
            step = ReActStep(
                thought=thought, raw_response=response_text, actions=[], timestamp=asyncio.get_event_loop().time()
            )
            self.steps.append(step)

            # 注意：模型思考内容已在 main_agent.py 中流式打印，此处不再重复显示

            # 检查是否完成
            if native_tool_calls:
                # 原生 Tool Calling: 有 tool_calls = 未完成，继续execute
                pass
            elif not actions:
                # An empty completion is not a successful task. Surface it as
                # an error; MainAgent.execute must not append the completed marker.
                if not str(response_text or "").strip():
                    raise EmptyModelResponseError(
                        "provider returned an empty final response (no text, no tool calls)"
                    )
                # If background subagents are still running, wait for them and
                # inject their reports so the parent can close the loop instead
                # of returning early and leaving orphan tasks.
                if callable(getattr(self, "subagent_wait_provider", None)):
                    try:
                        waited = await self.subagent_wait_provider() or []
                    except Exception:
                        waited = []
                    if waited:
                        for report in waited:
                            messages.append({
                                "role": "system",
                                "content": self._format_subagent_report(report),
                            })
                        if on_new_messages:
                            await on_new_messages(messages[msg_count_before:])
                        continue

                # 无 tool_calls 且无文本 actions → 任务完成
                # 先追加 assistant 回复到 messages，确保 last_messages 包含模型输出内容
                response_entry = {"role": "assistant", "content": response_text}
                if reasoning_content:
                    response_entry["reasoning_content"] = reasoning_content
                if isinstance(response, dict) and response.get("usage"):
                    response_entry["usage"] = response["usage"]
                    response_entry["model"] = (self.usage_meta or {}).get("model")
                messages.append(response_entry)

                # 增量持久化：本轮新消息立即保存到会话文件
                if on_new_messages:
                    await on_new_messages(messages[msg_count_before:])

                print(style(t("agent.task_done", default="✅ Task completed"), fg=GREEN))
                total_time = asyncio.get_event_loop().time() - start_time
                if self.logger:
                    await self.logger.log_iteration(
                        iteration=iteration + 1,
                        thought=thought,
                        action=None,
                        action_input=None,
                        execution_time=asyncio.get_event_loop().time() - iteration_start,
                    )
                    await self.logger.finish_task(
                        final_status="completed",
                        total_iterations=iteration + 1,
                        total_time=total_time,
                        summary={"final_thought": response_text},
                    )
                self.last_messages = messages
                self._emit_event({
                    "type": "task_end",
                    "status": "completed",
                    "session_id": session_id,
                    "iterations": iteration + 1,
                    "total_time": total_time,
                    "usage": self._task_usage,
                })
                return {
                    "status": "completed",
                    "final_thought": response_text,
                    "iterations": iteration + 1,
                    "steps": self.steps,
                    "total_time": total_time,
                    "usage": self._task_usage,
                }

            # execute所有Action（增强错误处理和重试机制）
            all_observations = []
            all_observations_for_display = []  #   for显示的简化版本

            # ─── Stale loop detection: warn model when stuck on unreadable fetch_url pages ───
            # Injects a [SYSTEM WARNING] into the message context so the model sees it in
            # the next API call. Each unique domain warning is issued at most once per run
            # (tracked by _stale_warnings_issued). Does NOT track run_shell or other tools.
            stale_warning = self._detect_stale_loop(actions)
            if stale_warning:
                print(f"\n⚠️  {stale_warning}")
                messages.append({
                    "role": "system",
                    "content": f"[SYSTEM WARNING]: {stale_warning}",
                })

            # 基于剩余上下文预算计算自适应截断阈值（复用模型调用前的缓存）
            if len(messages) == getattr(self, '_cached_compact_msg_count', -1):
                current_tokens = self._cached_compact_tokens
            else:
                effective_msgs, _, current_tokens = await self._build_model_view(
                    messages, session_id
                )
            policy = self._policy or resolve_context_policy(self.context_config, self._route())
            total_budget = policy.context_window
            remaining_budget = max(0, total_budget - current_tokens)
            # A fixed per-result inline budget is more predictable than a
            # fraction of a 1M window; the spill layer preserves full output.
            self._adaptive_threshold_chars = int(
                min(
                    max(2000, remaining_budget * settings.output.budget_ratio),
                    policy.inline_tool_tokens,
                ) * 4
            )

            for i, action_item in enumerate(actions):
                if sys.stdout.isatty():
                    print(style(f"🛠️  Action {i + 1}/{len(actions)}: {action_item.action}", fg=BLUE))
                action_start = asyncio.get_event_loop().time()

                # 添加重试机制（使 with 配置的最大重试次数，来自 aacode_config.yaml）
                max_retries = settings.limits.max_retries
                retry_count = 0
                observation = None
                observation_for_display = None

                while retry_count < max_retries:
                    try:
                        # Get 完整的工具execute结果
                        full_result = await self._execute_action_internal(
                            action_item.action, action_item.action_input
                        )

                        # 为Agent保留完整结果
                        observation = full_result
                        observation = self._dedupe_observation(
                            action_item.action, action_item.action_input or {}, observation
                        )

                        # 为 user显示生成简化版本
                        observation_for_display = self._format_observation_for_display(
                            action_item.action, full_result
                        )

                        # 检查是否需要重试（某些错误可以重试）
                        if observation and isinstance(observation, str):
                            if "error" in observation.lower():
                                retryable_errors = [
                                    "timeout",
                                    "connection",
                                    "temporary",
                                ]
                                if any(
                                    err in observation.lower()
                                    for err in retryable_errors
                                ):
                                    retry_count += 1
                                    if retry_count < max_retries:
                                        print(
                                            f"⚠️  Action failed, retry {retry_count}/{max_retries}..."
                                        )
                                        await asyncio.sleep(1)  # 等待1秒后重试
                                        continue
                        break  # 成功或不可重试的错误，退出重试循环

                    except asyncio.CancelledError:
                        # 任务被取消，重新抛出以便上层处理
                        raise
                    except Exception as e:
                        retry_count += 1
                        if retry_count < max_retries:
                            print(
                                f"⚠️  Action error, retry {retry_count}/{max_retries}: {str(e)}"
                            )
                            await asyncio.sleep(1)
                        else:
                            observation = f"Execution error (retried {max_retries} times): {str(e)}"
                            observation_for_display = observation
                            break

                if observation is None:
                    observation = f"Execution failed: no result (retried {max_retries} times)"
                    observation_for_display = observation

                action_time = asyncio.get_event_loop().time() - action_start

                # Structured status event (P1-lite): lets the desktop client
                # distinguish tool failure/cancel from ordinary output.
                status, error_code = self._classify_tool_status(observation)
                self._emit_tool_status(
                    call_id=action_item.call_id or f"call_{iteration}_{i}",
                    tool=action_item.action,
                    status=status,
                    duration_ms=int(action_time * 1000),
                    error_code=error_code,
                    error_message=observation if error_code else None,
                )

                # 工具结果进入模型历史前先做 spill：完整内容落盘，inline 只保留
                # head/tail。这样后续请求重放的是稳定形式，不会每次追加都付全量。
                full_observation = observation
                call_id = action_item.call_id or f"call_{iteration}_{i}"
                model_observation = self._prepare_observation(
                    action_item.action, full_observation, call_id
                )
                action_item.observation = model_observation
                assert step.actions is not None, "step.actions should not be None"
                step.actions.append(action_item)
                all_observations.append(model_observation)  # model-visible form
                all_observations_for_display.append(
                    observation_for_display or full_observation or ""
                )  # user sees the readable form

                # 实时打印 Observation（供客户端显示）
                display_obs = observation_for_display or full_observation or ""
                self._emit_event({
                    "type": "tool_result",
                    "call_id": call_id,
                    "tool": action_item.action,
                    "status": status,
                    "duration_ms": int(action_time * 1000),
                    "content": display_obs[:8000],
                    "truncated": len(display_obs) > 8000,
                    "full_observation_chars": len(str(full_observation)),
                })
                if display_obs:
                    # 仅在没有 observation_for_display 时才做安全截断
                    # （_format_observation_for_display 已负责显示截断+标记，不重复截断）
                    if not observation_for_display and len(display_obs) > 3000:
                        display_obs = display_obs[:3000] + f"\n... (truncated, {len(observation)} chars total)"
                    print(f"{style('📋 Observation:', fg=BLUE, bold=True)}\n{display_obs}", flush=True)
                    # ─── 源头数据：发送完整原始内容给前端做 markdown 渲染 ───
                    # Rust 层 read_line() 逐行读取会：1) 丢弃空行  2) 拦截 {/[ 开头的 JSON 行
                    # 前端逐行拼接重组的内容可能丢失信息，与 Python 原始数据不一致
                    # 因此必须在 Python 侧发送 seg_content，前端渲染时使用此原始数据而非 Rust 重组数据
                    if not sys.stdout.isatty():
                        _full_obs = (observation or observation_for_display or "")
                        import json as _json
                        print(_json.dumps({"type": "seg_content", "seg": "observation", "content": _full_obs}), flush=True)

                # 🔥 新增：从错误中自动更新待办清单
                if todo_manager:
                    await self._update_todo_from_error(observation, todo_manager, session_id)

                # 死循环检测：记录 fetch_url 结果
                if action_item.action == "fetch_url":
                    url = (action_item.action_input or {}).get("url", "")
                    if url:
                        self._record_fetch_url_result(url, observation)

                # Log tool call
                if self.logger:
                    await self.logger.log_tool_call(
                        tool_name=action_item.action,
                        tool_input=action_item.action_input or {},
                        result=observation,
                        execution_time=action_time,
                        success=not (
                            observation.lower().startswith("error")
                            or "error" in observation.lower()
                        ),
                        metadata=(
                            {"retry_count": retry_count} if retry_count > 0 else None
                        ),
                    )

            # 合并所有观察结果（AgentGet 完整内容）
            observation = "\n".join(
                [f"Action {i + 1}  result: {obs}" for i, obs in enumerate(all_observations)]
            )

            # 合并显示版本（ user看到简化版本）
            observation_for_display = "\n".join(
                [
                    f"Action {i + 1}  result: {obs}"
                    for i, obs in enumerate(all_observations_for_display)
                ]
            )

            # 添加到上下文消息
            if native_tool_calls:
                # ─── 原生 Tool Calling 消息格式 ───
                # assistant 消息包含 tool_calls
                assistant_msg: dict = {"role": "assistant", "content": response_text}
                # kimi-k2 等模型要求 reasoning_content 必须在 assistant 消息中保持一致
                if reasoning_content:
                    assistant_msg["reasoning_content"] = reasoning_content
                if isinstance(response, dict) and response.get("usage"):
                    assistant_msg["usage"] = response["usage"]
                    assistant_msg["model"] = (self.usage_meta or {}).get("model")
                openai_tool_calls = []
                for tc in native_tool_calls:
                    args_str = json.dumps(tc["arguments"], ensure_ascii=False) if isinstance(tc["arguments"], dict) else str(tc["arguments"])
                    openai_tool_calls.append({
                        "id": tc.get("id", f"call_{len(openai_tool_calls)}"),
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": args_str,
                        },
                    })
                assistant_msg["tool_calls"] = openai_tool_calls
                messages.append(assistant_msg)

                # tool 结果消息
                for otc, observation_item in zip(openai_tool_calls, all_observations):
                    messages.append({
                        "role": "tool",
                        "tool_call_id": otc["id"],
                        "content": str(observation_item),
                    })
                repeat_notice = self._repeat_notice(actions)
                if repeat_notice:
                    messages.append({"role": "system", "content": repeat_notice})
                    self._emit_event({"type": "repeat_reminder", "text": repeat_notice})
            else:
                # ─── 文本解析消息格式 ───
                fallback_assistant = {"role": "assistant", "content": response_text}
                if isinstance(response, dict) and response.get("usage"):
                    fallback_assistant["usage"] = response["usage"]
                    fallback_assistant["model"] = (self.usage_meta or {}).get("model")
                messages.append(fallback_assistant)
                messages.append(
                    {
                        "role": "system",
                        "content": f"[System] Tool execution result below. Please continue to the next step (Thought→Action) based on the result. If the task is completed, output the final summary directly.\n\nObservation: {observation}",
                    }
                )
                repeat_notice = self._repeat_notice(actions)
                if repeat_notice:
                    messages.append({"role": "system", "content": repeat_notice})
                    self._emit_event({"type": "repeat_reminder", "text": repeat_notice})

            # 增量持久化：本轮新消息立即保存到会话文件
            # 在上下文压缩和 finalize 检查之前保存，确保取消/压缩都不会丢消息
            if on_new_messages:
                await on_new_messages(messages[msg_count_before:])

            # 上下文一致性检查（在 messages 更新后，确保 assistant token 统计正确）

            await self._validate_context_consistency(
                all_observations, all_observations_for_display, messages
            )

            # Log iteration（使 with 完整observation）
            if self.logger:
                await self.logger.log_iteration(
                    iteration=iteration + 1,
                    thought=thought,
                    action=", ".join([a.action for a in actions]) if actions else None,
                    action_input={"multiple_actions": True, "count": len(actions)},
                    observation=observation,  # 日志记录完整内容
                    execution_time=asyncio.get_event_loop().time() - iteration_start,
                )

            # Retrieval checkpoint advancement happens at the next model call,
            # inside _build_model_view(). No summary is generated and no stored
            # message is modified or deleted here.

        total_time = asyncio.get_event_loop().time() - start_time
        if self.logger:
            await self.logger.finish_task(
                final_status="max_iterations_reached",
                total_iterations=self.max_iterations,
                total_time=total_time,
                summary={
                    "last_thought": self.steps[-1].thought if self.steps else None
                },
            )

        print("\n⚠️  Maximum iterations reached, task may not be complete")
        print(f"💡 Tip: continue the session to finish remaining work")

        self.last_messages = messages
        self._emit_event({
            "type": "task_end",
            "status": "max_iterations_reached",
            "session_id": session_id,
            "iterations": self.max_iterations,
            "usage": self._task_usage,
        })
        return {
            "status": "max_iterations_reached",
            "iterations": self.max_iterations,
            "steps": self.steps,
            "total_time": total_time,
            "message": "Maximum iterations reached, suggest continuing the session to complete the task",
        }

    def _retrieval_config(self) -> tuple:
        cfg = self.context_config
        if not cfg:
            return 100000, 20000, 2, 4
        trigger = int(getattr(cfg, "retrieval_trigger_tokens", 100000) or 100000)
        max_context = int(getattr(cfg, "max_context_length", trigger) or trigger)
        trigger = max(1000, min(trigger, max_context))
        keep = int(getattr(cfg, "retrieval_keep_tokens", 20000) or 20000)
        recent = int(getattr(cfg, "retrieval_keep_recent_user_messages", 2) or 2)
        rounds = int(getattr(cfg, "retrieval_keep_min_rounds", 4) or 4)
        return trigger, keep, recent, rounds

    def _latest_real_user_index(self, messages: List[Dict]) -> int:
        for index in range(len(messages) - 1, -1, -1):
            if is_real_user_message(messages[index]):
                return index
        return -1

    def _pending_todo_lines(self, session_id: Optional[str], limit: int = 10) -> List[str]:
        manager = self.todo_manager
        if not manager:
            return []
        try:
            resolver = getattr(manager, "_resolve_todo_file", None)
            path = resolver(session_id) if resolver else getattr(manager, "current_todo_file", None)
            if not path or not Path(path).exists():
                return []
            result = []
            for line in Path(path).read_text(encoding="utf-8", errors="ignore").splitlines():
                stripped = line.strip()
                if stripped.startswith("- [ ]"):
                    result.append(stripped[5:].strip()[:120])
                    if len(result) >= limit:
                        break
            return result
        except Exception:
            return []

    def _changed_files(self, limit: int = 15) -> List[str]:
        if not self.project_path:
            return []
        try:
            import subprocess

            proc = subprocess.run(
                ["git", "status", "--short"],
                cwd=str(self.project_path),
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode != 0:
                return []
            return [line.strip() for line in proc.stdout.splitlines() if line.strip()][:limit]
        except Exception:
            return []

    def _last_error(self, messages: List[Dict]) -> str:
        markers = ("error", "failed", "traceback", "exception", "❌")
        for message in reversed(messages):
            if message.get("role") not in ("tool", "assistant"):
                continue
            text = message.get("content") or ""
            if not isinstance(text, str):
                text = str(text)
            lowered = text.lower()
            if any(marker in lowered for marker in markers):
                return text.replace("\n", " ").strip()[:300]
        return ""

    async def _build_checkpoint_stub(
        self,
        messages: List[Dict],
        cutoff: int,
        latest_user_index: int,
        session_id: Optional[str],
    ) -> str:
        lines = ["<conversation-checkpoint>"]
        if cutoff > 0:
            lines.append(f"Older messages omitted: messages 1-{max(0, cutoff - 1)}.")
        lines.append(
            "Full history is persisted. Use search_history / read_history to retrieve "
            "older context. Never cat the session JSON."
        )
        if session_id:
            lines.append(f"Session: {session_id}")

        pending = self._pending_todo_lines(session_id)
        if pending:
            lines.append("Unfinished todos:")
            lines.extend(f"- {item}" for item in pending)

        changed = self._changed_files()
        if changed:
            lines.append("Changed files:")
            lines.extend(f"- {item}" for item in changed)

        error = self._last_error(messages[:cutoff])
        if error:
            lines.append(f"Last error: {error}")

        earlier_users = []
        for index, message in enumerate(messages[:cutoff]):
            if not is_real_user_message(message):
                continue
            if latest_user_index >= 0 and index == latest_user_index:
                continue
            raw = message.get("content") or ""
            if not isinstance(raw, str):
                raw = str(raw)
            text = raw.replace("\n", " ")
            earlier_users.append(f"- [{index}] {text.strip()[:80]}")
        if earlier_users:
            lines.append("Earlier user messages:")
            lines.extend(earlier_users[-10:])

        lines.append("</conversation-checkpoint>")
        stub = "\n".join(lines)
        if len(stub) > 6000:
            stub = stub[:6000] + "\n[truncated]"
        return stub

    def _render_view(
        self,
        messages: List[Dict],
        cutoff: int,
        latest_user: int,
        stub: str,
    ) -> List[Dict]:
        return (
            render_retrieval_view(messages, cutoff, latest_user, stub)
            if cutoff > 0
            else list(messages)
        )

    def _pruned_view(self, view: List[Dict], messages: List[Dict]) -> List[Dict]:
        """Apply persisted prune replacements to a rendered view without mutating messages."""
        items = (self._prune_state or {}).get("items") if isinstance(self._prune_state, dict) else None
        if not items:
            return view
        index_by_id = {id(message): index for index, message in enumerate(messages)}
        result = []
        for message in view:
            index = index_by_id.get(id(message))
            entry = items.get(str(index)) if index is not None else None
            if entry and entry.get("content") is not None:
                result.append({**message, "content": entry["content"]})
            else:
                result.append(message)
        return result

    def _view_tokens(self, messages: List[Dict], view: List[Dict], cutoff: int, checkpoint: Optional[Dict]) -> int:
        """Use a provider anchor plus a heuristic delta when it is still valid."""
        checkpoint = checkpoint or {}
        if not self._last_prefix:
            from aacode.utils.token_usage import fingerprint as _fp
            self._last_prefix = {
                "system_hash": _fp(self._system_prompt_for_hash or ""),
                "tools_hash": self._tools_hash,
            }
        anchor = checkpoint.get("anchor") if isinstance(checkpoint.get("anchor"), dict) else None
        prune_generation = int((self._prune_state or {}).get("generation", 0)) if isinstance(self._prune_state, dict) else 0
        if anchor:
            try:
                same_view = int(anchor.get("cutoff_index", -1)) == int(cutoff)
                same_prune = int(anchor.get("prune_generation", 0)) == prune_generation
                same_prefix = (
                    anchor.get("system_hash") == self._last_prefix.get("system_hash")
                    and anchor.get("tools_hash") == self._tools_hash
                )
                same_model = not anchor.get("model") or anchor.get("model") == self._route().model
                count = int(anchor.get("message_count", -1))
                if same_view and same_prune and same_prefix and same_model and 0 <= count <= len(messages):
                    delta = messages[count:]
                    return int(anchor.get("prompt_total", 0)) + self._estimate_input_tokens(delta)
            except Exception:
                pass
        return self._estimate_input_tokens(view)

    def _summary_prefix(
        self,
        view: List[Dict],
        messages: List[Dict],
        new_cutoff: int,
    ) -> Tuple[List[Dict], int]:
        """Return the exact previous-view prefix through the new cutoff."""
        target = messages[new_cutoff] if new_cutoff < len(messages) else None
        if target is None:
            return list(view), len(view)
        for index, item in enumerate(view):
            if item is target:
                return list(view[:index]), index
        # The cutoff may point at a message hidden by the previous view; fall
        # back to the original history prefix (one cold summary at worst).
        return list(messages[:new_cutoff]), new_cutoff

    def _trim_summary_prefix(self, prefix: List[Dict], policy: ContextPolicy) -> List[Dict]:
        max_tokens = max(1, policy.context_window - policy.summary_max_tokens - policy.headroom_tokens)
        if self._estimate_input_tokens(prefix) <= max_tokens:
            return prefix
        if not prefix:
            return prefix
        system = prefix[0]
        tail = list(prefix[1:])
        while tail and self._estimate_input_tokens([system] + tail) > max_tokens:
            tail.pop(0)
        return [system] + tail

    async def _summarize(
        self,
        prefix: List[Dict],
        policy: ContextPolicy,
        session_id: Optional[str],
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        if policy.summary_mode == SUMMARY_MODE_OFF:
            return None, None
        prefix = self._trim_summary_prefix(prefix, policy)
        messages = build_summary_messages(prefix, SUMMARY_INSTRUCTION)
        async def _attempt(msgs: List[Dict]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
            try:
                response = await self._call_model(msgs, purpose="summary")
            except ContextOverflowError:
                raise
            except Exception as exc:
                print(style(f"⚠️  Summary call failed: {exc}", fg=BLUE))
                return None, None
            text = response.get("text", "") if isinstance(response, dict) else str(response or "")
            usage = response.get("usage") if isinstance(response, dict) else None
            return text, usage

        text, usage = await _attempt(messages)
        if text and not validate_summary(text):
            nudge = {
                "role": "user",
                "content": (
                    "Your previous answer did not contain every required Markdown section. "
                    "Repeat the checkpoint using the exact section headings, keeping every section "
                    "and writing (none) for empty ones."
                ),
            }
            text, usage = await _attempt(messages + [nudge])
        if not text or not validate_summary(text):
            return None, usage
        if usage:
            usage = dict(usage)
            usage["source"] = "compaction"
            merge_usage(self._task_usage, usage)
            self._record_compaction_usage(usage, session_id)
        return text.strip(), usage

    async def _prune_retained(
        self,
        messages: List[Dict],
        cutoff: int,
        policy: ContextPolicy,
        previous: Optional[Dict[str, Any]],
        session_id: Optional[str],
    ) -> Dict[str, Any]:
        previous = previous if isinstance(previous, dict) else {}
        if not policy.prune_enabled:
            return previous
        # Drop replacements that are now outside the retained view; the full
        # original content remains in the session log and spill files.
        items = {
            key: value for key, value in (previous.get("items") or {}).items()
            if str(key).isdigit() and int(key) >= cutoff
        }
        indices = select_prunable_indices(
            messages,
            cutoff,
            policy.prune_min_rounds,
            policy.prune_threshold_chars,
            items,
        )
        generation = int(previous.get("generation", 0))
        for index in indices:
            message = messages[index]
            content = message.get("content", "")
            pruned = prune_text_middle(
                content,
                threshold_chars=policy.prune_threshold_chars,
                head_chars=policy.prune_head_chars,
                tail_chars=policy.prune_tail_chars,
            )
            if not pruned:
                continue
            new_text, before, after = pruned
            call_id = message.get("tool_call_id") or f"idx{index}"
            path = spill_preview(
                content,
                self.project_path,
                session_id or self.session_id,
                call_id,
                label="tool",
                head_chars=policy.prune_head_chars,
                tail_chars=policy.prune_tail_chars,
            )[1] if self.project_path else None
            display_path = None
            if path is not None:
                try:
                    display_path = str(path.relative_to(Path(self.project_path)))
                except Exception:
                    display_path = str(path)
            marker = (
                f"\n\n[... middle pruned: {before - after} chars; "
                f"full output: {display_path or 'unavailable'} "
                f"(use rg/sed/head/tail) ...]\n\n"
            )
            head = content[:policy.prune_head_chars]
            tail_text = content[-policy.prune_tail_chars:] if policy.prune_tail_chars else ""
            replacement = head + marker + tail_text
            items[str(index)] = {
                "content": replacement,
                "chars_before": before,
                "chars_after": len(replacement),
                "call_id": call_id,
                "spill_path": display_path,
            }
            generation += 1
        return {"generation": generation, "items": items}

    async def _build_model_view(
        self,
        messages: List[Dict],
        session_id: Optional[str],
        force: bool = False,
        aggressive: bool = False,
    ) -> tuple:
        """Return the model view, advancing a frozen cutoff only when needed.

        The cutoff is frozen while the view fits the policy threshold, which is
        what keeps provider prefix caches warm. Tool-result pruning and the
        optional summary are batched with a cutoff advance so the view changes
        once, not on every step.
        """
        policy = self._policy or resolve_context_policy(self.context_config, self._route())
        checkpoint = self.context_checkpoint if isinstance(self.context_checkpoint, dict) else None
        checkpoint = checkpoint or {}
        cutoff = int(checkpoint.get("cutoff_index") or 0)
        cutoff = max(0, min(cutoff, len(messages)))
        latest_user = self._latest_real_user_index(messages)
        stub = checkpoint.get("stub", "") if checkpoint else ""
        self._prune_state = checkpoint.get("prune") if isinstance(checkpoint.get("prune"), dict) else {}
        self._last_summary = checkpoint.get("summary") if isinstance(checkpoint.get("summary"), str) else None

        if cutoff > 0 and not stub:
            stub = await self._build_checkpoint_stub(messages, cutoff, latest_user, session_id)
            checkpoint = {
                **checkpoint,
                "cutoff_index": cutoff,
                "omitted_messages": cutoff,
                "keep_tokens": policy.retain_tokens,
                "stub": stub,
                "session_id": session_id,
            }
            self.context_checkpoint = checkpoint
            if self.on_checkpoint:
                await self.on_checkpoint(checkpoint)

        view = self._pruned_view(
            self._render_view(messages, cutoff, latest_user, stub),
            messages,
        )
        tokens = self._view_tokens(messages, view, cutoff, checkpoint)
        self._last_context_tokens = tokens
        hard_ceiling = policy.context_window - policy.max_output_tokens - policy.headroom_tokens

        def _assert_switch_fits(measured: int) -> None:
            if self._model_switch_check and hard_ceiling > 0 and measured > hard_ceiling:
                raise ModelSwitchError(
                    "MODEL_SWITCH_COMPACTION_FAILED: history does not fit the destination model "
                    f"({measured} > {hard_ceiling}); choose a larger model or run /compact first."
                )

        if not force and tokens <= policy.threshold_tokens:
            _assert_switch_fits(tokens)
            return view, cutoff > 0 or bool(self._prune_state.get("items")), tokens

        # Move the cutoff forward. The retention policy keeps the newest
        # verbatim tail; the cutoff is monotonically non-decreasing.
        # Overflow recovery drops the retained-tail budget so it can make
        # real progress; normal pressure keeps the configured verbatim tail.
        keep_target = 0 if aggressive else policy.retain_tokens
        new_cutoff, new_latest_user = compute_retrieval_cutoff(
            self.encoding,
            messages,
            current_cutoff=cutoff,
            keep_tokens=keep_target,
            keep_recent_user_messages=max(1, int(getattr(self.context_config, "retrieval_keep_recent_user_messages", 2) or 2)),
            keep_min_rounds=max(2, int(getattr(self.context_config, "retrieval_keep_min_rounds", 4) or 4)),
        )
        if force and new_cutoff <= cutoff:
            # Overflow recovery must make progress even if the estimator did
            # not cross the retention boundary. Drop the oldest remaining round.
            starts = [i for i, m in enumerate(messages) if i == 0 or m.get("role") != "tool"]
            candidates = [s for s in starts if s > cutoff]
            if candidates:
                new_cutoff = candidates[0]
        if new_cutoff <= cutoff:
            if tokens > policy.threshold_tokens:
                print(style(
                    f"⚠️  Context is above the trigger ({tokens} > {policy.threshold_tokens}) "
                    "but no safe cutoff can reduce it further",
                    fg=BLUE,
                ))
            return view, cutoff > 0 or bool(self._prune_state.get("items")), tokens

        prefix, prefix_end = self._summary_prefix(view, messages, new_cutoff)
        shadowed = prefix[1:] if prefix else []
        shadow_tokens = self._estimate_input_tokens(shadowed)

        summary_text = self._last_summary
        summary_usage = checkpoint.get("summary_usage") if isinstance(checkpoint, dict) else None
        should_summarize = (
            policy.summary_mode == SUMMARY_MODE_ALWAYS
            or (policy.summary_mode == SUMMARY_MODE_ADAPTIVE and shadow_tokens >= policy.summary_min_shadow_tokens)
        )
        if should_summarize and len(prefix) > 1:
            new_summary, new_usage = await self._summarize(prefix, policy, session_id)
            if new_summary:
                summary_text = new_summary
                summary_usage = new_usage
            # If the new summary call failed, keep the prior checkpoint summary
            # instead of dropping it from the model view.

        continue_base = await self._build_checkpoint_stub(
            messages, new_cutoff, new_latest_user, session_id
        )
        if summary_text:
            new_stub = frame_summary(summary_text) + "\n\n" + continue_base
        else:
            new_stub = continue_base

        prune = await self._prune_retained(
            messages, new_cutoff, policy, self._prune_state, session_id
        )
        prune_generation = int(prune.get("generation", 0)) if isinstance(prune, dict) else 0
        checkpoint = {
            "version": 2,
            "cutoff_index": new_cutoff,
            "omitted_messages": new_cutoff,
            "keep_tokens": policy.retain_tokens,
            "trigger_tokens": policy.threshold_tokens,
            "stub": new_stub,
            "summary": summary_text,
            "summary_usage": summary_usage,
            "summary_tokens": self._estimate_input_tokens([{"role": "user", "content": new_stub}]),
            "prune": prune,
            "anchor": None,
            "session_id": session_id,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        self.context_checkpoint = checkpoint
        self._prune_state = prune
        if self.on_checkpoint:
            await self.on_checkpoint(checkpoint)

        view = self._pruned_view(
            self._render_view(messages, new_cutoff, new_latest_user, new_stub),
            messages,
        )
        tokens = self._estimate_input_tokens(view)
        self._last_context_tokens = tokens
        _assert_switch_fits(tokens)
        self._last_was_compacted = True
        if self.logger:
            await self.logger.log_context_update(
                update_type="retrieval_checkpoint",
                content=(
                    f"Omitted messages 1-{new_cutoff}; "
                    f"model view tokens {tokens}; summary={bool(summary_text)}; "
                    f"pruned={len((prune or {}).get('items', {}))}"
                ),
            )
        print(
            style(
                f"📦 Context cutoff: omitted {new_cutoff} messages, "
                f"keeping ~{tokens} tokens"
                + (" + summary" if summary_text else "")
                + (f" + {len((prune or {}).get('items', {}))} pruned tool results" if prune.get("items") else ""),
                fg=BLUE,
            )
        )
        self._emit_event({
            "type": "compaction",
            "session_id": session_id,
            "cutoff_index": new_cutoff,
            "tokens": tokens,
            "summary": bool(summary_text),
            "pruned": len((prune or {}).get("items", {})),
            "summary_usage": summary_usage,
        })
        return view, True, tokens

    def _dedupe_observation(self, action: str, arguments: Dict[str, Any], observation: Any) -> Any:
        """Collapse an identical repeated read-only result to a short reference.

        The tool still executes, so a changed file/output is returned normally.
        Only an identical result from the same tool+arguments within the recent
        window becomes a one-line reference, saving the full output tokens.
        """
        policy = self._policy or resolve_context_policy(self.context_config, self._route())
        if not policy.read_cache_enabled or not isinstance(observation, str):
            return observation
        if action == "run_shell":
            command = str(arguments.get("command") or "")
            if not re.match(r"^\s*(cat|head|tail|sed\s+-n|ls|find|grep|rg|git\s+(status|diff|log|show)|pwd|wc|stat|du|tree|which|echo)\b", command):
                return observation
        elif action not in {
            "search_web", "fetch_url", "fetch_rendered", "search_history",
            "read_history", "get_todo_summary", "get_mcp_status", "browser_tools",
            "browser_call", "ax_act", "list_mcp_tools",
        }:
            return observation
        key = tool_repeat_key(action, arguments)
        previous = self._read_cache.get(key)
        if previous is not None and previous == observation:
            return (
                f"[Same result as an earlier identical {action} call; "
                f"{len(observation)} chars omitted. Reuse the earlier result.]"
            )
        self._read_cache[key] = observation
        if key not in self._read_cache_order:
            self._read_cache_order.append(key)
        # Bound the cache; the point is recent-call deduplication, not a store.
        while len(self._read_cache_order) > 32:
            old = self._read_cache_order.pop(0)
            self._read_cache.pop(old, None)
        return observation

    def _prepare_observation(self, action: str, observation: Any, call_id: str) -> str:
        """Spill oversized tool output before it enters model-visible history."""
        text = observation if isinstance(observation, str) else str(observation)
        policy = self._policy or resolve_context_policy(self.context_config, self._route())
        if not text or policy.inline_tool_tokens <= 0:
            return text
        # run_shell already archives its own full output and appends a stable
        # marker; do not wrap it twice.
        if "[Output truncated; full output saved to" in text:
            return text
        if not should_inline_spill(text, policy.inline_tool_tokens, self.encoding):
            return text
        try:
            preview, path = spill_preview(
                text,
                self.project_path,
                self.session_id,
                call_id,
                label=action,
                head_chars=policy.inline_head_chars,
                tail_chars=policy.inline_tail_chars,
            )
            if path is not None:
                self._emit_event({
                    "type": "tool_spill",
                    "tool": action,
                    "call_id": call_id,
                    "path": str(path),
                    "original_chars": len(text),
                })
            return preview
        except Exception:
            return text

    def _repeat_notice(self, actions: List[ActionItem]) -> Optional[str]:
        """Return a reminder when the same tool+arguments repeats consecutively."""
        policy = self._policy or resolve_context_policy(self.context_config, self._route())
        if not policy.repeat_tool_enabled or not actions:
            return None
        reminder = None
        for action in actions:
            key = tool_repeat_key(action.action, action.action_input or {})
            chain = self._repeat_chain
            count = chain["count"] + 1 if chain and chain.get("key") == key else 1
            self._repeat_chain = {"key": key, "count": count}
            if count not in policy.repeat_tool_thresholds:
                continue
            if count == policy.repeat_tool_thresholds[0]:
                reminder = (
                    "You are repeating the exact same tool call with identical arguments. "
                    "Carefully analyze the previous result before calling again: if the task is "
                    "not complete, try a different approach or different arguments instead of "
                    "repeating the call."
                )
            else:
                preview = json.dumps(action.action_input or {}, ensure_ascii=False)
                if len(preview) > 500:
                    preview = preview[:500] + "…"
                reminder = (
                    "Repeated tool call detected:\n"
                    f"- tool: {action.action}\n"
                    f"- consecutive_calls: {count}\n"
                    f"- arguments: {preview}\n"
                    "The repeated calls are not making progress. Do not call this tool with "
                    "these exact arguments again. Inspect the latest result and choose a "
                    "different action, different arguments, or finish the task if enough "
                    "evidence has been gathered."
                )
        return reminder

    async def compact_now(self, messages: List[Dict], session_id: Optional[str] = None) -> Dict[str, Any]:
        """Compact an idle session even below the automatic pressure threshold.

        This is the manual /compact operation. It uses the normal retention
        budget (not the aggressive overflow policy), persists the checkpoint,
        and never sends the compacted view to the model.
        """
        if not isinstance(self.context_checkpoint, dict):
            self.context_checkpoint = {
                "version": 2,
                "cutoff_index": 0,
                "omitted_messages": 0,
                "anchor": None,
            }
        self._policy = resolve_context_policy(self.context_config, self._route())
        before = int(self.context_checkpoint.get("cutoff_index") or 0)
        view, changed, tokens = await self._build_model_view(
            messages, session_id, force=True, aggressive=False
        )
        after = int(self.context_checkpoint.get("cutoff_index") or 0)
        return {
            "status": "compacted" if changed and after > before else "noop",
            "cutoff_before": before,
            "cutoff_after": after,
            "tokens": tokens,
            "summary": bool(self.context_checkpoint.get("summary")),
            "pruned": len((self.context_checkpoint.get("prune") or {}).get("items", {})),
        }

    def _classify_tool_status(self, observation: Any) -> tuple:
        """Return (status, error_code) for a tool result."""
        # run_shell (and similar tools) return structured dicts. ``success``
        # means the tool itself ran; the command's returncode/stderr decide
        # whether the command failed. Treat timeouts and nonzero exits with
        # stderr as errors, while allowing common benign exit 1 (e.g. grep
        # with no match) to remain visible output rather than a failure.
        if isinstance(observation, dict):
            if observation.get("timeout"):
                return "error", "timeout"
            dict_error = str(observation.get("error") or "")
            if dict_error or observation.get("allowed") is False:
                error_text = dict_error.lower()
                if "safety guard" in error_text or "dangerous operation" in error_text:
                    return "error", "safety_guard"
                if "timeout" in error_text or "timed out" in error_text:
                    return "error", "timeout"
                if "not found" in error_text:
                    return "error", "not_found"
                return "error", "tool_error"
            returncode = observation.get("returncode")
            if returncode not in (0, None):
                stderr = str(observation.get("stderr") or "").strip()
                if stderr or returncode not in (1,):
                    if "not found" in stderr.lower():
                        return "error", "not_found"
                    return "error", "exit_code"
        text = observation if isinstance(observation, str) else str(observation)
        lowered = text.lower()
        error_prefixes = (
            "❌",
            "error:",
            "execution error",
            "execution failed",
            "command rejected",
            "tool execution",
        )
        is_error = text.startswith(error_prefixes) or "traceback" in lowered
        if not is_error:
            return "success", None

        if "safety guard" in lowered or "dangerous operation" in lowered or "user cancelled" in lowered:
            return "error", "safety_guard"
        if "timeout" in lowered or "timed out" in lowered:
            return "error", "timeout"
        if "parameter validation" in lowered or "parameter parsing" in lowered or "missing required" in lowered:
            return "error", "validation"
        if "not found" in lowered:
            return "error", "not_found"
        if "cancelled" in lowered or "canceled" in lowered:
            return "error", "cancelled"
        return "error", "tool_error"

    def _emit_tool_status(
        self,
        call_id: str,
        tool: str,
        status: str,
        duration_ms: int,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> None:
        """Emit a structured tool event for the desktop client.

        This complements the existing text protocol without replacing it.
        """
        if sys.stdout.isatty():
            return
        payload: Dict[str, Any] = {
            "type": "tool_status",
            "call_id": call_id,
            "tool": tool,
            "status": status,
            "duration_ms": duration_ms,
        }
        if error_code:
            payload["error_code"] = error_code
        if error_message:
            payload["error_message"] = str(error_message)[:500]
        print(json.dumps(payload, ensure_ascii=False), flush=True)

    def _record_compaction_usage(self, usage: Dict[str, Any], session_id: Optional[str]) -> None:
        """Persist the auxiliary summary call separately from the main turn."""
        tracker = self._usage_tracker
        if tracker is None:
            return
        usage = ensure_canonical_usage(usage, self._route().provider or "unknown") or usage
        event = {
            "source": "compaction",
            "session_id": session_id or self.session_id,
            "run_id": None,
            "iteration": None,
            "provider": self._route().provider,
            "model": self._route().model,
            "stream": True,
            "status": "ok",
            "usage_source": usage.get("usage_source", "provider"),
            "cache_hit_rate": cache_hit_rate(usage),
        }
        event.update(usage)
        tracker.record(event)

    def _record_usage(
        self,
        response: Any,
        run_id: str,
        iteration: int,
        session_id: Optional[str],
        context_tokens: int,
        messages_count: int,
        compacted: bool,
    ) -> None:
        """Persist provider-reported usage, update the anchor, and emit telemetry."""
        usage = ensure_canonical_usage(
            response.get("usage") if isinstance(response, dict) else None,
            self._route().provider or "unknown",
        )
        meta = self.usage_meta or {}
        request_messages = getattr(self, "_last_request_messages", []) or []
        diagnostics = prefix_diagnostics(
            request_messages,
            system_prompt=self._system_prompt_for_hash,
            tools=None,
            previous=self._prefix_previous,
        )
        diagnostics["tools_hash"] = self._tools_hash
        self._last_prefix = diagnostics
        previous_rate = None
        if isinstance(self._prefix_previous, dict):
            previous_rate = self._prefix_previous.get("cache_hit_rate")
        rate = cache_hit_rate(usage) if usage else None
        self._prefix_previous = {
            **prefix_state(request_messages, diagnostics),
            "cache_hit_rate": rate,
        }

        event: Dict[str, Any] = {
            "source": meta.get("source", "main"),
            "session_id": session_id or self.session_id,
            "run_id": run_id,
            "iteration": iteration,
            "provider": meta.get("provider"),
            "gateway": meta.get("gateway"),
            "model": meta.get("model"),
            "stream": True,
            "status": "ok",
            "usage_source": "provider" if usage else "missing",
            "estimated_input_tokens": context_tokens,
            "context_tokens_estimate": context_tokens,
            "messages_count": messages_count,
            "compacted": bool(compacted),
            "system_hash": diagnostics.get("system_hash"),
            "tools_hash": diagnostics.get("tools_hash"),
            "history_hash": diagnostics.get("history_hash"),
            "first_diff": diagnostics.get("first_diff"),
        }

        if usage:
            event.update(usage)
            event["cache_hit_rate"] = rate
            merge_usage(self._task_usage, usage)
            self._task_input_tokens += int(usage.get("prompt_total") or 0)
            self._task_output_tokens += int(usage.get("output") or 0)
            # Anchor only provider-reported usage; an estimate is not a billing fact.
            if isinstance(self.context_checkpoint, dict):
                prompt_total = int(usage.get("prompt_total") or context_tokens)
                self.context_checkpoint["anchor"] = {
                    "cutoff_index": int(self.context_checkpoint.get("cutoff_index", 0)),
                    "prune_generation": int((self._prune_state or {}).get("generation", 0)) if isinstance(self._prune_state, dict) else 0,
                    "message_count": len(self._full_messages_for_anchor),
                    "prompt_total": prompt_total,
                    "model": self._route().model,
                    "system_hash": diagnostics.get("system_hash"),
                    "tools_hash": self._tools_hash,
                    "usage": usage,
                }
            self._last_usage = usage
        else:
            # Without provider usage, still count the anchored estimate toward
            # the task budget; the UI labels it as estimated.
            self._task_input_tokens += int(context_tokens or 0)

        policy = self._policy or resolve_context_policy(self.context_config, self._route())
        budget_exceeded = (
            (policy.task_input_token_budget and self._task_input_tokens > policy.task_input_token_budget)
            or (policy.task_output_token_budget and self._task_output_tokens > policy.task_output_token_budget)
        )
        if budget_exceeded:
            self._budget_exceeded = True
            event["budget_exceeded"] = True

        pricing = self._route().pricing or {}
        cost = usage_cost(usage, pricing) if usage else None
        event["cost"] = cost
        event["currency"] = pricing.get("currency", "") if isinstance(pricing, dict) else ""
        event["context_window"] = policy.context_window
        event["context_trigger_tokens"] = policy.context_window
        event["context_retain_tokens"] = policy.retain_tokens
        event["context_percent"] = (
            int(round(context_tokens / policy.context_window * 100)) if policy.context_window else None
        )

        tracker = self._usage_tracker
        if tracker is not None:
            tracker.record(event)

        # Anomaly hints: a fresh task with a cold prefix or a sudden hit-rate
        # drop almost always means the prompt prefix changed.
        if usage and rate is not None:
            if previous_rate is None and rate < 0.30 and context_tokens > 2000:
                print(style(
                    f"⚠️  Cache hit {rate:.1%} on the first call of this task; "
                    f"prefix may have changed (system={diagnostics.get('system_hash')}, first_diff={diagnostics.get('first_diff')})",
                    fg=BLUE,
                ), flush=True)
            elif previous_rate is not None and previous_rate - rate > 0.40:
                print(style(
                    f"⚠️  Cache hit dropped {previous_rate:.0%} → {rate:.0%}; "
                    f"first_diff={diagnostics.get('first_diff')}",
                    fg=BLUE,
                ), flush=True)

        if usage:
            self._emit_event({
                "type": "usage",
                "session_id": session_id or self.session_id,
                "iteration": iteration,
                "usage": usage,
                "context_tokens": context_tokens,
                "context_window": policy.context_window,
                "context_percent": event.get("context_percent"),
                "cache_hit_rate": rate,
                "cost": cost,
                "currency": event.get("currency", ""),
                "total": self._task_usage,
                "budget_exceeded": self._budget_exceeded,
            })

        if _is_tty_for_events() and usage and os.getenv("AACODE_USAGE_QUIET", "0") != "1":
            print(
                style(
                    f"📊 iter {iteration}: ctx {format_tokens(context_tokens)} "
                    f"({event.get('context_percent')}%) | cache {rate:.1%} | "
                    f"in {format_tokens(usage.get('prompt_total', 0))} "
                    f"(uncached {format_tokens(usage.get('uncached_input', 0))}) | "
                    f"out {format_tokens(usage.get('output', 0))} | "
                    f"cost {format_cost(cost)}",
                    fg=BLUE,
                ),
                flush=True,
            )

    def _parse_response(self, response: str) -> tuple:
        """解析模型响应（支持多个action）- 增强健壮性版本"""
        # 阶段1: 尝试解析JSON格式（支持多个action）
        json_patterns = [
            r"```json\s*\n(.*?)\n```",  # 标准json代码块
            r"```JSON\s*\n(.*?)\n```",  # 大写JSON
            r"```\s*\n(\{.*?\})\s*\n```",  # 普通代码块包裹的JSON
            r'(\{[\s\S]*?"thought"[\s\S]*?\})',  # 直接的JSON对象（包含thought字段）
            r"```json\s*\n(.*?)(?:\n```|$)",  # 不严格的结束标记
        ]

        for pattern in json_patterns:
            json_match = re.search(pattern, response, re.DOTALL)
            if json_match:
                json_str = None
                try:
                    json_str = json_match.group(1).strip()
                    # 清理可能的markdown残留
                    json_str = (
                        json_str.replace("```json", "")
                        .replace("```JSON", "")
                        .replace("```", "")
                        .strip()
                    )

                    # 尝试修复常见的JSON格式问题
                    json_str = self._fix_json_format(json_str)

                    data = json.loads(json_str)
                    thought = (
                        data.get("thought")
                        or data.get("thinking")
                        or data.get("reasoning")
                        or ""
                    )

                    # 支持单个action或多个action
                    actions_data = data.get("actions", [])
                    if not actions_data and "action" in data:
                        # 单个action的兼容格式
                        actions_data = [
                            {
                                "action": data.get("action"),
                                "action_input": data.get("action_input", {}),
                            }
                        ]

                    actions = []
                    for action_data in actions_data:
                        if isinstance(action_data, dict) and "action" in action_data:
                            action_name = action_data["action"]
                            action_input = (
                                action_data.get("action_input")
                                or action_data.get("input")
                                or {}
                            )

                            # 验证action_input是字典
                            if not isinstance(action_input, dict):
                                action_input = {"value": action_input}

                            actions.append(
                                ActionItem(
                                    action=action_name, action_input=action_input
                                )
                            )

                    if thought and actions:
                        return thought, actions
                except json.JSONDecodeError as e:
                    # 记录JSON解析错误，但继续尝试其他格式
                    print(f"⚠️  JSON parse failed (pattern {pattern[:20]}...): {str(e)}")
                    if json_str:
                        print(f"⚠️  Attempted JSON: {json_str[:100]}...")
                    else:
                        print(f"⚠️  Attempted JSON: [unable to extract JSON string]")
                    continue
                except Exception as e:
                    print(f"⚠️  JSON processing exception: {str(e)}")
                    continue

        # 阶段2: 解析文本格式（支持多个action）
        thought_match = re.search(
            r"Thought[:\s]*(.*?)(?=Action|$)", response, re.DOTALL | re.IGNORECASE
        )
        thought = thought_match.group(1).strip() if thought_match else response[:200]

        actions = []

        # 改进的解析逻辑：精确匹配Action和Action Input对
        lines = response.split("\n")
        i = 0

        while i < len(lines):
            line = lines[i].strip()

            # 匹配Action lines（支持编号，但Action名称不能是"Input"）
            action_match = re.match(
                r"Action\s*(\d+)?[:\s]+(?!Input)(.+)", line, re.IGNORECASE
            )

            if action_match:
                action_num = action_match.group(1)  # 可能是None
                action_name = action_match.group(2).strip()

                # 跳过空的action名称或只有冒号
                if (
                    not action_name
                    or action_name == ":"
                    or action_name.lower() == "input"
                ):
                    i += 1
                    continue

                # 清理action名称（移除可能的引号和空格）
                action_name = action_name.strip("`\"' ")

                # 查找对应的Action Input（最多向下查找10 lines）
                action_input = {}
                found_input = False

                for j in range(i + 1, min(i + 11, len(lines))):
                    input_line = lines[j].strip()

                    # 如果遇到下一个Action，停止查找
                    if re.match(
                        r"Action\s*(\d+)?[:\s]+(?!Input)", input_line, re.IGNORECASE
                    ):
                        break

                    # 匹配 Action Input / Input  lines
                    input_match = re.match(
                        r"(?:Action\s*)?Input\s*(\d+)?[:\s]+(.+)", input_line, re.IGNORECASE
                    )

                    if input_match:
                        input_num = input_match.group(1)
                        input_text = input_match.group(2).strip()

                        # 检查编号是否匹配（如果都有编号）
                        if action_num and input_num and action_num != input_num:
                            continue

                        # 解析输入
                        if input_text.startswith("{"):
                            try:
                                # 清理可能的markdown残留
                                clean_input = (
                                    input_text.replace("```json", "")
                                    .replace("```", "")
                                    .strip()
                                )
                                # 尝试修复JSON格式
                                clean_input = self._fix_json_format(clean_input)
                                action_input = json.loads(clean_input)
                                found_input = True
                                break
                            except json.JSONDecodeError:
                                # 单 linesJSON parse failed，尝试收集后续 lines拼接完整JSON
                                collected_lines: list[str] = [input_text]
                                for k in range(j + 1, min(j + 20, len(lines))):
                                    # 遇到下一个Action标记则停止收集
                                    if re.match(
                                        r"\s*(?:Thought|Action|Observation)[:\s]",
                                        lines[k],
                                        re.IGNORECASE,
                                    ):
                                        break
                                    # 遇到空 lines也停止收集
                                    if not lines[k].strip():
                                        break
                                    collected_lines.append(lines[k])

                                    # 方式1: 字面换 lines连接（适  for原本就合法的多 linesJSON）
                                    json_text1 = "\n".join(collected_lines)
                                    clean1 = (
                                        json_text1.replace("```json", "")
                                        .replace("```", "")
                                        .strip()
                                    )
                                    clean1 = self._fix_json_format(clean1)
                                    try:
                                        action_input = json.loads(clean1)
                                        found_input = True
                                        break
                                    except json.JSONDecodeError:
                                        pass

                                if found_input:
                                    break

                                # 方式2:  with  json.dumps 安全转义（终极兜底）
                                # 提取 command 原始值，json.dumps 自动处理所有特殊字符
                                # （换 lines、双引号、反斜杠、\b \t \r 等转义序列）
                                full_raw = "\n".join(collected_lines)
                                cmd_match = re.match(
                                    r'\s*\{\s*"(command|cmd|shell|script|exec)"\s*:\s*"',
                                    full_raw,
                                )
                                if cmd_match:
                                    key_name = cmd_match.group(1)
                                    raw_value = full_raw[cmd_match.end():]
                                    raw_value = re.sub(r'"\s*\}?\s*$', '', raw_value)
                                    safe_value = json.dumps(raw_value)
                                    for kn in [key_name, "command"]:
                                        safe_json = '{"' + kn + '": ' + safe_value + '}'
                                        try:
                                            action_input = json.loads(safe_json)
                                            found_input = True
                                            break
                                        except json.JSONDecodeError:
                                            continue
                                    if found_input:
                                        break

                                if found_input:
                                    break

                                # 多 lines收集仍失败，提供详细错误信息
                                print(f"⚠️  Action Input JSON parse failed: multi-line JSON unresolvable | raw input: {input_text[:100]}...")
                                action_input = {
                                    "_error": "JSON format error: multi-line text cannot be parsed as valid JSON",
                                    "_raw": input_text[:500],
                                    "_suggestion": "Check JSON format: 1) Keys must use double quotes 2) String values must use double quotes 3) Use \\\\n to escape multi-line commands 4) Or use heredoc for multi-line commands",
                                }
                                found_input = True
                                break
                        else:
                            # 非JSON格式，尝试智能解析
                            action_input = self._parse_non_json_input(input_text)
                            found_input = True
                            break

                # 添加action（即使没有Found input也添加空字典）
                actions.append(
                    ActionItem(
                        action=action_name,
                        action_input=action_input if found_input else {},
                    )
                )

            i += 1

        # 如果没有解析到thought，使 with 响应的前200字符
        if not thought:
            thought = response[:500] + ("..." if len(response) > 200 else "")

        return thought, actions

    def _fix_json_format(self, json_str: str) -> str:
        """尝试修复常见的JSON格式问题"""
        json_str = re.sub(r",\s*}", "}", json_str)
        json_str = re.sub(r",\s*]", "]", json_str)
        # 修复 JSON 结构字符前出现的转义换 lines（多 lines收集时可能产生）
        json_str = re.sub(r'\\n(\s*[}\]",:\]])', r"\1", json_str)
        return json_str

    def _parse_non_json_input(self, input_text: str) -> Dict:
        """解析非JSON格式的输入"""
        # 尝试解析key=value格式
        if "=" in input_text:
            result = {}
            pairs = input_text.split(",")
            for pair in pairs:
                if "=" in pair:
                    key, value = pair.split("=", 1)
                    result[key.strip()] = value.strip().strip("\"'")
            if result:
                return result

        # 否则作为单个字符串值
        return {"input": input_text}

    def _format_observation_for_display(self, action: str, result: Any) -> str:
        """
        格式化observation  for显示给 user（简化版本）
        Agent内部仍然Get 完整结果
        """
        # 特殊处理：fetch_url 结果摘要而非原始 HTML
        if action == "fetch_url" and isinstance(result, dict) and result.get("success"):
            url = result.get("url", "")
            content_length = result.get("content_length", 0)
            raw_length = result.get("raw_length", 0)
            content_warning = result.get("content_warning")
            content = result.get("content", "")

            lines = []
            lines.append(f"🌐 {url}")
            if raw_length:
                lines.append(f"Raw HTML: {raw_length} bytes, Cleaned text: {content_length} chars")
            else:
                lines.append(f"Content: {content_length} chars")

            if content_warning:
                lines.append(content_warning)

            # 显示清洗后的文本前 500 字符作为预览
            if content:
                preview = content[:500]
                if len(content) > 500:
                    preview += f"\n... (total {content_length} chars)"
                lines.append(f"\n── Preview ──\n{preview}")

            lines.append("\n💡 Use run_shell to read the saved extract file for full content.")
            return "\n".join(lines)

        # 其他Action：统一预览截断（仅影响终端显示，不影响 Agent 看到的内容）
        result_str = str(result)
        display_max = settings.output.display_preview_chars
        if len(result_str) > display_max:
            preview = result_str[:display_max]
            return f"{preview}...\n\n(Display truncated, {len(result_str)} chars total. Agent received full content)"
        return result_str

    def _detect_stale_loop(self, actions: List[ActionItem]) -> Optional[str]:
        """Detect when the model is stuck fetching unreadable content from the
        same domain repeatedly.

        Only tracks fetch_url calls. Rule: if the last 3 fetches to domain X
        all returned no readable content (e.g. JS-only pages, redirect walls,
        CSS garbage), warn the model to switch to search_web.

        We intentionally do NOT track consecutive calls to other tools.
        run_shell is the universal tool used for most operations (reading files,
        running tests, git, etc.) and consecutive calls are normal workflow.

        Returns a warning string to inject as [SYSTEM WARNING], or None.
        """
        for action_item in actions:
            if action_item.action != "fetch_url":
                continue

            domain_tracker = self._stale_tracker.get("fetch_url_by_domain", {})
            for domain, entries in domain_tracker.items():
                if len(entries) < 3:
                    continue
                # Check if the 3 most recent fetches all returned no content
                last_three = entries[-3:]
                checks = [not r.get("has_content", True) for r in last_three]
                if all(checks):
                    warn_key = f"fetch_url_stale_{domain}"
                    if warn_key not in self._stale_warnings_issued:
                        self._stale_warnings_issued.add(warn_key)
                        return (
                            f"Last {len(entries)} fetch_url calls to '{domain}' returned unreadable content"
                            " (page may be dynamically rendered or content was stripped)."
                            " Try search_web for alternative sources, or proceed based on existing knowledge."
                        )

        return None

    def _record_fetch_url_result(self, url: str, observation: Any):
        """Record fetch_url result for stale-loop detection.

        Called after every fetch_url action completes. Strips HTML tags from
        the observation and checks if at least 200 chars of readable text remain.
        Entries are capped at 5 per domain (FIFO) to bound memory.

        Performance: urlparse is O(1); the regex strip is O(n) on the observation
        text which is already bounded by the tool's content length limit.
        """
        from urllib.parse import urlparse

        try:
            domain = urlparse(url).netloc
        except Exception:
            domain = url

        domain_tracker = self._stale_tracker["fetch_url_by_domain"]
        if domain not in domain_tracker:
            domain_tracker[domain] = []

        obs_str = str(observation)
        text_only = re.sub(r'<[^>]+>', ' ', obs_str)
        text_only = re.sub(r'\s+', ' ', text_only).strip()
        has_content = len(text_only) >= 200

        domain_tracker[domain].append({
            "url": url,
            "has_content": has_content,
        })

        # Keep only last 5 entries per domain to bound memory
        if len(domain_tracker[domain]) > 5:
            domain_tracker[domain] = domain_tracker[domain][-5:]

    async def _execute_action_internal(self, action: str, action_input: Dict) -> str:
        """executeAction（内部方法，返回完整结果）"""
        registry = get_global_registry()

        if action not in self.tools:
            # 使 with 工具注册表提供友好的错误消息
            return registry.format_tool_not_found_error(action)
        if self.active_tool_names is not None and action not in self.active_tool_names:
            return (
                f"Error: tool '{action}' is not enabled in this session's tool profile. "
                "Use one of the tools advertised in the current request."
            )

        try:
            # 验证输入参数
            if action_input is None:
                action_input = {}

            if not isinstance(action_input, dict):
                return f'Error: Action input must be a dict, current type: {type(action_input)}\nHint: Please use {{"key": "value"}} format'

            # 检查是否包含JSON解析错误
            if "_error" in action_input:
                error_detail = action_input["_error"]
                raw_input = action_input.get("_raw", "N/A")
                suggestion = action_input.get("_suggestion", "Check JSON format")
                return f"❌ Parameter parsing error\n\nError: {error_detail}\nRaw input: {raw_input}\n\n💡 {suggestion}"

            # 使 with 工具注册表验证参数
            validation_result = registry.validate_call(action, action_input)
            if not validation_result.valid:
                # 返回详细的验证错误消息
                error_msg = f"❌ Parameter validation failed\n\n{validation_result.error_message}\n\n"
                # 添加工具文档引 with 
                doc = registry.get_documentation(action)
                if doc:
                    error_msg += f"📖 Tool docs:\n{doc[:500]}..."
                return error_msg

            # 规范化参数（将别名转换为标准名称）
            schema = registry.get_schema(action)
            if schema:
                action_input = schema.normalize_params(action_input)

            # 异步execute工具（增加timeout保护 + 心跳）
            async def _heartbeat(act, start, timeout):
                deadline = start + timeout
                while True:
                    remaining = max(0, deadline - time.time())
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(3, remaining))
                    elapsed = int(time.time() - start)
                    print(f"⏳ {act} running... ({elapsed}s / {timeout}s timeout)", flush=True)

            hb_task: asyncio.Task | None = None
            action_start = time.time()
            # run_shell / run_skills 自己管超时，框架不做二次兜底
            timeout_cfg = getattr(settings, "timeout", None)
            tool_timeout = (
                timeout_cfg.tool_default
                if timeout_cfg and action not in (
                    "run_shell", "run_skills", "delegate_task", "collect_tasks", "get_task_status", "cancel_task"
                )
                else None
            )
            hb_task = asyncio.create_task(_heartbeat(action, action_start, tool_timeout or 600))
            try:
                coro = (
                    self.tools[action](**action_input)
                    if asyncio.iscoroutinefunction(self.tools[action])
                    else asyncio.get_event_loop().run_in_executor(
                        None, lambda: self.tools[action](**action_input)
                    )
                )
                if tool_timeout:
                    result = await asyncio.wait_for(coro, timeout=tool_timeout)
                else:
                    result = await coro
            except asyncio.TimeoutError:
                return f"❌ Tool execution timeout after {tool_timeout}s: {action}"
            except asyncio.CancelledError:
                raise
            finally:
                if hb_task:
                    hb_task.cancel()
                    try:
                        await hb_task
                    except (asyncio.CancelledError, asyncio.TimeoutError):
                        pass

            # 处理结果（增强None检查）
            if result is None:
                return "✅ Execution successful (no return value)"

            # 处理字典结果（增强错误检测）
            if isinstance(result, dict):
                formatted = _format_error_result(action, result)
                if formatted is not None:
                    return formatted

            # 自适应截断：基于剩余上下文预算
            result_str = str(result)

            # run_shell 不经过框架截断（工具自己管 max_output）
            if action == "run_shell" and isinstance(result, dict):
                # 避免 command 重复：heredoc 等场景 command 包含文件内容，模型已在
                # tool_calls 中发送过，无需在 tool 消息中再次回传
                summary = dict(result)
                cmd = summary.pop("command", "")
                first_line = cmd.split('\n')[0][:200] if cmd else ''
                if len(cmd) > len(first_line) or len(cmd) > 200:
                    summary["command"] = first_line + ("..." if first_line and len(cmd) > len(first_line) else "")
                elif first_line:
                    summary["command"] = first_line
                summary.pop("working_directory", None)
                return json.dumps(summary, ensure_ascii=False)

            threshold_chars = getattr(self, "_adaptive_threshold_chars", None)
            if threshold_chars is None:
                return result_str

            preview_chars = max(
                500,
                min(threshold_chars, int(settings.output.max_preview_tokens * 4)),
            )

            if len(result_str) > threshold_chars:
                try:
                    output_file = await self.context_manager.save_large_output(
                        result_str, f"{action}_output.txt"
                    )
                    preview = result_str[:preview_chars]
                    return (
                        f"📄 Output too long ({len(result_str)} chars, "
                        f"~{len(result_str) // 4} tokens), "
                        f"saved to file: {output_file}\n\n"
                        f"💡 Use run_shell (cat) to view full content\n\n"
                        f"First {preview_chars} chars preview:\n{preview}..."
                    )
                except Exception as e:
                    return (
                        f"{result_str[:preview_chars]}...\n\n"
                        f"⚠️ (Output too long, truncated. Save failed: {str(e)})"
                    )

            return result_str

        except TypeError as e:
            # 参数错误（增强提示）
            error_str = str(e)
            error_msg = f"❌ Execution error: parameter mismatch\n\n{error_str}\n\n"

            # 尝试提取缺失或多余的参数信息
            if "missing" in error_str.lower():
                error_msg += "💡 Possible cause: missing required parameters\n"
            elif (
                "unexpected" in error_str.lower()
                or "got an unexpected" in error_str.lower()
            ):
                error_msg += "💡 Possible cause: non-existent parameter name used\n"
            elif "takes" in error_str.lower() and "positional" in error_str.lower():
                error_msg += "💡 Possible cause: parameter count mismatch\n"

            error_msg += f"\n📝 Your input:\n"
            error_msg += f"  Action: {action}\n"
            error_msg += f"  Parameters: {action_input}\n\n"

            # 添加工具文档（完整版）
            doc = registry.get_documentation(action)
            if doc:
                error_msg += f"📖 Correct tool documentation:\n{doc}\n"

            # 添加常见错误提示
            error_msg += "\n🔧 Common solutions:\n"
            error_msg += "  1. Check if parameter names are spelled correctly\n"
            error_msg += "  2. Ensure all required parameters are provided\n"
            error_msg += "  3. Verify parameter types are correct (string, number, etc.)\n"
            error_msg += "  4. Refer to the tool documentation and examples above\n"

            return error_msg
        except FileNotFoundError as e:
            return f"🔍 Execution error: file not found\n\n{str(e)}\n\n💡 Tips:\n- Check if file path is correct\n- Verify the file exists\n- Use run_shell + find/ls to view available files"
        except PermissionError as e:
            return f"🔒 Execution error: insufficient permissions\n\n{str(e)}\n\n💡 Tips:\n- May need to modify file permissions\n- Use run_shell to execute chmod command\n- Or choose a directory with proper access"
        except ConnectionError as e:
            return f"🌐 Execution error: network connection failed\n\n{str(e)}\n\n💡 Tips:\n- Check network connection\n- Retry later\n- Check firewall settings"
        except Exception as e:
            # 提供更详细的错误信息（增强诊断）
            import traceback

            error_trace = traceback.format_exc()
            error_type = type(e).__name__
            error_msg = str(e)

            # 特殊错误类型的友好提示
            friendly_tips = {
                "JSONDecodeError": "JSON format error, check the input JSON string format",
                "KeyError": "Missing required key, check the input parameters",
                "ValueError": "Value error, check if the input parameter value is valid",
                "ImportError": "Import error, possibly missing dependency package, use run_shell to install",
                "ModuleNotFoundError": "Module not found, use run_shell to install the dependency package",
                "AttributeError": "Attribute error, the object may not have this attribute or method",
                "IndexError": "Index error, list index out of range",
                "KeyboardInterrupt": "user interrupted operation",
            }

            tip = friendly_tips.get(error_type, "Check the error message and fix accordingly")

            return f"❌ Execution error: {error_type}\n\n{error_msg}\n\n💡 Tip: {tip}\n\n📋 Details:\n{error_trace[:300]}..."

    def _build_compact_view(self, messages: List[Dict]) -> tuple:
        """
        构建可传入模型的 round-aware 压缩视图。

        不修改原始 messages 列表，每次从全量消息中按 round 边界
        选出 system_prompt + 前N轮 + 摘要 + 后N轮，确保 tool_calls/tool_messages
        完整性。

        Returns:
            (view_messages, was_compacted, token_count): 压缩视图的消息列表, 是否压缩, token 数
        """
        protect_first = (
            self.context_config.compact_protect_first_rounds
            if self.context_config
            else 1
        )
        keep_last = (
            self.context_config.compact_keep_rounds
            if self.context_config
            else 10
        )
        max_tokens = (
            self.context_config.max_context_length
            if self.context_config
            else 1000000
        )
        protect_last_user = (
            self.context_config.compact_protect_user_rounds
            if self.context_config
            else 2
        )
        return build_compact_view(
            encoding=self.encoding,
            messages=messages,
            max_tokens=max_tokens,
            protect_first_rounds=protect_first,
            keep_last_rounds=keep_last,
            cached_summary=self._compact_summary,
            protect_last_user_rounds=protect_last_user,
        )

    async def _compact_context(self, messages: List[Dict]):
        """上下文缩减 - 智能版：生成 AI 摘要并缓存，不修改全量 messages

        仅在最后 N 条用户消息之前的历史轮次中生成摘要，后 N 条用户消息及其之后的所有轮次不参与压缩。
        """
        print(style("📦 Executing smart context compaction...", fg=BLUE))

        history_file = await self.context_manager.save_history(self.steps)

        protect_first_rounds = (
            self.context_config.compact_protect_first_rounds
            if self.context_config
            else 1
        )
        keep_last_rounds = (
            self.context_config.compact_keep_rounds
            if self.context_config
            else 10
        )
        summary_steps = (
            self.context_config.compact_summary_steps if self.context_config else 10
        )
        protect_last_user_rounds = (
            self.context_config.compact_protect_user_rounds
            if self.context_config
            else 2
        )

        # 使用 round 感知拆分，确保不会切断 tool_calls/tool_messages 配对
        rounds = split_into_rounds(messages)

        # 找到从末尾数第 N 条真实用户消息所在轮，仅在此之前的历史中生成摘要
        latest_user_idx = _find_last_n_real_user_round(rounds, protect_last_user_rounds)

        if latest_user_idx is not None:
            pre_user_rounds = rounds[:latest_user_idx]
            if len(pre_user_rounds) <= protect_first_rounds:
                print(style("✅ Pre-user rounds within threshold, no compaction needed", fg=GREEN))
                return
            middle_rounds = pre_user_rounds[protect_first_rounds:]
        else:
            if len(rounds) <= protect_first_rounds + keep_last_rounds:
                print(style("✅ Round count within threshold, no compaction needed", fg=GREEN))
                return
            middle_rounds = rounds[protect_first_rounds:-keep_last_rounds]

        middle_messages = [m for r in middle_rounds for m in r]

        if not middle_messages:
            print(style("✅ No intermediate messages to compact", fg=GREEN))
            return

        # 智能缩减文件内容：将大段文件内容保存到 .aacode
        middle_messages = await self._compact_file_contents(middle_messages)

        # 使用模型生成三块智能摘要
        try:
            summaries = await self._generate_three_part_summary(
                middle_messages, self.steps[-summary_steps:]
            )
        except Exception as e:
            print(t("context.smart_summary_fail", e=str(e)))
            summary = await self._generate_summary(self.steps[-summary_steps:])
            summaries = {
                "file_content_summary": "",
                "tool_execution_summary": summary,
                "keep_original_summary": "",
            }

        # 构建并缓存摘要内容（供后续 _build_compact_view 使用）
        compact_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._compact_summary = f"""## 🧠 Smart History Summary (AI Generated)

**⏰ Compaction Time**: {compact_time}

### 📁 File Content Summary
{summaries["file_content_summary"] or "No file read operations"}

### 🔧 Tool Execution Summary
{summaries["tool_execution_summary"] or "No tool execution"}

### 💡 Important Information (Kept Original)
{summaries["keep_original_summary"] or "No special information to retain"}

**Full History**: {history_file}

**Important Notes**: 
- The above summary was generated by AI analysis, categorically retaining key information
- File contents have been archived and can be re-read via the archive path
- To view the full history, use run_shell (cat) to read the above file
- Continue executing the current task, referencing recent observations
- Avoid duplicating already completed work"""

        self._compact_summary_msg_count = len(messages)

        # ─── 追加压缩摘要到全量 messages 末尾（持久化，跨任务缓存前缀可命中）───
        compact_msg = {"role": "system", "content": self._compact_summary}
        messages.append(compact_msg)

        # 验证：使用缓存摘要构建压缩视图，确认 tool_calls 完整性
        view, _, new_tokens = self._build_compact_view(messages)
        old_tokens = self._estimate_tokens(messages)
        self._post_compact_tokens = new_tokens  # 记录压缩后基准值

        threshold = (
            self.context_config.compact_trigger_tokens
            if self.context_config
            else 8000
        )

        status = "✅" if new_tokens <= threshold else "⚠️"
        print(style(f"{status} Smart context compaction done: full messages kept intact ({len(messages)} messages) | Summary cached for compact view | Token: {old_tokens} → {new_tokens} (compact view: {(old_tokens - new_tokens) / max(old_tokens, 1) * 100:.1f}% reduction) | " + (f"Below trigger ({threshold})" if new_tokens <= threshold else f"Still above trigger ({threshold}), protected last {protect_last_user_rounds} user rounds may be large") + f" | Protected first {protect_first_rounds} pre-user rounds | Summarized {len(middle_rounds)} history rounds before latest user message", fg=GREEN if new_tokens <= threshold else RED))

    async def _compact_file_contents(self, messages: List[Dict]) -> List[Dict]:
        """
        智能缩减内容：将大段内容Save 到.aacode，只保留 summarized 和路径

        处理的内容类型：
        1. run_shell 的大段文件内容输出
        2. run_shell 的长输出

        Args:
            messages: 消息列表

        Returns:
            缩减后的消息列表
        """
        compacted = []

        for msg in messages:
            content = msg.get("content", "")

            # 跳过已经归档的内容（避免重复处理）
            if "[Archived]" in content or "Archive path:" in content:
                compacted.append(msg)
                continue

            # 检查是否包含大段内容（超过500字符）
            if len(content) > 500:
                import re

                new_content = content
                content_modified = False

                # 策略1：匹配代码块（```...```）超过500字符的
                code_blocks = list(
                    re.finditer(r"```[\s\S]{500,}?```", new_content, re.DOTALL)
                )

                for match in code_blocks:
                    content_block = match.group(0)

                    # 判断内容类型
                    content_type = self._detect_content_type(content, content_block)
                    identifier = self._extract_identifier(content, content_type)

                    # Save 到.aacode/context/
                    try:
                        saved_path = await self.context_manager.save_large_output(
                            content_block,
                            f"{content_type}_{identifier}_{asyncio.get_event_loop().time():.0f}.txt",
                        )

                        # 生成智能 summarized 
                        summary = self._generate_content_summary(
                            content_block, content_type
                        )

                        # 替换为简短引 with （包含 summarized 、路径和哈希）
                        # 从路径中提取哈希值
                        import re

                        hash_match = re.search(r"_([a-f0-9]{8})\.txt$", saved_path)
                        hash_info = f"Hash: {hash_match.group(1)}" if hash_match else ""

                        if content_type == "file_content":
                            replacement = f"""[{self._get_content_type_name(content_type)} Archived]
Original file: {identifier}
Archive path: {saved_path}
Size: {len(content_block)} chars
{hash_info}
Summary: {summary}
💡 To view full content, use run_shell to read the archive file: {saved_path}"""
                        else:
                            replacement = f"""[{self._get_content_type_name(content_type)} Archived]
Identifier: {identifier}
Archive path: {saved_path}
Size: {len(content_block)} chars
{hash_info}
Summary: {summary}
💡 To view full content, use run_shell to read the archive file: {saved_path}"""

                        new_content = new_content.replace(content_block, replacement)
                        content_modified = True

                    except Exception as e:
                        print(f"⚠️  Save {content_type} content failed: {e}")

                # 策略2：如果没有代码块，但内容很长（>1500字符），检查是否有大段文本
                if not content_modified and len(content) > 1500:
                    # 检查是否有搜索结果、文件列表等
                    if "match" in content.lower() or "search" in content.lower():
                        content_type = "search_results"
                        identifier = self._extract_identifier(content, content_type)

                        try:
                            saved_path = await self.context_manager.save_large_output(
                                content,
                                f"{content_type}_{identifier}_{asyncio.get_event_loop().time():.0f}.txt",
                            )

                            summary = self._generate_content_summary(
                                content, content_type
                            )

                            if content_type == "file_content":
                                new_content = f"""[{self._get_content_type_name(content_type)} Archived]
Original file: {identifier}
Archive path: {saved_path}
Size: {len(content)} chars
Summary: {summary}
💡 To view full content, use run_shell (cat) to read the archive file, or search for files yourself"""
                            else:
                                new_content = f"""[{self._get_content_type_name(content_type)} Archived]
Identifier: {identifier}
Archive path: {saved_path}
Size: {len(content)} chars
Summary: {summary}
💡 To view full content, use run_shell (cat) to read the archive file, or search for files yourself"""

                            content_modified = True

                        except Exception as e:
                            print(f"⚠️  Save {content_type} content failed: {e}")

                # 如果内容被修改，更新消息
                if content_modified:
                    msg = msg.copy()
                    msg["content"] = new_content

            compacted.append(msg)

        return compacted

    def _detect_content_type(self, full_content: str, content_block: str) -> str:
        """检测内容类型"""
        full_lower = full_content.lower()

        # 检查上下文关键词
        if any(
            kw in full_lower
            for kw in ["file content"]
        ):
            return "file_content"
        elif any(
            kw in full_lower
            for kw in ["Executing command", "run_shell", "command output", "stdout"]
        ):
            return "shell_output"
        elif any(
            kw in full_lower             for kw in ["code output"]
        ):
            return "code_output"
        else:
            # 默认类型
            return "content"

    def _extract_identifier(self, full_content: str, content_type: str) -> str:
        """提取内容的标识符（文件名、命令等）"""
        import re

        if content_type == "file_content":
            # 策略1: 从观察内容开头提取文件路径
            # format: "```python\n# path/to/file.py\n..."
            match = re.search(
                r"```[a-z]*\s*\n\s*#\s*([^\n]+\.[\w]+)", full_content, re.IGNORECASE
            )
            if match:
                return match.group(1).strip()

            # 策略2: 查找明确的文件路径标记
            match = re.search(
                r"file path[:\s]+([^\n\s]+\.[\w]+)",
                full_content,
                re.IGNORECASE,
            )
            if match:
                return match.group(1).strip()

            # 策略3: 查找任何看起来像文件路径的内容（包含扩展名）
            match = re.search(
                r"([a-zA-Z0-9_/\-\.]+\.(?:py|js|ts|md|txt|json|yaml|yml|csv|html|css))",
                full_content,
                re.IGNORECASE,
            )
            if match:
                return match.group(1).strip()

            return "unknown_file"

        elif content_type == "shell_output":
            # 提取命令
            match = re.search(
                r"(?:command)[:\s]+([^\n]+)", full_content, re.IGNORECASE
            )
            if match:
                cmd = match.group(1).strip()
                # 只保留命令的前30个字符，清理特殊字符
                cmd = (
                    cmd[:30]
                    .replace(" ", "_")
                    .replace("/", "_")
                    .replace("|", "_")
                    .replace(">", "_")
                )
                return cmd
            return "unknown_cmd"

        elif content_type == "search_results":
            # 提取搜索查询
            match = re.search(
                r"(?:search|query)[:\s]+([^\n]+)", full_content, re.IGNORECASE
            )
            if match:
                query = (
                    match.group(1)
                    .strip()[:30]
                    .replace(" ", "_")
                    .replace('"', "")
                    .replace("'", "")
                )
                return query
            return "unknown_search"

        elif content_type == "file_list":
            return "file_list"

        elif content_type == "code_output":
            return "code_output"

        else:
            return "content"

    def _generate_content_summary(self, content_block: str, content_type: str) -> str:
        """生成内容的智能 summarized """
        # 提取前200字符作为预览
        preview = content_block[:200].replace("\n", " ").strip()
        if len(content_block) > 200:
            preview += "..."

        # 根据内容类型添加额外信息
        if content_type == "shell_output":
            # 检查是否有错误
            if "error" in content_block.lower() or "failed" in content_block.lower():
                preview = "⚠️ Contains error info | " + preview
            elif (
                "success" in content_block.lower() or "passed" in content_block.lower()
            ):
                preview = "✅ Execution successful | " + preview

        elif content_type == "search_results":
            # 统计匹配数
            import re

            matches = len(re.findall(r"\n", content_block[:1000]))
            preview = f"~{matches} matches | " + preview

        elif content_type == "file_list":
            # 统计文件数
            import re

            files = len(re.findall(r"\n", content_block[:1000]))
            preview = f"~{files} files | " + preview

        return preview

    def _get_content_type_name(self, content_type: str) -> str:
        """Get friendly name for content type"""
        names = {
            "file_content": "File Content",
            "shell_output": "Shell Output",
            "search_results": "Search Results",
            "file_list": "File List",
            "code_output": "Code Output",
            "content": "Content",
        }
        return names.get(content_type, "Content")

    async def _generate_intelligent_summary(
        self, middle_messages: List[Dict], recent_steps: List[ReActStep]
    ) -> str:
        """Use model to generate intelligent summary"""
        # 构建 summarized 请求
        summary_prompt = f"""Please analyze the following conversation history and execution steps, and generate a concise but comprehensive summary.

**Summary Requirements**:
1. Retain all key decisions and important discoveries
2. Record completed main tasks and subtasks
3. Note important errors encountered and solutions
4. Retain important file paths and configuration information
5. Remove redundant and duplicate information
6. Use structured format (headings, lists)
7. Keep within 500-800 characters

**Tool Content Offloading Principles** (Important!):
For tool outputs that have completed their purpose, they should be appropriately condensed, but archive paths must be retained:

1. **Archived Content**:
   - If you see "[xxx Archived]" markers, the full content has been saved
   - Archive paths must be retained in the summary, format: `Archive: .aacode/context/xxx.txt`
   - The summary can be further condensed, but archive paths cannot be deleted

2. **File Reading Content** (via run_shell cat/head/tail):
   - If the file content has already been used (e.g., code has been written based on it, configuration has been understood)
   - Summary: Retain key info + archive path
   - Example: `Read config.py, understood database config | Archive: .aacode/context/file_content_xxx.txt`

3. **run_shell Output**:
- If the command output has already been processed (e.g., packages installed based on version info)
   - Summary: Retain results + archive path
   - Example: `Ran pytest, 15 passed | Archive: .aacode/context/shell_output_xxx.txt`

 4. **run_shell Output** (using shell commands like grep/find instead of search):
    - If search results have already been used (e.g., target file found and modified)
    - Summary: Only keep "Ran xxx command, found N matches, located xxx file"

**Key Principles**:
- ✅ Must retain: Archive paths (.aacode/context/xxx.txt)
- ✅ Must retain: Key decisions and discoveries
- ✅ Can condense: Detailed output content
- ❌ Cannot delete: Archive path references
- ❌ Cannot delete: Unresolved error information
   - Summary: Only keep "Read xxx file, understood yyy", do not retain full content
   - Exception: If may be needed for reference later, retain key parts

2. **run_shell Output**:
- If the command output has already been processed (e.g., packages installed based on version info, bugs fixed based on test results)
   - Summary: Only keep "Ran xxx command, result was yyy", do not retain full output
   - Exception: If it's an error message and unresolved, retain detailed information

 **Criteria for Offloading**:
- ✅ Can offload: Tool output has achieved its purpose (understanding, verification, locating, etc.)
- ✅ Can offload: Subsequent steps did not reference this content again
- ❌ Cannot offload: Content contains unresolved errors
- ❌ Cannot offload: Content is the core reference material for the current task
- ❌ Cannot offload: Subsequent steps may need to view it again

**Summary Examples**:

Bad summary (retained too much already-used content):
```
Step 1: Read config.py file
Content: [Complete 500-line config file content]
Step 2: Modified database connection based on config file
```

Good summary (properly offloaded):
```
Step 1: Read config.py, understood database config (host=localhost, port=5432)
Step 2: Modified database connection based on config, tests passed
[config.py full content archived, use run_shell (cat) if needed]
```

**Conversation History** ({len(middle_messages)} messages):
"""

        # 添加中间消息的简要内容
        for i, msg in enumerate(middle_messages[:20]):  # 最多20条
            role = msg.get("role", "unknown")
            content = msg.get("content", "")[:200]  # 每条最多200字符
            summary_prompt += f"\n[{role}] {content}..."

        if len(middle_messages) > 20:
            summary_prompt += f"\n... {len(middle_messages) - 20} more messages"

        # 添加execute步骤
        summary_prompt += f"\n\n**Execution Steps** (last {len(recent_steps)} steps):\n"
        for i, step in enumerate(recent_steps):
            summary_prompt += f"\nStep {i + 1}: {step.thought[:150]}..."
            if step.actions:
                summary_prompt += (
                    f"\n  Action: {', '.join([a.action for a in step.actions])}"
                )

        summary_prompt += (
            "\n\nPlease generate a summary (500-800 chars), properly offloading tool content that has completed its purpose:"
        )

        # 调 with 模型生成 summarized 
        try:
            summary_messages = [{"role": "user", "content": summary_prompt}]
            summary_response = await asyncio.wait_for(
                self.model_caller(summary_messages),
                timeout=30.0,  # 30秒timeout
            )

            # 清理 summarized （移除可能的markdown格式）
            summary_text = summary_response.get("text", summary_response) if isinstance(summary_response, dict) else summary_response
            summary = summary_text.strip()
            if summary.startswith("```"):
                summary = "\n".join(summary.split("\n")[1:-1])

            # 限制长度
            if len(summary) > 1000:
                summary = summary[:1000] + "..."

            return summary
        except asyncio.TimeoutError:
            return "Summary generation timed out, please check full history"
        except Exception as e:
            return f"Summary generation failed: {str(e)}"

    async def _generate_three_part_summary(
        self, middle_messages: List[Dict], recent_steps: List[ReActStep]
    ) -> Dict[str, str]:
        """Use model to generate three-part classified summary"""
        summary_prompt = f"""Please analyze the following conversation history and generate a three-part classified summary.

**Conversation History** ({len(middle_messages)} messages):
"""

        # 添加中间消息的简要内容
        for i, msg in enumerate(middle_messages[:30]):  # 最多30条
            role = msg.get("role", "unknown")
            content = msg.get("content", "")[:300]  # 每条最多300字符
            summary_prompt += f"\n[{role}] {content}..."

        if len(middle_messages) > 30:
            summary_prompt += f"\n... {len(middle_messages) - 30} more messages"

        summary_prompt += f"""

**Requirements**: Generate a three-part summary, return JSON format:

{{
  "file_content_summary": "File content summary (200-300 words)",
  "tool_execution_summary": "Tool execution summary (200-300 words)",
  "keep_original_summary": "Important information to retain as-is (100-200 words)"
}}

**Section Descriptions**:

1. **file_content_summary**:
   - Summarize all file reading operations (run_shell cat/head/tail etc.)
   - Format: `Read config.py (database config), main.py (main program) | Archive: .aacode/context/xxx.txt`
   - Must retain archive paths
   - If no file reads, return empty string

2. **tool_execution_summary**:
   - Summarize run_shell and other tool executions
   - Format: `Ran 3 tests (2 passed), several file operations | Archive: .aacode/context/xxx.txt`
   - Retain key results and archive paths
   - If no tool executions, return empty string

3. **keep_original_summary**:
   - Include unresolved errors
   - Include key decisions and architecture choices
   - Include important technical dependencies and parameters
   - Include key tool execution results
   - If nothing special to retain, return empty string

**Key Principles**:
- ✅ Must retain all archive paths (.aacode/context/xxx.txt)
- ✅ Archived content only keeps summary + path, not detailed content
- ✅ Unresolved errors must be in keep_original_summary
- ❌ Do not duplicate information
- ❌ Do not retain detailed output of completed tasks

Please return the three-part summary in JSON format:"""

        # 调 with 模型生成 summarized 
        try:
            summary_messages = [{"role": "user", "content": summary_prompt}]
            summary_response = await asyncio.wait_for(
                self.model_caller(summary_messages),
                timeout=60.0,  # 60秒timeout
            )

            # 解析JSON响应
            summary_text2 = summary_response.get("text", summary_response) if isinstance(summary_response, dict) else summary_response
            summaries = self._extract_json_from_response(summary_text2)

            if summaries and isinstance(summaries, dict):
                return {
                    "file_content_summary": summaries.get("file_content_summary", ""),
                    "tool_execution_summary": summaries.get(
                        "tool_execution_summary", ""
                    ),
                    "keep_original_summary": summaries.get("keep_original_summary", ""),
                }
            else:
                # 如果无法解析JSON，返回默认值
                return {
                    "file_content_summary": "",
                    "tool_execution_summary": summary_response[:500],
                    "keep_original_summary": "",
                }
        except asyncio.TimeoutError:
            return {
                "file_content_summary": "",
                "tool_execution_summary": "Summary generation timed out",
            }
        except Exception as e:
            return {
                "file_content_summary": "",
                "tool_execution_summary": f"Summary generation failed: {str(e)}",
                "keep_original_summary": "",
            }

    def _extract_json_from_response(self, response: str) -> Optional[Dict]:
        """从模型响应中提取JSON（复 with 健壮的解析逻辑）"""
        import json
        import re

        # 使 with 与 _parse_response 相同的JSON解析模式
        json_patterns = [
            r"```json\s*\n(.*?)\n```",  # 标准json代码块
            r"```JSON\s*\n(.*?)\n```",  # 大写JSON
            r"```\s*\n(\{.*?\})\s*\n```",  # 普通代码块包裹的JSON
            r"(\{[\s\S]*?\})",  # 直接的JSON对象
            r"```json\s*\n(.*?)(?:\n```|$)",  # 不严格的结束标记
        ]

        for pattern in json_patterns:
            json_match = re.search(pattern, response, re.DOTALL)
            if json_match:
                json_str = None
                try:
                    json_str = json_match.group(1).strip()
                    # 清理可能的markdown残留
                    json_str = (
                        json_str.replace("```json", "")
                        .replace("```JSON", "")
                        .replace("```", "")
                        .strip()
                    )

                    # 尝试修复常见的JSON格式问题
                    json_str = self._fix_json_format(json_str)

                    data = json.loads(json_str)
                    return data
                except json.JSONDecodeError:
                    # 记录但继续尝试其他模式
                    continue
                except Exception:
                    continue

        return None

    async def _update_todo_from_thought(self, thought: str, todo_manager) -> None:
        """从思考中自动更新待办清单（已废弃，不再自动记录思考过程）"""
        pass

    async def _update_todo_from_error(self, observation, todo_manager, session_id: Optional[str] = None) -> None:
        """从错误观察中自动添加修复任务到待办清单 - 优化版：更精确的错误检测"""
        try:
            if not todo_manager:
                return

            # 1. 处理字典格式的observation
            if isinstance(observation, dict):
                # 特殊处理：run_shell 的返回
                # run_shell 总是返回 success=True（工具execute成功）
                # 需要检查 returncode 来判断命令是否成功
                if "returncode" in observation:
                    returncode = observation.get("returncode", 0)
                    if returncode == 0:
                        # 命令execute成功，不是错误
                        return
                    # returncode != 0，继续检查是否需要添加Todo item
                    # 但不是所有非零退出码都需要添加Todo item
                    # 例如：grep 没Found 匹配（退出码1）是正常的
                    stderr = observation.get("stderr", "")
                    if stderr and any(
                        err in stderr.lower()
                        for err in ["error", "exception", "traceback", "failed"]
                    ):
                        # stderr 中有明确的错误信息，才添加Todo item
                        pass
                    else:
                        # 只是非零退出码，但没有明确错误，不添加Todo item
                        return

                # 如果明确标记为成功，直接返回
                if observation.get("success") is True and "error" not in observation:
                    return

                # 如果有 error 字段但 success=True，可能是timeout等情况
                if observation.get("success") is True and "error" in observation:
                    # 检查是否是timeout
                    if observation.get("timeout"):
                        # timeout可以添加Todo item
                        pass
                    else:
                        # 其他情况，提取 error 字段
                        pass

                # 如果没有error字段且success=True，不当作错误
                if "error" not in observation and observation.get("success") is True:
                    return

                # 提取error字段作为观察内容
                if "error" in observation:
                    observation = str(observation.get("error", ""))
                else:
                    observation = str(observation)

            # 2. 转换为字符串并检查
            obs_str = str(observation)
            obs_lower = obs_str.lower()

            # 3. 先检查成功标识（更严格）
            success_indicators = [
                "'success': true",
                '"success": true',
                "✅",
                "successfully",
                "completed",
                "passed",
            ]

            if any(indicator.lower() in obs_lower for indicator in success_indicators):
                return

            # 4. 排除误报情况
            false_positive_patterns = [
                "no error",
                "error: none",
                "error=false",
                "0 errors",
                "without error",
                "error handling",  # 讨论错误处理的文本
            ]

            if any(pattern in obs_lower for pattern in false_positive_patterns):
                return

            # 5. 检测真正的错误（更精确的标识）
            error_indicators = [
                # Python 异常
                "traceback (most recent call last)",
                "exception:",
                # 明确的错误标记
                "❌",
                "execution failed",
                "command failed",
                # 参数错误
                "Parameter validation failed",
                "parameter validation failed",
                # 权限错误
                "permission denied",
                "insufficient permission",
                # 工具execute异常
                "tool execution error",
            ]

            has_error = any(indicator in obs_lower for indicator in error_indicators)

            # 如果没有明确的错误标识，但包含"error"关键词，进一步检查
            if not has_error and "error" in obs_lower:
                # 检查是否是真正的错误消息格式
                import re

                # 匹配 "error: xxx" 格式
                if re.search(r"(error)[:\s]+\w+", obs_lower):
                    has_error = True

            if not has_error:
                return

            # 6. 提取更详细的错误信息
            error_type, error_detail = self._extract_error_info(obs_str)

            # 7. 只有在错误类型明确时才添加Todo item
            if error_type != "Unknown error":
                fix_task = f"{error_type}: {error_detail}"
                await todo_manager.add_todo_item(
                    item=fix_task, priority="high", category="Error Fix", session_id=session_id
                )

                # 不再打印"已自动添加Todo item"，因为 add_todo_item 已经打印了
                # 只在日志级别记录
                pass
            else:
                # 未知错误：不自动添加Todo item，避免噪音
                pass

        except Exception as e:
            # 静默失败，避免干扰主流程
            pass

    def _extract_error_info(self, observation: str) -> tuple:
        """提取错误类型和详细信息"""
        import re

        # 1. 尝试匹配 Python 异常
        exception_patterns = [
            (r"(ImportError|ModuleNotFoundError)[:\s]+(.+)", "ImportError"),
            (r"(SyntaxError)[:\s]+(.+)", "SyntaxError"),
            (r"(NameError)[:\s]+(.+)", "NameError"),
            (r"(TypeError)[:\s]+(.+)", "TypeError"),
            (r"(ValueError)[:\s]+(.+)", "ValueError"),
            (r"(AttributeError)[:\s]+(.+)", "AttributeError"),
            (r"(FileNotFoundError)[:\s]+(.+)", "FileNotFoundError"),
            (r"(PermissionError)[:\s]+(.+)", "PermissionError"),
        ]

        for pattern, error_name in exception_patterns:
            match = re.search(pattern, observation, re.IGNORECASE)
            if match:
                error_detail = match.group(2).strip()[:150]
                return error_name, error_detail

        # 2. 尝试匹配命令execute失败（改进：更精确的匹配）
        if "command failed" in observation.lower():
            # 提取退出码
            exitcode_match = re.search(r"exit code[:\s]+(\d+)", observation)
            if exitcode_match:
                exitcode = exitcode_match.group(1)
                # 提取 stderr 或错误消息
                stderr_match = re.search(
                    r"error output[:\s]+(.+)", observation, re.IGNORECASE | re.DOTALL
                )
                if stderr_match:
                    stderr_text = stderr_match.group(1).strip()[:150]
                    return "Command Execution Failed", f"Exit code {exitcode}: {stderr_text}"
                return "Command Execution Failed", f"Exit code {exitcode}"

            # 没有退出码信息，尝试提取错误输出
            stderr_match = re.search(
                r"error output[:\s]+(.+)", observation, re.IGNORECASE | re.DOTALL
            )
            if stderr_match:
                return "Command Execution Failed", stderr_match.group(1).strip()[:150]

            return "Command Execution Failed", "Command returned non-zero exit code"

        # 3. 检查 returncode 或 exit code
        if "returncode" in observation.lower() or "exit code" in observation.lower():
            stderr_match = re.search(
                r"stderr[:\s]+(.+)", observation, re.IGNORECASE | re.DOTALL
            )
            if stderr_match:
                return "Command Execution Failed", stderr_match.group(1).strip()[:150]
            return "Command Execution Failed", "Command returned non-zero exit code"

        # 4. 尝试匹配参数错误
        if (
            "Parameter validation failed" in observation
            or "parameter validation failed" in observation.lower()
        ):
            # 提取参数名
            param_match = re.search(r"parameter[:\s]+(\w+)", observation)
            if param_match:
                return "Parameter Error", f"Parameter {param_match.group(1)} validation failed"
            return "Parameter Error", observation[:150]

        # 5. 尝试匹配权限错误
        if "permission" in observation.lower():
            return "Permission Error", observation[:150]

        # 6. 尝试匹配文件不存在
        if "not found" in observation.lower():
            return "File Not Found", observation[:150]

        # 7. 未知错误
        return "Unknown Error", observation[:150]

    async def _generate_summary(self, recent_steps: List[ReActStep]) -> str:
        """生成步骤 summarized  - 优化：包含更多关键信息"""
        summary_parts = []
        for i, step in enumerate(recent_steps):
            # 保留更多思考内容（从100提高到200字符）
            thought_preview = step.thought[:200] + (
                "..." if len(step.thought) > 200 else ""
            )
            summary_parts.append(f"\n### Step {i + 1}")
            summary_parts.append(f"**Thought**: {thought_preview}")

            if step.actions:
                summary_parts.append(
                    f"**Action**: {', '.join([a.action for a in step.actions])}"
                )

                # 添加关键观察结果
                for j, action in enumerate(step.actions):
                    if action.observation:
                        # 保留观察结果的前150字符
                        obs_preview = action.observation[:150] + (
                            "..." if len(action.observation) > 150 else ""
                        )
                        summary_parts.append(f"  - {action.action}: {obs_preview}")

        return "\n".join(summary_parts)

    async def _validate_context_consistency(
        self,
        all_observations: List[str],
        all_observations_for_display: List[str],
        messages: List[Dict],
    ) -> None:
        """
        验证上下文一致性

        Args:
            all_observations: AgentGet 的完整观察结果
            all_observations_for_display:  user看到的简化观察结果
            messages: 当前消息列表
        """
        # 1. 检查观察结果数量一致性
        if len(all_observations) != len(all_observations_for_display):
            print(f"⚠️  Context consistency warning: observation count mismatch | Agent: {len(all_observations)}, User: {len(all_observations_for_display)}")

        # 2. 检查token使 with 情况
        current_tokens = self._estimate_tokens(messages)
        if current_tokens > 5000:  # 警告阈值
            sys_ct, usr_ct, asst_ct, tool_ct = 0, 0, 0, 0
            for msg in messages:
                role = msg.get("role", "")
                n = self._estimate_tokens([msg])
                if role == "system":
                    sys_ct += n
                elif role == "user":
                    usr_ct += n
                elif role == "assistant":
                    asst_ct += n
                elif role == "tool":
                    tool_ct += n
            print(f"📊 Context monitor: ~{current_tokens} tokens |  System: {sys_ct} |  User: {usr_ct} | Assistant: {asst_ct} | Tool: {tool_ct}")

        # 3. 检查归档路径是否保留（简化版本中）
        for i, obs_display in enumerate(all_observations_for_display):
            if ".aacode/context/" in obs_display:
                # 检查对应的完整观察是否也包含归档路径
                if (
                    i < len(all_observations)
                    and ".aacode/context/" in all_observations[i]
                ):
                    # 提取归档文件名
                    import re

                    archive_match = re.search(
                        r"\.aacode/context/([^\s]+\.txt)", obs_display
                    )
                    if archive_match:
                        archive_file = archive_match.group(1)
                        print(style(f"✅ Archive path match: action{i + 1}archived to  {archive_file}", fg=GREEN))
                else:
                    print(
                        f"⚠️  Archive path inconsistency: Action {i + 1} simplified version has archive path but full version may be missing"
                    )

    def _estimate_tokens(self, messages: List[Dict]) -> int:
        """估算消息列表的 token 数（含 tool_calls / tool_call_id / reasoning_content）"""
        return _util_estimate_tokens(self.encoding, messages)


# 测试
if __name__ == "__main__":
    pass
