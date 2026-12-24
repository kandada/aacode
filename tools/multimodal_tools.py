# Copyright (c) 2024-2026 xiefujin <490021684@qq.com>
# Licensed under GNU GPLv3, see LICENSE file for full license terms.

# 多模态工具
# tools/multimodal_tools.py
"""
多模态理解工具 - 支持图片和视频理解
"""

import asyncio
import base64
import logging
import os
import sys
from pathlib import Path
from typing import Dict, Any, List, Optional, Union
import openai
from aacode.i18n import t

logger = logging.getLogger(__name__)


def normalize_anthropic_base_url(base_url: str) -> str:
    """Normalize Anthropic-compatible base URL before SDK appends /v1/messages."""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return base
    lower = base.lower()
    if any(token in lower for token in ("minimax", "deepseek", "moonshot")):
        if base.endswith("/v1/anthropic"):
            return base[: -len("/v1/anthropic")] + "/anthropic"
        if base.endswith("/anthropic/v1"):
            return base[:-3]
        if base.endswith("/v1"):
            return base[:-3] + "/anthropic"
        if not base.endswith("/anthropic"):
            return base + "/anthropic"
        return base
    if base.endswith("/v1"):
        return base[:-3]
    return base

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from config import settings
else:
    from ..config import settings


class MultimodalTools:
    """多模态理解工具集"""

    def __init__(self, project_path: Path, main_model_config: Optional[Dict[str, Any]] = None):
        self.project_path = project_path
        self.main_model_config = main_model_config or {}
        self._encoded_cache: Dict[str, tuple] = {}
        self._semaphore = asyncio.Semaphore(
            max(1, int(getattr(settings.multimodal, "max_concurrency", 2) or 2))
        )
        self._init_model_config()

    def _init_model_config(self):
        """Auto-resolve the effective vision route.

        No explicit enable switch: explicit user selection wins when usable,
        otherwise a multimodal main model is the default, otherwise pick a
        deterministic available vision model. With no available model the
        route is empty.
        """
        self.default_model = getattr(settings.multimodal, "default_model", "")
        self.models = getattr(settings.multimodal, "models", {})
        selected_key = str(self.default_model or "")
        candidate = {}
        if selected_key:
            resolved = self._resolve_model_config(selected_key)
            if self._config_available(resolved) and self._config_supports_vision(resolved):
                candidate = resolved
        if not candidate:
            main = self._main_vision_config()
            if main:
                candidate = main
        if not candidate:
            candidate = self._auto_vision_config()
        self.current_model_config = candidate or {}
        if candidate and candidate.get("model_key"):
            self.default_model = str(candidate["model_key"])

    @staticmethod
    def _config_supports_vision(cfg: Dict[str, Any]) -> bool:
        if not isinstance(cfg, dict):
            return False
        return bool(cfg.get("image") or cfg.get("vision") or cfg.get("multimodal") or cfg.get("video"))

    @staticmethod
    def _config_available(cfg: Dict[str, Any]) -> bool:
        if not isinstance(cfg, dict) or not cfg.get("name"):
            return False
        if str(cfg.get("api_key") or "").strip():
            return True
        provider = str(cfg.get("provider") or "").strip().upper()
        return bool(provider and os.getenv(f"{provider}_API_KEY")) or bool(os.getenv("MULTIMODAL_API_KEY"))

    def _entry_has_credentials(self, entry: Dict[str, Any]) -> bool:
        if str(entry.get("api_key") or "").strip():
            return True
        provider_id = str(entry.get("provider") or "").strip()
        provider = (getattr(settings.model, "providers", {}) or {}).get(provider_id)
        if isinstance(provider, dict):
            if str(provider.get("api_key") or "").strip():
                return True
            env_key = str(provider.get("env_key") or "").strip()
            if env_key and os.getenv(env_key):
                return True
        if provider_id and os.getenv(f"{provider_id.upper()}_API_KEY"):
            return True
        return False

    def _main_vision_config(self) -> Dict[str, Any]:
        try:
            from aacode.utils.media_content import main_model_image_capable
            name = str((self.main_model_config or {}).get("name") or settings.model.default_model or "")
            profile = settings.get_model_profile(name) if name else settings.get_model_profile()
            merged = {**(profile or {}), **(self.main_model_config or {})}
            if not main_model_image_capable(merged):
                return {}
            config = dict(merged)
            config["model_key"] = str(config.get("model_key") or config.get("key") or name)
            config["image"] = True
            config["multimodal"] = True
            return config if self._config_available(config) and self._config_supports_vision(config) else {}
        except Exception:
            return {}

    def _auto_vision_config(self) -> Dict[str, Any]:
        model_models = getattr(settings.model, "models", {}) or {}
        for key in sorted(model_models):
            entry = model_models.get(key)
            if not isinstance(entry, dict) or entry.get("enabled") is False:
                continue
            if not (entry.get("multimodal") or entry.get("image") or entry.get("vision") or entry.get("video")):
                continue
            if not self._entry_has_credentials(entry):
                continue
            cfg = self._resolve_model_config(str(key))
            if self._config_available(cfg) and self._config_supports_vision(cfg):
                return cfg
        for key in sorted(self.models or {}):
            entry = self.models.get(key)
            if not isinstance(entry, dict) or entry.get("enabled") is False:
                continue
            if not (entry.get("image", entry.get("vision", entry.get("multimodal", False))) or entry.get("video")):
                continue
            cfg = self._resolve_model_config(str(key))
            if self._config_available(cfg) and self._config_supports_vision(cfg):
                return cfg
        return {}

    def _provider_entry_for(self, key: str):
        models = getattr(settings.model, "models", {}) or {}
        if not key:
            return key, None
        if key in models and isinstance(models.get(key), dict):
            return key, models[key]
        # Legacy key may point at a model whose catalog entry uses another key.
        legacy = self.models.get(key) if isinstance(self.models, dict) else None
        legacy_name = str((legacy or {}).get("name") or key)
        for candidate_key, entry in models.items():
            if not isinstance(entry, dict):
                continue
            if str(entry.get("name") or "") == legacy_name:
                return candidate_key, entry
        return key, None

    def _resolve_model_config(self, model_name: Optional[str] = None) -> Dict[str, Any]:
        key = str(model_name or self.default_model or "")
        resolved_key, entry = self._provider_entry_for(key)
        if isinstance(entry, dict):
            profile = settings.get_model_profile(resolved_key)
            provider_id = str(entry.get("provider") or "")
            provider = (settings.model.providers or {}).get(provider_id) if provider_id else None
            api_key = (
                profile.get("api_key")
                or entry.get("api_key")
                or (provider or {}).get("api_key")
                or ""
            )
            base_url = profile.get("base_url") or entry.get("base_url") or (provider or {}).get("base_url") or ""
            gateway = profile.get("gateway") or entry.get("gateway") or ("anthropic" if "anthropic" in str((provider or {}).get("type") or "") else "openai")
            image = bool(entry.get("multimodal", profile.get("multimodal", False)))
            video = bool(entry.get("video", False))
            audio = bool(entry.get("audio", False))
            pdf = bool(entry.get("pdf", False))
            return {
                "model_key": resolved_key,
                "name": str(profile.get("name") or entry.get("name") or key),
                "display_name": str(entry.get("display_name") or profile.get("name") or entry.get("name") or key),
                "provider": provider_id or str(profile.get("provider") or ""),
                "base_url": base_url,
                "api_key": api_key,
                "gateway": gateway,
                "image": image,
                "video": video,
                "audio": audio,
                "pdf": pdf,
                "multimodal": image or video,
            }
        legacy = self.models.get(key) if isinstance(self.models, dict) else None
        if isinstance(legacy, dict):
            result = dict(legacy)
            result.setdefault("model_key", key)
            result.setdefault("gateway", "openai")
            result["image"] = bool(legacy.get("image", legacy.get("vision", legacy.get("multimodal", True))))
            result["video"] = bool(legacy.get("video", False))
            result["audio"] = bool(legacy.get("audio", False))
            result["pdf"] = bool(legacy.get("pdf", False))
            result["multimodal"] = result["image"] or result["video"]
            if not str(result.get("api_key") or "").strip():
                provider = str(result.get("provider") or "").strip().upper()
                result["api_key"] = (
                    (os.getenv(f"{provider}_API_KEY") if provider else "")
                    or os.getenv("MULTIMODAL_API_KEY")
                    or ""
                )
            result["_legacy"] = True
            return result
        return {}

    def _create_minimax_config(self):
        """Legacy compatibility helper retained for old configs."""
        minimax_config = {
            "name": "MiniMax-M2.5",
            "provider": "minimax",
            "gateway": "anthropic",
            "base_url": settings.model.base_url or os.getenv("MULTIMODAL_API_URL") or "https://api.minimax.chat/v1",
            "api_key": settings.model.api_key or os.getenv("LLM_API_KEY"),
            "image": True,
            "video": True,
            "vision": True,
            "max_image_size": 10485760,
            "max_video_size": 104857600,
            "supported_formats": {
                "images": [".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"],
                "videos": [".mp4", ".avi", ".mov", ".mkv", ".webm"],
            },
        }
        self.models["minimax_m2.5"] = minimax_config
        self.default_model = "minimax_m2.5"
        self.current_model_config = minimax_config

    def _get_model_config(self, model_name: Optional[str] = None) -> Dict[str, Any]:
        if model_name:
            cfg = self._resolve_model_config(model_name)
            if self._config_available(cfg):
                return cfg
        return dict(self.current_model_config or {})

    @staticmethod
    def _mime_type(path: Path) -> str:
        suffix = path.suffix.lower()
        return {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".bmp": "image/bmp",
        }.get(suffix, "application/octet-stream")

    def _encode_image(self, image_path: str) -> str:
        """将图片编码为base64（按路径+mtime缓存）"""
        path = Path(image_path)
        try:
            stat = path.stat()
            key = str(path.resolve())
            cached = self._encoded_cache.get(key)
            if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
                return cached[2]
        except OSError:
            key = image_path
            stat = None
        with open(image_path, "rb") as image_file:
            encoded = base64.b64encode(image_file.read()).decode("utf-8")
        if stat is not None:
            self._encoded_cache[key] = (stat.st_mtime_ns, stat.st_size, encoded)
        return encoded

    def _validate_file(
        self, file_path: str, file_type: str = "image", model_config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """验证文件是否存在且格式正确"""
        model_config = model_config or self.current_model_config

        if file_type == "image":
            allowed_formats = model_config.get("supported_formats", {}).get(
                "images", [".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"]
            )
            max_size = model_config.get("max_image_size", 10485760)
        else:
            allowed_formats = model_config.get("supported_formats", {}).get(
                "videos", [".mp4", ".avi", ".mov", ".mkv", ".webm"]
            )
            max_size = model_config.get("max_video_size", 104857600)

        # 检查文件是否存在
        if not os.path.exists(file_path):
            return {"valid": False, "error": f"File not found: {file_path}"}

        # 检查文件大小
        file_size = os.path.getsize(file_path)
        if file_size > max_size:
            max_size_mb = max_size / (1024 * 1024)
            actual_size_mb = file_size / (1024 * 1024)
            return {
                "valid": False,
                "error": f"File too large: {actual_size_mb:.1f}MB, max supported: {max_size_mb:.1f}MB",
            }

        # 检查文件格式
        file_ext = Path(file_path).suffix.lower()
        if file_ext not in allowed_formats:
            return {
                "valid": False,
                "error": f"Unsupported file format: {file_ext}, supported formats: {', '.join(allowed_formats)}",
            }

        return {"valid": True, "size": file_size}

    async def read_image(self, image_path: str = "", **kwargs) -> str:
        """Load a project image into the routed main model context."""
        if not image_path:
            image_path = kwargs.pop("image", kwargs.pop("path", kwargs.pop("file", "")))
        main_cfg = self.main_model_config or {}
        from aacode.utils.media_content import main_model_image_capable
        if not main_model_image_capable(main_cfg):
            return (
                "read_image is unavailable for the current routed model: it does not "
                "declare image input. Use understand_image(image_path=...) for a text description."
            )
        if not image_path:
            return "read_image requires image_path."
        candidate = Path(image_path)
        if not candidate.is_absolute():
            candidate = self.project_path / candidate
        try:
            full = candidate.resolve()
            root = self.project_path.resolve()
            if full != root and root not in full.parents:
                return "read_image path must stay inside the project directory."
            if not full.is_file():
                return f"read_image file not found: {image_path}"
            rel = str(full.relative_to(root))
        except Exception:
            return "read_image path must stay inside the project directory."
        # Validate image type/size using main route limits when present.
        validation = self._validate_file(str(full), "image", main_cfg)
        if not validation.get("valid"):
            return f"read_image failed: {validation.get('error', 'invalid image')}"
        if validation.get("size", 0) <= 0:
            return "read_image failed: image file is empty"
        if any(ch in rel for ch in "[]\n\r"):
            return "read_image failed: image path cannot contain '[', ']', or newlines"
        from aacode.utils.media_content import make_read_image_marker
        return make_read_image_marker(rel)

    async def understand_image(
        self, image_path: str, prompt: str = "Please describe the content of this image in detail", **kwargs
    ) -> Dict[str, Any]:
        """
        理解单张或多张图片的内容

        Args:
            image_path: 图片路径，支持单张图片或用逗号分隔的多张图片路径
                       例如: "image1.jpg" 或 "image1.jpg,image2.png"
            prompt: 提问内容
            **kwargs: 其他参数（用于兼容）
        """
        try:
            if not image_path:
                for alt in ("image", "path", "file"):
                    image_path = kwargs.pop(alt, "")
                    if image_path:
                        break
            model_config = self._get_model_config(kwargs.get("model"))
            if not model_config.get("name"):
                return {"error": "No available vision model configured."}
            if not model_config.get("image", True):
                return {"error": f"Current model {model_config.get('name')} does not support image understanding"}

            # 处理多张图片
            image_paths = [p.strip() for p in image_path.split(",")]

            # 解析所有图片路径为完整路径
            resolved_paths: List[Path] = []
            for img_path in image_paths:
                if not os.path.isabs(img_path):
                    full_path = self.project_path / img_path
                else:
                    full_path = Path(img_path)
                resolved_paths.append(full_path)

            # 验证所有图片
            for img_path in resolved_paths:
                validate_result = self._validate_file(str(img_path), "image", model_config)
                if not validate_result["valid"]:
                    return {"error": validate_result["error"]}

            # 编码所有图片
            image_contents = []
            for img_path in image_paths:
                # 如果是相对路径，尝试相对于项目路径
                if not os.path.isabs(img_path):
                    full_path = self.project_path / img_path
                else:
                    full_path = Path(img_path)

                base64_image = self._encode_image(str(full_path))
                image_contents.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{self._mime_type(Path(full_path))};base64,{base64_image}"
                        },
                    }
                )

            # 构建消息
            messages = [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": prompt}, *image_contents],
                }
            ]

            # 调用API
            response = await self._call_vision_api(messages, model_config)

            return {
                "success": True,
                "description": response,
                "images_count": len(image_paths),
                "images": image_paths,
            }

        except Exception as e:
            return {"error": f"Image understanding failed: {str(e)}"}

    async def understand_video(
        self,
        video_path: str,
        prompt: str = "Please describe the content of this video in detail, including scenes, characters, actions, etc.",
        **kwargs,
    ) -> Dict[str, Any]:
        """
        理解视频内容

        Args:
            video_path: 视频文件路径
            prompt: 提问内容
            **kwargs: 其他参数
        """
        try:
            if not video_path:
                for alt in ("video", "path", "file"):
                    video_path = kwargs.pop(alt, "")
                    if video_path:
                        break
            model_config = self._get_model_config(kwargs.get("model"))

            # 检查模型是否支持视频
            if not model_config.get("video", False):
                return {"error": f"Current model {model_config.get('name')} does not support video understanding"}

            # 解析视频路径为完整路径
            video_full_path = Path(video_path)
            if not video_full_path.is_absolute():
                video_full_path = self.project_path / video_path

            # 验证视频文件
            validate_result = self._validate_file(str(video_full_path), "video", model_config)
            if not validate_result["valid"]:
                return {"error": validate_result["error"]}

            # 对于视频，需要将视频帧提取或使用其他方式处理
            # 这里使用 base64 编码视频（注意：视频过大会导致API调用失败）
            # Kimi K2.5 原生支持视频输入

            # 读取视频文件并编码
            with open(str(video_full_path), "rb") as video_file:
                base64_video = base64.b64encode(video_file.read()).decode("utf-8")

            # 构建消息 - 视频使用 url 类型
            messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "video_url",
                            "video_url": {
                                "url": f"data:video/{video_full_path.suffix[1:]};base64,{base64_video}"
                            },
                        },
                    ],
                }
            ]

            # 调用API
            response = await self._call_vision_api(messages, model_config)

            return {
                "success": True,
                "description": response,
                "video": str(video_full_path),
            }

        except Exception as e:
            return {"error": f"Video understanding failed: {str(e)}"}

    async def understand_ui_design(
        self,
        design_path: str,
        prompt: str = "Please analyze this UI design in detail, describe the layout, colors, components, etc., and try to generate corresponding HTML/CSS code",
        generate_code: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        """
        理解UI设计稿并生成前端代码

        Args:
            design_path: 设计稿路径（图片或多个图片）
            prompt: 提问内容
            generate_code: 是否生成前端代码
            **kwargs: 其他参数
        """
        try:
            if not design_path:
                for alt in ("design", "path", "image", "file"):
                    design_path = kwargs.pop(alt, "")
                    if design_path:
                        break
            if "code" in kwargs:
                generate_code = kwargs.pop("code")
            model_config = self._get_model_config(kwargs.get("model"))
            if not model_config.get("image", True):
                return {"error": f"Current model {model_config.get('name')} does not support image understanding"}

            # 处理多张图片
            design_paths = [p.strip() for p in design_path.split(",")]

            # 解析所有图片路径为完整路径
            resolved_paths: List[Path] = []
            for img_path in design_paths:
                if not os.path.isabs(img_path):
                    full_path = self.project_path / img_path
                else:
                    full_path = Path(img_path)
                resolved_paths.append(full_path)

            # 验证所有图片
            for img_path in resolved_paths:
                validate_result = self._validate_file(str(img_path), "image", model_config)
                if not validate_result["valid"]:
                    return {"error": validate_result["error"]}

            # 构建更详细的prompt
            if generate_code:
                full_prompt = f"""{prompt}

Please output the analysis result in the following format:

## UI Analysis
1. Overall layout:
2. Color scheme:
3. Typography:
4. Components:
5. Responsive design:

## Frontend Code
Please generate corresponding HTML/CSS code (use pure CSS, no frameworks):
```html
<!-- Complete code -->
```
"""
            else:
                full_prompt = prompt

            # 编码所有图片
            image_contents = []
            for img_path in design_paths:
                if not os.path.isabs(img_path):
                    full_path = self.project_path / img_path
                else:
                    full_path = Path(img_path)

                base64_image = self._encode_image(str(full_path))
                image_contents.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{self._mime_type(Path(full_path))};base64,{base64_image}"
                        },
                    }
                )

            messages = [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": full_prompt}, *image_contents],
                }
            ]

            # 调用API
            response = await self._call_vision_api(messages, model_config)

            return {
                "success": True,
                "analysis": response,
                "designs_count": len(design_paths),
                "designs": design_paths,
                "code_generated": generate_code,
            }

        except Exception as e:
            return {"error": f"UI design understanding failed: {str(e)}"}

    async def _call_vision_api(self, messages: List[Dict], model_config: Dict) -> str:
        """Call the selected multimodal model with timeout, retry and concurrency control."""
        timeout = float(getattr(settings.multimodal, "request_timeout", 120) or 120)
        retries = max(0, int(getattr(settings.multimodal, "max_retries", 1) or 0))
        last_exc = None
        async with self._semaphore:
            for attempt in range(retries + 1):
                try:
                    return await asyncio.wait_for(
                        self._call_vision_api_once(messages, model_config), timeout=timeout
                    )
                except Exception as exc:
                    last_exc = exc
                    text = str(exc).lower()
                    retryable = isinstance(exc, asyncio.TimeoutError) or any(marker in text for marker in ("timeout", "connection", "429", "rate limit", "500", "502", "503", "504", "temporar"))
                    if attempt >= retries or not retryable:
                        raise
                    await asyncio.sleep(min(2.0, 0.5 * (attempt + 1)))
        raise last_exc or RuntimeError("Multimodal request failed")

    async def _call_vision_api_once(self, messages: List[Dict], model_config: Dict) -> str:
        """Call the selected multimodal model using its real provider route."""
        model_name = model_config.get("name") or "kimi-k2.5"
        api_key = (
            model_config.get("api_key")
            or os.getenv("MULTIMODAL_API_KEY")
            or settings.get_model_profile(model_config.get("model_key") or model_name).get("api_key")
            or settings.model.api_key
        )
        base_url = (
            model_config.get("base_url")
            or os.getenv("MULTIMODAL_API_URL")
            or settings.get_model_profile(model_config.get("model_key") or model_name).get("base_url")
            or "https://api.openai.com/v1"
        )
        gateway = str(model_config.get("gateway") or "openai").lower()
        if not api_key:
            raise ValueError("Multimodal model API key not configured")

        if "anthropic" in gateway:
            return await self._call_anthropic_vision(messages, model_config, api_key, base_url, model_name)

        client = openai.AsyncOpenAI(api_key=api_key, base_url=base_url)
        simplified_messages = self._simplify_messages_for_api(messages)
        try:
            response = await client.chat.completions.create(
                model=model_name,
                messages=simplified_messages,  # type: ignore
                temperature=0.7,
                max_tokens=4096,
            )
            content = response.choices[0].message.content
            return content if content is not None else ""
        except Exception as e:
            logger.exception("Multimodal API call failed: %s", e)
            raise

    async def _call_anthropic_vision(
        self, messages: List[Dict], model_config: Dict, api_key: str, base_url: str, model_name: str
    ) -> str:
        try:
            import anthropic
        except ImportError as exc:
            raise RuntimeError("Anthropic SDK is required for Anthropic multimodal models") from exc
        converted = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            blocks = []
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "text":
                        blocks.append({"type": "text", "text": part.get("text", "")})
                    elif part.get("type") == "image_url":
                        url = str((part.get("image_url") or {}).get("url") or "")
                        if ";base64," in url:
                            header, data = url.split(";base64,", 1)
                            media_type = header.replace("data:", "") or "image/png"
                            blocks.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}})
                    elif part.get("type") == "video_url":
                        raise ValueError("Anthropic gateway does not support video input")
            else:
                blocks.append({"type": "text", "text": str(content)})
            converted.append({"role": "user" if role != "assistant" else "assistant", "content": blocks})
        saved = os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
        try:
            client = anthropic.AsyncAnthropic(
                api_key=api_key,
                base_url=normalize_anthropic_base_url(base_url),
            )
        finally:
            if saved is not None:
                os.environ["ANTHROPIC_AUTH_TOKEN"] = saved
        response = await client.messages.create(model=model_name, max_tokens=4096, messages=converted)
        texts = [getattr(block, "text", "") for block in getattr(response, "content", []) if getattr(block, "type", "") == "text"]
        return "\n".join(t for t in texts if t)

    def _simplify_messages_for_api(self, messages: List[Dict]) -> List[Dict[str, Any]]:
        """简化消息格式以兼容API"""
        simplified = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")

            if isinstance(content, list):
                # 处理多模态消息
                api_content = []
                for part in content:
                    if isinstance(part, dict):
                        if part.get("type") == "text":
                            api_content.append(
                                {"type": "text", "text": part.get("text", "")}
                            )
                        elif part.get("type") == "image_url" and isinstance(
                            part.get("image_url"), dict
                        ):
                            api_content.append(
                                {
                                    "type": "image_url",
                                    "image_url": {
                                        "url": part["image_url"].get("url", "")
                                    },
                                }
                            )
                simplified.append({"role": role, "content": api_content})
            else:
                simplified.append({"role": role, "content": content})
        return simplified

    def _convert_to_text_only(self, messages: List[Dict]) -> List[Dict[str, str]]:
        """将消息转换为纯文本格式"""
        text_messages = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")

            if isinstance(content, list):
                # 提取所有文本部分
                text_parts = []
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        text_parts.append(part.get("text", ""))
                text_content = " ".join(text_parts) if text_parts else "[Contains image content]"
                text_messages.append({"role": role, "content": text_content})
            else:
                text_messages.append({"role": role, "content": str(content)})
        return text_messages

    async def analyze_image_consistency(
        self,
        image_paths: str,
        prompt: str = "Please analyze the similarity of people in these images and determine if they are the same person",
        **kwargs,
    ) -> Dict[str, Any]:
        """
        分析多张图片中的人物一致性

        Args:
            image_paths: 多张图片路径，用逗号分隔
            prompt: 提问内容
            **kwargs: 其他参数
        """
        try:
            if not image_paths:
                for alt in ("images", "paths", "files", "image_path"):
                    image_paths = kwargs.pop(alt, "")
                    if image_paths:
                        break
            model_config = self._get_model_config(kwargs.get("model"))
            if not model_config.get("image", True):
                return {"error": f"Current model {model_config.get('name')} does not support image understanding"}

            # 处理多张图片
            paths = [p.strip() for p in image_paths.split(",")]

            if len(paths) < 2:
                return {"error": "At least two images are required for consistency analysis"}

            # 解析所有图片路径为完整路径
            resolved_paths: List[Path] = []
            for img_path in paths:
                if not os.path.isabs(img_path):
                    full_path = self.project_path / img_path
                else:
                    full_path = Path(img_path)
                resolved_paths.append(full_path)

            # 验证所有图片
            for img_path in resolved_paths:
                validate_result = self._validate_file(str(img_path), "image", model_config)
                if not validate_result["valid"]:
                    return {"error": validate_result["error"]}

            # 编码所有图片
            image_contents = []
            for img_path in paths:
                if not os.path.isabs(img_path):
                    full_path = self.project_path / img_path
                else:
                    full_path = Path(img_path)

                base64_image = self._encode_image(str(full_path))
                image_contents.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{self._mime_type(Path(full_path))};base64,{base64_image}"
                        },
                    }
                )

            full_prompt = f"""{prompt}

Please analyze the consistency of these images:
1. If they are images of people, determine if facial features, clothing, scenes, etc. are consistent
2. If they are images of objects, analyze if style, color, features, etc. are consistent
3. Provide a similarity score (0-100%) and detailed analysis
"""

            messages = [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": full_prompt}, *image_contents],
                }
            ]

            response = await self._call_vision_api(messages, model_config)

            return {
                "success": True,
                "analysis": response,
                "images_count": len(paths),
                "images": paths,
            }

        except Exception as e:
            logger.exception("Consistency analysis failed: %s", e)
            return {"error": f"Consistency analysis failed: {str(e)}"}


