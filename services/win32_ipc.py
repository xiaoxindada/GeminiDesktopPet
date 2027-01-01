"""Windows 原生 IPC、启动目录快捷方式、窗口样式与启动命令行辅助工具。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Iterable, Optional

MAIN_MUTEX_NAME = "GeminiDesktopPet_SingleInstance_Mutex"
WATCHER_MUTEX_NAME = "GeminiDesktopPet_FollowWatcher_Mutex"
WAKE_EVENT_NAME = "GeminiDesktopPet_WakeSignal_Event"
WAKE_AG_CLI_EVENT_NAME = "GeminiDesktopPet_WakeAgCliSignal_Event"
WAKE_AG_EVENT_NAME = "GeminiDesktopPet_WakeAgSignal_Event"
WAKE_GEMINI_EVENT_NAME = "GeminiDesktopPet_WakeGeminiSignal_Event"
CLOSE_EVENT_NAME = "GeminiDesktopPet_CloseSignal_Event"
STOP_WATCHER_EVENT_NAME = "GeminiDesktopPet_StopFollowWatcher_Event"
STOP_ALL_EVENT_NAME = "GeminiDesktopPet_StopAll_Event"

STARTUP_SHORTCUT_NAME = "GeminiDesktopPet.lnk"
FOLLOW_STARTUP_SHORTCUT_NAME = "GeminiDesktopPet_FollowWatcher.lnk"

_ERROR_ALREADY_EXISTS = 183
_SYNCHRONIZE = 0x00100000
_EVENT_MODIFY_STATE = 0x0002
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_WAIT_FAILED = 0xFFFFFFFF

_GWL_EXSTYLE = -20
_WS_EX_TOPMOST = 0x00000008

_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2
_HWND_BOTTOM = 1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_SW_SHOW = 5
_SW_RESTORE = 9

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_winmm = ctypes.WinDLL("winmm", use_last_error=True)
_dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
_winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
_winmm.timeBeginPeriod.restype = wintypes.UINT
_winmm.timeEndPeriod.argtypes = [wintypes.UINT]
_winmm.timeEndPeriod.restype = wintypes.UINT


_kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.CreateMutexW.restype = wintypes.HANDLE
_kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.OpenMutexW.restype = wintypes.HANDLE
_kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
_kernel32.ReleaseMutex.restype = wintypes.BOOL

_kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.CreateEventW.restype = wintypes.HANDLE
_kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.OpenEventW.restype = wintypes.HANDLE
_kernel32.SetEvent.argtypes = [wintypes.HANDLE]
_kernel32.SetEvent.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.WaitForMultipleObjects.argtypes = [
    wintypes.DWORD,
    ctypes.POINTER(wintypes.HANDLE),
    wintypes.BOOL,
    wintypes.DWORD,
]
_kernel32.WaitForMultipleObjects.restype = wintypes.DWORD

_user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
_user32.SetWindowPos.restype = wintypes.BOOL
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.restype = wintypes.BOOL
_user32.BeginDeferWindowPos.argtypes = [ctypes.c_int]
_user32.BeginDeferWindowPos.restype = ctypes.c_void_p
_user32.DeferWindowPos.argtypes = [
    ctypes.c_void_p,
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
_user32.DeferWindowPos.restype = ctypes.c_void_p
_user32.EndDeferWindowPos.argtypes = [ctypes.c_void_p]
_user32.EndDeferWindowPos.restype = wintypes.BOOL
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.IsWindow.argtypes = [wintypes.HWND]
_user32.IsWindow.restype = wintypes.BOOL
_user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
_user32.AttachThreadInput.restype = wintypes.BOOL
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.IsIconic.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL
_user32.BringWindowToTop.argtypes = [wintypes.HWND]
_user32.BringWindowToTop.restype = wintypes.BOOL
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.SetActiveWindow.argtypes = [wintypes.HWND]
_user32.SetActiveWindow.restype = wintypes.HWND
_shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
_shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.HRESULT
_shell32.SHGetFolderPathW.argtypes = [
    wintypes.HWND,
    ctypes.c_int,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
]
_shell32.SHGetFolderPathW.restype = ctypes.HRESULT


class Win32Mutex:
    """Windows 命名互斥体封装，用于单实例与守护进程锁。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self._handle: Optional[wintypes.HANDLE] = None
        self.created_new = False

    def acquire(self) -> bool:
        handle = _kernel32.CreateMutexW(None, True, self.name)
        if not handle:
            return False
        err = ctypes.get_last_error()
        self._handle = handle
        self.created_new = err != _ERROR_ALREADY_EXISTS
        return self.created_new

    @staticmethod
    def exists(name: str) -> bool:
        handle = _kernel32.OpenMutexW(_SYNCHRONIZE, False, name)
        if handle:
            _kernel32.CloseHandle(handle)
            return True
        return False

    def release(self) -> None:
        if self._handle:
            if self.created_new:
                _kernel32.ReleaseMutex(self._handle)
            _kernel32.CloseHandle(self._handle)
            self._handle = None
            self.created_new = False


