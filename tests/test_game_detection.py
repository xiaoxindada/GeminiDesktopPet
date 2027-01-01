"""游戏启动与退出生命周期检测、气泡提示、配置持久化与 Win32 置顶切换测试。"""

from __future__ import annotations

from pathlib import Path
import struct
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from models.pet_settings import PetSettings
from services import game_detection_service as gds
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
from services.game_detection_sources import (
    GameCatalog,
    GameCatalogEntry,
    ProcessGpuMetrics,
    StaticExeFingerprint,
    _extract_dir_from_icon_or_path,
    inspect_exe_on_disk,
    inspect_pe_imports,
    normalize_win_path,
    parse_battlenet_product_db,
    parse_epic_manifest_item,
    parse_pdh_pid,
    parse_riot_product_settings_yaml,
    parse_steam_appmanifest_acf,
    parse_steam_libraryfolders_vdf,
    parse_xbox_microsoft_game_config,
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


def test_wallpaper_engine_renderers_never_trigger_game_mode(tmp_path: Path) -> None:
    # 壁纸子进程没有主窗口，但会持续使用 GPU，安装目录也带有 Steam DLL。
    fingerprint = StaticExeFingerprint(has_engine_marker=True, engine_markers=("steam_api64.dll",))
    gpu = ProcessGpuMetrics(util_3d_pct=7.0)
    library = tmp_path / "steamapps" / "common"
    game = library / "Game" / "Game.exe"
    for renderer in (
        tmp_path / "webwallpaper64.exe",
        tmp_path / "WebWallpaper32.exe",
        tmp_path / "Wallpaper Engine" / "renderer.exe",
        library / "wallpaper_engine" / "bin" / "helper.exe",
    ):
        snapshot = SystemGameSnapshot(
            processes=((101, renderer.name), (102, game.name)),
            process_paths=((101, str(renderer)), (102, str(game))),
            gpu_metrics=((101, gpu), (102, gpu)),
        )
        detected = detect_running_games(snapshot, fingerprint_fn=lambda _: fingerprint)
        assert set(detected) == {102}, renderer.name
        assert detected[102].reason == "on_disk_engine_gpu"
        assert not classify_window_candidate(
            _win(process_name=renderer.name, exe_path=str(renderer), gpu_metrics=gpu),
            fingerprint_fn=lambda _: fingerprint,
        ).is_game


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


def test_suppression_without_a_game_window_does_not_send_pet_to_bottom() -> None:
    with (
        patch.object(win32_ipc._user32, "SetWindowPos", return_value=1) as move,
        patch.object(win32_ipc._user32, "IsWindow", return_value=0) as is_window,
        patch.object(win32_ipc._user32, "GetWindowLongPtrW", return_value=win32_ipc._WS_EX_TOPMOST),
    ):
        for target in (0, 0x1111, 0x2222, 0x3333):
            # 依次模拟尚无主窗、自身、已失效句柄、游戏自身已置顶。
            is_window.return_value = target == 0x3333
            move.reset_mock()
            assert win32_ipc.set_window_topmost(0x1111, False, behind_hwnd=target)
            assert [call.args[1] for call in move.call_args_list] == [win32_ipc._HWND_NOTOPMOST]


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


def _build_minimal_pe64_with_imports(dll_names: list[str]) -> bytes:
    """构造最小合法 PE32+ 二进制（含 1 个 .rdata 节和静态导入表）用于离线单测。"""
    pe_offset = 0x80
    opt_size = 240
    sec_raw_off = 0x400
    sec_rva = 0x2000

    buf = bytearray(sec_raw_off + 0x1000)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 60, pe_offset)

    # PE 签名 + COFF 头
    buf[pe_offset : pe_offset + 4] = b"PE\x00\x00"
    struct.pack_into("<HHIIIHH", buf, pe_offset + 4, 0x8664, 1, 0, 0, 0, opt_size, 0x0022)

    # PE32+ Optional Header（Magic=0x20B，Import Table 位于 DataDirectory[1]）
    opt_off = pe_offset + 24
    struct.pack_into("<H", buf, opt_off, 0x20B)
    imp_dir_size = (len(dll_names) + 1) * 20
    struct.pack_into("<II", buf, opt_off + 112 + 8, sec_rva, imp_dir_size)

    # 节表项 .rdata
    sec_hdr_off = opt_off + opt_size
    buf[sec_hdr_off : sec_hdr_off + 8] = b".rdata\x00\x00"
    struct.pack_into("<IIII", buf, sec_hdr_off + 8, 0x1000, sec_rva, 0x1000, sec_raw_off)

    # 导入描述符与 DLL ASCII 名称
    str_rel = (len(dll_names) + 1) * 20
    for idx, dll in enumerate(dll_names):
        name_rva = sec_rva + str_rel
        struct.pack_into("<IIIII", buf, sec_raw_off + idx * 20, 0, 0, 0, name_rva, 1)
        encoded = dll.encode("ascii") + b"\x00"
        buf[sec_raw_off + str_rel : sec_raw_off + str_rel + len(encoded)] = encoded
        str_rel += len(encoded)
    return bytes(buf)