def get_multimodal_tools_schema() -> List[Dict[str, Any]]:
    """获取多模态工具的schema定义"""
    return [
        {
            "type": "function",
            "function": {
                "name": "read_image",
                "description": "Load a project image into the current model context for direct inspection (not via the configured vision model). Requires the routed main model and provider to support image input in tool results; if unavailable, use understand_image for a text description.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "image_path": {"type": "string", "description": "Project image path, e.g. 'attachments/screenshot.png'"},
                    },
                    "required": ["image_path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "understand_image",
                "description": "Understand image content - supports single or multiple images. Can be used to analyze screenshots, photos, design drafts, etc. This tool is especially suitable for scenarios where you need to view images but don't need to generate code.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "image_path": {
                            "type": "string",
                            "description": "Image path, supports single or multiple (comma separated). Example: 'screenshot.png' or 'img1.jpg,img2.png'",
                        },
                        "prompt": {
                            "type": "string",
                            "description": "What do you want to know about the image? Example: 'What is the main content of this image?'",
                        },
                    },
                    "required": ["image_path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "understand_video",
                "description": "Understand video content - analyze scenes, characters, actions, etc. in the video. Requires video file path.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "video_path": {"type": "string", "description": "Video file path"},
                        "prompt": {
                            "type": "string",
                            "description": "What do you want to know about the video? Example: 'What happened in the video?'",
                        },
                    },
                    "required": ["video_path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "understand_ui_design",
                "description": "Understand UI design drafts/page screenshots and generate frontend code - an important tool for frontend development. Can analyze design drafts or page screenshots, describe UI layout, colors, components, etc., and try to generate corresponding HTML/CSS code. This tool combines multimodal understanding with frontend development knowledge, avoiding disconnection between understanding and code.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "design_path": {
                            "type": "string",
                            "description": "Design draft path, supports single or multiple (comma separated). Example: 'mockup.png' or 'desktop.png,mobile.png'",
                        },
                        "prompt": {
                            "type": "string",
                            "description": "How do you want to analyze this design? Example: 'Please analyze this login page design'",
                        },
                        "generate_code": {
                            "type": "boolean",
                            "description": "Whether to generate frontend code, default is true",
                            "default": True,
                        },
                    },
                    "required": ["design_path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "analyze_image_consistency",
                "description": "Analyze consistency across multiple images (people or objects) - used to check if people in multiple images are the same person, or if object styles are consistent. Suitable for image creation and video production scenarios.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "image_paths": {
                            "type": "string",
                            "description": "Multiple image paths, comma separated. Example: 'person1.jpg,person2.jpg'",
                        },
                        "prompt": {
                            "type": "string",
                            "description": "What aspects of consistency do you want to analyze?",
                        },
                    },
                    "required": ["image_paths"],
                },
            },
        },
    ]


def effective_multimodal_capabilities() -> Dict[str, bool]:
    """Resolve capabilities of the currently selected multimodal model."""
    try:
        tools = MultimodalTools(Path("."))
        cfg = tools._get_model_config()
        return {
            "image": bool(cfg.get("image", cfg.get("multimodal", False))),
            "video": bool(cfg.get("video", False)),
            "audio": bool(cfg.get("audio", False)),
            "pdf": bool(cfg.get("pdf", False)),
        }
    except Exception:
        return {"image": False, "video": False, "audio": False, "pdf": False}