class Win32Event:
    """Windows 命名事件封装，用于跨进程唤醒与退出信号通知。"""

    def __init__(self, name: str, manual_reset: bool = False, initial_state: bool = False) -> None:
        self.name = name
        self.handle: Optional[wintypes.HANDLE] = _kernel32.CreateEventW(
            None, manual_reset, initial_state, name
        )

    @staticmethod
    def open_and_set(name: str) -> bool:
        handle = _kernel32.OpenEventW(_EVENT_MODIFY_STATE, False, name)
        if not handle:
            return False
        try:
            return bool(_kernel32.SetEvent(handle))
        finally:
            _kernel32.CloseHandle(handle)

    def set(self) -> bool:
        if not self.handle:
            return False
        return bool(_kernel32.SetEvent(self.handle))

    def close(self) -> None:
        if self.handle:
            _kernel32.CloseHandle(self.handle)
            self.handle = None


def wait_any_events(events: Iterable[Win32Event], timeout_ms: int) -> int:
    """等待任意事件触发，返回索引；超时返回 -1。"""
    handles = [ev.handle for ev in events if ev.handle]
    if not handles:
        return -1
    arr = (wintypes.HANDLE * len(handles))(*handles)
    res = _kernel32.WaitForMultipleObjects(len(handles), arr, False, timeout_ms)
    if res == _WAIT_TIMEOUT or res == _WAIT_FAILED:
        return -1
    idx = res - _WAIT_OBJECT_0
    if 0 <= idx < len(handles):
        return idx
    return -1


def ensure_app_user_model_id(app_id: str = "GeminiDesktopPet") -> None:
    try:
        _shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def begin_high_res_timer(period_ms: int = 1) -> bool:
    """在动画运动期按需请求 Windows 1ms 多媒体时钟精度，消除 15.6ms 唤醒抖动。"""
    if os.name != "nt":
        return False
    try:
        return int(_winmm.timeBeginPeriod(max(1, int(period_ms)))) == 0
    except Exception:
        return False


def end_high_res_timer(period_ms: int = 1) -> None:
    """释放与 begin_high_res_timer 成对的高精度时钟请求，待机时零额外功耗。"""
    if os.name != "nt":
        return
    try:
        _winmm.timeEndPeriod(max(1, int(period_ms)))
    except Exception:
        pass


class _DwmTimingInfo(ctypes.Structure):
    """DWM_TIMING_INFO：只用到前部的刷新周期与最近一次垂直刷新时刻，其余字段仅占位。"""

    _pack_ = 1
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("rateRefresh", ctypes.c_uint32 * 2),
        ("qpcRefreshPeriod", ctypes.c_uint64),
        ("rateCompose", ctypes.c_uint32 * 2),
        ("qpcVBlank", ctypes.c_uint64),
        ("_reserved", ctypes.c_byte * 256),
    ]