def test_win32_window_enumeration_handles_none_owner_cloaked_hidden_owner_and_uwp() -> None:
    # 模拟真实 ctypes 行为：GetWindow(hwnd, GW_OWNER) 在无宿主时返回 None 而非 0
    # 窗口集合：
    # - 0x1001: 无宿主正常游戏窗（owner=None）-> 必须被枚举到
    # - 0x1002: 隐藏消息宿主拥有的渲染主窗（owner=0x9000, 隐藏）-> 必须被枚举到
    # - 0x1003: 可见大窗口拥有的普通附属弹窗（owner=0x1001, 可见, 非前台）-> 跳过
    # - 0x1004: DWM Cloaked 挂起窗口 -> 跳过
    # - 0x1005: ApplicationFrameHost 托管 UWP 游戏 -> 解包为子进程 PID 与子窗口类名
    owners = {0x1001: None, 0x1002: 0x9000, 0x1003: 0x1001, 0x1004: None, 0x1005: None}
    visible = {0x1001: 1, 0x1002: 1, 0x1003: 1, 0x1004: 1, 0x1005: 1, 0x9000: 0}
    cloaked = {0x1004}
    pids = {0x1001: 5001, 0x1002: 5002, 0x1003: 5001, 0x1004: 5004, 0x1005: 5005}
    classes = {
        0x1001: "CustomGameWnd",
        0x1002: "HiddenOwnerGameWnd",
        0x1003: "#32770",
        0x1004: "Windows.UI.Core.CoreWindow",
        0x1005: "ApplicationFrameWindow",
    }
    bounds = {
        0x1001: (0, 0, 1920, 1080),
        0x1002: (100, 100, 1380, 820),
        0x1003: (200, 200, 700, 500),
        0x1004: (0, 0, 1920, 1080),
        0x1005: (0, 0, 1920, 1080),
    }

    def fake_enum_windows(cb, lparam):
        for h in (0x1001, 0x1002, 0x1003, 0x1004, 0x1005):
            cb(h, lparam)
        return 1

    def fake_get_tid_pid(hwnd, pid_ptr):
        pid_ptr._obj.value = pids.get(int(hwnd), 0)
        return 1

    def fake_get_class(hwnd, buf, _n):
        text = classes.get(int(hwnd), "")
        buf.value = text
        return len(text)

    with (
        patch.object(gds.sys, "platform", "win32"),
        patch.object(
            gds,
            "_snapshot_running_processes",
            return_value=(
                (5001, "AlphaGame.exe"),
                (5002, "HiddenOwnerGame.exe"),
                (5004, "CloakedApp.exe"),
                (5005, "ApplicationFrameHost.exe"),
                (5006, "StoreGame.exe"),
            ),
        ),
        patch.object(gds, "_query_user_notification_state", return_value=QUNS_ACCEPTS_NOTIFICATIONS),
        patch.object(
            gds,
            "_query_process_image_path",
            side_effect=lambda pid: (rf"D:\Games\Proc{pid}\App{pid}.exe", False),
        ),
        patch.object(gds, "_is_window_cloaked", side_effect=lambda h: int(h) in cloaked),
        patch.object(gds, "_get_window_bounds", side_effect=lambda h: bounds.get(int(h), (0, 0, 0, 0))),
        patch.object(gds, "_get_monitor_bounds", return_value=_MON_1080P),
        patch.object(gds, "_resolve_uwp_child_info", return_value=(5006, "Windows.UI.Core.CoreWindow")),
        patch.object(gds._user32, "EnumWindows", side_effect=fake_enum_windows),
        patch.object(gds._user32, "GetForegroundWindow", return_value=0x1001),
        patch.object(gds._user32, "IsWindowVisible", side_effect=lambda h: visible.get(int(h), 0)),
        patch.object(gds._user32, "IsIconic", return_value=0),
        patch.object(gds._user32, "GetWindow", side_effect=lambda h, _c: owners.get(int(h))),
        patch.object(gds._user32, "GetWindowLongPtrW", return_value=0),
        patch.object(gds._user32, "GetWindowThreadProcessId", side_effect=fake_get_tid_pid),
        patch.object(gds._user32, "GetClassNameW", side_effect=fake_get_class),
    ):
        snap = gds.sample_system_game_snapshot(self_pid=999999)

    by_hwnd = {w.hwnd: w for w in snap.windows}
    assert set(by_hwnd.keys()) == {0x1001, 0x1002, 0x1005}
    assert by_hwnd[0x1001].process_name == "AlphaGame.exe" and by_hwnd[0x1001].is_foreground
    assert by_hwnd[0x1002].process_name == "HiddenOwnerGame.exe"
    assert by_hwnd[0x1005].pid == 5006
    assert by_hwnd[0x1005].process_name == "StoreGame.exe"
    assert by_hwnd[0x1005].class_name == "Windows.UI.Core.CoreWindow"

    # 验证 _get_window_bounds 在 DWM 返回空矩形时回退到 GetWindowRect
    def fake_dwm_empty(_hwnd, _attr, rect_ptr, _sz):
        rect_ptr._obj.left = rect_ptr._obj.top = rect_ptr._obj.right = rect_ptr._obj.bottom = 0
        return 0

    def fake_get_window_rect(_hwnd, rect_ptr):
        rect_ptr._obj.left, rect_ptr._obj.top = 10, 20
        rect_ptr._obj.right, rect_ptr._obj.bottom = 1290, 740
        return 1

    with (
        patch.object(gds._dwmapi, "DwmGetWindowAttribute", side_effect=fake_dwm_empty),
        patch.object(gds._user32, "GetWindowRect", side_effect=fake_get_window_rect),
    ):
        assert gds._get_window_bounds(0x1001) == (10, 20, 1290, 740)


