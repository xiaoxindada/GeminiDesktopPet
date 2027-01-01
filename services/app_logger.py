"""可开关的本地运行日志（写入用户目录 ~/.GeminiDesktopPet/Logs/YYYY-MM-DD.log，仅保存最近 7 天）。

级别约定：
- INFO：仅记录启动、退出、更新、联动唤醒等低频关键节点，轮询和逐条消息不写日志，也不记录对话内容。
- WARN / ERROR：记录失败原因；后台轮询反复抛出的同一条报错由本模块统一折叠，调用方无需自行限流。
"""

from __future__ import annotations

from datetime import datetime, timedelta
import os
import threading
import time
from typing import Optional

from models.app_version import AppVersion, get_user_config_dir

# 同一条 WARN/ERROR 在该时长内只写一次，到期后再次出现时附带期间的重复次数。
_REPEAT_WINDOW_SEC = 300.0
_REPEAT_CACHE_LIMIT = 128


class AppLogger:
    _lock = threading.Lock()
    _enabled: bool = False
    # (级别, 标签, 内容) -> [上次写入时刻, 之后被折叠的次数]
    _repeats: dict[tuple[str, str, str], list] = {}

    @classmethod
    def log_directory(cls) -> str:
        return str(get_user_config_dir() / "Logs")

    @classmethod
    def initialize(cls, enabled: bool) -> None:
        with cls._lock:
            cls._enabled = bool(enabled)
            cls._repeats.clear()
            if cls._enabled:
                cls._ensure_dir_and_prune()

    @classmethod
    def set_enabled(cls, enabled: bool) -> None:
        if enabled == cls._enabled:
            return
        cls.initialize(enabled)
        if enabled:
            cls.info("Logger", f"运行日志已开启（{AppVersion.current_display()}）")

    @classmethod
    def info(cls, tag: str, message: str) -> None:
        cls._write("INFO", tag, message)

    @classmethod
    def warn(cls, tag: str, message: str) -> None:
        cls._write("WARN", tag, message)

    @classmethod
    def error(cls, tag: str, message: str, exc: Optional[BaseException] = None) -> None:
        detail = message if exc is None else f"{message} | {type(exc).__name__}: {exc}"
        cls._write("ERROR", tag, detail)

    @classmethod
    def _write(cls, level: str, tag: str, message: str) -> None:
        if not cls._enabled:
            return
        try:
            now = datetime.now()
            line = f"[{now.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}] [{level}] [{tag}] {message}\n"
            log_dir = cls.log_directory()
            file_path = os.path.join(log_dir, f"{now.strftime('%Y-%m-%d')}.log")
            with cls._lock:
                if not cls._enabled:
                    return
                if level != "INFO":
                    repeated = cls._claim_repeat_locked((level, tag, message))
                    if repeated is None:
                        return
                    if repeated:
                        line = f"{line[:-1]}（此前已重复 {repeated} 次）\n"
                os.makedirs(log_dir, exist_ok=True)
                with open(file_path, "a", encoding="utf-8") as fp:
                    fp.write(line)
        except Exception:
            pass

    @classmethod
    def _claim_repeat_locked(cls, key: tuple[str, str, str]) -> Optional[int]:
        """返回 None 表示应折叠；否则返回上次写入后被折叠的次数。调用方须持有 _lock。"""
        now = time.monotonic()
        entry = cls._repeats.get(key)
        if entry is not None and now - entry[0] < _REPEAT_WINDOW_SEC:
            entry[1] += 1
            return None
        # 重新插入以保持按写入时间排序，超出上限时淘汰最久未写入的一条。
        cls._repeats.pop(key, None)
        if len(cls._repeats) >= _REPEAT_CACHE_LIMIT:
            cls._repeats.pop(next(iter(cls._repeats)))
        cls._repeats[key] = [now, 0]
        return entry[1] if entry is not None else 0

    @classmethod
    def _ensure_dir_and_prune(cls) -> None:
        try:
            log_dir = cls.log_directory()
            os.makedirs(log_dir, exist_ok=True)
            cutoff = datetime.now() - timedelta(days=7)
            for name in os.listdir(log_dir):
                if not name.lower().endswith(".log"):
                    continue
                full = os.path.join(log_dir, name)
                try:
                    mtime = datetime.fromtimestamp(os.path.getmtime(full))
                    if mtime < cutoff:
                        os.remove(full)
                except Exception:
                    pass
        except Exception:
            pass
