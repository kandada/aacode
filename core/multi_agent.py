# Copyright (c) 2024-2026 xiefujin <490021684@qq.com>
# Licensed under GNU GPLv3, see LICENSE file for full license terms.

# core/multi_agent.py
"""Real sub-agent delegation with independent budgets and usage attribution."""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from aacode.i18n import t
from aacode.utils.colors import style, BLUE
from aacode.utils.token_usage import fingerprint


@dataclass
class AgentTask:
    """Agent 任务定义"""

    id: str
    description: str
    parent_id: Optional[str] = None
    status: str = "pending"  # pending, running, completed, failed, cancelled, budget_exceeded
    result: Optional[Dict] = None
    created_at: float = 0.0
    agent_type: str = "general"
    background: bool = False


CODE_TOOL_NAMES = {"run_shell", "search_history", "read_history", "run_skills", "submit_result"}
RESEARCH_TOOL_NAMES = CODE_TOOL_NAMES | {
    "search_web", "fetch_url", "fetch_rendered", "browser_call", "browser_tools", "ax_act",
}
TODO_TOOL_NAMES = {
    "add_todo_item", "mark_todo_completed", "update_todo_item", "get_todo_summary",
}
PARENT_CONTEXT_TOOL_NAMES = {"search_parent_history", "read_parent_history", "get_parent_summary"}
READ_ONLY_TASK_TYPES = {"research", "search", "reviewer", "explore"}