def test_windows_subfolder_is_not_blacklisted_and_handle_free_path_fallback_works() -> None:
    # 位于游戏目录 ...\Windows\ 子目录下的游戏不应被误判为 Windows 系统程序
    assert not gds._is_blacklisted_process(
        "mygame.exe", r"d:\games\mygame\windows\mygame.exe"
    )
    assert not gds._is_blacklisted_process(
        "game.exe", r"d:\steamlibrary\steamapps\common\demo\binaries\windows\game.exe"
    )
    assert gds._is_blacklisted_process("notepad.exe", r"c:\windows\system32\notepad.exe")
    assert gds._is_blacklisted_process(
        "customsys.exe", r"c:\windows\system32\customsys.exe"
    )
    # 非游戏 WindowsApps 系统包被排除，但第三方游戏包放行
    assert gds._is_blacklisted_process(
        "calc.exe",
        r"c:\program files\windowsapps\microsoft.windowscalculator_11.0\calc.exe",
    )
    assert not gds._is_blacklisted_process(
        "forza.exe",
        r"c:\program files\windowsapps\microsoft.624f8b84b80_3.0\forza.exe",
    )

    # 反作弊阻断 OpenProcess 时仍通过无句柄回退解析 exe 路径，同时保留 access_denied=True
    with (
        patch.object(gds.sys, "platform", "win32"),
        patch.object(gds._kernel32, "OpenProcess", return_value=None),
        patch.object(gds.ctypes, "get_last_error", return_value=5),
        patch.object(
            gds,
            "_query_process_image_path_fallback",
            return_value=r"D:\Games\ProtectedTitle\ProtectedTitle.exe",
        ),
    ):
        path, denied = gds._query_process_image_path(6001)
    assert path == r"D:\Games\ProtectedTitle\ProtectedTitle.exe"
    assert denied is True


