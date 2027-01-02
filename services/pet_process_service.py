"""桌宠进程的识别、PID 标记与停止逻辑，供主程序、后台守护和 CleanConfig 共用。

CleanConfig.exe 会完整打包本模块的导入链，请勿在此引入界面、设置或联动探测模块。
"""

from __future__ import annotations

import os
import time
from typing import Optional

import psutil

from models.app_version import get_user_config_dir
from services.app_logger import AppLogger
from services.win32_ipc import (
    CLOSE_EVENT_NAME,
    MAIN_MUTEX_NAME,
    STOP_ALL_EVENT_NAME,
    STOP_WATCHER_EVENT_NAME,
    WATCHER_MUTEX_NAME,
    Win32Event,
    Win32Mutex,
    get_project_entry_script,
)

_MAIN_PID_FILE = "main.pid"
_WATCHER_PID_FILE = "watcher.pid"
_PET_PROCESS_NAMES = frozenset(
    {
        "geminidesktoppet.exe",
        "geminidesktoppet",
        "geminidesktoppet_followwatcher.exe",
        "geminidesktoppet_followwatcher",
        "followwatcher.exe",
        "followwatcher",
    }
)
_ENTRY_SCRIPT_NAMES = ("main.py", "follow_watcher.py")


def _get_pid_marker_path(filename: str) -> str:
    return os.path.join(str(get_user_config_dir()), filename)


def _runs_project_entry_script(proc: psutil.Process) -> bool:
    """源码态识别：命令行须指向本项目目录下的入口脚本，同名脚本不算，避免误杀其他项目的 main.py。"""
    project_dir = os.path.dirname(os.path.abspath(get_project_entry_script()))
    for arg in proc.cmdline()[1:]:
        if os.path.basename(arg).lower() not in _ENTRY_SCRIPT_NAMES:
            continue
        # 相对路径要按目标进程自己的工作目录解析，而不是当前进程的。
        script = arg if os.path.isabs(arg) else os.path.join(proc.cwd(), arg)
        if os.path.normcase(os.path.dirname(os.path.abspath(script))) == os.path.normcase(project_dir):
            return True
    return False


def _is_sidecar(proc: psutil.Process) -> bool:
    # 桥接由宿主托管，源码入口和手动启动的守护副本也必须排除。
    return (proc.name() or "").lower() == "geminidesktoppet_sidecarbridge.exe" or any(
        arg.lower() == "--sidecar-bridge" for arg in (proc.cmdline() or ())
    )


def _is_pet_process(proc: psutil.Process) -> bool:
    """判断进程是否属于本桌宠或其后台守护（兼容打包态与源码态）。"""
    try:
        name = (proc.name() or "").lower()
        matches = name in _PET_PROCESS_NAMES or (name.startswith("python") and _runs_project_entry_script(proc))
        return matches and not _is_sidecar(proc)
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return False


