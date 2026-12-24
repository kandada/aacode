#!/usr/bin/env python3
# Copyright (c) 2024-2026 xiefujin <490021684@qq.com>
# Licensed under GNU GPLv3, see LICENSE file for full license terms.

"""
aacode CLI - Command Line Interface
支持 pip install 后通过 aacode init / aacode run 运行
"""

import argparse
import asyncio
import os
import shutil
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
import yaml
from aacode.i18n import t
from aacode.utils.colors import style, GREEN


PRESET_MODELS = {
    "1": {
        "key": "deepseek",
        "name": "deepseek-chat",
        "gateway": "openai",
        "base_url": "https://api.deepseek.com/v1",
    },
    "2": {
        "key": "moonshot_kimi_k2.5",
        "name": "kimi-k2.5",
        "gateway": "openai",
        "base_url": "https://api.moonshot.cn/v1",
    },
    "3": {
        "key": "minimax_m2.5",
        "name": "MiniMax-M2.5",
        "gateway": "anthropic",
        "base_url": "https://api.minimax.chat/anthropic",
    },
}


def _write_env(env_file: Path, updates: dict):
    """去重更新写入 .env（保留已有其它键，覆盖同名键）"""
    existing = {}
    order = []
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            k = k.strip()
            if k not in existing:
                order.append(k)
            existing[k] = v.strip()
    for k, v in updates.items():
        if k not in existing:
            order.append(k)
        existing[k] = v
    lines = [f"{k}={existing[k]}" for k in order]
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(env_file, 0o600)
    except OSError:
        pass