def test_storefront_parsers_catalog_lookup_and_helper_exclusion() -> None:
    vdf = '''
    "libraryfolders"
    {
        "0" { "path" "C:\\\\Program Files (x86)\\\\Steam" }
        "1" { "path" "D:\\\\SteamLibrary" }
    }
    '''
    assert len(parse_steam_libraryfolders_vdf(vdf)) == 2

    acf = '''
    "AppState"
    {
        "appid" "2358720"
        "name" "Sample Action RPG"
        "installdir" "SampleActionRPG"
    }
    '''
    assert parse_steam_appmanifest_acf(acf) == ("2358720", "Sample Action RPG", "SampleActionRPG")

    epic_game = parse_epic_manifest_item(
        '{"AppName":"SpaceOdyssey","DisplayName":"Space Odyssey",'
        '"InstallLocation":"D:\\\\EpicGames\\\\SpaceOdyssey","LaunchExecutable":"Bin\\\\Space.exe"}'
    )
    assert epic_game is not None and epic_game.source == "epic"
    assert (
        parse_epic_manifest_item(
            '{"AppName":"UE_5.4","DisplayName":"Unreal Engine 5.4","InstallLocation":"D:\\\\UE_5.4"}'
        )
        is None
    )

    xbox_xml = (
        "<Game><ExecutableList><Executable Name='GameBin.exe'/></ExecutableList>"
        "<ShellVisuals DefaultDisplayName='Star Racer'/></Game>"
    )
    xbox_entries = parse_xbox_microsoft_game_config(xbox_xml, r"D:\XboxGames\StarRacer\Content")
    assert len(xbox_entries) == 1 and xbox_entries[0].display_name == "Star Racer"

    assert (
        parse_riot_product_settings_yaml('product_install_full_path: "D:/Riot Games/TacticalShooter"')
        == "D:/Riot Games/TacticalShooter"
    )
    assert parse_battlenet_product_db(b"\x00\x01D:\\Blizzard\\HeroArena\x00D:\\Battle.net\\Agent\x00") == [
        r"D:\Blizzard\HeroArena"
    ]
    assert parse_pdh_pid("pid_12345_luid_0x00000000_0x00010A2B_phys_0_eng_0_engtype_3D") == 12345

    catalog = GameCatalog(
        [
            GameCatalogEntry("Sample Action", "steam", install_dir=r"D:\Library\Foo"),
            GameCatalogEntry(
                "Standalone Gem",
                "game_config_store",
                exe_path=r"D:\Standalone\Gem\Gem.exe",
                is_verified_storefront=False,
                strong_game_flag=True,
            ),
        ]
    )
    # 边界匹配：D:\Library\Foo 不得误命中 D:\Library\FooBar
    assert catalog.lookup(r"D:\Library\Foo\Bin\Foo.exe")[0] is not None
    assert catalog.lookup(r"D:\Library\FooBar\App.exe") == (None, None)
    assert catalog.lookup(r"D:\Standalone\Gem\Gem.exe")[1] is not None

    # 即使位于已验证商店目录内，反作弊引导器/崩溃上报/内置浏览器也必须被排除
    helper = _win(
        pid=7001,
        process_name="start_protected_game.exe",
        exe_path=r"D:\Library\Foo\start_protected_game.exe",
    )
    assert not classify_window_candidate(helper, catalog=catalog).is_game


def test_on_disk_engine_pe_imports_and_electron_guard() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        # 1. 构造含 PE 导入表与上层 Content\Paks 的反作弊独立游戏目录
        game_root = Path(tmp) / "MyCustomGame"
        exe_dir = game_root / "Binaries" / "Win64"
        exe_dir.mkdir(parents=True)
        (game_root / "Content" / "Paks").mkdir(parents=True)
        exe_path = exe_dir / "MyCustomGame.exe"
        exe_path.write_bytes(_build_minimal_pe64_with_imports(["d3d11.dll", "xinput1_4.dll"]))
        # 即使同目录存在 libcef.dll（内置公告页），存在强引擎特征时也不误判为 Electron 壳
        (exe_dir / "libcef.dll").write_bytes(b"")

        imports = inspect_pe_imports(str(exe_path))
        assert {"d3d11.dll", "xinput1_4.dll"}.issubset(imports)
        fp = inspect_exe_on_disk(str(exe_path))
        assert fp.has_engine_marker is True
        assert fp.pe_graphics_imports is True
        assert fp.pe_game_io_imports is True
        assert fp.is_electron_or_cef is False

        # 2. 构造纯 Electron 桌面工具目录（无任何游戏引擎特征）
        elec_dir = Path(tmp) / "RandomElectronTool"
        (elec_dir / "resources").mkdir(parents=True)
        (elec_dir / "chrome_elf.dll").write_bytes(b"")
        (elec_dir / "resources" / "app.asar").write_bytes(b"")
        elec_exe = elec_dir / "RandomElectronTool.exe"
        elec_exe.write_bytes(_build_minimal_pe64_with_imports(["d3d12.dll", "dxgi.dll"]))

        elec_fp = inspect_exe_on_disk(str(elec_exe))
        assert elec_fp.is_electron_or_cef is True
        assert elec_fp.has_engine_marker is False

        # 未入黑名单的 Electron 全屏高显存应用（即便加载 d3d12/vulkan 且出现在 GameConfigStore）也不得误判
        gcs_catalog = GameCatalog(
            [
                GameCatalogEntry(
                    "RandomElectronTool",
                    "game_config_store",
                    exe_path=str(elec_exe),
                    is_verified_storefront=False,
                    strong_game_flag=True,
                )
            ]
        )
        elec_win = _win(
            pid=7100,
            process_name="RandomElectronTool.exe",
            exe_path=str(elec_exe),
            class_name="CustomHost",
            window_rect=_MON_1080P,
            gpu_metrics=ProcessGpuMetrics(dedicated_mb=420.0, util_3d_pct=18.0),
        )
        assert not classify_window_candidate(
            elec_win,
            catalog=gcs_catalog,
            fingerprint_fn=inspect_exe_on_disk,
            deep_inspector=lambda _p, _e: (600.0, frozenset({"d3d12.dll", "vulkan-1.dll"}), False),
        ).is_game


