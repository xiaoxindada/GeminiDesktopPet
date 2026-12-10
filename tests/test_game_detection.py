"""游戏启动与退出生命周期检测、气泡提示、配置持久化与 Win32 置顶切换测试。"""

from __future__ import annotations

import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from models.pet_settings import PetSettings
from services.game_detection_service import (
    GameDetectionResult,
    GameDetectionService,
    GameModeStateMachine,
    QUNS_ACCEPTS_NOTIFICATIONS,
    QUNS_BUSY,
    QUNS_RUNNING_D3D_FULL_SCREEN,
    SystemGameSnapshot,
    WindowCandidate,
    classify_window_candidate,
    detect_running_games,
)
from services.settings_service import SettingsService
from services import win32_ipc


_MON_1080P = (0, 0, 1920, 1080)
_WS_CAPTION = 0x00C00000


def _win(**overrides) -> WindowCandidate:
    base = dict(
        hwnd=0x1234,
        pid=4321,
        process_name="demo.exe",
        exe_path=r"D:\Apps\demo.exe",
        class_name="CustomWnd",
        window_title="Demo",
        window_rect=_MON_1080P,
        monitor_rect=_MON_1080P,
        style=0,
        ex_style=0,
        is_visible=True,
        is_iconic=False,
        is_foreground=True,
        notification_state=QUNS_ACCEPTS_NOTIFICATIONS,
        working_set_mb=None,
        loaded_modules=None,
        access_denied=False,
    )
    base.update(overrides)
    return WindowCandidate(**base)


def test_blacklisted_apps_are_excluded_even_when_fullscreen_with_d3d() -> None:
    inspector = MagicMock()
    chrome = _win(
        process_name="chrome.exe",
        exe_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        class_name="Chrome_WidgetWin_1",
        notification_state=QUNS_BUSY,
        loaded_modules=frozenset({"d3d11.dll", "dxgi.dll"}),
        working_set_mb=900.0,
    )
    assert not classify_window_candidate(chrome, deep_inspector=inspector).is_game
    inspector.assert_not_called()

    steam_launcher = _win(
        process_name="steamwebhelper.exe",
        exe_path=r"D:\Steam\bin\cef\steamwebhelper.exe",
        class_name="SDL_app",
    )
    assert not classify_window_candidate(steam_launcher, deep_inspector=inspector).is_game

    crash_tool = _win(
        process_name="UnrealCrashReporter.exe",
        exe_path=r"D:\SteamLibrary\steamapps\common\MyGame\UnrealCrashReporter.exe",
    )
    assert not classify_window_candidate(crash_tool, deep_inspector=inspector).is_game


def test_process_launch_and_window_multi_signal_detection() -> None:
    # 1. 游戏进程刚启动、主窗口尚未创建时即可按进程名立即识别
    launch_snap = SystemGameSnapshot(
        processes=((888, "cs2.exe"), (999, "MyAction-Win64-Shipping.exe"), (111, "chrome.exe")),
        windows=(),
    )
    detected = detect_running_games(launch_snap, self_pid=999999)
    assert set(detected.keys()) == {888, 999}
    assert detected[888].reason == "known_game_exe" and detected[888].hwnd == 0
    assert detected[999].reason == "unreal_shipping_exe"

    # 2. 引擎类名与游戏库路径支持非前台窗口识别
    non_fg_unity = _win(
        pid=2001,
        process_name="UnknownIndie.exe",
        class_name="UnityWndClass",
        window_rect=(100, 100, 1380, 820),
        style=_WS_CAPTION,
        is_foreground=False,
    )
    assert classify_window_candidate(non_fg_unity).reason == "game_engine_class"

    steam_game = _win(
        pid=2002,
        process_name="IndieQuest.exe",
        exe_path=r"D:\SteamLibrary\steamapps\common\IndieQuest\IndieQuest.exe",
        window_rect=(120, 80, 1400, 800),
        style=_WS_CAPTION,
        is_foreground=False,
    )
    assert classify_window_candidate(steam_game).reason == "game_library_path"

    d3d_res = classify_window_candidate(
        _win(process_name="CustomGame.exe", notification_state=QUNS_RUNNING_D3D_FULL_SCREEN)
    )
    assert d3d_res.is_game and d3d_res.reason == "d3d_exclusive_fullscreen"