def get_dwm_refresh_timing() -> Optional[tuple[float, float]]:
    """返回 (屏幕刷新周期秒, 距最近一次垂直刷新已过去的秒数)；系统不提供时返回 None。"""
    info = _DwmTimingInfo()
    info.cbSize = ctypes.sizeof(_DwmTimingInfo)
    now, freq = ctypes.c_int64(), ctypes.c_int64()
    try:
        if _dwmapi.DwmGetCompositionTimingInfo(None, ctypes.byref(info)) != 0:
            return None
        _kernel32.QueryPerformanceCounter(ctypes.byref(now))
        _kernel32.QueryPerformanceFrequency(ctypes.byref(freq))
    except (OSError, AttributeError):
        return None
    if freq.value <= 0 or info.qpcRefreshPeriod <= 0:
        return None
    return (
        info.qpcRefreshPeriod / freq.value,
        (now.value - int(info.qpcVBlank)) / freq.value,
    )


def align_delay_to_refresh(delay: float, refresh: float, since_vblank: float) -> float:
    """把下一帧的等待时长逐步拉向刷新周期的前 1/4 处。

    提交时刻若贴着刷新边界，毫秒级抖动就会造成「停一帧、跳两帧」；离边界足够远则每次刷新恰好一帧。
    每次只修正一小部分，避免校准本身引入跳帧。
    """
    error = (since_vblank + delay - refresh * 0.25) % refresh
    if error > refresh * 0.5:
        error -= refresh
    return delay - error * 0.15


def get_window_rect(hwnd: int) -> Optional[tuple[int, int, int, int]]:
    """读取 Win32 窗口当前物理屏幕矩形 (left, top, right, bottom)。"""
    if os.name != "nt" or not hwnd:
        return None
    try:
        rect = wintypes.RECT()
        if _user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    return None


def move_windows_atomically(moves: Iterable[tuple[int, int, int]]) -> bool:
    """用 BeginDeferWindowPos/EndDeferWindowPos 在单次 DWM 事务内同步移动多个顶层窗口。

    moves 每项为 (hwnd, phys_x, phys_y)，用于桌宠与独立气泡窗口同帧位移，消除双窗错拍拉扯。
    """
    if os.name != "nt":
        return False
    items = [(int(hwnd), int(x), int(y)) for hwnd, x, y in moves if hwnd]
    if not items:
        return False
    try:
        hdwp = _user32.BeginDeferWindowPos(len(items))
        if not hdwp:
            return False
        flags = _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE
        for hwnd, px, py in items:
            hdwp = _user32.DeferWindowPos(
                hdwp,
                wintypes.HWND(hwnd),
                wintypes.HWND(0),
                px,
                py,
                0,
                0,
                flags,
            )
            if not hdwp:
                return False
        return bool(_user32.EndDeferWindowPos(hdwp))
    except Exception:
        return False


def set_window_topmost(hwnd: int, topmost: bool, *, behind_hwnd: int = 0) -> bool:
    """无闪烁切换窗口置顶状态；退出置顶时退到目标窗口下方，避免挡住无边框全屏游戏。"""
    if not hwnd or sys.platform != "win32":
        return False
    flags = _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE
    try:
        if topmost:
            return bool(_user32.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0, flags))
        ok = bool(_user32.SetWindowPos(hwnd, _HWND_NOTOPMOST, 0, 0, 0, 0, flags))
        # 仅用 HWND_NOTOPMOST 会把窗口停在普通窗口最前，仍可能压在无边框游戏上；
        # 目标是非置顶窗口时紧贴其后，若目标已提权（UIPI）或自身置顶则回落到 HWND_BOTTOM。
        placed = False
        if behind_hwnd and behind_hwnd != hwnd and _user32.IsWindow(behind_hwnd):
            behind_ex = int(_user32.GetWindowLongPtrW(behind_hwnd, _GWL_EXSTYLE))
            if not (behind_ex & _WS_EX_TOPMOST):
                placed = bool(_user32.SetWindowPos(hwnd, behind_hwnd, 0, 0, 0, 0, flags))
        if not placed:
            placed = bool(_user32.SetWindowPos(hwnd, _HWND_BOTTOM, 0, 0, 0, 0, flags))
        return ok and placed
    except Exception:
        return False