class PetProcessService:
    """通过命名事件、互斥体与 PID 标记协调并停止桌宠相关进程。"""

    @staticmethod
    def try_signal_named_event(event_name: str) -> bool:
        return Win32Event.open_and_set(event_name)

    @staticmethod
    def is_stop_all_signaled(stop_all_event_name: str = STOP_ALL_EVENT_NAME) -> bool:
        # 仅通过 OpenEventW 打开已存在的命名事件，避免检查信号时意外创建事件句柄
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenEventW(0x00100000, False, stop_all_event_name)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0
        finally:
            kernel32.CloseHandle(handle)

    @staticmethod
    def acquire_stop_all_signal(stop_all_event_name: str = STOP_ALL_EVENT_NAME) -> Win32Event:
        ev = Win32Event(stop_all_event_name, manual_reset=True, initial_state=True)
        Win32Event.open_and_set(stop_all_event_name)
        return ev

    @staticmethod
    def is_main_instance_running(main_mutex_name: str = MAIN_MUTEX_NAME) -> bool:
        return Win32Mutex.exists(main_mutex_name)

    @staticmethod
    def is_follow_watcher_running(watcher_mutex_name: str = WATCHER_MUTEX_NAME) -> bool:
        return Win32Mutex.exists(watcher_mutex_name)

    @staticmethod
    def record_main_pid(pid: int) -> None:
        PetProcessService._write_pid_marker(_MAIN_PID_FILE, pid)

    @staticmethod
    def clear_main_pid(pid: int) -> None:
        PetProcessService._clear_pid_marker(_MAIN_PID_FILE, pid)

    @staticmethod
    def record_watcher_pid(pid: int) -> None:
        PetProcessService._write_pid_marker(_WATCHER_PID_FILE, pid)

    @staticmethod
    def clear_watcher_pid(pid: int) -> None:
        PetProcessService._clear_pid_marker(_WATCHER_PID_FILE, pid)

    @staticmethod
    def clear_all_pid_markers() -> None:
        for fn in (_MAIN_PID_FILE, _WATCHER_PID_FILE):
            p = _get_pid_marker_path(fn)
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass

    @staticmethod
    def try_get_live_main_process() -> Optional[psutil.Process]:
        return PetProcessService._get_recorded_live_process(_MAIN_PID_FILE)

    @staticmethod
    def try_get_live_watcher_process() -> Optional[psutil.Process]:
        return PetProcessService._get_recorded_live_process(_WATCHER_PID_FILE)

    @staticmethod
    def get_other_pet_processes() -> list[psutil.Process]:
        self_pid = os.getpid()
        excluded_pids: set[int] = {self_pid}
        try:
            for parent in psutil.Process(self_pid).parents():
                excluded_pids.add(parent.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pass

        result: list[psutil.Process] = []
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                if proc.pid in excluded_pids:
                    continue
                if _is_pet_process(proc) and proc.is_running():
                    try:
                        cmd_low = [a.lower() for a in (proc.cmdline() or ())]
                        if "--close-pet" in cmd_low:
                            continue
                    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                        continue
                    result.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return result

    @staticmethod
    def kill_process_tree_safe(proc: psutil.Process) -> None:
        try:
            # 逐层遍历才能跳过整个桥接子树，不能仅在枚举根进程时过滤。
            if _is_sidecar(proc):
                return
            for child in proc.children():
                PetProcessService.kill_process_tree_safe(child)
            proc.kill()
        except (psutil.Error, OSError):
            pass

    @staticmethod
    def wait_for_process_exit(proc: psutil.Process, timeout_ms: int) -> bool:
        try:
            proc.wait(timeout=max(0.01, timeout_ms / 1000.0))
            return True
        except psutil.NoSuchProcess:
            return True
        except (psutil.TimeoutExpired, psutil.AccessDenied, OSError):
            return False

    @staticmethod
    def _find_onefile_bootloader_parent(proc: object) -> Optional[psutil.Process]:
        """识别 PyInstaller --onefile 外层引导进程（与子进程共用同一 exe 路径）。"""
        if not isinstance(proc, psutil.Process):
            return None
        try:
            parent = proc.parent()
            if parent is None or parent.pid == os.getpid():
                return None
            if os.path.normcase(os.path.abspath(parent.exe())) == os.path.normcase(os.path.abspath(proc.exe())):
                return parent
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pass
        return None

    @classmethod
    def stop_follow_watcher(cls, timeout_ms: int = 800) -> None:
        # 保留停止事件直到等待结束，并在发信号前取得进程，避免 PID 标记被退出中的守护先清除。
        stop_event = Win32Event(STOP_WATCHER_EVENT_NAME, manual_reset=True)
        try:
            watcher = cls.try_get_live_watcher_process()
            bootloader = cls._find_onefile_bootloader_parent(watcher)
            stop_event.set()
            deadline = time.monotonic() + timeout_ms / 1000.0
            while watcher is None and cls.is_follow_watcher_running() and time.monotonic() < deadline:
                time.sleep(0.025)
                watcher = cls.try_get_live_watcher_process()
                if watcher is not None:
                    bootloader = cls._find_onefile_bootloader_parent(watcher)
            if watcher is not None and not cls.wait_for_process_exit(watcher, timeout_ms):
                # 守护可能刚启动桌宠，强制回收时只能结束守护本身。
                watcher.kill()
                if not cls.wait_for_process_exit(watcher, 1000):
                    AppLogger.warn("AppFollow", "等待后台联动守护退出超时")
            # 若是 PyInstaller --onefile 守护，同时等待外层引导进程释放临时目录与 exe 句柄。
            if bootloader is not None and not cls.wait_for_process_exit(bootloader, max(timeout_ms, 1500)):
                bootloader.kill()
                cls.wait_for_process_exit(bootloader, 1000)
        except psutil.NoSuchProcess:
            pass
        except (psutil.AccessDenied, OSError) as exc:
            AppLogger.error("AppFollow", "停止后台联动守护失败", exc)
        finally:
            stop_event.close()

    @classmethod
    def stop_all_instances(cls, stop_all: bool = True, force: bool = True) -> None:
        """统一停止主程序与跟随守护进程（CLI 关停与配置清理共用的核心逻辑）。"""
        stop_all_handle = cls.acquire_stop_all_signal() if stop_all else None
        try:
            live_main = cls.try_get_live_main_process()
            signaled = cls.try_signal_named_event(CLOSE_EVENT_NAME)
            if not signaled and cls.is_main_instance_running():
                # 若主进程刚起步尚未创建命名事件，短暂轮询重发确保收到优雅关闭信号
                wait_sig = time.monotonic() + 1.5
                while time.monotonic() < wait_sig and not signaled and cls.is_main_instance_running():
                    time.sleep(0.1)
                    signaled = cls.try_signal_named_event(CLOSE_EVENT_NAME)

            if live_main is None:
                live_main = cls.try_get_live_main_process()

            # 等待主 GUI 实例优雅保存坐标并退出
            if live_main is not None:
                cls.wait_for_process_exit(live_main, 3500)
            elif cls.is_main_instance_running():
                deadline = time.monotonic() + 3.5
                while time.monotonic() < deadline and cls.is_main_instance_running():
                    time.sleep(0.1)

            if stop_all:
                cls.stop_follow_watcher(1500)

            if stop_all or force:
                if live_main is not None and live_main.is_running():
                    cls.kill_process_tree_safe(live_main)
                    cls.wait_for_process_exit(live_main, 1200)

                for proc in cls.get_other_pet_processes():
                    cls.kill_process_tree_safe(proc)

                cls.clear_all_pid_markers()
                time.sleep(0.2)
        finally:
            if stop_all_handle is not None:
                stop_all_handle.close()

    @staticmethod
    def _write_pid_marker(filename: str, pid: int) -> None:
        try:
            user_dir = str(get_user_config_dir())
            os.makedirs(user_dir, exist_ok=True)
            create_time = int(psutil.Process(pid).create_time())
            with open(_get_pid_marker_path(filename), "w", encoding="utf-8") as fp:
                fp.write(f"{pid}|{create_time}")
        except Exception:
            pass

    @staticmethod
    def _clear_pid_marker(filename: str, pid: int) -> None:
        path = _get_pid_marker_path(filename)
        try:
            if not os.path.exists(path):
                return
            with open(path, "r", encoding="utf-8") as fp:
                raw = fp.read().strip()
            pid_str = raw.split("|", 1)[0]
            if int(pid_str) == pid:
                os.remove(path)
        except Exception:
            pass

    @staticmethod
    def _get_recorded_live_process(filename: str) -> Optional[psutil.Process]:
        path = _get_pid_marker_path(filename)
        try:
            if not os.path.exists(path):
                return None
            with open(path, "r", encoding="utf-8") as fp:
                parts = fp.read().strip().split("|")
            pid = int(parts[0])
            if pid <= 0:
                raise ValueError("Invalid pid")
            proc = psutil.Process(pid)
            if not proc.is_running() or not _is_pet_process(proc):
                raise ValueError("Process mismatch")
            if filename == _WATCHER_PID_FILE and "--follow-watcher" not in (
                arg.lower() for arg in proc.cmdline()
            ):
                raise ValueError("Process is not a follow watcher")
            if len(parts) >= 2:
                rec_ts = int(parts[1])
                if abs(int(proc.create_time()) - rec_ts) > 5:
                    raise ValueError("PID reused")
            return proc
        except Exception:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except Exception:
                pass
            return None