def test_anti_cheat_windowed_borderless_caption_gpu_and_false_positive_guards() -> None:
    catalog = GameCatalog(
        [
            GameCatalogEntry("StorefrontRPG", "steam", install_dir=r"D:\CustomLib\StorefrontRPG"),
            GameCatalogEntry(
                "WindowsKnownIndie",
                "game_config_store",
                exe_path=r"D:\Portable\Indie\Indie.exe",
                is_verified_storefront=False,
                strong_game_flag=True,
            ),
        ]
    )

    # 1. 反作弊提权 + 窗口化：商店目录命中（零 VM_READ）
    ac_store_win = _win(
        pid=8001,
        process_name="RPGMain.exe",
        exe_path=r"D:\CustomLib\StorefrontRPG\RPGMain.exe",
        window_rect=(120, 80, 1400, 800),
        style=_WS_CAPTION,
        is_foreground=False,
        access_denied=True,
    )
    res_store = classify_window_candidate(ac_store_win, catalog=catalog)
    assert res_store.is_game and res_store.reason == "storefront_steam"

    # 2. 反作弊提权 + 窗口化 + 独立目录：磁盘引擎特征命中（零 VM_READ）
    ac_disk_win = _win(
        pid=8002,
        process_name="StandaloneUnity.exe",
        exe_path=r"D:\Portable\MyUnity\StandaloneUnity.exe",
        window_rect=(120, 80, 1400, 800),
        style=_WS_CAPTION,
        is_foreground=False,
        access_denied=True,
    )
    res_disk = classify_window_candidate(
        ac_disk_win,
        fingerprint_fn=lambda _p: StaticExeFingerprint(
            has_engine_marker=True, engine_markers=("unityplayer.dll",), pe_graphics_imports=True
        ),
    )
    assert res_disk.is_game and res_disk.reason == "on_disk_engine"

    # 3. 反作弊提权 + 窗口化 + GameConfigStore(TitleId) 命中
    ac_gcs_win = _win(
        pid=8003,
        process_name="Indie.exe",
        exe_path=r"D:\Portable\Indie\Indie.exe",
        window_rect=(120, 80, 1400, 800),
        style=_WS_CAPTION,
        is_foreground=False,
        access_denied=True,
    )
    assert classify_window_candidate(ac_gcs_win, catalog=catalog).is_game

    # 4. 反作弊提权 + 保留 WS_CAPTION 的现代无边框全屏游戏（WM_NCCALCSIZE）+ QUNS_BUSY/GPU 佐证
    ac_caption_borderless = _win(
        pid=8004,
        process_name="ModernBorderless.exe",
        exe_path=r"D:\Other\ModernBorderless.exe",
        window_rect=_MON_1080P,
        style=_WS_CAPTION,
        is_foreground=True,
        notification_state=QUNS_BUSY,
        access_denied=True,
    )
    res_cap = classify_window_candidate(ac_caption_borderless)
    assert res_cap.is_game and res_cap.reason == "protected_fullscreen_game"

    # 5. 反作弊窗口化自定义引擎：PE 图形+手柄导入 + PDH 3D GPU 活跃组合命中
    ac_pe_gpu = _win(
        pid=8005,
        process_name="Custom3D.exe",
        exe_path=r"D:\Other\Custom3D.exe",
        window_rect=(100, 100, 1380, 820),
        style=_WS_CAPTION,
        access_denied=True,
        gpu_metrics=ProcessGpuMetrics(dedicated_mb=480.0, util_3d_pct=35.0),
    )
    assert classify_window_candidate(
        ac_pe_gpu,
        fingerprint_fn=lambda _p: StaticExeFingerprint(
            pe_graphics_imports=True, pe_game_io_imports=True
        ),
    ).is_game

    # 6. Layer 1 无可见主窗但有强 3D GPU 活跃的商店游戏提前命中
    gpu_launch_snap = SystemGameSnapshot(
        processes=((8006, "RPGMain.exe"),),
        windows=(),
        gpu_metrics=((8006, ProcessGpuMetrics(dedicated_mb=650.0, util_3d_pct=25.0)),),
        process_paths=((8006, r"D:\CustomLib\StorefrontRPG\RPGMain.exe"),),
    )
    early_hits = detect_running_games(gpu_launch_snap, self_pid=999999, catalog=catalog)
    assert 8006 in early_hits and early_hits[8006].reason == "storefront_steam_gpu"

    # 7. 误判守卫：未入黑名单的普通窗口化桌面工具即便加载 d3d12/vulkan 且有静态显存也不应误判
    desktop_tool = _win(
        pid=8007,
        process_name="SomeCadViewer.exe",
        exe_path=r"D:\Tools\SomeCadViewer.exe",
        window_rect=(100, 100, 1380, 820),
        style=_WS_CAPTION,
        is_foreground=True,
        gpu_metrics=ProcessGpuMetrics(dedicated_mb=240.0, util_3d_pct=0.0),
    )
    assert not classify_window_candidate(
        desktop_tool,
        deep_inspector=lambda _p, _e: (320.0, frozenset({"d3d12.dll", "vulkan-1.dll", "dxgi.dll"}), False),
    ).is_game

    # 8. GamePP / RTSS / OBS 等悬浮工具永不误判
    for tool_name in ("gamepp.exe", "rtss.exe", "obs64.exe", "msedgewebview2.exe"):
        assert not classify_window_candidate(
            _win(
                pid=8008,
                process_name=tool_name,
                gpu_metrics=ProcessGpuMetrics(dedicated_mb=500.0, util_3d_pct=30.0),
            ),
            catalog=catalog,
        ).is_game


