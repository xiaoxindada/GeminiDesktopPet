"""打游戏截屏、前景游戏窗口识别、全局热键与直连 Antigravity CLI 搜攻略服务。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Callable, Optional

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, QThread, Qt, Signal
from PySide6.QtGui import QGuiApplication, QPixmap

from models.character_lore import CHARACTER_NAME, CharacterLore
from services.app_logger import AppLogger

_WM_HOTKEY = 0x0312
_MOD_ALT = 0x0001
_MOD_NOREPEAT = 0x4000
_VK_Q = 0x51
_VK_W = 0x57

HOTKEY_ID_SCREENSHOT_GUIDE = 0x4751  # Alt + Q
HOTKEY_ID_TEXT_GUIDE = 0x4757        # Alt + W

_MAX_SAVED_CAPTURES = 12
_MAX_CAPTURE_WIDTH = 1600
_CREATE_NO_WINDOW = 0x08000000

_IGNORED_WINDOW_TITLES = frozenset(
    {
        "",
        "Program Manager",
        "Windows Input Experience",
        "Gemini 娘桌宠",
        "游戏攻略助手",
    }
)


def get_active_character_name() -> str:
    """获取当前生效的桌宠角色名称（默认 Gemini 娘）。"""
    try:
        name = (CharacterLore.get_active_profile().name or "").strip()
        if name:
            return name
    except Exception:
        pass
    return CHARACTER_NAME


@dataclass(frozen=True)
class CaptureContext:
    """触发攻略助手时采集的瞬时游戏上下文。"""

    window_title: str = ""
    image_path: Optional[Path] = None


def get_capture_dir() -> Path:
    """返回截图缓存目录（位于系统临时目录下，不污染项目目录）。"""
    capture_dir = Path(tempfile.gettempdir()) / "GeminiDesktopPet" / "game_captures"
    capture_dir.mkdir(parents=True, exist_ok=True)
    return capture_dir


def get_foreground_window_title() -> str:
    """读取当前前台窗口标题，用于自动识别正在玩的游戏名。"""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if title in _IGNORED_WINDOW_TITLES or title.endswith("游戏攻略助手"):
            return ""
        return title
    except Exception as exc:
        AppLogger.warn("GameGuide", f"读取前景窗口标题失败: {exc}")
        return ""


def _prune_old_captures(capture_dir: Path) -> None:
    try:
        files = sorted(
            capture_dir.glob("capture_*.jpg"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old_file in files[_MAX_SAVED_CAPTURES:]:
            old_file.unlink(missing_ok=True)
    except Exception:
        pass


def capture_primary_screen() -> Optional[Path]:
    """零注入截取主屏幕画面（适配 4K 高分屏并自动缩放至合适分辨率）。"""
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return None
    pixmap: QPixmap = screen.grabWindow(0)
    if pixmap.isNull():
        return None

    if pixmap.width() > _MAX_CAPTURE_WIDTH:
        pixmap = pixmap.scaledToWidth(
            _MAX_CAPTURE_WIDTH, Qt.TransformationMode.SmoothTransformation
        )

    capture_dir = get_capture_dir()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    out_path = capture_dir / f"capture_{stamp}.jpg"
    if not pixmap.save(str(out_path), "JPG", 88):
        return None
    _prune_old_captures(capture_dir)
    return out_path


def find_agy_executable() -> Optional[str]:
    """查找本机已安装的 Antigravity CLI (agy.exe)。"""
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    if candidate.is_file():
        return str(candidate)
    return None


def build_guide_prompt(
    question: str,
    window_title: str = "",
    image_path: Optional[Path] = None,
    character_name: Optional[str] = None,
) -> str:
    """构造发送给 Antigravity CLI 的游戏攻略查询提示词。"""
    clean_q = question.strip()
    if not clean_q:
        clean_q = "帮我看看当前游戏画面，告诉我这里怎么过、有什么要点或需要注意的地方。"

    role_name = (character_name or "").strip() or get_active_character_name()
    lines = [
        f"你是桌面宠物「{role_name}」，正在帮用户边打游戏边查攻略。",
        "请直接给出清晰、精简、适合打游戏时一眼扫完的重点步骤或结论（用简短条目，不要长篇大论）。",
        "如果涉及具体游戏的版本机制、配队、任务解法或宝箱/解谜位置，请优先用 search_web 查证最新攻略再回答，不要瞎编。",
    ]
    if window_title:
        lines.append(f"当前检测到用户的前台窗口标题：{window_title}")
    if image_path is not None:
        lines.append(
            f"请先用 read_file 查看用户刚刚截取的游戏画面：{image_path.as_posix()}"
        )
    lines.append(f"用户问题：{clean_q}")
    return "\n".join(lines)


class GameGuideWorker(QThread):
    """后台线程调用 agy.exe 执行看图 + 联网搜攻略，不阻塞桌宠 60fps 动画。"""

    finished_ok = Signal(str)
    finished_err = Signal(str)

    def __init__(
        self,
        question: str,
        window_title: str = "",
        image_path: Optional[Path] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._question = question
        self._window_title = window_title
        self._image_path = image_path
        self._proc: Optional[subprocess.Popen[str]] = None

    def cancel(self) -> None:
        self.requestInterruption()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def run(self) -> None:
        agy_exe = find_agy_executable()
        if not agy_exe:
            self.finished_err.emit(
                "未找到本机 Antigravity CLI（agy.exe），请确认已安装 Antigravity CLI。"
            )
            return

        prompt = build_guide_prompt(
            self._question,
            window_title=self._window_title,
            image_path=self._image_path,
        )
        cmd = [
            agy_exe,
            "-p",
            prompt,
            "--output-format",
            "text",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--print-timeout",
            "120s",
        ]
        if self._image_path is not None:
            cmd.extend(["--add-dir", str(self._image_path.parent)])

        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")

        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
                env=env,
            )
            stdout, stderr = self._proc.communicate(timeout=135)
            if self.isInterruptionRequested():
                return
            if self._proc.returncode == 0 and stdout.strip():
                self.finished_ok.emit(stdout.strip())
                return
            err_msg = (stderr or stdout or "").strip()
            if not err_msg:
                err_msg = f"反重力返回非零退出码 ({self._proc.returncode})"
            self.finished_err.emit(err_msg[:500])
        except subprocess.TimeoutExpired:
            self.cancel()
            self.finished_err.emit("查询超时啦，可能是网络波动，再试一次看看喵~")
        except Exception as exc:
            self.finished_err.emit(f"调用反重力失败：{exc}")
        finally:
            self._proc = None


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


class GameGuideHotkeyFilter(QAbstractNativeEventFilter):
    """注册 Windows 全局热键（Alt+Q 截屏问攻略 / Alt+W 打字快搜）。"""

    def __init__(
        self,
        on_screenshot_guide: Callable[[], None],
        on_text_guide: Callable[[], None],
    ) -> None:
        super().__init__()
        self._on_screenshot_guide = on_screenshot_guide
        self._on_text_guide = on_text_guide
        self._registered_ids: list[int] = []

    def register(self) -> tuple[bool, bool]:
        """向 Windows 注册全局热键，返回 (alt_q_ok, alt_w_ok)。"""
        if os.name != "nt":
            return (False, False)
        user32 = ctypes.windll.user32
        mods = _MOD_ALT | _MOD_NOREPEAT
        ok_q = bool(user32.RegisterHotKey(None, HOTKEY_ID_SCREENSHOT_GUIDE, mods, _VK_Q))
        if ok_q:
            self._registered_ids.append(HOTKEY_ID_SCREENSHOT_GUIDE)
        else:
            AppLogger.warn("GameGuide", "全局热键 Alt+Q 注册失败（可能被其他软件占用）")

        ok_w = bool(user32.RegisterHotKey(None, HOTKEY_ID_TEXT_GUIDE, mods, _VK_W))
        if ok_w:
            self._registered_ids.append(HOTKEY_ID_TEXT_GUIDE)
        else:
            AppLogger.warn("GameGuide", "全局热键 Alt+W 注册失败（可能被其他软件占用）")
        return (ok_q, ok_w)

    def unregister(self) -> None:
        if os.name != "nt":
            return
        user32 = ctypes.windll.user32
        for hk_id in self._registered_ids:
            try:
                user32.UnregisterHotKey(None, hk_id)
            except Exception:
                pass
        self._registered_ids.clear()

    def nativeEventFilter(self, eventType, message):  # type: ignore[override]
        if eventType in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                msg = _MSG.from_address(int(message))
                if msg.message == _WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    if hk_id == HOTKEY_ID_SCREENSHOT_GUIDE:
                        self._on_screenshot_guide()
                        return True, 0
                    if hk_id == HOTKEY_ID_TEXT_GUIDE:
                        self._on_text_guide()
                        return True, 0
            except Exception as exc:
                AppLogger.warn("GameGuide", f"热键消息解析异常: {exc}")
        return False, 0
