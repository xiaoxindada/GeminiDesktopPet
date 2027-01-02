"""GeminiDesktopPet 用户配置清理工具（可打包为独立 CleanConfig.exe 随程序发布）。"""

from __future__ import annotations

import argparse
import sys
from typing import Optional

from models.app_version import AppVersion
from services.config_cleanup_service import CleanupTargets, resolve_default_targets, run_cleanup


def _configure_stdout() -> None:
    """避免中文在重定向或旧代码页控制台中触发编码异常。"""
    if not hasattr(sys.stdout, "reconfigure"):
        return
    try:
        encoding = sys.stdout.encoding or "utf-8"
        if sys.platform == "win32" and not sys.stdout.isatty():
            import ctypes

            if ctypes.WinDLL("kernel32").GetConsoleOutputCP() == 65001:
                encoding = "utf-8"
        sys.stdout.reconfigure(encoding=encoding, errors="replace")
    except Exception:
        pass


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="CleanConfig",
        description="清理 GeminiDesktopPet 用户配置、本地缓存与启动目录快捷方式。",
    )
    parser.add_argument("-y", "--yes", action="store_true", help="跳过交互确认与退出暂停，直接执行清理。")
    parser.add_argument("-V", "--version", action="store_true", help="显示版本号并退出。")
    # 兼容 Windows 习惯的 /y 参数
    return parser.parse_args(["--yes" if arg.lower() == "/y" else arg for arg in argv])


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip().lower()
    except EOFError:
        return ""


def _confirm(targets: CleanupTargets) -> bool:
    print("========================================================")
    print(f"  GeminiDesktopPet 配置清理工具 ({AppVersion.current_display()})")
    print("========================================================")
    print("将停止运行中的 GeminiDesktopPet 进程，并清理以下内容：")
    print(f"  1. 统一用户配置与数据目录 : {targets.user_config_dir}")
    print("     （包含设置、角色档案、对话记录、日志、音效与更新缓存，删除后无法恢复）")
    print("  2. 用户启动目录开机快捷方式（若存在）")
    if targets.gemini_config_dir is not None:
        print("  3. 桌宠在 Antigravity 中的实时对话联动（保留其他配置）")
    print()
    return _ask("确认继续清理? [y/N]: ") in ("y", "yes")


def _clean(targets: CleanupTargets) -> int:
    report = run_cleanup(targets)

    print("\n--- 清理结果 ---")
    for path in report.removed:
        print(f"  [已清理] {path}")
    for path in report.missing:
        print(f"  [不存在] {path}")
    for label, error in report.failed:
        print(f"  [失败] {label}: {error}")

    if report.failed:
        print("\n部分项目未能清理，请确认无其他程序占用后重试。")
        return 1
    print("\n清理完成，现在可直接删除 GeminiDesktopPet 程序目录。")
    return 0


def main(args: Optional[list[str]] = None) -> int:
    _configure_stdout()
    parsed = _parse_args(list(sys.argv[1:] if args is None else args))
    if parsed.version:
        print(f"GeminiDesktopPet CleanConfig {AppVersion.current_display()}")
        return 0

    targets = resolve_default_targets()
    if parsed.yes:
        return _clean(targets)

    if _confirm(targets):
        exit_code = _clean(targets)
    else:
        print("已取消，未删除任何文件。")
        exit_code = 0
    _ask("\n按回车键退出...")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
