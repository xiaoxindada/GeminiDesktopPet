"""清理统一用户目录（%USERPROFILE%/.GeminiDesktopPet）与启动目录快捷方式。

CleanConfig.exe 会完整打包本模块的导入链，请勿在此引入界面、设置或联动探测模块。
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
from typing import NamedTuple

from models.app_version import get_user_config_dir
from services.pet_process_service import PetProcessService
from services.win32_ipc import (
    FOLLOW_STARTUP_SHORTCUT_NAME,
    STARTUP_SHORTCUT_NAME,
    get_windows_startup_dir,
)


class CleanupTargets(NamedTuple):
    """需要清理的用户目录与开机自启快捷方式。"""

    user_config_dir: Path
    startup_shortcuts: tuple[Path, ...] = ()


class CleanupReport(NamedTuple):
    """清理结果；failed 为（对象说明, 错误信息）。"""

    removed: list[Path]
    missing: list[Path]
    failed: list[tuple[str, str]]


def resolve_default_targets() -> CleanupTargets:
    startup_dir = get_windows_startup_dir()
    return CleanupTargets(
        user_config_dir=get_user_config_dir(),
        startup_shortcuts=(
            startup_dir / STARTUP_SHORTCUT_NAME,
            startup_dir / FOLLOW_STARTUP_SHORTCUT_NAME,
        ),
    )


def run_cleanup(targets: CleanupTargets, *, stop_instances: bool = True) -> CleanupReport:
    """执行清理。范围必须由调用方显式给出，避免误删真实用户目录。"""
    report = CleanupReport([], [], [])

    # 先停止主进程与后台守护：释放文件占用，并防止其退出时重新写回配置。
    if stop_instances:
        try:
            PetProcessService.stop_all_instances(stop_all=True, force=True)
        except Exception as exc:
            report.failed.append(("停止运行中的桌宠进程", str(exc) or type(exc).__name__))

    config_dir = targets.user_config_dir
    if config_dir.exists():
        _remove(config_dir, _remove_tree, report)
    else:
        report.missing.append(config_dir)

    for shortcut in targets.startup_shortcuts:
        if shortcut.is_file():
            _remove(shortcut, _remove_file, report)
    return report


def _remove(path: Path, remover, report: CleanupReport) -> None:
    try:
        remover(path)
        report.removed.append(path)
    except OSError as exc:
        report.failed.append((str(path), str(exc)))


def _remove_file(path: Path) -> None:
    os.chmod(path, stat.S_IWRITE)
    path.unlink()


def _remove_tree(folder: Path) -> None:
    try:
        shutil.rmtree(folder)
    except PermissionError:
        # 清除只读属性后重试一次，兼容只读缓存/配置文件
        for root, dirs, files in os.walk(folder):
            for name in (*dirs, *files):
                try:
                    os.chmod(os.path.join(root, name), stat.S_IWRITE)
                except OSError:
                    pass
        shutil.rmtree(folder)