def test_lazy_deep_inspection_modules_and_protected_fallback() -> None:
    mod_res = classify_window_candidate(
        _win(
            process_name="StandaloneGame.exe",
            exe_path=r"D:\Custom\StandaloneGame.exe",
            window_rect=(100, 100, 1380, 820),
            style=_WS_CAPTION,
            is_foreground=False,
        ),
        deep_inspector=lambda _pid, _path: (650.0, frozenset({"d3d11.dll", "fmod64.dll"}), False),
    )
    assert mod_res.is_game and mod_res.reason == "game_modules"

    # 未入黑名单的第三方 Electron 全屏应用不应仅凭 d3d11.dll 误判为游戏
    unknown_electron = classify_window_candidate(
        _win(
            process_name="SomeWebApp.exe",
            class_name="Chrome_WidgetWin_1",
            window_rect=_MON_1080P,
        ),
        deep_inspector=lambda _pid, _path: (500.0, frozenset({"d3d11.dll", "dxgi.dll"}), False),
    )
    assert not unknown_electron.is_game

    # 受反作弊保护无法读模块的前台无边框全屏游戏兜底命中
    protected = classify_window_candidate(
        _win(
            process_name="ProtectedShooter.exe",
            exe_path=r"D:\Shooter\ProtectedShooter.exe",
            window_rect=_MON_1080P,
            style=0,
        ),
        deep_inspector=lambda _pid, _path: (None, None, True),
    )
    assert protected.is_game and protected.reason == "protected_borderless_fullscreen"


def test_lifecycle_state_machine_latches_across_alt_tab_until_exit() -> None:
    sm = GameModeStateMachine()
    game_launch = {888: GameDetectionResult(True, hwnd=0, pid=888, process_name="cs2.exe", reason="known_game_exe")}
    game_ready = {888: GameDetectionResult(True, hwnd=0x9001, pid=888, process_name="cs2.exe", reason="known_game_exe")}

    # 1. 游戏进程启动：首次进入，entered=True
    assert sm.update(game_launch, alive_pids={888, 100}) == (True, True, True, "cs2.exe", 0)

    # 2. 游戏窗口创建完成：刷新 hwnd 但 entered=False（不重复弹气泡）
    assert sm.update(game_ready, alive_pids={888, 100}, foreground_pid=888) == (
        True,
        False,
        True,
        "cs2.exe",
        0x9001,
    )

    # 3. 切屏回桌面（检测不到前台游戏，但 PID 888 仍存活）：保持游戏模式不变，不恢复置顶
    assert sm.update({}, alive_pids={888, 100}, foreground_pid=100) == (
        False,
        False,
        True,
        "cs2.exe",
        0x9001,
    )

    # 4. 游戏进程彻底退出：立即退出游戏模式并恢复置顶
    assert sm.update({}, alive_pids={100}, foreground_pid=100) == (True, False, False, "", 0)


def test_service_detects_already_running_game_on_startup_and_resets_when_disabled() -> None:
    enabled = [True]
    events: list[tuple[bool, bool, str, int]] = []
    ready_event = threading.Event()
    running_snap = SystemGameSnapshot(
        processes=((777, "GenshinImpact.exe"),),
        windows=(_win(hwnd=0x5555, pid=777, process_name="GenshinImpact.exe"),),
    )

    svc = GameDetectionService(
        interval_ms=5000,
        enabled_provider=lambda: enabled[0],
        sample_fn=lambda: running_snap,
        self_pid=999999,
    )

    # 覆盖后台信号发射为直接同步记录，验证 start() 无需等待一个轮询周期即立刻探测
    def fake_emit(is_active: bool, entered: bool, proc: str, hwnd: int, _via: bool) -> None:
        events.append((is_active, entered, proc, hwnd))
        ready_event.set()

    svc._emit_change = fake_emit  # type: ignore[method-assign]
    svc.on_game_state_changed = lambda a, e, p, h: events.append((a, e, p, h))

    svc.start()
    try:
        assert ready_event.wait(timeout=2.0)
        assert events == [(True, True, "GenshinImpact.exe", 0x5555)]
    finally:
        svc.stop()

    # 关闭设置开关后立即复位状态恢复置顶
    enabled[0] = False
    svc.reset_if_disabled()
    assert events[-1] == (False, False, "", 0)


def test_game_detect_setting_persists_in_user_config() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        svc = SettingsService(tmp)
        loaded_default = svc.load()
        assert loaded_default.game_detect_enabled is True

        settings = PetSettings(game_detect_enabled=False)
        svc.save(settings)
        assert svc.load().game_detect_enabled is False