def bring_window_to_front(hwnd: int) -> None:
    """将普通设置/详情窗口还原、提到前层并请求前台焦点。"""
    if not hwnd or sys.platform != "win32":
        return
    try:
        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, _SW_RESTORE)
        else:
            _user32.ShowWindow(hwnd, _SW_SHOW)

        # 通过短暂置顶脉冲 + 临时附加前台线程输入队列，绕过托盘/Tool 窗口弹出后的 Z 序遮挡与聚焦限制
        was_topmost = bool(_user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE) & 0x00000008)
        fg_hwnd = _user32.GetForegroundWindow()
        fg_tid = _user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        cur_tid = _kernel32.GetCurrentThreadId()
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(_user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            _user32.SetWindowPos(
                hwnd,
                _HWND_TOPMOST,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_SHOWWINDOW,
            )
            if not was_topmost:
                _user32.SetWindowPos(
                    hwnd,
                    _HWND_NOTOPMOST,
                    0,
                    0,
                    0,
                    0,
                    _SWP_NOMOVE | _SWP_NOSIZE | _SWP_SHOWWINDOW,
                )
            _user32.BringWindowToTop(hwnd)
            _user32.SetForegroundWindow(hwnd)
            _user32.SetActiveWindow(hwnd)
        finally:
            if attached:
                _user32.AttachThreadInput(cur_tid, fg_tid, False)
    except Exception:
        pass


def get_project_entry_script() -> str:
    return str(Path(__file__).resolve().parents[1] / "main.py")


def get_launch_command(args: Iterable[str] = (), *, gui: bool = True) -> list[str]:
    """构建自举命令行：打包态返回 exe 路径；源码态优先 main.py，否则回退 python -m cli。"""
    arg_list = list(args)
    if getattr(sys, "frozen", False):
        return [sys.executable, *arg_list]

    exe = sys.executable
    if gui:
        candidate = Path(exe).with_name("pythonw.exe")
        if candidate.exists():
            exe = str(candidate)

    entry_script = Path(get_project_entry_script())
    if entry_script.is_file():
        return [exe, str(entry_script), *arg_list]
    return [exe, "-m", "cli", *arg_list]


def subprocess_no_window_flags() -> int:
    return 0x08000000 if os.name == "nt" else 0


def subprocess_hidden_kwargs() -> dict[str, Any]:
    """仅设置无窗口创建标志（CREATE_NO_WINDOW），避免 STARTUPINFO(SW_HIDE) 影响子进程初始化或校验。"""
    if os.name != "nt":
        return {}
    return {"creationflags": subprocess_no_window_flags()}


_CSIDL_STARTUP = 0x0007
_COINIT_APARTMENTTHREADED = 0x2


class _COMGUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _make_guid(guid_text: str) -> _COMGUID:
    # 仅解析固定格式常量，不引入 uuid，避免独立 exe 连带打包 platform、_wmi、_uuid 等模块。
    d1, d2, d3, d4, d5 = guid_text.split("-")
    return _COMGUID(int(d1, 16), int(d2, 16), int(d3, 16), (ctypes.c_ubyte * 8)(*bytes.fromhex(d4 + d5)))


def get_windows_startup_dir() -> Path:
    """获取当前用户的 Windows 启动文件夹路径（shell:startup）。"""
    if os.name == "nt":
        try:
            buf = ctypes.create_unicode_buffer(260)
            if _shell32.SHGetFolderPathW(0, _CSIDL_STARTUP, 0, 0, buf) == 0 and buf.value:
                return Path(buf.value)
        except Exception:
            pass
    appdata = Path(os.environ.get("APPDATA") or Path.home())
    return appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def create_windows_shortcut(
    shortcut_path: Path,
    target_path: str,
    arguments: str = "",
    working_dir: str = "",
    description: str = "",
    icon_path: Optional[str] = None,
) -> bool:
    """通过原生 COM IShellLinkW 创建 Windows 快捷方式（.lnk），免注册表写入且无黑框脚本。"""
    if os.name != "nt":
        return False

    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_COMGUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_COMGUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long

    # 仅在当前线程由本函数初始化 COM（S_OK / S_FALSE）时配对释放
    hr_init = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    should_uninit = hr_init in (0, 1)
    p_shell_link = ctypes.c_void_p()
    p_persist_file = ctypes.c_void_p()
    rel_sl = None
    rel_pf = None
    try:
        clsid_sl = _make_guid("00021401-0000-0000-C000-000000000046")
        iid_isl = _make_guid("000214F9-0000-0000-C000-000000000046")
        iid_ipf = _make_guid("0000010B-0000-0000-C000-000000000046")

        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid_sl), None, 1, ctypes.byref(iid_isl), ctypes.byref(p_shell_link)
        )
        if hr < 0 or not p_shell_link.value:
            return False

        # 通过 IShellLinkW 与 IPersistFile 的标准 COM 虚函数表索引直接绑定方法：
        # IShellLinkW: 0=QueryInterface, 2=Release, 7=SetDescription, 9=SetWorkingDirectory,
        #              11=SetArguments, 17=SetIconLocation, 20=SetPath
        vt_sl = ctypes.cast(
            ctypes.cast(p_shell_link, ctypes.POINTER(ctypes.c_void_p))[0],
            ctypes.POINTER(ctypes.c_void_p),
        )
        qi = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_COMGUID), ctypes.POINTER(ctypes.c_void_p)
        )(vt_sl[0])
        rel_sl = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vt_sl[2])
        set_desc = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR)(vt_sl[7])
        set_wd = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR)(vt_sl[9])
        set_args = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR)(vt_sl[11])
        set_icon = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_int)(
            vt_sl[17]
        )
        set_path = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR)(vt_sl[20])

        shortcut_path.parent.mkdir(parents=True, exist_ok=True)
        set_path(p_shell_link, target_path)
        if arguments:
            set_args(p_shell_link, arguments)
        if working_dir:
            set_wd(p_shell_link, working_dir)
        if description:
            set_desc(p_shell_link, description)
        if icon_path:
            set_icon(p_shell_link, icon_path, 0)

        if qi(p_shell_link, ctypes.byref(iid_ipf), ctypes.byref(p_persist_file)) < 0:
            return False
        # IPersistFile: 2=Release, 6=Save
        vt_pf = ctypes.cast(
            ctypes.cast(p_persist_file, ctypes.POINTER(ctypes.c_void_p))[0],
            ctypes.POINTER(ctypes.c_void_p),
        )
        rel_pf = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vt_pf[2])
        save_pf = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR, wintypes.BOOL)(
            vt_pf[6]
        )
        return save_pf(p_persist_file, str(shortcut_path), True) >= 0
    except Exception:
        return False
    finally:
        if p_persist_file.value and rel_pf is not None:
            rel_pf(p_persist_file)
        if p_shell_link.value and rel_sl is not None:
            rel_sl(p_shell_link)
        if should_uninit:
            ole32.CoUninitialize()