class MultiAgentSystem:
    """多 Agent 协作系统。

    子 Agent 是真实的、独立预算的 Agent，而不是占位实现。父 Agent 只拿到
    结构化结果（最终回答 + 状态 + usage），不会把子 Agent 的完整 transcript
    重新塞回上下文。
    """

    def __init__(self, main_agent, context_manager):
        self.main_agent = main_agent
        self.context_manager = context_manager
        self.sub_agents: Dict[str, Any] = {}
        self.tasks: Dict[str, AgentTask] = {}
        self.task_queue: asyncio.Queue = asyncio.Queue()
        self._bg_handles: Dict[str, asyncio.Task] = {}
        self._bg_watchers: Dict[str, asyncio.Task] = {}
        self._pending_reports: Dict[str, Dict[str, Any]] = {}
        try:
            from aacode.config import settings
            concurrency = max(1, int(getattr(settings.agent, "max_sub_agent_concurrency", 3) or 3))
        except Exception:
            concurrency = 3
        self._semaphore = asyncio.Semaphore(concurrency)
        # All children share the global concurrency limit. The parent agent
        # plans disjoint file ownership when launching parallel writes; no
        # branch/worktree isolation is imposed by the runtime.

    def _tool_names(self, task_type: str) -> set:
        task_type = (task_type or "general").lower()
        if task_type in ("code", "code_analysis", "test", "testing"):
            return set(CODE_TOOL_NAMES)
        if task_type in ("research", "search"):
            return set(RESEARCH_TOOL_NAMES)
        return set(CODE_TOOL_NAMES | {"search_web", "fetch_url", "fetch_rendered"})

    def _new_task(
        self,
        task_description: str,
        parent_id: str = "main",
        agent_type: str = "general",
        background: bool = False,
    ) -> AgentTask:
        task_id = f"task_{len(self.tasks)}_{int(asyncio.get_event_loop().time() * 1000)}"
        task = AgentTask(
            id=task_id,
            description=task_description,
            parent_id=parent_id,
            status="pending",
            created_at=asyncio.get_event_loop().time(),
            agent_type=str(agent_type or "general"),
            background=bool(background),
        )
        self.tasks[task_id] = task
        return task

    def _task_snapshot(self, task: AgentTask) -> Dict[str, Any]:
        result = task.result if isinstance(task.result, dict) else {}
        structured = result.get("structured") if isinstance(result.get("structured"), dict) else {}
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        total = usage.get("total")
        if total is None:
            total = int(usage.get("prompt_total") or 0) + int(usage.get("output") or 0)
        summary = structured.get("summary") or result.get("result") or ""
        return {
            "task_id": task.id,
            "agent_type": task.agent_type,
            "description": task.description[:300],
            "status": task.status,
            "background": task.background,
            "iterations": result.get("iterations"),
            "tokens": total,
            "usage": usage,
            "summary": str(summary)[:1200],
            "changed_files": structured.get("files_changed") or [],
            "error": result.get("error"),
            "child_session_id": result.get("session_id"),
            "parent_session_id": getattr(getattr(getattr(self, "main_agent", None), "session_manager", None), "current_session_id", "") or "",
            "created_at": task.created_at,
        }

    def _emit_task_event(self, event: str, task: AgentTask) -> None:
        payload = {
            "type": "subagent_event",
            "event": event,
            "task": self._task_snapshot(task),
        }
        agent = self.main_agent
        emit = getattr(agent, "_emit_event", None)
        if callable(emit):
            try:
                emit(payload)
                return
            except Exception:
                pass
        loop = getattr(agent, "react_loop", None)
        if loop is not None and hasattr(loop, "_emit_event"):
            try:
                loop._emit_event(payload)
            except Exception:
                pass

    def _queue_report(self, task: AgentTask) -> None:
        self._pending_reports[task.id] = {
            "task_id": task.id,
            "description": task.description[:200],
            "status": task.status,
            "result": task.result,
        }

    def _cancel_request_path(self, task_id: str) -> Path:
        project = getattr(self.main_agent, "project_path", None)
        base = Path(project) if project else Path(".")
        return base / ".aacode" / "subagents" / "cancel" / str(task_id)

    async def _watch_cancel(self, task_id: str) -> None:
        path = self._cancel_request_path(task_id)
        try:
            while True:
                handle = self._bg_handles.get(task_id)
                if handle is None or handle.done():
                    return
                if path.exists():
                    try:
                        path.unlink()
                    except OSError:
                        pass
                    handle.cancel()
                    return
                await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            return

    async def _execute_task_body(
        self,
        task: AgentTask,
        task_type: str,
        context_strategy: str,
        depth: int,
        background: bool,
    ) -> None:
        task.status = "running"
        self._emit_task_event("started", task)
        try:
            result = await self._run_child(
                task_id=task.id,
                task_description=task.description,
                task_type=task_type,
                context_strategy=context_strategy,
                depth=depth,
            )
            task.status = result.get("status", "completed")
            task.result = result
            event = "completed" if task.status == "completed" else "failed"
            self._emit_task_event(event, task)
        except asyncio.CancelledError:
            task.status = "cancelled"
            task.result = {"status": "cancelled", "error": "Subagent cancelled"}
            self._emit_task_event("cancelled", task)
            raise
        except asyncio.TimeoutError:
            task.status = "failed"
            task.result = {"status": "failed", "error": "Subagent timed out"}
            self._emit_task_event("failed", task)
        except Exception as exc:
            task.status = "failed"
            task.result = {"status": "failed", "error": str(exc)}
            self._emit_task_event("failed", task)
        finally:
            watcher = self._bg_watchers.pop(task.id, None)
            if watcher is not None and not watcher.done():
                watcher.cancel()
            if background:
                self._queue_report(task)

    async def _run_task_record(
        self,
        task: AgentTask,
        task_type: str,
        context_strategy: str,
        depth: int,
        background: bool,
    ) -> None:
        try:
            async with self._semaphore:
                await self._execute_task_body(task, task_type, context_strategy, depth, background)
        except asyncio.CancelledError:
            # Cancellation may happen while waiting for the semaphore, before
            # _execute_task_body had a chance to mark/emit the task.
            if task.status != "cancelled":
                task.status = "cancelled"
                task.result = {"status": "cancelled", "error": "Subagent cancelled"}
                self._emit_task_event("cancelled", task)
                if background:
                    self._queue_report(task)
            raise

    async def delegate_task(
        self,
        task_description: str,
        task_type: str = "general",
        context_strategy: str = "isolated",
        background: bool = False,
    ) -> Dict[str, Any]:
        """Run a real child agent, sync by default or in-process background."""
        try:
            from aacode.config import settings
            max_depth = int(getattr(settings.agent, "max_sub_agent_depth", 2) or 2)
        except Exception:
            max_depth = 2
        parent_depth = int(getattr(self.main_agent, "agent_depth", 0) or 0)
        if parent_depth >= max_depth:
            return {
                "task_id": "",
                "status": "error",
                "error": f"Subagent depth limit reached ({max_depth}); refusing to delegate further.",
            }

        task = self._new_task(task_description, agent_type=task_type, background=background)
        if background:
            handle = asyncio.create_task(
                self._run_task_record(
                    task, task_type, context_strategy, parent_depth + 1, background=True
                )
            )
            self._bg_handles[task.id] = handle
            self._bg_watchers[task.id] = asyncio.create_task(self._watch_cancel(task.id))
            return {
                "task_id": task.id,
                "status": "running",
                "background": True,
                "result": None,
            }

        await self._run_task_record(
            task, task_type, context_strategy, parent_depth + 1, background=False
        )
        return {
            "task_id": task.id,
            "status": task.status,
            "result": task.result,
        }

    def drain_reports(self) -> List[Dict[str, Any]]:
        reports = list(self._pending_reports.values())
        self._pending_reports.clear()
        return reports

    async def wait_for_background_reports(self, timeout: Optional[float] = None) -> List[Dict[str, Any]]:
        handles = [h for h in self._bg_handles.values() if not h.done()]
        if handles:
            await asyncio.wait(handles, timeout=timeout)
        return self.drain_reports()

    def has_pending_background(self) -> bool:
        return any(not h.done() for h in self._bg_handles.values())

    async def collect_tasks(
        self,
        task_ids: Optional[List[str]] = None,
        wait: bool = True,
        timeout: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        if isinstance(task_ids, str):
            task_ids = [task_ids]
        if task_ids:
            ids = list(task_ids)
        else:
            ids = [tid for tid, task in self.tasks.items() if getattr(task, "background", False)]
        if wait:
            handles = [self._bg_handles[i] for i in ids if i in self._bg_handles and not self._bg_handles[i].done()]
            if handles:
                await asyncio.wait(handles, timeout=timeout)
        out: List[Dict[str, Any]] = []
        for task_id in ids:
            task = self.tasks.get(task_id)
            if task is None:
                out.append({"task_id": task_id, "status": "error", "error": "Task not found"})
                continue
            handle = self._bg_handles.get(task_id)
            pending = bool(handle is not None and not handle.done())
            self._pending_reports.pop(task_id, None)
            out.append({
                "task_id": task_id,
                "status": task.status,
                "result": task.result,
                "pending": pending,
            })
            if handle is not None and handle.done():
                self._bg_handles.pop(task_id, None)
        return out

    def get_task_status(self, task_id: str) -> Dict[str, Any]:
        task = self.tasks.get(task_id)
        if task is None:
            return {"task_id": task_id, "status": "error", "error": "Task not found"}
        handle = self._bg_handles.get(task_id)
        return {
            "task_id": task_id,
            "status": task.status,
            "pending": bool(handle is not None and not handle.done()),
            "result": task.result,
        }

    async def cancel_task(self, task_id: str) -> Dict[str, Any]:
        task = self.tasks.get(task_id)
        if task is None:
            return {"task_id": task_id, "status": "error", "error": "Task not found"}
        handle = self._bg_handles.pop(task_id, None)
        if handle is not None and not handle.done():
            handle.cancel()
            try:
                await handle
            except asyncio.CancelledError:
                pass
            task.status = "cancelled"
            task.result = {"status": "cancelled", "error": "Subagent cancelled"}
        self._pending_reports.pop(task_id, None)
        return {"task_id": task_id, "status": task.status, "result": task.result}

    async def cancel_all_background(self) -> None:
        handles = list(self._bg_handles.values())
        for handle in handles:
            if not handle.done():
                handle.cancel()
        watchers = list(self._bg_watchers.values())
        for watcher in watchers:
            if not watcher.done():
                watcher.cancel()
        if handles:
            await asyncio.gather(*handles, return_exceptions=True)
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)
        self._bg_handles.clear()
        self._bg_watchers.clear()
        self._pending_reports.clear()

    async def _run_child(
        self,
        task_id: str,
        task_description: str,
        task_type: str,
        context_strategy: str,
        depth: int,
    ) -> Dict[str, Any]:
        from aacode.config import settings
        from .sub_agent import SubAgent

        parent = self.main_agent
        tool_names = self._tool_names(task_type)
        # Parent context tools are always read-only and scoped to this child.
        # Todo tools are intentionally not inherited: children must not mutate
        # the parent's todo list.
        tool_names |= PARENT_CONTEXT_TOOL_NAMES
        try:
            from aacode.utils.tool_schemas import get_all_schemas
            child_schemas = {k: v for k, v in get_all_schemas().items() if k in tool_names}
            tools_hash = fingerprint(child_schemas)
        except Exception:
            tools_hash = None

        model_config = dict(parent.model_config or {})
        if getattr(settings.agent, "subagent_model", ""):
            profile = settings.get_model_profile(settings.agent.subagent_model)
            for key in ("name", "gateway", "base_url", "api_key", "max_tokens", "max_output_tokens"):
                if profile.get(key) is not None:
                    model_config[key] = profile[key]
        child_caller = parent._create_model_caller(model_config, tool_names)

        child_tools = {
            name: func for name, func in parent.tools.items()
            if name in tool_names and name not in ("delegate_task", "create_sub_agent")
        }

        child_context = copy.copy(settings.context)
        child_context.task_input_token_budget = int(
            getattr(settings.agent, "subagent_input_token_budget", 0) or 0
        )
        child_context.task_output_token_budget = int(
            getattr(settings.agent, "subagent_output_token_budget", 0) or 0
        )

        profile = settings.get_model_profile(model_config.get("name"))
        route = {
            "provider": str(profile.get("name") or "").split("-", 1)[0],
            "model": str(profile.get("name") or ""),
            "context_window": int(profile.get("context_window") or settings.context.max_context_length or 1_000_000),
            "max_output_tokens": int(profile.get("max_output_tokens") or profile.get("max_tokens") or 0),
            "pricing": profile.get("pricing") if isinstance(profile.get("pricing"), dict) else None,
        }

        from aacode.utils.session_manager import SessionManager
        child_manager = SessionManager(parent.project_path)
        parent_session = getattr(parent.session_manager, "current_session_id", None) or "session"
        child_session_id = await child_manager.create_session(
            task_description, title=f"[subagent] {task_description[:60]}"
        )

        from aacode.core.subagent_context import build_parent_context_reader
        from aacode.tools.history_tools import HistoryTools
        from aacode.utils.tool_registry import get_global_registry
        from aacode.utils.tool_schemas import get_schema

        parent_reader = build_parent_context_reader(parent)
        own_history = HistoryTools(parent.project_path)
        own_history.attach_session_manager(child_manager)
        for name in ("search_history", "read_history", "list_sessions", *sorted(TODO_TOOL_NAMES)):
            child_tools.pop(name, None)
        child_tools["search_history"] = own_history.search_history
        child_tools["read_history"] = own_history.read_history
        child_tools["search_parent_history"] = parent_reader.search_parent_history
        child_tools["read_parent_history"] = parent_reader.read_parent_history
        child_tools["get_parent_summary"] = parent_reader.get_parent_summary
        registry = get_global_registry()
        for name in PARENT_CONTEXT_TOOL_NAMES:
            schema = get_schema(name)
            if schema is not None:
                registry.register(child_tools[name], schema)

        extra_context = ""
        if context_strategy == "shared" and self.context_manager is not None:
            try:
                extra_context = await self.context_manager.get_context()
            except Exception:
                extra_context = ""
        elif context_strategy == "minimal" and self.context_manager is not None:
            try:
                extra_context = await self.context_manager.get_compact_context()
            except Exception:
                extra_context = ""
        brief = parent_reader.get_parent_summary()
        prompt = f"{brief}\n\n## Assigned Task\n{task_description}"
        if extra_context:
            prompt = f"{prompt}\n\nProject context:\n{extra_context[:6000]}"

        child = SubAgent(
            agent_id=f"sub_{task_type}_{task_id}",
            system_prompt=(
                f"You are a focused {task_type} sub-agent. Complete the assigned task and "
                "return a concise result. Do not delegate further. Use the available tools "
                "only as needed, and stop when the task is complete."
            ),
            model_caller=child_caller,
            tools=child_tools,
            context_manager=self.context_manager,
            parent_agent_id=parent.agent_id,
            project_path=parent.project_path,
            context_config=child_context,
            route_context=route,
            session_manager=child_manager,
            usage_meta={
                "source": "subagent",
                "session_id": child_session_id,
                "parent_session_id": parent_session,
                "task_id": task_id,
                "model": model_config.get("name"),
                "gateway": model_config.get("gateway"),
                "tools_hash": tools_hash,
            },
            max_iterations=int(getattr(settings.agent, "max_sub_agent_iterations", 30) or 30),
        )
        self.sub_agents[task_id] = child

        timeout = int(getattr(settings.agent, "subagent_timeout_seconds", 600) or 600)
        result = await asyncio.wait_for(child.execute(prompt), timeout=timeout)

        child_usage = result.get("usage") or {}
        try:
            parent.session_manager.record_subagent_usage(child_usage)
        except Exception:
            pass

        final_text = (
            result.get("final_thought")
            or result.get("message")
            or result.get("error")
            or ""
        )
        final_text = str(final_text)
        spill_path = None
        if len(final_text) > 12000:
            try:
                from aacode.utils.context_policy import spill_text
                path = spill_text(
                    parent.project_path,
                    parent_session,
                    task_id,
                    final_text,
                    label="subagent",
                )
                if path:
                    spill_path = str(path)
                    final_text = final_text[:8000] + (
                        f"\n\n[... subagent output truncated; full result: {path} ...]"
                    )
            except Exception:
                final_text = final_text[:12000] + "\n[... subagent output truncated ...]"

        return {
            "status": result.get("status", "completed"),
            "result": final_text,
            "iterations": result.get("iterations"),
            "usage": result.get("usage") or {},
            "structured": result.get("structured"),
            "session_id": child_session_id,
            "spill_path": spill_path,
            "depth": depth,
        }

    async def _prepare_subagent_context(self, strategy: str) -> str:
        """Compatibility helper retained for external callers."""
        if strategy == "isolated":
            return ""
        if strategy == "shared" and self.context_manager is not None:
            try:
                return await self.context_manager.get_context()
            except Exception:
                return ""
        if strategy == "minimal" and self.context_manager is not None:
            try:
                return await self.context_manager.get_compact_context()
            except Exception:
                return ""
        return ""

    async def _notify_main_agent(self, task: AgentTask) -> None:
        print(style(t("multi.task_done", id=task.id), fg=BLUE))
