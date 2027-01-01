"""游戏模式置顶抑制与隐藏重现后恢复 WS_EX_TOPMOST 的回归测试。"""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget

from models.pet_settings import PetSettings
from services.antigravity_quota_service import AntigravityQuotaService
from services.gemini_chat_service import GeminiChatService
from services.sound_service import SoundService
from services.sprite_manager import SpriteManager
from services.system_monitor_service import SystemMonitorService
from services.win32_ipc import set_window_topmost
from views.pet_window import PetWindow
from views.quota_window import QuotaWindow


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Win32 WS_EX_TOPMOST only")

_GWL_EXSTYLE = -20
_WS_EX_TOPMOST = 0x00000008
_user32 = ctypes.WinDLL("user32", use_last_error=True) if sys.platform == "win32" else None
if _user32 is not None:
    _user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = ctypes.c_void_p


_QT_APP: QApplication | None = None


def _qt_app() -> QApplication:
    global _QT_APP
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _QT_APP = app
    return app


def _dispose_widgets(app: QApplication, *widgets: QWidget) -> None:
    """在解释器退出前显式释放 Qt 窗口（含阴影效果），避免与 QApplication 析构竞态。"""
    for widget in widgets:
        widget.close()
        widget.deleteLater()
    app.processEvents()


def _is_hwnd_topmost(hwnd: int) -> bool:
    assert _user32 is not None and hwnd
    return bool(int(_user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE)) & _WS_EX_TOPMOST)


def _create_test_pet(tmp_path: Path) -> PetWindow:
    settings = PetSettings(
        auto_walk=False,
        sound_enabled=False,
        chat_sync_enabled=False,
        show_speech_bubble=True,
        last_left=-2000.0,
        last_top=-2000.0,
    )
    service = Mock(settings_path=tmp_path / "settings.json")
    sound = SoundService()
    sound.enabled = False
    pet = PetWindow(
        settings,
        service,
        SpriteManager(),
        sound,
        SystemMonitorService(),
        GeminiChatService(),
    )
    pet._suppress_loaded_default_greeting = True
    return pet


def test_pet_and_speech_bubble_restore_topmost_after_hidden_unsuppress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _qt_app()
    game_win = QWidget()
    game_win.resize(160, 120)
    game_win.move(-2000, -2000)
    game_win.show()
    app.processEvents()
    game_hwnd = int(game_win.winId())

    calls: list[tuple[int, bool]] = []

    def _recording_set_topmost(hwnd: int, topmost: bool, *, behind_hwnd: int = 0) -> bool:
        calls.append((hwnd, topmost))
        return set_window_topmost(hwnd, topmost, behind_hwnd=behind_hwnd)

    monkeypatch.setattr("views.pet_window.set_window_topmost", _recording_set_topmost)

    pet = _create_test_pet(tmp_path)
    try:
        pet.show()
        pet._frame_timer.stop()
        app.processEvents()

        # 1. 游戏启动提示气泡在延迟退置顶前仍保持置顶。
        assert pet.show_game_detected_bubble("DemoGame.exe", 2.6) is True
        app.processEvents()
        pet_hwnd = int(pet.winId())
        bubble_hwnd = int(pet._speech_bubble.winId())
        assert _is_hwnd_topmost(pet_hwnd) is True
        assert _is_hwnd_topmost(bubble_hwnd) is True

        # 2. 进入置顶抑制后，桌宠与气泡（含抑制期重新弹出的气泡）均保持非置顶。
        pet.set_topmost_suppressed(True, behind_hwnd=game_hwnd)
        app.processEvents()
        assert _is_hwnd_topmost(pet_hwnd) is False
        assert _is_hwnd_topmost(bubble_hwnd) is False

        pet._hide_speech_bubble()
        app.processEvents()
        calls.clear()
        pet.show_bubble("游戏进行中的普通提示", 4.0, force=True)
        app.processEvents()
        assert _is_hwnd_topmost(int(pet._speech_bubble.winId())) is False
        # 拖拽过程中也可能弹出新气泡，不应因此再次降低桌宠主窗口的层级。
        assert (pet_hwnd, False) not in calls

        # 3. 气泡与桌宠隐藏期间解除抑制，窗口应保持隐藏并同步恢复已创建句柄的置顶标志。
        pet._hide_speech_bubble()
        pet.hide()
        app.processEvents()
        calls.clear()
        pet.set_topmost_suppressed(False, behind_hwnd=0)
        app.processEvents()
        assert pet.isVisible() is False
        assert pet._speech_bubble.isVisible() is False
        assert (pet_hwnd, True) in calls
        assert (bubble_hwnd, True) in calls

        # 即使隐藏期间 WS_EX_TOPMOST 被外部清空，重新显示时仍须通过 SetWindowPos 恢复且不抢焦点。
        set_window_topmost(pet_hwnd, False)
        set_window_topmost(bubble_hwnd, False)
        calls.clear()
        pet.show()
        app.processEvents()
        assert _is_hwnd_topmost(int(pet.winId())) is True
        assert (int(pet.winId()), True) in calls

        set_window_topmost(bubble_hwnd, False)
        game_win.activateWindow()
        app.processEvents()
        fg_before = _user32.GetForegroundWindow()
        calls.clear()

        pet.show_bubble("游戏退出后重新弹出气泡", 4.0, force=True)
        app.processEvents()
        assert (int(pet._speech_bubble.winId()), True) in calls
        assert _is_hwnd_topmost(int(pet._speech_bubble.winId())) is True
        assert _user32.GetForegroundWindow() == fg_before

        # 4. 聊天面板重开后同样恢复置顶。
        pet._hide_speech_bubble()
        set_window_topmost(int(pet._speech_bubble.winId()), False)
        calls.clear()
        pet.open_chat_dialog()
        app.processEvents()
        assert (int(pet._speech_bubble.winId()), True) in calls
        assert _is_hwnd_topmost(int(pet._speech_bubble.winId())) is True
    finally:
        _dispose_widgets(app, pet, game_win)