def test_deep_cache_uses_short_ttl_for_transient_failures_and_stop_closes_gpu_monitor() -> None:
    fake_gpu = MagicMock()
    svc = GameDetectionService(
        sample_fn=lambda: SystemGameSnapshot(),
        gpu_monitor=fake_gpu,
        self_pid=999999,
    )
    svc._owns_gpu_monitor = True

    clock = [100.0]
    mod_calls = [0]

    def fake_modules(_pid: int):
        mod_calls[0] += 1
        if mod_calls[0] == 1:
            # 模拟刚启动时的瞬时 ERROR_PARTIAL_COPY（modules=None, denied=False）
            return (None, False)
        return (frozenset({"d3d11.dll", "fmod64.dll"}), False)

    with (
        patch.object(gds.time, "monotonic", side_effect=lambda: clock[0]),
        patch.object(gds, "_query_process_working_set_mb", return_value=(200.0, False)),
        patch.object(gds, "_query_process_modules", side_effect=fake_modules),
    ):
        _ws1, mods1, denied1 = svc._inspect_process_deep(9001, r"d:\game\app.exe")
        assert mods1 is None and denied1 is False
        assert mod_calls[0] == 1

        # 0.5 秒内命中短缓存，不重复扫
        clock[0] = 100.5
        _ws2, mods2, _ = svc._inspect_process_deep(9001, r"d:\game\app.exe")
        assert mods2 is None and mod_calls[0] == 1

        # 1.6 秒后短缓存过期（不再锁死 10 秒），重新扫描即可拿到已加载的游戏模块
        clock[0] = 101.6
        _ws3, mods3, _ = svc._inspect_process_deep(9001, r"d:\game\app.exe")
        assert mods3 == frozenset({"d3d11.dll", "fmod64.dll"}) and mod_calls[0] == 2

        # 进程已稳定运行超过 8 秒后，采用 10 秒长缓存
        clock[0] = 112.0
        svc._inspect_process_deep(9001, r"d:\game\app.exe")
        assert mod_calls[0] == 3
        clock[0] = 118.0
        svc._inspect_process_deep(9001, r"d:\game\app.exe")
        assert mod_calls[0] == 3

    svc.stop()
    fake_gpu.close.assert_called_once()