def test_set_window_topmost_sinks_behind_game_and_falls_back_to_bottom() -> None:
    calls: list[tuple[int, int]] = []

    def fake_set_window_pos(hwnd, insert_after, _x, _y, _cx, _cy, _flags):
        calls.append((int(hwnd), int(insert_after)))
        # 模拟目标窗口为提权窗口导致插到其后失败
        return int(insert_after) != 0x7777

    with (
        patch.object(win32_ipc.sys, "platform", "win32"),
        patch.object(win32_ipc._user32, "SetWindowPos", side_effect=fake_set_window_pos),
        patch.object(win32_ipc._user32, "IsWindow", return_value=1),
        patch.object(win32_ipc._user32, "GetWindowLongPtrW", return_value=0),
    ):
        assert win32_ipc.set_window_topmost(0x1111, False, behind_hwnd=0x7777) is True
        assert calls == [
            (0x1111, win32_ipc._HWND_NOTOPMOST),
            (0x1111, 0x7777),
            (0x1111, win32_ipc._HWND_BOTTOM),
        ]

        calls.clear()
        assert win32_ipc.set_window_topmost(0x1111, True) is True
        assert calls == [(0x1111, win32_ipc._HWND_TOPMOST)]


def test_game_detected_bubble_and_delayed_topmost_flow() -> None:
    from app import PetApplicationCoordinator
    from views.pet_window import PetWindow

    # 1. 验证 PetWindow.show_game_detected_bubble 文案与防抢焦点守卫
    shown_bubbles: list[tuple[str, float, bool]] = []
    fake_pet = SimpleNamespace(
        isVisible=lambda: True,
        _is_chat_open=False,
        _sync_thinking_pinned=False,
        show_bubble=lambda msg, dur, force=False: shown_bubbles.append((msg, dur, force)),
    )
    assert PetWindow.show_game_detected_bubble(fake_pet, "GenshinImpact.exe", 2.6) is True
    assert len(shown_bubbles) == 1
    assert "GenshinImpact" in shown_bubbles[0][0] and ".exe" not in shown_bubbles[0][0]
    assert shown_bubbles[0][2] is True

    fake_pet._is_chat_open = True
    assert PetWindow.show_game_detected_bubble(fake_pet, "cs2.exe", 2.6) is False

    # 2. 验证 Coordinator 游戏启动时只弹一次气泡并延迟退置顶，窗口就绪时不重复弹气泡，退出后恢复置顶
    timer_state = {"active": False}
    fake_timer = SimpleNamespace(
        start=lambda _ms: timer_state.__setitem__("active", True),
        stop=lambda: timer_state.__setitem__("active", False),
        isActive=lambda: timer_state["active"],
    )
    bubble_calls: list[str] = []
    topmost_calls: list[tuple[bool, int]] = []
    coord = SimpleNamespace(
        _game_mode_active=False,
        _game_mode_hwnd=0,
        _game_topmost_applied=False,
        _game_topmost_delay_timer=fake_timer,
        _quota_win=None,
        _pet=SimpleNamespace(
            show_game_detected_bubble=lambda proc, duration_sec=2.6: (
                bubble_calls.append(proc) or True
            ),
            set_topmost_suppressed=lambda sup, behind_hwnd=0: topmost_calls.append((sup, behind_hwnd)),
        ),
    )
    coord._apply_game_topmost_suppression = (
        lambda sup, behind_hwnd=0: PetApplicationCoordinator._apply_game_topmost_suppression(
            coord, sup, behind_hwnd=behind_hwnd
        )
    )

    # 游戏刚启动（尚未创建主窗口）：弹一次气泡并启动延迟计时器
    PetApplicationCoordinator._on_game_state_changed(coord, True, True, "cs2.exe", 0)
    assert bubble_calls == ["cs2.exe"]
    assert timer_state["active"] is True
    assert topmost_calls == []

    # 延迟到期：正式退出始终置顶
    timer_state["active"] = False
    PetApplicationCoordinator._apply_pending_game_topmost(coord)
    assert topmost_calls == [(True, 0)]

    # 游戏主窗口随后就绪（entered=False）：不重复弹气泡，仅同步更新落位句柄
    PetApplicationCoordinator._on_game_state_changed(coord, True, False, "cs2.exe", 0x2222)
    assert bubble_calls == ["cs2.exe"]
    assert topmost_calls == [(True, 0), (True, 0x2222)]

    # 游戏进程关闭：恢复始终置顶
    PetApplicationCoordinator._on_game_state_changed(coord, False, False, "", 0)
    assert timer_state["active"] is False
    assert topmost_calls == [(True, 0), (True, 0x2222), (False, 0)]