def test_quota_window_restores_topmost_after_hide_and_unsuppress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _qt_app()
    game_win = QWidget()
    game_win.resize(160, 120)
    game_win.move(-2000, -2000)
    game_win.show()
    app.processEvents()
    game_hwnd = int(game_win.winId())

    calls: list[tuple[int, bool]] = []

    def _recording_set_topmost(hwnd: int, topmost: bool, *, behind_hwnd: int = 0) -> bool:
        calls.append((hwnd, topmost))
        return set_window_topmost(hwnd, topmost, behind_hwnd=behind_hwnd)

    monkeypatch.setattr("views.quota_window.set_window_topmost", _recording_set_topmost)

    quota = QuotaWindow(AntigravityQuotaService(), anchor_pet=None, auto_close_after=False)
    try:
        quota.move(-2000, -2000)
        quota.show_loading_card()
        app.processEvents()
        hwnd = int(quota.winId())
        assert _is_hwnd_topmost(hwnd) is True

        # 抑制期间隐藏再重开，额度卡片仍须保持非置顶。
        quota.set_topmost_suppressed(True, behind_hwnd=game_hwnd)
        app.processEvents()
        assert _is_hwnd_topmost(hwnd) is False

        quota.hide()
        app.processEvents()
        quota.show_loading_card()
        app.processEvents()
        assert _is_hwnd_topmost(int(quota.winId())) is False

        # 隐藏期间退出游戏模式，不误显示窗口且同步恢复置顶标志；后续重开时可靠置顶且不抢焦点。
        quota.hide()
        app.processEvents()
        calls.clear()
        quota.set_topmost_suppressed(False, behind_hwnd=0)
        app.processEvents()
        assert quota.isVisible() is False
        assert (hwnd, True) in calls

        set_window_topmost(int(quota.winId()), False)
        game_win.activateWindow()
        app.processEvents()
        fg_before = _user32.GetForegroundWindow()
        calls.clear()

        quota.show_loading_card()
        app.processEvents()
        assert (int(quota.winId()), True) in calls
        assert _is_hwnd_topmost(int(quota.winId())) is True
        assert _user32.GetForegroundWindow() == fg_before

        # close() 销毁原生句柄后解除抑制，不应提前创建原生句柄，再次打开时正常置顶。
        quota.set_topmost_suppressed(True, behind_hwnd=game_hwnd)
        quota.close()
        app.processEvents()
        quota.set_topmost_suppressed(False, behind_hwnd=0)
        assert quota.testAttribute(Qt.WidgetAttribute.WA_WState_Created) is False
        quota.show_loading_card()
        app.processEvents()
        assert _is_hwnd_topmost(int(quota.winId())) is True
    finally:
        _dispose_widgets(app, quota, game_win)


def test_non_topmost_window_flag_is_not_forced_to_topmost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _qt_app()
    pet = _create_test_pet(tmp_path)
    quota = QuotaWindow(AntigravityQuotaService(), anchor_pet=None, auto_close_after=False)
    try:
        pet.setWindowFlags(pet.windowFlags() & ~Qt.WindowType.WindowStaysOnTopHint)
        pet._speech_bubble.setWindowFlags(
            pet._speech_bubble.windowFlags() & ~Qt.WindowType.WindowStaysOnTopHint
        )
        quota.setWindowFlags(quota.windowFlags() & ~Qt.WindowType.WindowStaysOnTopHint)

        pet.show()
        pet._frame_timer.stop()
        pet.show_bubble("非置顶气泡测试", 4.0, force=True)
        quota.move(-2000, -2000)
        quota.show_loading_card()
        app.processEvents()

        pet_calls: list[tuple[int, bool]] = []
        quota_calls: list[tuple[int, bool]] = []
        monkeypatch.setattr(
            "views.pet_window.set_window_topmost",
            lambda hwnd, topmost, **_kw: pet_calls.append((hwnd, topmost)) or True,
        )
        monkeypatch.setattr(
            "views.quota_window.set_window_topmost",
            lambda hwnd, topmost, **_kw: quota_calls.append((hwnd, topmost)) or True,
        )

        pet.set_topmost_suppressed(False)
        pet._sync_bubble_window_styles()
        quota.set_topmost_suppressed(False)
        quota.ensure_on_top()

        assert not any(topmost for _, topmost in pet_calls)
        assert not any(topmost for _, topmost in quota_calls)
        assert _is_hwnd_topmost(int(pet.winId())) is False
        assert _is_hwnd_topmost(int(pet._speech_bubble.winId())) is False
        assert _is_hwnd_topmost(int(quota.winId())) is False
    finally:
        _dispose_widgets(app, quota, pet)