def test_library_marker_exclusions_editors_and_electron_bypass_guard() -> None:
    # 1. 非游戏网易/工具软件不因目录路径触发误判
    for proc, path, cls in (
        ("YoudaoDict.exe", r"D:\Netease\YoudaoDict\YoudaoDict.exe", "CustomWnd"),
        ("mailmaster.exe", r"C:\Program Files (x86)\Netease\MailMaster\mailmaster.exe", "Chrome_WidgetWin_1"),
        ("SomeNeteaseTool.exe", r"D:\Netease\SomeNeteaseTool\SomeNeteaseTool.exe", "Chrome_WidgetWin_1"),
        ("BorderlessGaming.exe", r"D:\SteamLibrary\steamapps\common\Borderless Gaming\BorderlessGaming.exe", "CustomWnd"),
        ("HelperTool.exe", r"D:\SteamLibrary\steamapps\common\3DMark\HelperTool.exe", "CustomWnd"),
        ("UnrealEditor.exe", r"D:\Epic Games\UE_5.4\Engine\Binaries\Win64\UnrealEditor.exe", "UnrealWindow"),
        ("SubTool.exe", r"D:\Epic Games\UE_5.4\Engine\Binaries\Win64\SubTool.exe", "CustomWnd"),
        ("Unity.exe", r"D:\Tools\Unity\Editor\Unity.exe", "UnityContainerWndClass"),
        ("VendorWebShell.exe", r"D:\Epic Games\VendorWebShell\VendorWebShell.exe", "Chrome_WidgetWin_1"),
    ):
        assert not classify_window_candidate(
            _win(pid=8201, process_name=proc, exe_path=path, class_name=cls),
            fingerprint_fn=lambda _p: StaticExeFingerprint(has_engine_marker=True)
            if proc == "Unity.exe"
            else StaticExeFingerprint(),
        ).is_game, f"unexpected false positive for {proc}"

    # 2. 严格游戏库目录内的 RPG Maker / NW.js 游戏仍可绕过 Chromium 守卫正常识别
    nw_game = _win(
        pid=8202,
        process_name="Game.exe",
        exe_path=r"D:\SteamLibrary\steamapps\common\PixelRPG\Game.exe",
        class_name="Chrome_WidgetWin_1",
        window_rect=(100, 100, 1380, 820),
        style=_WS_CAPTION,
    )
    assert classify_window_candidate(nw_game).is_game


