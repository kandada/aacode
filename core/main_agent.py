# Copyright (c) 2024-2026 xiefujin <490021684@qq.com>
# Licensed under GNU GPLv3, see LICENSE file for full license terms.

# 主Agent
# core/main_agent.py
"""
主Agent实现，负责协调任务和委托子任务
"""

import asyncio
import json
import re
import sys
import uuid
from aacode.i18n import t
from aacode.utils.anthropic_thinking import (
    THINKING_MODE_ADAPTIVE,
    is_thinking_mode_rejected,
    next_thinking_mode,
    thinking_kwargs_for_mode,
)
from aacode.utils.colors import style, RED, GREEN, BLUE
from aacode.utils.session_manager import SessionMessage
from aacode.utils.thinking_extractor import OpenAIThinkingExtractor
from aacode.utils.usage_tracker import normalize_anthropic_usage, normalize_openai_usage
from aacode.utils.token_usage import fingerprint, cache_hit_rate, usage_cost
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Any, Optional
import os
import ast
import subprocess
import openai
import anthropic

# ─── 流式输出架构说明 ───────────────────────────────────────────
# 
# 数据流：Python stdout → Rust read_line() → Tauri emit → 前端 JS
#
# 两种输出模式（由 _is_tty 决定）：
#   1. TTY 模式（CLI 终端直接运 lines）：
#      - print(text, end="") 逐字追加，不加换 lines，终端实时显示
#      -  user在终端直接看到流式输出
#
#   2. 管道模式（Tauri 桌面客户端通过子进程调 with ）：
#      - Rust 端 with  read_line() 按 lines读取 stdout
#      - read_line() 需要 \n 才能返回一 lines，所以 print(text) 必须加换 lines
#      - 但模型 token 本身可能包含 \n（如表格 lines间换 lines），这个 \n 会和
#        print 加的 \n 混淆，导致 Rust 端无法区分
#      - 解决方案：_stream_print 在管道模式下将 token 中的 \n 转义为 \x00，
#        Rust 端 read_line 后 trim 掉 print 加的 \n，再将 \x00 还原为 \n
#      - 这样前端收到的 content 就是模型的原始 token，换 lines信息不失真
#
# 系统日志 lines（如 "🤖 模型思考中"、"📋 Observation:" 等）：
#   - 直接 with  print() 输出，不经过 _stream_print
#   - Rust 端 trim 后发送给前端，前端通过 emoji 前缀识别并加 \n 分 lines
#   - 注意：不要 with  _stream_print 输出系统标记 lines，否则 \x00 转义会干扰前端识别
#
# ⚠️ 重要：不要修改 TTY 模式下的 end=""  lines为，这是终端流式显示所必需的
# ⚠️ 重要：不要去掉管道模式下的 \x00 转义，否则表格等多 lines内容会渲染失败
# ─────────────────────────────────────────────────────────────────

_is_tty = sys.stdout.isatty()
_JSON_EVENTS = os.getenv("AACODE_JSON_EVENTS") == "1"
_ANSI_RE = __import__("re").compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

def _stream_print(text, newline_after=False, kind="text"):
    """
    流式输出模型 token。
    
    - TTY 模式：逐字追加（end=""），终端实时显示
    - 管道模式：token 中 \\n 转义为 \\x00 后 print（带换 lines），
      Rust read_line() 读取后还原 \\x00 → \\n，去掉 print 加的末尾 \\n
    
    Only for model streaming token output. System marker lines (emoji prefix) should use print() directly.
    """
    if _JSON_EVENTS:
        try:
            text = _ANSI_RE.sub("", str(text))
            print(json.dumps({"type": "text_delta", "kind": kind, "text": text}, ensure_ascii=False), flush=True)
        except Exception:
            pass
        return
    if _is_tty:
        print(text, end="", flush=True)
    else:
        # 管道模式：转义 token 中的 \n 为 \x00，避免和 print 自动加的 \n 混淆
        # Rust 端 read_line() 读到一 lines后：trim 末尾 \n → 还原 \x00 → \n → 发送给前端
        escaped = text.replace('\n', '\x00')
        print(escaped, flush=True)
    if newline_after and _is_tty:
        print()

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from core.agent import BaseAgent
    from core.react_loop import AsyncReActLoop, ContextOverflowError, EmptyModelResponseError, ModelSwitchError
    from core.multi_agent import MultiAgentSystem
    from core.prompts import SYSTEM_PROMPT_FOR_MAIN_AGENT
    from tools.atomic_tools import AtomicTools
    from tools.code_tools import CodeTools
    from tools.sandbox_tools import SandboxTools
    from tools.web_tools import WebTools
    from tools.todo_tools import TodoTools
    from utils.mcp_manager import MCPManager
    from utils.session_manager import SessionManager
    from utils.tool_registry import get_global_registry
    from utils.tool_schemas import get_all_schemas, get_schema
    from tools.skills_tools import SkillsManager, SkillInfo
    from tools.multimodal_tools import MultimodalTools, get_multimodal_tools_schema
    from tools.browser_tools import FastbrowserTools
    from tools.history_tools import HistoryTools
    from core.sub_agent import SubAgent
    from config import settings
else:
    from .agent import BaseAgent
    from .react_loop import AsyncReActLoop, ContextOverflowError, EmptyModelResponseError, ModelSwitchError
    from .multi_agent import MultiAgentSystem
    from .prompts import SYSTEM_PROMPT_FOR_MAIN_AGENT
    from ..tools.atomic_tools import AtomicTools
    from ..tools.code_tools import CodeTools
    from ..tools.sandbox_tools import SandboxTools
    from ..tools.web_tools import WebTools
    from ..tools.todo_tools import TodoTools
    from ..utils.mcp_manager import MCPManager
    from ..utils.session_manager import SessionManager
    from ..utils.tool_registry import get_global_registry
    from ..utils.tool_schemas import get_all_schemas, get_schema
    from ..tools.skills_tools import SkillsManager, SkillInfo
    from ..tools.multimodal_tools import MultimodalTools, get_multimodal_tools_schema
    from ..tools.browser_tools import FastbrowserTools
    from ..tools.history_tools import HistoryTools
    from .sub_agent import SubAgent
    from ..config import settings


CORE_TOOL_NAMES = {
    "list_tool_schemas", "get_tool_schema", "call_tool",
    "run_shell", "run_skills", "delegate_task",
    "collect_tasks", "get_task_status", "cancel_task",
    "add_todo_item", "mark_todo_completed", "update_todo_item",
    "get_todo_summary", "list_todo_files", "add_execution_record",
    "search_history", "read_history",
}
WEB_TOOL_NAMES = {
    "search_web", "fetch_url", "fetch_rendered",
    "browser_call", "browser_tools", "ax_act",
}
MEDIA_TOOL_NAMES = {
    "understand_image", "understand_video",
    "understand_ui_design", "analyze_image_consistency", "read_image",
}
# High-intent, small-schema media tools exposed by the auto profile when media
# capability is available. Larger/low-frequency media tools stay behind
# call_tool discovery.
LIGHT_MEDIA_TOOL_NAMES = {"understand_image", "read_image"}
MCP_TOOL_NAMES = {"list_mcp_tools", "call_mcp_tool", "get_mcp_status"}


def select_tool_names(profile: str = "auto", enable_media: bool = True, enable_mcp: bool = True) -> set:
    """Select the model-facing tool schemas for this session.

    The active list is stable for the session so the provider prefix cache and
    tool declarations do not churn. ``full`` keeps every schema; ``core`` is
    the minimal coding loop; ``auto`` adds web tools but leaves heavy media/MCP
    schemas opt-in.
    """
    profile = (profile or "auto").lower()
    if profile == "core":
        return set(CORE_TOOL_NAMES)
    if profile == "auto":
        # Everyday coding: core + lightweight web tools + only the high-intent
        # media tools with small schemas. Browser/heavy-media/MCP stay opt-in.
        names = set(CORE_TOOL_NAMES | {"search_web", "fetch_url", "fetch_rendered"})
        if enable_media:
            names |= LIGHT_MEDIA_TOOL_NAMES
        return names
    names = set(CORE_TOOL_NAMES | WEB_TOOL_NAMES)
    if enable_mcp:
        names |= MCP_TOOL_NAMES
    if profile == "web":
        return names
    if profile == "full":
        if enable_media:
            names |= MEDIA_TOOL_NAMES
        names |= MCP_TOOL_NAMES
        return names
    # Unknown profile names fall back to the safe auto set.
    names = set(CORE_TOOL_NAMES | {"search_web", "fetch_url", "fetch_rendered"})
    if enable_media:
        names |= LIGHT_MEDIA_TOOL_NAMES
    return names


def _make_anthropic_client(api_key: str, base_url: str):
    """构造 AsyncAnthropic 客户端，屏蔽 ANTHROPIC_AUTH_TOKEN 环境变量泄漏。

    anthropic SDK 在 init 时会把 env var ``ANTHROPIC_AUTH_TOKEN`` 缓存进
    ``auth_headers`` 当作 Bearer token，与 ``api_key`` 参数**同时**发送
    （``X-Api-Key`` + ``Authorization: Bearer``）。若用户同台机器上曾配过
    其他 provider（如 Aliyun）的 env var，值不是当前 provider 的 key，
    会导致 SDK 在调用 DeepSeek / 其它 provider 时被认证拒掉。

    测试覆盖：``tests/test_anthropic_auth_isolation.py``。
    """
    saved = os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
    try:
        client = anthropic.AsyncAnthropic(api_key=api_key, base_url=base_url)
    finally:
        if saved is not None:
            os.environ["ANTHROPIC_AUTH_TOKEN"] = saved
    return client


def _format_anthropic_messages(messages: List[Dict]) -> tuple[str, List[Dict]]:
    """Convert the internal OpenAI-shaped history into Anthropic messages.

    Anthropic requires every ``tool_use`` block to be answered by the *same*
    immediately-following user message.  The ReAct loop stores one ``role:
    tool`` message per result, so a two-tool turn becomes two consecutive user
    messages if converted naively.  Anthropic-compatible providers (DeepSeek,
    MiniMax, ...) reject that on the next iteration with::

        tool_use ids were found without tool_result blocks immediately after

    Group all consecutive tool results into one user message instead.  Multiple
    internal system messages are folded into the single top-level ``system``
    field, preserving their order.
    """
    system_parts: List[str] = []
    formatted: List[Dict[str, Any]] = []
    pending_tool_results: List[Dict[str, Any]] = []

    def flush_tool_results() -> None:
        if pending_tool_results:
            formatted.append({"role": "user", "content": pending_tool_results.copy()})
            pending_tool_results.clear()

    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content", "")
        if role == "system":
            if content:
                system_parts.append(str(content))
            continue
        if role == "tool":
            pending_tool_results.append({
                "type": "tool_result",
                "tool_use_id": msg.get("tool_call_id", ""),
                "content": content if isinstance(content, list) else (str(content) if content else ""),
            })
            continue

        flush_tool_results()
        if role == "assistant":
            tool_calls = msg.get("tool_calls", [])
            if tool_calls:
                blocks: List[Dict[str, Any]] = []
                if content:
                    blocks.append({"type": "text", "text": str(content)})
                for tc in tool_calls:
                    func = tc.get("function", {})
                    args = func.get("arguments", "{}")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except json.JSONDecodeError:
                            args = {}
                    blocks.append({
                        "type": "tool_use",
                        "id": tc.get("id", ""),
                        "name": func.get("name", ""),
                        "input": args,
                    })
                formatted.append({"role": "assistant", "content": blocks})
            elif content:
                formatted.append({"role": "assistant", "content": str(content)})
            continue
        if content:
            formatted.append({
                "role": "user",
                "content": content if isinstance(content, list) else str(content),
            })

    flush_tool_results()
    return "\n\n".join(system_parts), formatted