def _update_yaml_model(config_file: Path, model: dict, api_key: str):
    """读-改-写 yaml：设置 default_model 及对应模型条目的 api_key/name/base_url/gateway"""
    data = {}
    if config_file.exists():
        try:
            data = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        except Exception:
            data = {}
    model_section = data.get("model")
    if not isinstance(model_section, dict):
        model_section = {}
    models = model_section.get("models")
    if not isinstance(models, dict):
        models = {}
    key = model["key"]
    entry = models.get(key) if isinstance(models.get(key), dict) else {}
    from aacode.config import DEFAULT_CONTEXT_WINDOW, DEFAULT_MAX_OUTPUT_TOKENS
    entry.setdefault("context_window", DEFAULT_CONTEXT_WINDOW)
    entry.setdefault("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
    entry.update(
        {
            "name": model["name"],
            "gateway": model["gateway"],
            "base_url": model["base_url"],
            "api_key": api_key,
        }
    )
    models[key] = entry
    model_section["models"] = models
    model_section["default_model"] = key
    data["model"] = model_section
    with open(config_file, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True)
    try:
        os.chmod(config_file, 0o600)
    except OSError:
        pass


def is_git_clone_mode():
    """检测是否在 git clone 模式下运行（存在 __pycache__ 或特定标记）"""
    return Path("aacode_config.yaml").exists() and Path("init.py").exists()


def is_pip_installed_mode():
    """检测是否通过 pip 安装模式运行"""
    try:
        import aacode

        return Path(aacode.__file__).parent.parent != Path.cwd() / "aacode"
    except ImportError:
        return False


def run_init_git_clone():
    """git clone 模式：执行原始的 init.py"""
    from aacode.init import init_project

    init_project()


def run_init_pip(argv=None):
    """Provider-first initialization: choose a provider and paste an API key.

    Built-in providers use the packaged catalog for endpoint/model defaults;
    only compatible providers ask for a Base URL. The new flow writes compact
    user YAML and does not create a legacy .env file.
    """
    import platformdirs
    from aacode.config import load_provider_catalog, popular_provider_entries, save_provider_connection

    parser = argparse.ArgumentParser(prog="aacode init")
    parser.add_argument("--provider", default="")
    parser.add_argument("--api-key-stdin", action="store_true", dest="api_key_stdin")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--model-id", default="")
    parser.add_argument("--env-key", default="")
    parser.add_argument("--refresh", action="store_true", help="Discover provider models after saving")
    args = parser.parse_args(argv or [])

    print("🚀 AACode Initialization Wizard\n")
    config_dir = Path(platformdirs.user_config_dir("com.aacode", roaming=True))
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_dir / "aacode_config.yaml"
    pkg_config = Path(__file__).parent / "aacode_config.yaml"
    if not config_file.exists() and pkg_config.exists():
        shutil.copy(pkg_config, config_file)
        print(style(t("cli.save_config", file=config_file), fg=GREEN))

    catalog = load_provider_catalog()
    popular = popular_provider_entries(20)
    recommended = [(str(i + 1), pid, label) for i, (pid, label) in enumerate(popular)]
    provider_id = args.provider.strip().lower()
    if not provider_id:
        print("Select provider:")
        for num, pid, label in recommended:
            print(f"  {num:>2}. {label} ({pid})")
        print("  Or type any provider id (see: aacode providers --all)")
        choice = input("Provider (id or number) [deepseek]: ").strip()
        if not choice:
            provider_id = "deepseek"
        elif choice.isdigit() and 1 <= int(choice) <= len(recommended):
            provider_id = recommended[int(choice) - 1][1]
        else:
            provider_id = choice.lower()
    if provider_id not in catalog:
        similar = [pid for pid in catalog if provider_id in pid.lower() or pid.lower() in provider_id][:5]
        print(f"❌ Unknown provider: {provider_id}")
        if similar:
            print("Close matches: " + ", ".join(similar))
        return 2
    provider = catalog.get(provider_id) or {}
    special = provider_id in ("openai-compatible", "anthropic-compatible")
    base_url = args.base_url.strip()
    if special and not base_url:
        base_url = input("Base URL: ").strip()
        while not base_url:
            print("❌ Base URL is required for compatible providers")
            base_url = input("Base URL: ").strip()

    api_key = args.api_key.strip()
    if args.api_key_stdin:
        api_key = sys.stdin.readline().strip()
    if not api_key and not args.env_key:
        env_name = str(provider.get("env_key") or "")
        prompt = f"API Key (leave empty to use {env_name}): " if env_name else "API Key: "
        api_key = input(prompt).strip()
    model_id = args.model_id.strip()
    if special and not model_id and not args.api_key_stdin:
        model_id = input("Model ID (optional, can discover later): ").strip()

    try:
        result = save_provider_connection(
            config_file,
            provider_id,
            api_key=api_key,
            base_url=base_url,
            env_key=args.env_key.strip(),
            model_id=model_id,
        )
    except ValueError as exc:
        print(f"❌ {exc}")
        return 2

    print(f"\n✅ Connected provider: {provider_id}")
    if result.get("default_model"):
        print(f"✅ Default model: {result['default_model']} ({result.get('model_name') or result['default_model']})")
    else:
        print("⚠ No default model yet. Add one with: aacode models --provider " + provider_id)
    print(f"Config: {config_file}")
    if args.refresh:
        try:
            from aacode.config import Settings
            from aacode.utils.providers import discover_provider_models
            settings = Settings(config_file=str(config_file))
            pconf = (settings.model.providers or {}).get(provider_id) or {}
            rows = discover_provider_models(pconf, provider_id=provider_id)
            print(f"Discovered {len(rows)} models. Run 'aacode models' to list them.")
        except Exception as exc:
            print(f"⚠ Model discovery failed: {exc}")
    else:
        print(f"Tip: run 'aacode models --provider {provider_id} --refresh' to discover models.")
    print("\n✅ Initialization complete! Run 'aacode run' to start")
    return 0

def _effective_settings():
    from aacode.config import Settings
    return Settings()


def run_providers(args):
    """List provider templates and configured credentials (never prints keys)."""
    import json
    parser = argparse.ArgumentParser(prog="aacode providers")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--all", action="store_true", dest="show_all", help="Include unconnected catalog providers")
    parsed = parser.parse_args(args)
    settings = _effective_settings()
    providers = settings.model.providers if isinstance(settings.model.providers, dict) else {}
    rows = []
    for pid, cfg in providers.items():
        if not isinstance(cfg, dict):
            continue
        key = cfg.get("api_key") or ""
        env_key = cfg.get("env_key") or ""
        has_key = bool(key or (env_key and os.getenv(env_key)))
        if not parsed.show_all and not has_key:
            continue
        rows.append({
            "id": pid,
            "name": cfg.get("name") or pid,
            "type": cfg.get("type") or cfg.get("gateway") or "openai_compatible",
            "base_url": cfg.get("base_url") or "",
            "has_key": has_key,
            "env_key": env_key,
        })
    if parsed.as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("No providers connected. Run 'aacode init' or 'aacode providers --all'.")
        return 0
    print("Providers:")
    for row in rows:
        key_state = "configured" if row["has_key"] else f"not set ({row['env_key'] or 'set api_key'})"
        print(f"  {row['id']:12} {row['type']:18} {row['base_url']}  key={key_state}")
    return 0


def run_models(args):
    """List models, optionally discovering candidates from a provider."""
    import json
    parser = argparse.ArgumentParser(prog="aacode models")
    parser.add_argument("provider", nargs="?", help="provider id or model filter")
    parser.add_argument("--provider", dest="provider_opt", default="")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parsed = parser.parse_args(args)
    provider_filter = parsed.provider_opt or parsed.provider or ""
    settings = _effective_settings()

    if parsed.refresh:
        if not provider_filter:
            print("Usage: aacode models --provider <provider-id> --refresh")
            return 2
        provider = (settings.model.providers or {}).get(provider_filter)
        if not isinstance(provider, dict):
            print(f"Unknown provider: {provider_filter}")
            return 2
        from aacode.utils.providers import ProviderDiscoveryError, discover_provider_models
        try:
            rows = discover_provider_models(provider, provider_id=provider_filter)
        except ProviderDiscoveryError as exc:
            print(f"Model discovery failed: {exc}")
            return 1
        if parsed.as_json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            print(f"Discovered {len(rows)} models from {provider_filter}:")
            for row in rows:
                ctx = row.get("context_window") or "?"
                out = row.get("max_output_tokens") or "?"
                print(f"  {row['id']}  (ctx {ctx}, out {out})")
        return 0

    from aacode.config import iter_available_models
    rows = []
    for key, entry, _provider in iter_available_models(settings):
        if provider_filter and provider_filter not in {str(key), str(entry.get("name") or ""), str(entry.get("provider") or "")}:
            continue
        rows.append({
            "key": key,
            "name": entry.get("name") or key,
            "provider": entry.get("provider") or "",
            "gateway": entry.get("gateway") or "openai",
            "context_window": entry.get("context_window"),
            "max_output_tokens": entry.get("max_output_tokens"),
        })
    if parsed.as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(f"{row['key']:32} {row['provider']:12} {row['name']}")
    return 0


def run_capabilities(args):
    """List or update multimodal capability overrides for a model."""
    parser = argparse.ArgumentParser(prog="aacode capabilities")
    parser.add_argument("--model", default="", help="Model key to edit")
    parser.add_argument("--image", choices=("on", "off"))
    parser.add_argument("--video", choices=("on", "off"))
    parser.add_argument("--audio", choices=("on", "off"))
    parser.add_argument("--pdf", choices=("on", "off"))
    parsed = parser.parse_args(args)
    settings = _effective_settings()
    if not parsed.model:
        from aacode.config import iter_available_models
        rows = []
        for key, entry, _provider in iter_available_models(settings):
            caps = [name for name in ("multimodal", "video", "audio", "pdf") if entry.get(name)]
            rows.append((key, str(entry.get("name") or key), ",".join(caps) or "-", str(entry.get("multimodal_source") or "unknown")))
        if not rows:
            print("No models available. Connect a provider first.")
            return 0
        print(f"{'key':32} {'name':28} {'capabilities':24} source")
        for row in rows:
            print(f"{row[0]:32} {row[1]:28} {row[2]:24} {row[3]}")
        return 0
    updates = {}
    for name, value in (("image", parsed.image), ("video", parsed.video), ("audio", parsed.audio), ("pdf", parsed.pdf)):
        if value is not None:
            updates[name] = value == "on"
    if not updates:
        print("Usage: aacode capabilities --model <key> [--image on|off] [--video on|off] [--audio on|off] [--pdf on|off]")
        return 2
    path = getattr(settings, "config_path", None)
    if not path:
        import platformdirs
        path = Path(platformdirs.user_config_dir("com.aacode", roaming=True)) / "aacode_config.yaml"
    from aacode.config import set_model_capabilities
    try:
        result = set_model_capabilities(path, parsed.model, **updates)
    except Exception as exc:
        print(f"Failed to update capabilities: {exc}")
        return 2
    print(f"Updated {result['model_key']}: {updates} (source=user)")
    return 0


def run_main_async(args):
    """调用 main.py 中的异步主函数"""
    from aacode.main import main as main_async
    import sys

    old_argv = sys.argv
    try:
        sys.argv = ["aacode"] + args
        asyncio.run(main_async())
    finally:
        sys.argv = old_argv


def _run_tui(args):
    """Launch the terminal UI, falling back to the line CLI on failure."""
    import argparse
    parser = argparse.ArgumentParser(prog="aacode tui")
    parser.add_argument("-p", "--project", default="")
    parser.add_argument("--session", default="")
    parser.add_argument("--model", default="")
    try:
        parsed = parser.parse_args(args)
    except SystemExit:
        return 2
    from aacode.tui import run_tui
    code = run_tui(project=parsed.project or os.getcwd(), session=parsed.session, model=parsed.model)
    return code


def main():
    """CLI main entry point"""
    if len(sys.argv) < 2:
        # Interactive terminal users get the TUI; pipes/CI keep the line CLI.
        if (
            sys.stdin.isatty()
            and sys.stdout.isatty()
            and os.getenv("AACODE_LEGACY_CLI") != "1"
            and not os.getenv("PYTEST_CURRENT_TEST")
        ):
            try:
                return _run_tui([])
            except Exception:
                pass
        run_main_async([])
        return 0

    command = sys.argv[1]

    if command == "init":
        if is_git_clone_mode():
            run_init_git_clone()
        else:
            code = run_init_pip(sys.argv[2:])
            if code:
                return code

    elif command == "run":
        run_main_async(sys.argv[2:])

    elif command == "tui":
        return _run_tui(sys.argv[2:])

    elif command == "providers":
        return run_providers(sys.argv[2:])

    elif command == "models":
        return run_models(sys.argv[2:])

    elif command == "capabilities":
        return run_capabilities(sys.argv[2:])

    elif command == "--help" or command == "-h":
        print("aacode - AI Coding Assistant")
        print("\nUsage:")
        print("  aacode init        Initialize configuration")
        print("  aacode tui         Open the full-screen terminal UI")
        print("  aacode providers   List configured providers")
        print("  aacode models      List models (--refresh --provider <id>)")
        print("  aacode capabilities List/edit model multimodal capabilities")
        print("  aacode              进入 TUI（非 TTY 时回退到交互会话模式）")
        print("  aacode <task>       在当前目录执行任务")
        print("  aacode run <task>   在当前目录执行任务")
        print('\n  aacode -p /path/to/project "task description"')
        print("  aacode --interactive")
        print("\n提示: 建议用引号包裹任务描述，如 aacode \"write a hello world program\"")

    else:
        run_main_async(sys.argv[1:])

    return 0


if __name__ == "__main__":
    sys.exit(main())