def test_game_config_store_bare_parent_dir_and_layer1_idle_vram_guard() -> None:
    # 1. Windows 10/11 GameConfigStore ExeParentDirectory 裸目录名可正常匹配，通用目录名被忽略
    catalog = GameCatalog(
        [
            GameCatalogEntry(
                "Assetto Corsa",
                "game_config_store",
                install_dir="Assetto Corsa",
                is_verified_storefront=False,
                strong_game_flag=True,
            ),
            GameCatalogEntry(
                "GenericBin",
                "game_config_store",
                install_dir="bin",
                is_verified_storefront=False,
                strong_game_flag=True,
            ),
            GameCatalogEntry(
                "GenericGames",
                "game_config_store",
                install_dir="Games",
                is_verified_storefront=False,
                strong_game_flag=True,
            ),
        ]
    )
    _, hit = catalog.lookup(r"D:\CustomLibrary\Assetto Corsa\acs.exe")
    assert hit is not None and hit.strong_game_flag is False
    assert catalog.lookup(r"D:\Tools\bin\tool.exe") == (None, None)
    assert catalog.lookup(r"D:\Games\MyUtil.exe") == (None, None)

    # 裸目录名作为弱信号：仅普通窗口不单独触发（40+15=55<70），叠加活跃 3D GPU 后可命中（40+30+15=85）
    plain_win = _win(
        pid=8301,
        process_name="acs.exe",
        exe_path=r"D:\CustomLibrary\Assetto Corsa\acs.exe",
        window_rect=(100, 100, 1380, 820),
        style=_WS_CAPTION,
    )
    assert not classify_window_candidate(plain_win, catalog=catalog).is_game
    gpu_win = _win(
        pid=8301,
        process_name="acs.exe",
        exe_path=r"D:\CustomLibrary\Assetto Corsa\acs.exe",
        window_rect=(100, 100, 1380, 820),
        style=_WS_CAPTION,
        gpu_metrics=ProcessGpuMetrics(dedicated_mb=420.0, util_3d_pct=22.0),
    )
    assert classify_window_candidate(gpu_win, catalog=catalog).is_game

    # 2. Layer 1 无可见窗口时：仅静态常驻显存（util_3d_pct=0）的最小化应用不得触发，真实 3D 渲染活跃才触发
    idle_minimized_snap = SystemGameSnapshot(
        processes=((8302, "acs.exe"),),
        windows=(),
        gpu_metrics=((8302, ProcessGpuMetrics(dedicated_mb=260.0, util_3d_pct=0.0)),),
        process_paths=((8302, r"D:\CustomLibrary\Assetto Corsa\acs.exe"),),
    )
    assert detect_running_games(idle_minimized_snap, self_pid=999999, catalog=catalog) == {}

    active_render_snap = SystemGameSnapshot(
        processes=((8302, "acs.exe"),),
        windows=(),
        gpu_metrics=((8302, ProcessGpuMetrics(dedicated_mb=320.0, util_3d_pct=18.0)),),
        process_paths=((8302, r"D:\CustomLibrary\Assetto Corsa\acs.exe"),),
    )
    hits = detect_running_games(
        active_render_snap,
        self_pid=999999,
        catalog=catalog,
        fingerprint_fn=lambda _p: StaticExeFingerprint(pe_graphics_imports=True),
    )
    assert 8302 in hits and hits[8302].reason == "game_config_store_gpu"


def test_path_normalization_icon_comma_protobuf_bnet_and_largest_hwnd_selection() -> None:
    # 1. \\?\ 前缀、\\?\UNC\ 与环境变量展开
    assert normalize_win_path(r"\\?\D:\Games\Demo\Game.exe") == r"d:\games\demo\game.exe"
    assert normalize_win_path(r"\\?\UNC\server\share\Game.exe") == r"\\server\share\game.exe"
    with patch.dict("os.environ", {"TEST_GAME_ROOT": r"D:\EnvGames"}):
        assert normalize_win_path(r"%TEST_GAME_ROOT%\Star\Star.exe") == r"d:\envgames\star\star.exe"

    # 2. 含逗号的目录名与非 .exe 图标路径解析
    assert _extract_dir_from_icon_or_path(r'"D:\Games\Me, Myself\Game.exe",0') == (
        r"D:\Games\Me, Myself",
        r"D:\Games\Me, Myself\Game.exe",
    )
    assert _extract_dir_from_icon_or_path(r"D:\Games\Demo\app.ico,0") == (r"D:\Games\Demo", "")

    # 3. Battle.net product.db protobuf 变长字段紧邻 ASCII wire tag (0x32='2') 时不截断不粘连
    p1 = b"D:\\Blizzard\\GameA"
    p2 = b"D:\\Battle.net\\Agent"
    pb_bytes = b"\x08\x01\x0a" + bytes([len(p1)]) + p1 + b"\x32\x04enUS\x12" + bytes([len(p2)]) + p2
    assert parse_battlenet_product_db(pb_bytes) == [r"D:\Blizzard\GameA"]

    # 4. 非前台多窗口游戏应优先绑定面积最大的主渲染 HWND
    small_win = _win(
        hwnd=0x3001,
        pid=8401,
        process_name="MultiWin.exe",
        class_name="UnityWndClass",
        window_rect=(0, 0, 400, 300),
        is_foreground=False,
    )
    large_win = _win(
        hwnd=0x3002,
        pid=8401,
        process_name="MultiWin.exe",
        class_name="UnityWndClass",
        window_rect=(0, 0, 1920, 1080),
        is_foreground=False,
    )
    snap = SystemGameSnapshot(processes=((8401, "MultiWin.exe"),), windows=(small_win, large_win))
    detected = detect_running_games(snap, self_pid=999999)
    assert 8401 in detected and detected[8401].hwnd == 0x3002