class MainAgent(BaseAgent):
    """主Agent，负责复杂任务分解和协调"""

    # 会话级 per-model thinking 模式缓存。
    # 命中记录后该模型不再尝试更高优先级的模式。
    # 进程重启或新会话自动清空（最坏代价：每个模型第一次请求一次重试）。
    _anthropic_thinking_cache: Dict[str, str] = {}

    def __init__(
        self,
        project_path: Path,
        context_manager: Any,
        safety_guard: Any,
        model_config: Dict,
        init_instructions: str = "",
        **kwargs,
    ):

        # Resolve the exact route before creating the caller so prompt/tool
        # fingerprints use the same model metadata as the requests.
        self.model_config = model_config
        self.event_callback = None
        self.model_profile = settings.get_model_profile(model_config.get("name"))
        try:
            from aacode.tools.multimodal_tools import effective_multimodal_capabilities
            multimodal_caps = effective_multimodal_capabilities()
        except Exception:
            multimodal_caps = {}
        media_capable = bool(
            getattr(settings.tools, "enable_media_tools", True)
            and (
                self.model_config.get("multimodal")
                or self.model_profile.get("multimodal")
                or any(multimodal_caps.get(k) for k in ("image", "video", "audio", "pdf"))
            )
        )
        self.active_tool_names = select_tool_names(
            getattr(settings.tools, "tool_profile", "auto"),
            media_capable,
            bool(getattr(settings.tools, "enable_mcp_tools", True)),
        )
        # read_image depends on the routed main model's image input, not on the
        # dedicated vision model switch. Keep full-profile parity with Rust:
        # main vision model + enable_media_tools advertises read_image even if
        # the separate multimodal/vision service is disabled.
        from aacode.utils.media_content import main_model_image_capable
        main_image = main_model_image_capable(
            {**(self.model_profile or {}), **self.model_config}
        )
        profile_name = str(getattr(settings.tools, "tool_profile", "auto") or "auto").lower()
        if (
            profile_name in ("auto", "full")
            and getattr(settings.tools, "enable_media_tools", True)
            and main_image
        ):
            self.active_tool_names.add("read_image")
        else:
            # A dedicated vision model makes media_capable true and adds
            # light/full MEDIA_TOOL_NAMES in select_tool_names, but read_image
            # depends on the routed main model, not the separate vision service.
            self.active_tool_names.discard("read_image")
        try:
            from aacode.utils.tool_schemas import get_all_schemas as _all_schemas
            _active_schemas = {k: v for k, v in _all_schemas().items() if k in self.active_tool_names}
            self._tools_hash = fingerprint(_active_schemas)
        except Exception:
            self._tools_hash = None
        model_caller = self._create_model_caller(model_config, self.active_tool_names)
        # Optional cheaper summary route. Specifying a model changes only the
        # auxiliary compaction call, never the conversation route.
        self.summary_caller = None
        try:
            summary_model = str(getattr(settings.context, "summary_model", "") or "")
            if summary_model:
                summary_config = settings.get_model_profile(summary_model)
                self.summary_caller = self._create_model_caller(summary_config, set())
        except Exception:
            self.summary_caller = None

        # 先initializedskills_manager，因为_create_tools需要它
        self.skills_manager = SkillsManager(project_path)

        # initialized工具（主Agent有更多工具）
        tools = self._create_tools(project_path, safety_guard)

        super().__init__(
            agent_id="main",
            system_prompt="",  # 先设置为空，稍后更新
            model_caller=model_caller,
            tools=tools,
            context_manager=context_manager,
            max_iterations=kwargs.get("max_iterations", 50),
        )

        # initialized技能（需要在super().__init__之后，因为需要self.tools）
        self._init_skills()

        # 生成 Skills 列表（for 系统提示词）
        skills_list = self.skills_manager.get_skills_list_for_prompt()

        # 系统提示（替换占位符）
        model_display_name = str(
            self.model_config.get("name")
            or (self.model_profile or {}).get("name")
            or "unknown"
        )
        system_prompt = SYSTEM_PROMPT_FOR_MAIN_AGENT.replace(
            "{skills_list}", skills_list
        ).replace("{model_name}", model_display_name)

        # 注入项目目录信息到系统提示词
        system_prompt += f"\n\n## Working Directory\nYour current working directory is: {project_path.absolute()}\nAll file operations should use paths relative to this directory.\nUser skills directory: {self.skills_manager.user_skills_dir}"

        # 自动读取 init.md（如果调用方未传入 init_instructions）
        if not init_instructions or not init_instructions.strip():
            init_file = project_path / "init.md"
            if init_file.exists():
                try:
                    init_instructions = init_file.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    pass

        # 注入 init.md 内容（项目指导原则，静态）
        if init_instructions and init_instructions.strip():
            system_prompt += f"\n\n## Project Init Instructions (init.md)\n{init_instructions}"

        # 注入 Todo 使用说明（静态）
        system_prompt += """

📋 Task Todo List
For simple tasks like just answering a user question, there's no need to create or update a todo list. Check relevant files and analyze quickly before answering.
For complex tasks, please use the todo task list.

Notes:
1. add_todo_item will return a todo_id (e.g., t1, t2), please remember it
2. When marking complete, prefer mark_todo_completed(todo_id="t1"), which is precise and reliable
3. If new task steps are needed, add new Todo items
4. If the task plan changes, update existing Todo items

Example:
add_todo_item(description="Implement authentication API") → returns todo_id: "t1"
mark_todo_completed(todo_id="t1") → precisely marked complete"""

        # 更新系统提示词
        self.system_prompt = system_prompt

        self.project_path = project_path
        self.safety_guard = safety_guard

        # 多Agent系统
        self.multi_agent_system = MultiAgentSystem(self, context_manager)

        # SubAgent注册表
        self.sub_agents: Dict[str, Any] = {}
        self.agent_depth = 0

        # 任务跟踪
        self.tasks: Dict[str, Dict] = {}

        # MCP管理器
        self.mcp_manager = MCPManager(project_path)

        # Skills管理器已经在__init__开头initialized了

        # 会话管理器
        self.session_manager = SessionManager(project_path)
        if hasattr(self, "history_tools"):
            self.history_tools.attach_session_manager(self.session_manager)

        # ReAct循环
        self.react_loop = AsyncReActLoop(
            model_caller=model_caller,
            tools=self.tools,
            context_manager=context_manager,
            max_iterations=kwargs.get("max_iterations", settings.MAX_REACT_ITERATIONS),
            project_path=project_path,
            context_config=settings.context,
        )

    # ------------------------------------------------------------------ #
    #  run_skills  —  统一技能入口，三种模式（仿 fastclaw）
    # ------------------------------------------------------------------ #

    _LIST_MODES = {None, "", "__list__", "list", "--list", "-l", "/list", "ls"}
    _INFO_MODES = {"__info__", "info", "--info", "-i", "/info"}

    async def _run_skills(self, skill_name: str = None, params: dict = None, timeout: int = None) -> str:
        """
        统一技能入口，三种模式：

          1. run_skills("__list__")                        — 列出所有技能
          2. run_skills("__info__", {"skill_name":"pandas"})— 查看技能详情
          3. run_skills("pandas", {"code":"df.describe()"}) — 执行技能

          多函数 skill 在 params 中传 "func":
            run_skills("playwright", {"func":"browser_automation", "url":"..."})

        timeout: 技能执行超时（秒），不指定时走配置 tool_default
        """
        if not hasattr(self, 'skills_manager'):
            return "Error: Skills manager not initialized"
        if not self.skills_manager.loaded_skills:
            self._init_skills()

        params = params or {}
        sname = skill_name.strip() if skill_name else None

        if not sname:
            sname = params.pop("skill_name", None) or params.pop("name", None)
        if sname and isinstance(sname, str):
            sname = sname.strip()

        # ---- help 模式 ----
        if sname == "help":
            return self._run_skills_help()

        # ---- 模式1: 列出全部 skill ----
        if sname in self._LIST_MODES:
            return self._format_skills_list()

        # ---- 模式2: 查看 skill 详情 ----
        if sname in self._INFO_MODES:
            return self._format_skill_detail(params)

        # ---- 模式3: 执行 skill ----
        self._prune_stale_skills()
        if sname not in self.skills_manager.loaded_skills:
            return f"Error: Skill '{skill_name}' not found"
        if sname not in self.skills_manager.enabled_skills:
            return f"Error: Skill '{skill_name}' not enabled"

        func_name = params.pop("func", None)
        # 注入项目路径，让 skill 函数用正确的工作目录解析相对路径
        params.setdefault("_project_path", str(self.skills_manager.project_path.absolute()))

        # 解析超时时间：模型指定 > 配置 tool_default
        if timeout is None:
            timeout = getattr(getattr(settings, 'timeout', None), 'tool_default', 300)
        try:

            exec_coro = self.skills_manager.execute_skill(
                sname, func_name=func_name, **params
            )
            result = await asyncio.wait_for(exec_coro, timeout=timeout)
            if isinstance(result, dict):
                if result.get("success"):
                    result_str = str(result.get("result", result))
                else:
                    result_str = f"Error: {result.get('error', str(result))}"
            else:
                result_str = str(result)

            # 结果过大时截断并存入 .aacode/extracts/
            max_chars = getattr(settings.limits, "skill_max_result_chars", 5000)
            if len(result_str) > max_chars:
                project_root = self.skills_manager.project_path.absolute()
                extracts_dir = project_root / ".aacode" / "extracts"
                extracts_dir.mkdir(parents=True, exist_ok=True)
                file_path = extracts_dir / f"skill_result_{uuid.uuid4().hex[:8]}.txt"
                file_path.write_text(result_str, encoding="utf-8")

                preview = result_str[:2000]
                result_str = (
                    f"Result truncated ({len(result_str)} chars).\n"
                    f"Full content saved to: {file_path}.\n"
                    f"Use run_shell to Grep the file for what you need.\n"
                    f"\n── Preview (2000 chars) ──\n{preview}"
                )

            return result_str

        except asyncio.TimeoutError:
            return f"Skill execution timeout ({timeout}s). The skill took too long to respond."
        except Exception as e:
            return f"Error executing skill '{skill_name}': {str(e)}"

    # ---- 辅助方法 ----

    def _run_skills_help(self) -> str:
        return (
            "run_skills — three modes:\n\n"
            "1. List: run_skills(\"__list__\")\n"
            "2. Info: run_skills(\"__info__\", {\"skill_name\": \"pandas\"})\n"
            "3. Execute: run_skills(\"pandas\", {\"code\": \"df.describe()\"})\n\n"
            "Multi-function skill: pass 'func' in params\n"
            "  run_skills(\"playwright\", {\"func\": \"browser_automation\", \"url\": \"...\"})\n\n"
            "Document skill (SKILL.md only, no script):\n"
            "  __info__ to view description, execute returns the instruction guide — follow its steps with run_shell"
        )

    def _prune_stale_skills(self):
        """清理磁盘上不再存在的 stale skill 缓存"""
        stale = [n for n in self.skills_manager.loaded_skills
                 if not Path(self.skills_manager.loaded_skills[n].skill_dir).exists()]
        for n in stale:
            self.skills_manager.loaded_skills.pop(n, None)
            if n in self.skills_manager.enabled_skills:
                self.skills_manager.enabled_skills.remove(n)

    def _format_skills_list(self) -> str:
        self._prune_stale_skills()
        enabled = self.skills_manager.list_enabled_skills()
        if not enabled:
            return "暂无可用技能"
        lines = ["可用技能列表:"]
        for name in enabled:
            info = self.skills_manager.loaded_skills.get(name)
            if info:
                lines.append(f"- {name}: {info.description}")
        return "\n".join(lines)

    def _format_skill_detail(self, params: dict) -> str:
        self._prune_stale_skills()
        target = params.get("skill_name") or params.get("name") or ""
        if not target:
            return "Error: skill_name is required for __info__ mode"
        if target not in self.skills_manager.loaded_skills:
            return f"Error: Skill '{target}' not found"
        self.skills_manager._load_full_instruction(target)
        info = self.skills_manager.loaded_skills[target]
        if info.full_md_content:
            return info.full_md_content
        return f"Skill: {target}\nDescription: {info.description}"

    def _init_skills(self):
        """初始化 skills——从 SKILL.md 自动发现，不依赖 yaml，不注册 per-function 工具"""
        if not settings.skills.enabled:
            print(t("skills.disabled"))
            return

        if not settings.skills.auto_discover:
            print(t("skills.auto_discover_disabled"))
            return

        discovered = self.skills_manager.discover_skills(load_full_instructions=False)
        if not discovered:
            print(t("skills.none_found"))
            return

        print(style(t("skills.discovered", count=len(discovered)), fg=BLUE))

        for skill_name, skill_info in discovered.items():
            desc = (
                skill_info.description[:50] + "..."
                if len(skill_info.description) > 50
                else skill_info.description
            )
            print(t("skills.skill_item", name=skill_name, desc=desc))

        # 自动启用所有发现的 skill
        enabled = list(discovered.keys())
        self.skills_manager.enable_skills(enabled)
        print(style(t("skills.enabled_count", count=len(enabled)), fg=GREEN))
        enabled_list = self.skills_manager.list_enabled_skills()
        print(style(t("skills.enabled_list", count=len(enabled_list), list=', '.join(enabled_list)), fg=GREEN))

        # 预加载所有技能的完整信息（供 __info__ 和 execute 使用）
        for skill_name in enabled_list:
            self.skills_manager._load_full_instruction(skill_name)

        print(style(t("skills.registered_tools", count=len(enabled_list)), fg=GREEN))

    @staticmethod
    def _is_retryable_model_error(e: Exception) -> bool:
        if isinstance(e, EmptyModelResponseError):
            return True
        try:
            import httpx
            if isinstance(e, (
                httpx.RemoteProtocolError, httpx.ReadError,
                httpx.ConnectError, httpx.TimeoutException,
            )):
                return True
        except ImportError:
            pass
        try:
            import openai as oai
            if isinstance(e, (
                oai.APIConnectionError, oai.APITimeoutError,
                oai.InternalServerError, oai.RateLimitError,
            )):
                return True
            if isinstance(e, oai.APIStatusError):
                return getattr(e, 'status_code', 0) >= 500
        except ImportError:
            pass
        return False

    def _create_model_caller(self, model_config: Dict, tool_names: Optional[set] = None):
        """创建模型调 with 器（支持流式输出、多网关、原生 Function Calling）"""

        from aacode.utils.tool_adapter import to_openai_tools, to_anthropic_tools
        from aacode.utils.tool_schemas import get_all_schemas

        _all_schemas = get_all_schemas()
        if tool_names is not None:
            _all_schemas = {k: v for k, v in _all_schemas.items() if k in tool_names}
        _openai_tools = None
        _anthropic_tools = None
        if _all_schemas:
            _openai_tools = to_openai_tools(_all_schemas)
            _anthropic_tools = to_anthropic_tools(_all_schemas)

        async def model_caller(messages: List[Dict], purpose: str = "chat") -> Dict[str, Any]:
            """调 with 模型，返回 {"text": str, "tool_calls": list, "usage": ...}"""
            gateway = model_config.get("gateway", "openai")
            native_tools = _anthropic_tools if gateway == "anthropic" else _openai_tools
            if purpose == "summary":
                native_tools = None
            call_config = dict(model_config)
            if purpose == "summary":
                call_config["max_tokens"] = max(256, int(getattr(settings.context, "summary_max_tokens", 2000) or 2000))

            # 重试机制：网络瞬断、协议错误、5xx等自动重试
            _max_retries = 3
            _last_exc = None
            for _retry in range(_max_retries):
                try:
                    # 使 with 提供的配置创建客户端
                    api_key = (
                        model_config.get("api_key")
                        or os.getenv("LLM_API_KEY")
                        or os.getenv("OPENAI_API_KEY")
                    )
                    base_url = (
                        model_config.get("base_url")
                        or os.getenv("LLM_API_URL")
                        or os.getenv("OPENAI_BASE_URL")
                    )
                    model_name = (
                        model_config.get("name")
                        or os.getenv("LLM_MODEL_NAME", "deepseek-chat")
                        or "deepseek-chat"
                    )
                    gateway = model_config.get("gateway", "openai")

                    if not api_key:
                        # API Key 未设置，抛出异常让 react_loop 显示错误
                        error_msg = "❌ API Key not configured! Please configure the API Key in client Settings, or run 'aacode init' to set it up."
                        print(error_msg)
                        raise RuntimeError(error_msg)

                    # 确保base_url不为None，根据模型名称和网关类型设置默认URL
                    if not base_url:
                        model_lower = model_name.lower() if model_name else ""
                        if gateway == "anthropic":
                            # 根据模型选择正确的Anthropic兼容端点
                            if "minimax" in model_lower:
                                base_url = "https://api.minimax.chat/anthropic"
                            elif "deepseek" in model_lower:
                                base_url = "https://api.deepseek.com/anthropic"
                            elif "kimi" in model_lower or "moonshot" in model_lower:
                                base_url = "https://api.moonshot.cn/anthropic"
                            elif "claude" in model_lower:
                                base_url = "https://api.anthropic.com"
                            else:
                                base_url = "https://api.anthropic.com"
                        else:
                            if "minimax" in model_lower:
                                base_url = "https://api.minimax.chat/v1"
                            elif "deepseek" in model_lower:
                                base_url = "https://api.deepseek.com/v1"
                            elif "kimi" in model_lower or "moonshot" in model_lower:
                                base_url = "https://api.moonshot.cn/v1"
                            elif "claude" in model_lower:
                                base_url = "https://api.openai.com/v1"
                            else:
                                base_url = "https://api.openai.com/v1"

                    # 根据网关类型创建客户端
                    if gateway == "anthropic":
                        result = await self._call_anthropic_api(
                            api_key, base_url, model_name, messages, call_config,
                            tools=native_tools,
                        )
                    else:
                        result = await self._call_openai_api(
                            api_key, base_url, model_name, messages, call_config,
                            tools=native_tools,
                        )
                    if purpose != "summary" and not result.get("tool_calls"):
                        text = result.get("text") or ""
                        if not str(text).strip():
                            raise EmptyModelResponseError(
                                "provider returned neither text nor tool calls"
                            )
                    return result
                except asyncio.CancelledError:
                    raise
                except Exception as _inner:
                    _last_exc = _inner
                    if _retry + 1 < _max_retries and self._is_retryable_model_error(_inner):
                        _delay = 2 ** _retry
                        print(f"⚠️  Model API error (attempt {_retry+1}/{_max_retries}), retrying in {_delay}s: [{type(_inner).__name__}] {_inner}")
                        await asyncio.sleep(_delay)
                    else:
                        break

            e = _last_exc
            if self._is_context_overflow_error(e):
                raise ContextOverflowError(str(e)) from e
            error_msg = f"Model call failed: [{type(e).__name__}] {str(e)}"
            print(style(f"\n❌ {error_msg}", fg=RED, bold=True))

            # 检查是否为认证错误
            error_str = str(e).lower()
            if (
                "401" in error_str
                or "authentication" in error_str
                or "invalid api key" in error_str
            ):
                print("\n🔑 API authentication failed! Check:")
                print("1. Is API key correct")
                print("2. Is LLM_API_KEY env var set")
                print("3. Does API key have proper permissions")
                print("4. Is API service available")
                print("\n💡 Suggestions:")
                print("- Run `export LLM_API_KEY=your_api_key`")
                print("- Check if API key is expired or revoked")
                print("- Verify API endpoint is correct")
                raise RuntimeError(f"API authentication failed: {error_msg}")

            # 检查是否为网络错误
            elif (
                "connection" in error_str
                or "timeout" in error_str
                or "network" in error_str
            ):
                print("\n🌐 Network connection failed! Check:")
                print("1. Is network working")
                print("2. Is API endpoint reachable")
                print("3. Firewall or proxy settings")
                print("\n💡 Suggestions:")
                print("- Check network connection")
                print("- Verify API service URL is correct")
                print("- Try `curl` to test API endpoint")
                raise RuntimeError(f"Network connection failed: {error_msg}")

            # 检查是否为配额错误
            elif (
                "quota" in error_str
                or "limit" in error_str
                or "rate limit" in error_str
            ):
                print("\n📊 API quota or limit error! Check:")
                print("1. Is API quota exhausted")
                print("2. Is rate limit reached")
                print("3. Is account balance sufficient")
                print("\n💡 Suggestions:")
                print("- Check API usage")
                print("- Wait for quota reset")
                print("- Upgrade API plan")
                raise RuntimeError(f"API quota error: {error_msg}")

            # 其他错误，提供通用建议
            else:
                print("\n⚠️  Model call error! Check:")
                print("1. API service status")
                print("2. Is model name correct")
                print("3. Are request parameters valid")
                print("\n💡 Suggestions:")
                print("- Check error details")
                print("- Check API documentation")
                print("- Contact technical support")
                raise RuntimeError(f"Model call error: {error_msg}")

        return model_caller

    @staticmethod
    def _is_context_overflow_error(error: Exception) -> bool:
        text = str(error).lower()
        markers = (
            "context length",
            "context window",
            "maximum context",
            "too many tokens",
            "prompt is too long",
            "reduce the length",
            "input is too long",
            "exceeds the model",
            "context_length_exceeded",
            "token limit",
        )
        return any(marker in text for marker in markers)

    async def _call_openai_api(
        self,
        api_key: str,
        base_url: str,
        model_name: str,
        messages: List[Dict],
        model_config: Dict,
        tools: Optional[List[Dict]] = None,
    ) -> Dict[str, Any]:
        """调 with OpenAI兼容API，返回 {"text": str, "tool_calls": list}"""
        client = openai.AsyncOpenAI(api_key=api_key, base_url=base_url)

        # Default: render attachment markers as neutral project references only.
        # Do not inject base64/native media automatically; the model decides via
        # multimodal tools whether visual inspection is needed.
        from aacode.utils.media_content import render_messages_for_model, expand_tool_media_messages
        messages = render_messages_for_model(messages)
        from aacode.utils.media_content import image_max_bytes_for, main_model_image_capable
        merged_model_cfg = {**(self.model_profile or {}), **(model_config or {})}
        capabilities = {"image": main_model_image_capable(merged_model_cfg)}
        messages = expand_tool_media_messages(
            messages,
            "openai",
            project_path=self.project_path,
            capabilities=capabilities,
            max_image_bytes=image_max_bytes_for(merged_model_cfg),
        )
        # 确保消息格式正确
        formatted_messages = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            entry = {"role": role, "content": content}
            if "tool_calls" in msg:
                entry["tool_calls"] = msg["tool_calls"]
            if "tool_call_id" in msg:
                entry["tool_call_id"] = msg["tool_call_id"]
            if "reasoning_content" in msg:
                entry["reasoning_content"] = msg["reasoning_content"]
            if role and (content or msg.get("tool_calls") or msg.get("tool_call_id")):
                formatted_messages.append(entry)

        # 处理不同模型的temperature限制
        temperature = model_config.get("temperature", 0.1)
        model_lower = model_name.lower() if model_name else ""
        # Kimi模型只接受temperature=1
        if "kimi" in model_lower or "moonshot" in model_lower:
            temperature = 1.0

        # 流式输出
        if _is_tty and not _JSON_EVENTS:
            _stream_print(style(t("model.thinking"), fg=BLUE))
        full_response = ""
        tool_calls_accumulator: Dict[int, Dict[str, str]] = {}
        self._tool_call_progress: Dict[int, Dict] = {}

        create_kwargs: dict = {
            "model": model_name,
            "messages": formatted_messages,
            "temperature": temperature,
            "max_tokens": model_config.get("max_tokens", 96000),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            create_kwargs["tools"] = tools
            create_kwargs["tool_choice"] = "auto"

        try:
            stream = await client.chat.completions.create(**create_kwargs)
        except Exception as exc:
            # Some OpenAI-compatible gateways reject stream_options. Retry
            # without it; usage will be unavailable for those gateways.
            message = str(exc).lower()
            unsupported = (
                "stream_options",
                "include_usage",
                "unexpected keyword",
                "extra inputs",
            )
            if not any(term in message for term in unsupported):
                raise
            create_kwargs.pop("stream_options", None)
            stream = await client.chat.completions.create(**create_kwargs)

        # ─── 流式响应处理 ───
        thinking_extractor = OpenAIThinkingExtractor()
        thinking_printed = False
        thinking_content = ""
        last_finish_reason = None
        last_usage = None
        async for chunk in stream:
            if getattr(chunk, "usage", None):
                last_usage = chunk.usage
            # With include_usage, the final chunk carries usage and may have
            # no choices. Never index into an empty choices list.
            if not chunk.choices:
                continue
            if chunk.choices[0].finish_reason:
                last_finish_reason = chunk.choices[0].finish_reason
            delta = chunk.choices[0].delta
            if delta is None:
                continue
            # 通过统一提取器拆出 thinking / content，兼容 reasoning_content / thinking 字段
            # 以及 <think>...</think> 标签内嵌三种格式
            think_chunk, content_chunk = thinking_extractor.feed(delta)
            if think_chunk:
                if not thinking_printed:
                    print("💭 Thinking process:", flush=True)
                    thinking_printed = True
                thinking_content += think_chunk
                _stream_print(think_chunk, kind="thinking")
            # 处理正常内容
            if content_chunk:
                if thinking_printed:
                    thinking_printed = False
                    # thinking 段完成，把累积的干净 reasoning 内容发往前端（在 "Thought:" 之前发出）
                    if not _is_tty and thinking_content:
                        import json as _json
                        print(_json.dumps({"type": "seg_content", "seg": "thinking", "content": thinking_content}), flush=True)
                    print("\nThought: ", end="", flush=True) if _is_tty else print("Thought: ", flush=True)
                full_response += content_chunk
                _stream_print(content_chunk)
            # 处理 tool_calls (流式累积，延迟打印以避免与 content token 交叉)
            if delta.tool_calls:
                for tc_delta in delta.tool_calls:
                    idx = tc_delta.index
                    if idx not in tool_calls_accumulator:
                        tool_calls_accumulator[idx] = {
                            "id": "",
                            "function_name": "",
                            "function_arguments": "",
                        }
                    acc = tool_calls_accumulator[idx]
                    if idx not in self._tool_call_progress:
                        self._tool_call_progress[idx] = {"name": "", "last_report": 0, "_name_printed": False}
                    progress = self._tool_call_progress[idx]
                    if tc_delta.id:
                        acc["id"] = tc_delta.id
                    if tc_delta.function:
                        if tc_delta.function.name:
                            acc["function_name"] += tc_delta.function.name
                            progress["name"] += tc_delta.function.name
                            if not progress["_name_printed"]:
                                progress["_name_printed"] = True
                                if not _is_tty:
                                    import json as _json
                                    fn = progress["name"]
                                    print(_json.dumps({"type": "tool_progress", "state": "building", "name": fn, "chars": 0}), flush=True)
                        if tc_delta.function.arguments:
                            chunk = tc_delta.function.arguments
                            acc["function_arguments"] += chunk
                            current_len = len(acc["function_arguments"])
                            if current_len - progress["last_report"] >= 500:
                                fn = progress["name"] or "?"
                                progress["last_report"] = current_len - (current_len % 500)
                                if not _is_tty:
                                    import json as _json
                                    print(_json.dumps({"type": "tool_progress", "state": "building", "name": fn, "chars": current_len}), flush=True)

        if _is_tty:
            print()  # CLI newline

        # ─── flush 标签解析器残余缓冲（处理标签跨 chunk 切分时最后一截被 hold-back 的内容）───
        tail_think, tail_content = thinking_extractor.finalize()
        if tail_think:
            thinking_content += tail_think
        if tail_content:
            full_response += tail_content

        if not _is_tty:
            if full_response:
                # thought 段完成，把累积的干净内容发往前端
                # 剥离末尾的 action 声明行（仅匹配严格格式），避免与系统打印的 🛠️ Action: 重复
                # 只匹配 "Action: <小写工具名>" + 可选 "Action Input: ..."，且必须出现在文本末尾
                _clean = full_response
                _m = re.search(
                    r'\n+Action:\s+[a-z][a-z0-9_-]*\s*(?:\nAction Input:\s*.*?)?\s*$',
                    _clean
                )
                if _m:
                    _clean = _clean[:_m.start()].strip()
                _clean = re.sub(r'\n{3,}', '\n\n', _clean)
                import json as _json
                print(_json.dumps({"type": "seg_content", "seg": "thought", "content": _clean}), flush=True)
            else:
                # 即使 full_response 为空也发 seg_content，让前端知道 thought 段已完成
                import json as _json
                print(_json.dumps({"type": "seg_content", "seg": "thought", "content": ""}), flush=True)

        # ─── 构建 tool_calls 列表 ───
        tool_calls_list = []
        for idx in sorted(tool_calls_accumulator.keys()):
            tc = tool_calls_accumulator[idx]
            if tc["function_name"]:
                tool_calls_list.append({
                    "id": tc["id"],
                    "name": tc["function_name"],
                    "arguments": tc["function_arguments"],
                })

        # ─── 检测 API 截断 ───
        if last_finish_reason == "length":
            warning = "\n\n[⚠️ WARNING: API response was truncated (max_tokens limit reached). "
            if tool_calls_list:
                invalid_tool_names = []
                for tc in tool_calls_list:
                    args = tc.get("arguments", "")
                    if isinstance(args, str):
                        try:
                            json.loads(args)
                        except json.JSONDecodeError:
                            invalid_tool_names.append(tc.get("name", "unknown"))
                if invalid_tool_names:
                    warning += f"Tool call arguments incomplete ({', '.join(invalid_tool_names)}). "
            warning += "Reduce content per request or increase max_tokens in config.]"
            full_response += warning

        # ─── 工具调用信息输出（流结束后统一打印，避免与 content token 交叉导致 segment 错位） ──
        if not _is_tty and tool_calls_list:
            import json as _json
            for tc in tool_calls_list:
                name = tc["name"]
                args = tc["arguments"]
                # 发送 tool_progress done 事件，让前端清除进度指示器
                print(_json.dumps({"type": "tool_progress", "state": "done", "name": name}), flush=True)
                # 用 \x00 转义内嵌换行，保持单行输出 → Rust 还原为 \n → 前端收到完整单 segment
                print(f"🛠️ Action: {name}\x00Action Input: {args}", flush=True)

        # ─── thinking 内容与正文分离返回 ───
        # reasoning_content 由独立的字段承载，不拼接到 content 中
        # 这样 session JSON 中 content 保持干净，reasoning 在 reasoning_content 字段中
        if thinking_content:
            clean_response = full_response.lstrip('\n')
            thinking_prefixes = [
                r'^Thought[:\s\n]*', r'^THINKING[:\s\n]*', r'^thinking[:\s\n]*', r'^reasoning[:\s\n]*',
            ]
            for pat in thinking_prefixes:
                clean_response = re.sub(pat, '', clean_response, flags=re.IGNORECASE).lstrip('\n')
            full_response = clean_response

        return {
            "text": full_response if full_response is not None else "",
            "tool_calls": tool_calls_list,
            "reasoning_content": thinking_content if thinking_content else None,
            "usage": normalize_openai_usage(last_usage),
        }

    async def _call_anthropic_api(
        self,
        api_key: str,
        base_url: str,
        model_name: str,
        messages: List[Dict],
        model_config: Dict,
        tools: Optional[List[Dict]] = None,
    ) -> Dict[str, Any]:
        """调 with 真正的Anthropic兼容API（如MiniMax），返回 {"text": str, "tool_calls": list}"""
        # 处理 Anthropic 兼容端点 URL 格式调整（与视觉模型共用一套规则）。
        from aacode.tools.multimodal_tools import normalize_anthropic_base_url
        adjusted_base_url = normalize_anthropic_base_url(base_url)
        if adjusted_base_url != base_url and base_url:
            print(t("net.adjust_url_dup", old=base_url, new=adjusted_base_url))

        # 使 with  AsyncAnthropic 客户端（对标 OpenAI 的 AsyncOpenAI）
        client = _make_anthropic_client(api_key, adjusted_base_url)

        from aacode.utils.media_content import render_messages_for_model, expand_tool_media_messages
        messages = render_messages_for_model(messages)
        from aacode.utils.media_content import image_max_bytes_for, main_model_image_capable
        merged_model_cfg = {**(self.model_profile or {}), **(model_config or {})}
        capabilities = {"image": main_model_image_capable(merged_model_cfg)}
        messages = expand_tool_media_messages(
            messages,
            "anthropic",
            project_path=self.project_path,
            capabilities=capabilities,
            max_image_bytes=image_max_bytes_for(merged_model_cfg),
        )
        # Anthropic格式的消息转换（多个 tool_result 必须合并到同一条 user 消息）
        system_message, formatted_messages = _format_anthropic_messages(messages)

        # Async 流式调 with 
        if _is_tty and not _JSON_EVENTS:
            _stream_print(style(t("model.thinking"), fg=BLUE))
        response = ""
        thinking_content = ""
        tool_calls_list = []
        last_usage = None

        # ── thinking 模式状态机 ──
        # 顺序：adaptive (首选, 无 budget_tokens) → enabled (fallback, 含 budget_tokens) → none
        # 命中后该模型会话内不再尝试更高优先级模式
        thinking_mode = self._anthropic_thinking_cache.get(model_name, THINKING_MODE_ADAPTIVE)

        async def _do_stream(mode):
            nonlocal response, thinking_content, tool_calls_list, last_usage
            stream_kwargs = {
                "model": model_name,
                "max_tokens": model_config.get("max_tokens", 96000),
                "temperature": model_config.get("temperature", 0.1),
                "messages": formatted_messages,
            }
            if system_message:
                stream_kwargs["system"] = system_message
            if tools:
                stream_kwargs["tools"] = tools
            thinking_kw = thinking_kwargs_for_mode(mode)
            if thinking_kw is not None:
                stream_kwargs["thinking"] = thinking_kw

            async with client.messages.stream(**stream_kwargs) as stream:
                thinking_printed = False
                async for event in stream:
                    event_type = getattr(event, 'type', '')
                    if event_type == 'content_block_start':
                        block = getattr(event, 'content_block', None)
                        if block:
                            bt = getattr(block, 'type', '')
                            if bt == 'thinking':
                                if not thinking_printed:
                                    print(style("💭 Thinking process:", fg=BLUE), flush=True)
                                    thinking_printed = True
                            elif bt == 'text' and thinking_printed:
                                thinking_printed = False
                                # thinking 段完成（在 "Thought:" 之前发出）
                                if not _is_tty and thinking_content:
                                    import json as _json
                                    print(_json.dumps({"type": "seg_content", "seg": "thinking", "content": thinking_content}), flush=True)
                                print("\nThought: ", end="", flush=True) if _is_tty else print("Thought: ", flush=True)
                    elif event_type == 'content_block_delta':
                        delta = getattr(event, 'delta', None)
                        if delta:
                            dt = getattr(delta, 'type', '')
                            if dt == 'thinking_delta':
                                chunk = getattr(delta, 'thinking', '')
                                if chunk:
                                    thinking_content += chunk
                                    _stream_print(chunk, kind="thinking")
                            elif dt == 'text_delta':
                                chunk = getattr(delta, 'text', '')
                                if chunk: response += chunk; _stream_print(chunk)

                # thought 段完成
                if not _is_tty:
                    import json as _json
                    print(_json.dumps({"type": "seg_content", "seg": "thought", "content": response}), flush=True)

                #  with  get_final_message Get 完整的 tool_use（非流式解析，可靠）
                final = await stream.get_final_message()
                last_usage = getattr(final, "usage", None)
                # Some Anthropic-compatible proxies return a final message
                # without replaying text as stream deltas.  Fall back to the
                # final content before adding the truncation warning, otherwise
                # a max_tokens response would surface only the warning text.
                if not response.strip():
                    final_text = "".join(
                        str(getattr(block, "text", "") or "")
                        for block in final.content
                        if getattr(block, "type", "") == "text"
                    )
                    if final_text:
                        response = final_text
                        _stream_print(final_text)
                # Check for max_tokens truncation
                if getattr(final, 'stop_reason', None) == "max_tokens":
                    warning_text = "\n\n[⚠️ WARNING: API response was truncated (max_tokens limit reached). Reduce content per request or increase max_tokens in config.]"
                    response += warning_text
                    if response and _is_tty:
                        print(warning_text, flush=True)
                for block in final.content:
                    if getattr(block, 'type', '') == 'tool_use':
                        tool_calls_list.append({
                            "id": getattr(block, 'id', ''),
                            "name": getattr(block, 'name', ''),
                            "arguments": getattr(block, 'input', {}),
                        })

        stream_succeeded = False
        while True:
            try:
                await _do_stream(thinking_mode)
                stream_succeeded = True
                # 缓存成功模式（会话内不再尝试更高优先级）
                self._anthropic_thinking_cache[model_name] = thinking_mode
                break
            except anthropic.APIError as e:
                # Context overflow is recoverable by compaction; let it reach
                # the ReAct loop instead of silently returning an empty reply.
                if self._is_context_overflow_error(e):
                    raise ContextOverflowError(str(e)) from e
                # 仅 thinking 模式被拒才降级；其他错误（认证、配额、模型不存在）原样传播
                if not is_thinking_mode_rejected(e, thinking_mode):
                    break
                nxt = next_thinking_mode(thinking_mode)
                if nxt is None:
                    # 已到终态（none）也被拒 → 整体放弃 thinking，降级非流式
                    break
                # 重置累积并切换模式重试
                response = ""
                thinking_content = ""
                tool_calls_list = []
                thinking_mode = nxt
                self._anthropic_thinking_cache[model_name] = thinking_mode

        if not stream_succeeded:
            # 流式失败 → 降级非流式（thinking 已被状态机判定不可用，所以这里不再附加）
            try:
                response = ""; thinking_content = ""; tool_calls_list = []
                create_kwargs = {
                    "model": model_name,
                    "max_tokens": model_config.get("max_tokens", 96000),
                    "temperature": model_config.get("temperature", 0.1),
                    "messages": formatted_messages,
                }
                if system_message:
                    create_kwargs["system"] = system_message
                if tools:
                    create_kwargs["tools"] = tools
                message = await client.messages.create(**create_kwargs)
                last_usage = getattr(message, "usage", None)
                # Check for max_tokens truncation (non-streaming fallback)
                if getattr(message, 'stop_reason', None) == "max_tokens":
                    response += "\n\n[⚠️ WARNING: API response was truncated (max_tokens limit reached). Reduce content per request or increase max_tokens in config.]"
                for block in message.content:
                    bt = getattr(block, 'type', '')
                    if bt == 'thinking':
                        chunk = getattr(block, 'thinking', '')
                        if chunk: print(style("💭 Thinking process:", fg=BLUE), flush=True); print(chunk, flush=True); thinking_content += chunk
                    elif bt == 'text':
                        chunk = getattr(block, 'text', '')
                        if chunk:
                            print("Thought:", flush=True)
                            print(chunk, flush=True)
                            response += chunk
                    elif bt == 'tool_use':
                        tool_calls_list.append({
                            "id": getattr(block, 'id', ''),
                            "name": getattr(block, 'name', ''),
                            "arguments": getattr(block, 'input', {}),
                        })
            except Exception as e:
                if self._is_context_overflow_error(e):
                    raise ContextOverflowError(str(e)) from e
                # 不要静默吞错：流式与非流式都失败时打印到 stderr，
                # Rust 端会转发为 error 事件让客户端可见（避免"无输出直接停"）
                print(
                    f"\n❌ Anthropic non-streaming fallback failed: [{type(e).__name__}] {e}",
                    file=sys.stderr,
                    flush=True,
                )
                raise

        # ─── thinking 内容与正文分离返回 ───
        if thinking_content:
            clean_resp = response.lstrip('\n')
            if clean_resp.startswith('Thought:'):
                clean_resp = clean_resp[len('Thought:'):].lstrip()
            response = clean_resp

        # ─── 工具调用信息输出（流结束后统一打印，避免与 content token 交叉导致 segment 错位） ──
        if not _is_tty and tool_calls_list:
            import json as _json
            for tc in tool_calls_list:
                name = tc["name"]
                args = tc["arguments"]
                if isinstance(args, dict):
                    args = _json.dumps(args, ensure_ascii=False)
                print(_json.dumps({"type": "tool_progress", "state": "done", "name": name}), flush=True)
                print(f"🛠️ Action: {name}\x00Action Input: {args}", flush=True)

        print()
        return {
            "text": response,
            "tool_calls": tool_calls_list,
            "reasoning_content": thinking_content if thinking_content else None,
            "usage": normalize_anthropic_usage(last_usage),
        }


    # ── Tool discovery / profile-stable proxy ─────────────────────
    def _schema_dict(self, schema: Any) -> Dict[str, Any]:
        return {
            "name": schema.name,
            "description": schema.description,
            "parameters": [
                {
                    "name": p.name,
                    "type": getattr(p.type, "__name__", str(p.type)),
                    "required": bool(p.required),
                    "default": p.default,
                    "description": p.description,
                    "aliases": list(p.aliases or []),
                    "example": p.example,
                }
                for p in (schema.parameters or [])
            ],
            "examples": schema.examples or [],
            "returns": schema.returns,
        }

    def list_tool_schemas(self, query: str = "", active_only: bool = False) -> str:
        """List every tool registered for this session, including profile-hidden ones."""
        registry = get_global_registry()
        needle = str(query or "").strip().lower()
        active = self.active_tool_names
        rows = []
        for name in sorted(self.tools.keys()):
            schema = registry.get_schema(name) or get_schema(name)
            if schema is None:
                continue
            is_active = active is None or name in active
            if active_only and not is_active:
                continue
            haystack = f"{name} {schema.description or ''}".lower()
            if needle and needle not in haystack:
                continue
            status = "active" if is_active else "inactive"
            description = (schema.description or "").splitlines()[0][:140]
            required = [p.name for p in (schema.parameters or []) if getattr(p, "required", False)]
            req_suffix = f" (required: {', '.join(required)})" if required else ""
            rows.append(f"- {name} [{status}] — {description}{req_suffix}")
        header = (
            f"Tool profile: {getattr(settings.tools, 'tool_profile', 'auto')} "
            f"({len(active) if active is not None else 'all'} active schemas, "
            f"{len(self.tools)} available functions)\n"
            "Use get_tool_schema(name) for parameters, then "
            "call_tool(name, arguments) to invoke a hidden tool without changing profiles."
        )
        return header + "\n\n" + ("\n".join(rows) if rows else "No matching tools.")

    def get_tool_schema(self, name: str) -> str:
        """Return the full schema for a tool, including inactive tools."""
        registry = get_global_registry()
        schema = registry.get_schema(str(name or "")) or get_schema(str(name or ""))
        if schema is None:
            return registry.format_tool_not_found_error(str(name or ""))
        return json.dumps(self._schema_dict(schema), ensure_ascii=False, indent=2, default=str)

    async def call_tool(self, name: str, arguments: Optional[Any] = None) -> str:
        """Invoke a registered tool without changing the advertised tool schema set."""
        registry = get_global_registry()
        name = str(name or "").strip()
        if name in {"call_tool", "list_tool_schemas", "get_tool_schema"}:
            return f"Error: {name} cannot be invoked recursively through call_tool."
        if name not in self.tools:
            return registry.format_tool_not_found_error(name)
        if name in MCP_TOOL_NAMES and not getattr(settings.tools, "enable_mcp_tools", True):
            return f"Error: MCP tools are disabled (tools.enable_mcp_tools=false): {name}"
        if name in MEDIA_TOOL_NAMES:
            profile = getattr(self, "model_profile", None) or {}
            from aacode.utils.media_content import main_model_image_capable
            main_image = main_model_image_capable(
                {**profile, **(getattr(self, "model_config", None) or {})}
            )
            if name == "read_image":
                if not getattr(settings.tools, "enable_media_tools", True) or not main_image:
                    return (
                        f"Error: read_image is unavailable for the current model/profile: {name}. "
                        "Use understand_image(image_path=...) for a text description."
                    )
            elif not getattr(settings.tools, "enable_media_tools", True) or not self.model_config.get("multimodal"):
                return f"Error: media tools are disabled for this model/profile: {name}"

        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except Exception as exc:
                return f"Error: arguments must be a JSON object: {exc}"
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return f"Error: arguments must be an object, got {type(arguments).__name__}"

        validation = registry.validate_call(name, arguments)
        if not validation.valid:
            return f"Invalid arguments for {name}: {validation.error_message}"
        schema = registry.get_schema(name) or get_schema(name)
        if schema is not None:
            arguments = schema.normalize_params(arguments)

        func = self.tools[name]
        timeout_cfg = getattr(settings, "timeout", None)
        timeout = getattr(timeout_cfg, "tool_default", 300) if timeout_cfg else 300
        try:
            if asyncio.iscoroutinefunction(func):
                result = await asyncio.wait_for(func(**arguments), timeout=timeout)
            else:
                result = await asyncio.wait_for(
                    asyncio.get_event_loop().run_in_executor(None, lambda: func(**arguments)),
                    timeout=timeout,
                )
        except asyncio.TimeoutError:
            return f"Error: {name} timed out after {timeout}s"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return f"Error: {name} failed: {type(exc).__name__}: {exc}"

        if isinstance(result, dict):
            return json.dumps(result, ensure_ascii=False, default=str)
        return str(result)

    def _create_tools(self, project_path: Path, safety_guard) -> Dict[str, Any]:
        """创建工具集并注册到工具注册表"""

        atomic_tools = AtomicTools(project_path, safety_guard)
        self.atomic_tools = atomic_tools
        code_tools = CodeTools(project_path, safety_guard)
        web_tools = WebTools(project_path, safety_guard)
        todo_tools = TodoTools(project_path, safety_guard,
                                get_session_id=lambda: self.session_manager.current_session_id)

        # 浏览器 + 无障碍工具（fastbrowser）
        browser_tools = FastbrowserTools(project_path)

        # 历史检索工具（只读，不切换当前会话）
        history_tools = HistoryTools(project_path)
        self.history_tools = history_tools

        # 保存web_tools引 with 以便后续清理
        self.web_tools = web_tools
        self.browser_tools = browser_tools

        # 包装fetch_url函数以保存结果
        async def wrapped_fetch_url(
            url: str,
            timeout: Optional[int] = None,
            max_content_length: int = 5000,
            **kwargs,
        ) -> Dict[str, Any]:
            # 调 with 原始fetch_url函数
            result = await web_tools.fetch_url(
                url, timeout, max_content_length, **kwargs
            )

            # 如果成功Get 到内容，保存到上下文文件
            if result.get("success") and "content" in result:
                try:
                    # 创建上下文目录
                    context_dir = project_path / ".aacode" / "context"
                    context_dir.mkdir(parents=True, exist_ok=True)

                    # 保存结果到web_fetch_result.txt
                    result_file = context_dir / "web_fetch_result.txt"
                    result_file.write_text(result["content"], encoding="utf-8")
                    print(
                        f"📁 Saved web_fetch result to: {result_file.relative_to(project_path)}"
                    )
                except Exception as e:
                    print(t("web.save_fetch_fail", e=str(e)))

            return result

        # 主Agent的特殊工具
        tools = {
            # Tool discovery / profile-stable proxy
            "list_tool_schemas": self.list_tool_schemas,
            "get_tool_schema": self.get_tool_schema,
            "call_tool": self.call_tool,
            # 原子工具
            "run_shell": atomic_tools.run_shell,
            "run_skills": self._run_skills,
            # 网络工具
            "search_web": web_tools.search_web,
            "fetch_url": wrapped_fetch_url,
            "search_code": web_tools.search_code,
            # 浏览器 + 无障碍工具（fastbrowser）
            "fetch_rendered": browser_tools.fetch_rendered,
            "browser_call": browser_tools.browser_call,
            "browser_tools": browser_tools.browser_tools,
            "ax_act": browser_tools.ax_act,
            # To-Do List工具
            "add_todo_item": todo_tools.add_todo_item,
            "mark_todo_completed": todo_tools.mark_todo_completed,
            "update_todo_item": todo_tools.update_todo_item,
            "get_todo_summary": todo_tools.get_todo_summary,
            "list_todo_files": todo_tools.list_todo_files,
            "add_execution_record": todo_tools.add_execution_record,
            # 管理工具
            "delegate_task": self.delegate_task,
            "collect_tasks": self.collect_tasks,
            "get_task_status": self.get_task_status,
            "cancel_task": self.cancel_task,
            # MCP工具
            "list_mcp_tools": self.list_mcp_tools,
            "call_mcp_tool": self.call_mcp_tool,
            "get_mcp_status": self.get_mcp_status,
            # Skills查询工具 — 通过 run_skills 的统一入口实现三模式
            # 会话管理工具
            "new_session": self.new_session,
            "continue_session": self.continue_session,
            "list_sessions": self.list_sessions,
            "switch_session": self.switch_session,
            "delete_session": self.delete_session,
            "get_conversation_history": self.get_conversation_history,
            "get_session_stats": self.get_session_stats,
            # 历史检索工具
            "search_history": history_tools.search_history,
            "read_history": history_tools.read_history,
            # 动态规划已集成到ReAct循环中，移除复杂规划工具
        }

        # 可选：沙箱工具
        try:
            sandbox_tools = SandboxTools(project_path, safety_guard)
            tools.update(
                {
                    "run_in_sandbox": sandbox_tools.run_in_sandbox,
                    "install_package": sandbox_tools.install_package,
                    "call_mcp": sandbox_tools.call_mcp,
                }
            )
        except:
            pass  # 沙箱工具可选

        # 多模态工具（图片/视频理解）
        multimodal_tools = MultimodalTools(
            project_path,
            main_model_config={**(self.model_profile or {}), **self.model_config},
        )
        # read_image does not use the dedicated vision model; it is gated by
        # the routed main model's image-input capability.
        tools["read_image"] = multimodal_tools.read_image
        tools.update(
            {
                "understand_image": multimodal_tools.understand_image,
                "understand_video": multimodal_tools.understand_video,
                "understand_ui_design": multimodal_tools.understand_ui_design,
                "analyze_image_consistency": multimodal_tools.analyze_image_consistency,
            }
        )

        # 注册工具到全局注册表
        registry = get_global_registry()
        registered_count = 0

        for tool_name, tool_func in tools.items():
            # 使 with 动态schemaGet 函数
            schema = get_schema(tool_name)
            if schema:
                registry.register(tool_func, schema)
                registered_count += 1

        # 注册多模态工具的schema
        from ..utils.tool_registry import ToolSchema, ToolParameter

        _JSON_TYPE_MAP = {
            "string": str, "integer": int, "number": float,
            "boolean": bool, "array": list, "object": dict,
        }

        _PARAM_ALIASES = {
            "image_path": ["image", "path", "file"],
            "video_path": ["video", "path", "file"],
            "design_path": ["design", "path", "image", "file"],
            "image_paths": ["images", "paths", "files", "image_path"],
            "prompt": ["question", "query"],
            "generate_code": ["code", "gen_code"],
        }

        multimodal_schema = get_multimodal_tools_schema()
        for schema_dict in multimodal_schema:
            func_name = schema_dict["function"]["name"]
            if func_name in tools:
                func_def = schema_dict["function"]
                params_def = func_def.get("parameters", {})
                properties = params_def.get("properties", {})
                required_fields = params_def.get("required", [])

                schema = ToolSchema(
                    name=func_name,
                    description=func_def.get("description", ""),
                    parameters=[
                        ToolParameter(
                            name=pname,
                            type=_JSON_TYPE_MAP.get(
                                properties[pname].get("type", "string"), str
                            ),
                            required=pname in required_fields,
                            description=properties[pname].get("description", ""),
                            aliases=_PARAM_ALIASES.get(pname, []),
                        )
                        for pname in properties.keys()
                    ],
                )
                registry.register(tools[func_name], schema)
                registered_count += 1

        print(style(t("tools.registered", count=registered_count), fg=GREEN))

        return tools

    async def _save_iteration_messages(self, new_msgs):
        """增量持久化：将 React 循环每轮新生成的消息立即保存到会话文件。

        重要：持久化的内容必须与发送给模型的内容逐字节一致，否则下一次
        请求的前缀缓存会从差异处失效。不要在这里清洗/改写 tool 内容。
        """
        try:
            for msg in new_msgs:
                if msg["role"] not in ("assistant", "tool", "system"):
                    continue
                content = msg.get("content", "")
                reasoning_content = msg.get("reasoning_content")
                tool_calls = msg.get("tool_calls")
                usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
                model = msg.get("model")
                counter = getattr(self.session_manager, "_count_tokens", None)
                if callable(counter):
                    tokens = counter(content or "")
                    if reasoning_content:
                        tokens += counter(reasoning_content)
                else:
                    tokens = len(content or "") // 4 + (len(reasoning_content or "") // 4)
                sm = SessionMessage(
                    role=msg["role"],
                    content=content,
                    timestamp=datetime.now().isoformat(timespec='seconds'),
                    tokens=tokens,
                    tool_calls=tool_calls,
                    tool_call_id=msg.get("tool_call_id"),
                    reasoning_content=reasoning_content,
                    usage=usage,
                    model=model,
                )
                self.session_manager.current_messages.append(sm)

            # 更新会话摘要
            if self.session_manager.current_session_id in self.session_manager.sessions_index:
                summary = self.session_manager.sessions_index[self.session_manager.current_session_id]
                summary.last_activity = datetime.now().isoformat(timespec='seconds')
                summary.total_messages = len(self.session_manager.current_messages)
                summary.total_tokens = self.session_manager._get_total_tokens()
                usage_summary = {}
                if hasattr(self.session_manager, "get_usage_summary"):
                    usage_summary = self.session_manager.get_usage_summary()
                if hasattr(summary, "calls"):
                    summary.calls = int(usage_summary.get("calls", 0))
                if hasattr(summary, "cache_hit_rate"):
                    summary.cache_hit_rate = float(usage_summary.get("cache_hit_rate") or 0.0)
                if hasattr(summary, "last_context_tokens"):
                    summary.last_context_tokens = getattr(self.react_loop, "_last_context_tokens", 0) if hasattr(self, "react_loop") else 0
                if hasattr(summary, "total_cost"):
                    route_fn = getattr(getattr(self, "react_loop", None), "_route", None)
                    pricing = route_fn().pricing if callable(route_fn) else None
                    cost = usage_cost(usage_summary, pricing)
                    summary.total_cost = float(cost or 0.0)

            # 每轮迭代立即写盘，确保客户端读取到的始终是最新数据
            await self.session_manager._save_session()
            self.session_manager._save_sessions_index()
            await self.session_manager._save_current_session_id()
        except Exception as e:
            print(t("error.save_session", e=str(e)))

    async def _finalize_session_save(self):
        """最终保存会话：更新元数据并写盘，用于执行结束或取消时调用。"""
        session_summary = self.session_manager.sessions_index.get(
            self.session_manager.current_session_id
        )
        if session_summary:
            session_summary.last_activity = datetime.now().isoformat(timespec='seconds')
            session_summary.total_messages = len(self.session_manager.current_messages)
            session_summary.total_tokens = self.session_manager._get_total_tokens()
            usage_summary = self.session_manager.get_usage_summary()
            session_summary.calls = int(usage_summary.get("calls", 0))
            session_summary.cache_hit_rate = float(usage_summary.get("cache_hit_rate") or 0.0)
            session_summary.last_context_tokens = getattr(self.react_loop, "_last_context_tokens", 0)
            session_summary.total_cost = float(
                usage_cost(usage_summary, getattr(self.react_loop, "_route")().pricing) or 0.0
            )

        await self.session_manager._save_session()
        self.session_manager._save_sessions_index()
        await self.session_manager._save_current_session_id()

    async def compact_context(self) -> Dict[str, Any]:
        """Manually compact the current idle session (the /compact command)."""
        session_id = self.session_manager.current_session_id
        if not session_id:
            return {"status": "error", "error": "No active session to compact."}
        bootstrap = self.session_manager.get_bootstrap() or {}
        system_prompt = bootstrap.get("system_prompt") or self.system_prompt
        history = await self.session_manager.get_messages(include_system=True)
        messages = [{"role": "system", "content": system_prompt}] + history
        if not isinstance(self.react_loop.context_checkpoint, dict):
            self.react_loop.context_checkpoint = self.session_manager.get_context_checkpoint() or {
                "version": 2,
                "cutoff_index": 0,
                "omitted_messages": 0,
                "anchor": None,
            }
        profile = settings.get_model_profile(self.model_config.get("name"))
        route = {
            "provider": str(profile.get("name") or "").split("-", 1)[0],
            "model": str(profile.get("name") or ""),
            "context_window": int(profile.get("context_window") or settings.context.max_context_length or 1_000_000),
            "max_output_tokens": int(profile.get("max_output_tokens") or profile.get("max_tokens") or 0),
            "pricing": profile.get("pricing") if isinstance(profile.get("pricing"), dict) else None,
        }
        self.react_loop.route_context = route
        self.react_loop.context_config = settings.context
        self.react_loop.summary_caller = self.summary_caller
        self.react_loop.session_id = session_id
        self.react_loop._system_prompt_for_hash = system_prompt
        self.react_loop._tools_hash = getattr(self, "_tools_hash", None)
        self.react_loop.active_tool_names = getattr(self, "active_tool_names", None)
        self.react_loop.usage_meta = {
            "provider": route["provider"],
            "gateway": self.model_config.get("gateway"),
            "model": route["model"],
            "tools_hash": getattr(self, "_tools_hash", None),
            "source": "compaction",
        }
        self.react_loop.on_checkpoint = self.session_manager.set_context_checkpoint
        result = await self.react_loop.compact_now(messages, session_id)
        try:
            await self.session_manager.set_context_checkpoint(self.react_loop.context_checkpoint)
            await self._finalize_session_save()
        except Exception:
            pass
        return result

    async def execute(
        self,
        task: str,
        task_dir: Optional[Path] = None,
        max_iterations: int = 20,
        todo_manager: Optional[Any] = None,
        event_callback: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        execute任务

        Args:
            task: 任务描述
            task_dir: 任务目录
            max_iterations: 最大迭代次数
            todo_manager: to-do-list管理器

        Returns:
            execute结果
        """
        display_task = task[:15] + "..." if len(task) > 15 else task
        print(style(t("agent.start_task", task=display_task), fg=BLUE, bold=True))
        self.start_time = asyncio.get_event_loop().time()
        self._save_batch_counter = 0

        # 如果已有当前会话，复 with ；否则创建新会话
        if self.session_manager.current_session_id:
            session_id = self.session_manager.current_session_id
            print(t("agent.session_reuse", id=session_id))
        else:
            session_id = await self.session_manager.create_session(task)
            print(t("agent.session_reuse", id=session_id))
        print(t("agent.session_hint", id=session_id))
        if event_callback is not None:
            self.event_callback = event_callback

        # ─── Session bootstrap: freeze the static system prompt ───
        # Rebuilding node 0 from live skills/init.md on every task would
        # invalidate the entire provider prefix. Keep the session's original
        # rendering and express changes as appended system notices instead.
        import hashlib as _hashlib
        fresh_system_prompt = self.system_prompt
        fresh_hash = _hashlib.sha256(fresh_system_prompt.encode("utf-8")).hexdigest()[:16]
        bootstrap = self.session_manager.get_bootstrap()
        dynamic_system_msgs = []
        if bootstrap and bootstrap.get("system_prompt"):
            full_system_prompt = bootstrap["system_prompt"]
            if bootstrap.get("system_hash") and bootstrap.get("system_hash") != fresh_hash:
                current_skills = sorted(getattr(self.skills_manager, "enabled_skills", []) or [])
                old_skills = bootstrap.get("skills_snapshot") or []
                notice = (
                    "[System] Project instructions changed since this session started. "
                    "The session keeps its original bootstrap for prefix-cache stability. "
                    "Re-read init.md or the skills list if the current task depends on them."
                )
                if current_skills != old_skills:
                    notice += "\nEnabled skills now: " + ", ".join(current_skills)
                dynamic_system_msgs.append({"role": "system", "content": notice})
                # Remember that this change was announced so later tasks do not
                # append the same notice again. The original rendering stays in
                # bootstrap.system_prompt for prefix stability.
                try:
                    bootstrap = dict(bootstrap)
                    bootstrap["system_hash"] = fresh_hash
                    bootstrap["skills_snapshot"] = current_skills
                    await self.session_manager.set_bootstrap(bootstrap)
                except Exception:
                    pass
        else:
            full_system_prompt = fresh_system_prompt
            try:
                await self.session_manager.set_bootstrap({
                    "version": 1,
                    "system_prompt": fresh_system_prompt,
                    "system_hash": fresh_hash,
                    "skills_snapshot": sorted(getattr(self.skills_manager, "enabled_skills", []) or []),
                    "init_md_hash": _hashlib.sha256(
                        (full_system_prompt or "").encode("utf-8")
                    ).hexdigest()[:16],
                    "cwd": str(self.project_path.absolute()) if self.project_path else "",
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                })
            except Exception as exc:
                print(f"⚠️  Failed to persist session bootstrap: {exc}")

        # Route-specific context policy (window/output/pricing).
        profile = settings.get_model_profile(self.model_config.get("name"))
        route = {
            "provider": str(profile.get("name") or "").split("-", 1)[0],
            "model": str(profile.get("name") or ""),
            "context_window": int(profile.get("context_window") or settings.context.max_context_length or 1_000_000),
            "max_output_tokens": int(profile.get("max_output_tokens") or profile.get("max_tokens") or 0),
            "pricing": profile.get("pricing") if isinstance(profile.get("pricing"), dict) else None,
        }
        self.react_loop.route_context = route
        self.react_loop.event_callback = self.event_callback
        self.react_loop.summary_caller = self.summary_caller
        self.react_loop.context_config = settings.context
        self.react_loop._tools_hash = getattr(self, "_tools_hash", None)
        self.react_loop.active_tool_names = getattr(self, "active_tool_names", None)
        self.react_loop.session_id = session_id

        # 将已创建的 todo 文件绑定到当前 session，实现会话级隔离
        if todo_manager:
            if not todo_manager.current_todo_file:
                files = await todo_manager.list_todo_files()
                if files:
                    todo_manager.current_todo_file = todo_manager.todo_dir / files[0]["filename"]
            if todo_manager.current_todo_file:
                todo_manager.set_session_todo(session_id, todo_manager.current_todo_file)

        # ─── 构建动态上下文消息（作为独立 system 消息追加，不嵌入 system prompt）───
        if todo_manager:
            try:
                todo_summary = await todo_manager.get_todo_summary(session_id=session_id)
                if "error" not in todo_summary:
                    todo_content = (
                        f"Todo files: {todo_summary.get('todo_file', 'Unknown')}\n"
                        f"Total items: {todo_summary.get('total_todos', 0)}, "
                        f"Completed: {todo_summary.get('completed_todos', 0)}, "
                        f"Pending: {todo_summary.get('pending_todos', 0)}, "
                        f"Completion rate: {todo_summary.get('completion_rate', 0):.1f}%"
                    )
                    dynamic_system_msgs.append({"role": "system", "content": todo_content})
            except Exception as e:
                print(f"⚠️  Failed to get todo summarized: {e}")

        # system prompt 保持静态（session bootstrap 版本）
        self.conversation_history[0]["content"] = full_system_prompt

        # 添加任务描述
        self.conversation_history.append(
            {
                "role": "user",
                "content": task,
            }
        )

        # ─── 保存 user 任务消息（在 react_loop 之前，确保取消也不会丢失）───
        has_user_msg = (
            len(self.session_manager.current_messages) > 0
            and self.session_manager.current_messages[-1].role == "user"
            and self.session_manager.current_messages[-1].content == task
        )
        if not has_user_msg:
            await self.session_manager.add_message("user", task)

        # ─── 获取历史消息（含动态 system 消息，用于跨任务缓存前缀匹配）───
        history_messages = await self.session_manager.get_messages(include_system=True)
        # create_session() already persists the first task.  ReactLoop appends
        # task_description again, so remove the just-saved copy from history;
        # otherwise every first request contains the same user message twice
        # (wasted prompt tokens and a confusing duplicate turn).
        if (
            history_messages
            and history_messages[-1].get("role") == "user"
            and history_messages[-1].get("content") == task
        ):
            history_messages = history_messages[:-1]

        # ─── 会话恢复保护：检测上次会话是否中断在工具执行中途 ───
        if history_messages and history_messages[-1].get("role") == "tool":
            print("⚠️  Detected incomplete previous session (ended mid-tool-execution). Injecting recovery hint.")
            recovery_hint = (
                "[系统提示] 上一轮任务在工具执行后中断。"
                " 请直接基于已有的工具执行结果和历史上下文继续，"
                " 不要重复之前的工具调用，优先基于已有信息给出结论或完成任务。"
            )
            history_messages.append({
                "role": "system",
                "content": recovery_hint,
            })

        # ─── 保存动态上下文系统消息到 session（持久化，后续任务可复用前缀）───
        for dsm in dynamic_system_msgs:
            await self.session_manager.add_message("system", dsm["content"])

        # ─── 运 linesReAct循环（增量持久化：每轮迭代立即保存消息）───
        _task_error = None
        result = None
        model_name = str(self.model_config.get("name") or "unknown")
        # Attach usage metadata without changing ReactLoop.run's signature
        # (some tests replace it with a lightweight fake).
        last_model = None
        for _message in reversed(history_messages or []):
            if _message.get("role") == "assistant" and _message.get("model"):
                last_model = _message.get("model")
                break
        checkpoint_anchor = (self.session_manager.get_context_checkpoint() or {}).get("anchor") or {}
        last_model = last_model or checkpoint_anchor.get("model")
        self.react_loop._model_switch_check = bool(
            last_model and last_model != route.get("model") and history_messages
        )
        self.react_loop.usage_meta = {
            "provider": model_name.split("-", 1)[0],
            "gateway": self.model_config.get("gateway"),
            "model": model_name,
            "tools_hash": getattr(self, "_tools_hash", None),
            "source": "main",
        }
        self.react_loop.subagent_report_provider = self._drain_subagent_reports
        self.react_loop.subagent_wait_provider = self._wait_subagent_reports
        # Retrieval checkpoint is stored in the session; messages stay untouched.
        self.react_loop.context_checkpoint = self.session_manager.get_context_checkpoint()
        self.react_loop.on_checkpoint = self.session_manager.set_context_checkpoint
        try:
            result = await self.react_loop.run(
                initial_prompt=full_system_prompt,
                task_description=task,
                todo_manager=todo_manager,
                history_messages=history_messages if history_messages else None,
                dynamic_system_messages=dynamic_system_msgs,
                on_new_messages=self._save_iteration_messages,
                session_id=session_id,
            )
        except asyncio.CancelledError:
            _task_error = asyncio.CancelledError()
            try:
                await self.multi_agent_system.cancel_all_background()
            except Exception:
                pass
            # 取消前先保存已增量持久化的消息（更新索引和时间戳）
            try:
                await self._finalize_session_save()
            except Exception:
                pass
            try:
                if hasattr(self, "web_tools"):
                    await self.web_tools.cleanup()
            except Exception as e:
                print(t("agent.clean_web_tools", e=str(e)))
            raise _task_error
        except Exception as e:
            _task_error = e
            try:
                await self.multi_agent_system.cancel_all_background()
            except Exception:
                pass
            print(style(t("agent.react_loop_failed", e=str(e)), fg=RED, bold=True))
            import traceback
            traceback.print_exc()
            try:
                await self._finalize_session_save()
            except Exception:
                pass
        finally:
            try:
                if hasattr(self, "web_tools"):
                    await self.web_tools.cleanup()
            except Exception as e:
                print(t("agent.clean_web_tools", e=str(e)))
            try:
                if hasattr(self, "browser_tools"):
                    await self.browser_tools.cleanup()
            except Exception as e:
                print(t("agent.clean_web_tools", e=str(e)))
            try:
                if hasattr(self, "multi_agent_system") and self.multi_agent_system.has_pending_background():
                    await self.multi_agent_system.cancel_all_background()
            except Exception:
                pass

        # If the loop stopped on max iterations with background children still
        # running, wait for their reports so no task is left orphaned.
        try:
            if hasattr(self, "multi_agent_system") and self.multi_agent_system.has_pending_background():
                reports = await self.multi_agent_system.wait_for_background_reports()
                if isinstance(result, dict):
                    result["subagent_reports"] = reports
        except Exception:
            pass

        # ─── React 循环已通过 on_new_messages 增量持久化 ─────────
        # 这里只需添加 "✅ Task completed" 标记并更新会话元数据
        try:
            if not _task_error:
                sm = SessionMessage(
                    role="assistant",
                    content="✅ Task completed",
                    timestamp=datetime.now().isoformat(timespec='seconds'),
                    tokens=self.session_manager._count_tokens("✅ Task completed"),
                )
                self.session_manager.current_messages.append(sm)

            await self._finalize_session_save()
        except Exception as e:
            print(t("error.save_session", e=str(e)))

        # 更新统计（即使异常也有部分 steps）
        self.iterations = len(self.react_loop.steps)

        execution_time = 0.0
        if self.start_time is not None:
            execution_time = asyncio.get_event_loop().time() - self.start_time

        # 非 CancelledError 的异常，保存后返回部分结果
        if _task_error:
            return {
                "status": "error",
                "error": str(_task_error),
                "iterations": self.iterations,
                "session_id": session_id,
                "agent_stats": self.get_stats(),
                "execution_time": execution_time,
            }

        # 正常返回
        return {
            **result,
            "session_id": session_id,
            "agent_stats": self.get_stats(),
            "execution_time": execution_time,
        }

    def _emit_event(self, event: Dict[str, Any]) -> None:
        try:
            if hasattr(self, "react_loop") and self.react_loop is not None:
                self.react_loop._emit_event(event)
                return
        except Exception:
            pass
        cb = getattr(self, "event_callback", None)
        if callable(cb):
            try:
                cb(event)
            except Exception:
                pass

    async def delegate_task(
        self,
        task_description: str,
        agent_type: str = "general",
        context_strategy: str = "isolated",
        task_type: Optional[str] = None,
        background: bool = True,
    ) -> Dict[str, Any]:
        """Delegate a task to a child agent, background by default."""
        if task_type:
            agent_type = task_type
        print(style(t("subagent.task_start", id=task_description[:50]), fg=BLUE))
        delegation_result = await self.multi_agent_system.delegate_task(
            task_description=task_description,
            task_type=agent_type,
            context_strategy=context_strategy,
            background=background,
        )
        task_id = delegation_result.get("task_id") or f"subtask_{len(self.tasks)}_{datetime.now().timestamp():.0f}"
        if delegation_result.get("status") == "error":
            self.tasks[task_id] = {
                "description": task_description,
                "agent_type": agent_type,
                "context_strategy": context_strategy,
                "status": "error",
                "created_at": datetime.now().isoformat(),
                "result": delegation_result,
            }
            return {
                "task_id": task_id,
                "status": "error",
                "error": delegation_result.get("error") or "Subagent delegation failed",
            }
        status = "running" if background else delegation_result.get("status", "completed")
        self.tasks[task_id] = {
            "description": task_description,
            "agent_type": agent_type,
            "context_strategy": context_strategy,
            "status": status,
            "created_at": datetime.now().isoformat(),
            "result": delegation_result if background else delegation_result.get("result"),
        }
        if background:
            return {
                "task_id": task_id,
                "status": "running",
                "background": True,
                "message": "Subagent started in background. Use collect_tasks to wait for its report.",
            }
        return {
            "task_id": task_id,
            "status": status,
            "delegation_result": delegation_result,
        }

    def _sync_subagent_task_rows(self, rows: Any) -> None:
        for row in rows or []:
            task_id = row.get("task_id") if isinstance(row, dict) else None
            if task_id in self.tasks:
                self.tasks[task_id]["status"] = row.get("status")
                self.tasks[task_id]["result"] = row.get("result")

    def _drain_subagent_reports(self) -> Any:
        reports = self.multi_agent_system.drain_reports()
        self._sync_subagent_task_rows(reports)
        return reports

    async def _wait_subagent_reports(self) -> Any:
        reports = await self.multi_agent_system.wait_for_background_reports()
        self._sync_subagent_task_rows(reports)
        return reports

    async def collect_tasks(
        self,
        task_ids: Optional[Any] = None,
        wait: bool = True,
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        if isinstance(task_ids, str):
            task_ids = [task_ids]
        wait_seconds = float(timeout) if timeout and int(timeout) > 0 else None
        rows = await self.multi_agent_system.collect_tasks(
            task_ids=list(task_ids) if task_ids else None,
            wait=bool(wait),
            timeout=wait_seconds,
        )
        self._sync_subagent_task_rows(rows)
        return {"tasks": rows}

    def get_task_status(self, task_id: str) -> Dict[str, Any]:
        row = self.multi_agent_system.get_task_status(str(task_id or ""))
        if row.get("status") != "error" and task_id in self.tasks:
            self.tasks[task_id]["status"] = row.get("status")
            self.tasks[task_id]["result"] = row.get("result")
        return row

    async def cancel_task(self, task_id: str) -> Dict[str, Any]:
        row = await self.multi_agent_system.cancel_task(str(task_id or ""))
        if task_id in self.tasks:
            self.tasks[task_id]["status"] = row.get("status")
            self.tasks[task_id]["result"] = row.get("result")
        return row

    async def check_task_status(self, task_id: str) -> Dict[str, Any]:
        return self.get_task_status(task_id)

    async def create_sub_agent(
        self, agent_type: str = "code", capabilities: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """创建SubAgent"""
        agent_id = f"sub_{agent_type}_{len(self.sub_agents)}"

        # 根据类型选择系统提示
        if agent_type == "code":
            system_prompt = """You are a specialized code-writing agent.
            Focus on:
            1. Write high-quality, maintainable code
            2. Follow best practices and coding standards
            3. Add necessary comments and documentation
            4. Write unit tests
            5. Keep it simple: complete the task with minimal changes to existing code
            6. Prefer incremental updates over full rewrites for small code changes
            7. Extend or modify existing code rather than creating new redundant files

            Use the provided tools to complete your task."""
        elif agent_type == "test":
            system_prompt = """You are a specialized testing agent.
            Focus on:
            1. Write comprehensive test cases
            2. Test edge cases and exception handling
            3. Performance and stress testing
            4. Generate test reports

            Use the provided tools to complete your task."""
        elif agent_type == "research":
            system_prompt = """You are a research agent.
            Focus on:
            1. Analyze requirements and scope
            2. Search for relevant documentation and best practices
            3. Provide comprehensive analysis and recommendations

            Use the provided tools to complete your task."""
        else:
            system_prompt = """You are a general-purpose sub-agent.
            Focus on completing the assigned task efficiently.
            Use the provided tools to complete your task."""

        # 注入项目目录信息到子代理系统提示词
        project_path_str = f"\n\nYour current working directory is: {self.project_path.absolute()}\nAll file operations should use paths relative to this directory.\nUser skills directory: {self.skills_manager.user_skills_dir}"
        system_prompt += project_path_str

        # 创建SubAgent
        tool_names = (set(self.active_tool_names) - {"run_skills", "delegate_task", "create_sub_agent"}) | {"submit_result"}
        child_caller = self._create_model_caller(self.model_config, tool_names)
        child_tools = {k: v for k, v in self.tools.items() if k in tool_names}
        profile = settings.get_model_profile(self.model_config.get("name"))
        route = {
            "provider": str(profile.get("name") or "").split("-", 1)[0],
            "model": str(profile.get("name") or ""),
            "context_window": int(profile.get("context_window") or settings.context.max_context_length or 1_000_000),
            "max_output_tokens": int(profile.get("max_output_tokens") or profile.get("max_tokens") or 0),
            "pricing": profile.get("pricing") if isinstance(profile.get("pricing"), dict) else None,
        }
        child_manager = None
        child_session_id = None
        try:
            child_manager = SessionManager(self.project_path)
            child_session_id = await child_manager.create_session(
                f"subagent {agent_id}", title=f"[subagent] {agent_id}"
            )
        except Exception:
            child_manager = None
        sub_agent = SubAgent(
            agent_id=agent_id,
            system_prompt=system_prompt,
            model_caller=child_caller,
            tools=child_tools,
            context_manager=self.context_manager,
            parent_agent_id=self.agent_id,
            project_path=self.project_path,
            context_config=settings.context,
            route_context=route,
            session_manager=child_manager,
            usage_meta={
                "source": "subagent",
                "session_id": child_session_id or f"{self.session_manager.current_session_id}:{agent_id}",
                "parent_session_id": self.session_manager.current_session_id,
                "model": self.model_config.get("name"),
                "gateway": self.model_config.get("gateway"),
                "tools_hash": fingerprint({k: v for k, v in get_all_schemas().items() if k in tool_names}),
            },
            max_iterations=settings.MAX_SUB_AGENT_ITERATIONS,
        )
        sub_agent.agent_depth = self.agent_depth + 1

        self.sub_agents[agent_id] = sub_agent

        return {
            "agent_id": agent_id,
            "agent_type": agent_type,
            "status": "created",
            "capabilities": capabilities if capabilities is not None else ["general"],
        }

    async def list_mcp_tools(self) -> Dict[str, Any]:
        """列出所有MCP工具"""
        try:
            tools_result = await self.mcp_manager.list_available_tools()
            return {
                "success": True,
                "tools": tools_result.get("tools", {}),
                "count": tools_result.get("count", 0),
                "connected_servers": tools_result.get("connected_servers", []),
            }
        except Exception as e:
            return {"error": f"Get MCPtool list failed: {str(e)}"}

    async def call_mcp_tool(
        self, tool_name: str, arguments: Optional[Dict] = None
    ) -> Dict[str, Any]:
        """调 with MCP工具"""
        try:
            result = await self.mcp_manager.call_tool(tool_name, arguments or {})
            return result
        except Exception as e:
            return {"error": f"MCP tool call failed: {str(e)}"}

    async def get_mcp_status(self) -> Dict[str, Any]:
        """Get MCP server状态"""
        try:
            status_result = await self.mcp_manager.get_server_status()
            return status_result
        except Exception as e:
            return {"error": f"Get MCP status failed: {str(e)}"}

    async def new_session(
        self, task: str, title: Optional[str] = None
    ) -> Dict[str, Any]:
        """创建新会话"""
        try:
            session_id = await self.session_manager.create_session(task, title)
            return {
                "success": True,
                "session_id": session_id,
                "message": "New session created",
            }
        except Exception as e:
            return {"error": f"Create session failed: {str(e)}"}

    async def continue_session(
        self, message: str, session_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """继续当前会话或指定会话"""
        try:
            # 添加 user消息
            added = await self.session_manager.add_message("user", message)
            if not added:
                return {"error": "Message add failed, possibly exceeding token limit"}

            # Get 会话历史
            messages = await self.session_manager.get_messages(session_id)

            return {
                "success": True,
                "session_id": session_id or self.session_manager.current_session_id,
                "messages": messages,
                "conversation_preview": await self.session_manager.get_conversation_history(),
            }
        except Exception as e:
            return {"error": f"Continue session failed: {str(e)}"}

    async def list_sessions(self) -> Dict[str, Any]:
        """列出所有会话"""
        try:
            sessions = await self.session_manager.list_sessions()
            return {"success": True, "sessions": sessions, "count": len(sessions)}
        except Exception as e:
            return {"error": f"Get session list failed: {str(e)}"}

    async def switch_session(self, session_id: str) -> Dict[str, Any]:
        """切换到指定会话"""
        try:
            success = await self.session_manager.switch_session(session_id)
            if success:
                return {
                    "success": True,
                    "session_id": session_id,
                    "message": "Session switched successfully",
                }
            else:
                return {"error": f"Session not found: {session_id}"}
        except Exception as e:
            return {"error": f"Switch session failed: {str(e)}"}

    async def delete_session(self, session_id: str) -> Dict[str, Any]:
        """删除会话"""
        try:
            success = await self.session_manager.delete_session(session_id)
            if success:
                from ..utils.todo_manager import get_todo_manager
                todo_mgr = get_todo_manager(self.project_path)
                todo_mgr.remove_session_todo(session_id)
                return {
                    "success": True,
                    "session_id": session_id,
                    "message": "Session deleted",
                }
            else:
                return {"error": f"Session not found: {session_id}"}
        except Exception as e:
            return {"error": f"Delete session failed: {str(e)}"}

    async def get_conversation_history(
        self,
        session_id: str = None,
        range_from: int = 0,
        range_to: int = None,
        max_content_chars: int = 100,
    ) -> Dict[str, Any]:
        """获取对话历史消息"""
        try:
            return await self.session_manager.get_conversation_history(
                session_id=session_id,
                range_from=range_from,
                range_to=range_to,
                max_content_chars=max_content_chars,
            )
        except Exception as e:
            return {"error": f"Get conversation history failed: {str(e)}"}

    # 移除复杂规划功能，使 with ReAct内置的动态规划
    # 相关的create_plan、execute_plan_step、get_plan_status等方法已删除

    async def get_session_stats(self) -> Dict[str, Any]:
        """Get 会话统计信息"""
        try:
            stats = self.session_manager.get_session_stats()
            return {"success": True, "stats": stats}
        except Exception as e:
            return {"error": f"Get session stats failed: {str(e)}"}

    async def get_project_status(self) -> Dict[str, Any]:
        """Get 项目状态"""
        try:
            # Get Git状态
            git_status = {}
            try:
                no_window = (
                    {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
                    if os.name == "nt"
                    else {}
                )
                result = subprocess.run(
                    ["git", "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    cwd=self.project_path,
                    **no_window,
                )
                if result.returncode == 0:
                    if result.stdout.strip():
                        git_status["changed_files"] = len(
                            result.stdout.strip().split("\n")
                        )
                    else:
                        git_status["changed_files"] = 0
                    git_status["has_changes"] = bool(result.stdout.strip())
            except:
                git_status["error"] = "Git not initialized or unavailable"

            # 统计文件
            file_count = 0
            total_size = 0
            for file_path in self.project_path.rglob("*"):
                if file_path.is_file():
                    file_count += 1
                    total_size += file_path.stat().st_size

            return {
                "project_path": str(self.project_path),
                "file_count": file_count,
                "total_size_bytes": total_size,
                "git_status": git_status,
                "active_tasks": len(
                    [t for t in self.tasks.values() if t["status"] != "completed"]
                ),
                "sub_agents": len(self.sub_agents),
            }

        except Exception as e:
            return {"error": str(e)}

    def __del__(self):
        """析构函数 - 不再尝试异步清理，避免 Windows 上 _sock.fileno() 错误刷屏。
        资源清理由 execute() 的 finally 块中 web_tools.cleanup() 完成。"""
        pass