def is_startup_entry_enabled(shortcut_name: str) -> bool:
    shortcut_path = get_windows_startup_dir() / shortcut_name
    return shortcut_path.is_file()


def set_startup_entry_enabled(
    shortcut_name: str,
    enable: bool,
    args: Iterable[str] = (),
    *,
    description: str = "",
    icon_path: Optional[str] = None,
    working_dir: Optional[str] = None,
    target_override: Optional[str] = None,
) -> bool:
    """启用或取消用户启动目录快捷方式（.lnk）。"""
    shortcut_path = get_windows_startup_dir() / shortcut_name
    if enable:
        if target_override:
            target = str(target_override)
            arg_list = list(args)
            arg_str = subprocess.list2cmdline(arg_list) if arg_list else ""
        else:
            cmd = get_launch_command(args, gui=True)
            target = cmd[0]
            arg_str = subprocess.list2cmdline(cmd[1:]) if len(cmd) > 1 else ""
        wd = working_dir or str(Path(target).resolve().parent)
        return create_windows_shortcut(
            shortcut_path,
            target_path=target,
            arguments=arg_str,
            working_dir=wd,
            description=description,
            icon_path=icon_path,
        )

    try:
        if shortcut_path.exists():
            shortcut_path.unlink()
        return True
    except OSError:
        return False
