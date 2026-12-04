"""安全的一键清理系统内存（RAM）与本地 AI 显存（VRAM）服务。"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import json
import os
import shutil
import subprocess
import urllib.request
from typing import Optional

import psutil
from PySide6.QtCore import QObject, QThread, Signal

from services.app_logger import AppLogger

_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_SET_QUOTA = 0x0100
_CREATE_NO_WINDOW = 0x08000000
_OLLAMA_BASE = "http://127.0.0.1:11434"
_COMFYUI_BASE = "http://127.0.0.1:8188"


@dataclass(frozen=True)
class CleanupReport:
    """一次内存/显存清理的统计结果。"""

    ram_before_mb: float
    ram_after_mb: float
    ram_freed_mb: float
    trimmed_processes: int
    unloaded_ollama_models: tuple[str, ...] = field(default_factory=tuple)
    comfyui_freed: bool = False
    vram_before_mb: Optional[float] = None
    vram_after_mb: Optional[float] = None

    @property
    def vram_freed_mb(self) -> Optional[float]:
        if self.vram_before_mb is None or self.vram_after_mb is None:
            return None
        return max(0.0, self.vram_before_mb - self.vram_after_mb)

    def format_summary(self) -> str:
        parts = [f"内存释放 {self.ram_freed_mb:.0f} MB（已整理 {self.trimmed_processes} 个进程）"]
        if self.unloaded_ollama_models:
            parts.append(f"卸载 Ollama 显存模型 {len(self.unloaded_ollama_models)} 个")
        if self.comfyui_freed:
            parts.append("已通知 ComfyUI 释放显存")
        vram_freed = self.vram_freed_mb
        if vram_freed is not None:
            parts.append(f"显存释放 {vram_freed:.0f} MB")
        return "🧹 清理完成！" + "，".join(parts) + "喵✨"


def _local_opener() -> urllib.request.OpenerDirector:
    """直连本机回环地址，绕过系统代理。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def query_nvidia_vram_used_mb() -> Optional[float]:
    """若本机有 NVIDIA 显卡与 nvidia-smi，读取当前总显存已用量（MB）。"""
    smi = shutil.which("nvidia-smi")
    if not smi:
        return None
    try:
        proc = subprocess.run(
            [smi, "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.returncode != 0:
            return None
        total = 0.0
        found = False
        for line in proc.stdout.splitlines():
            val = line.strip()
            if val:
                total += float(val)
                found = True
        return total if found else None
    except Exception:
        return None


def unload_ollama_vram_models(timeout: float = 2.0) -> list[str]:
    """优雅卸载当前驻留在 Ollama 显存中的所有模型（keep_alive=0）。"""
    opener = _local_opener()
    unloaded: list[str] = []
    try:
        with opener.open(f"{_OLLAMA_BASE}/api/ps", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return unloaded

    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return unloaded

    for item in models:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name.strip():
            continue
        for endpoint in ("/api/generate", "/api/embed"):
            payload = (
                {"model": name, "prompt": "", "keep_alive": 0}
                if endpoint == "/api/generate"
                else {"model": name, "input": "", "keep_alive": 0}
            )
            try:
                req = urllib.request.Request(
                    _OLLAMA_BASE + endpoint,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with opener.open(req, timeout=timeout) as r:
                    r.read()
                unloaded.append(name)
                break
            except Exception:
                continue
    return unloaded


def free_comfyui_vram(timeout: float = 2.0) -> bool:
    """若本机 ComfyUI (8188) 在运行，调用其 /free 接口优雅释放显存。"""
    opener = _local_opener()
    payload = json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8")
    req = urllib.request.Request(
        f"{_COMFYUI_BASE}/free",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp.read()
        return resp.status == 200
    except Exception:
        return False


def trim_working_sets() -> int:
    """通过 Win32 EmptyWorkingSet 安全回收各进程闲置工作集内存，不终止任何进程。"""
    if os.name != "nt":
        return 0
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    current_pid = os.getpid()
    trimmed = 0

    for proc in psutil.process_iter(attrs=["pid"]):
        pid = proc.info.get("pid")
        if not pid or pid <= 4 or pid == current_pid:
            continue
        handle = kernel32.OpenProcess(
            _PROCESS_QUERY_INFORMATION | _PROCESS_SET_QUOTA, False, int(pid)
        )
        if not handle:
            continue
        try:
            if psapi.EmptyWorkingSet(handle):
                trimmed += 1
        except Exception:
            pass
        finally:
            kernel32.CloseHandle(handle)
    return trimmed


def run_memory_and_vram_cleanup() -> CleanupReport:
    """执行一次完整的安全内存 + 显存清理并返回统计报告。"""
    ram_before_mb = psutil.virtual_memory().used / (1024 * 1024)
    vram_before_mb = query_nvidia_vram_used_mb()

    unloaded_ollama = unload_ollama_vram_models()
    comfyui_freed = free_comfyui_vram()
    trimmed = trim_working_sets()

    ram_after_mb = psutil.virtual_memory().used / (1024 * 1024)
    vram_after_mb = query_nvidia_vram_used_mb()
    ram_freed_mb = max(0.0, ram_before_mb - ram_after_mb)

    report = CleanupReport(
        ram_before_mb=ram_before_mb,
        ram_after_mb=ram_after_mb,
        ram_freed_mb=ram_freed_mb,
        trimmed_processes=trimmed,
        unloaded_ollama_models=tuple(unloaded_ollama),
        comfyui_freed=comfyui_freed,
        vram_before_mb=vram_before_mb,
        vram_after_mb=vram_after_mb,
    )
    AppLogger.info("MemoryCleaner", report.format_summary())
    return report


class MemoryCleanupWorker(QThread):
    """后台线程执行清理，避免卡顿桌宠界面。"""

    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)

    def run(self) -> None:
        try:
            report = run_memory_and_vram_cleanup()
            self.completed.emit(report)
        except Exception as exc:
            AppLogger.warn("MemoryCleaner", f"清理失败: {exc}")
            self.failed.emit(str(exc))
