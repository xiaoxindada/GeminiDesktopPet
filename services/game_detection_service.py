"""Windows 零注入游戏启动检测服务：按进程启停生命周期监测游戏，避免切屏反复抖动。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
import sys
import threading
import time
from typing import Callable, Iterable, Optional

from PySide6.QtCore import QObject, Qt, Signal

from services.app_logger import AppLogger


# SHQueryUserNotificationState 返回值常量
QUNS_NOT_PRESENT = 1
QUNS_BUSY = 2
QUNS_RUNNING_D3D_FULL_SCREEN = 3
QUNS_PRESENTATION_MODE = 4
QUNS_ACCEPTS_NOTIFICATIONS = 5
QUNS_QUIET_TIME = 6
QUNS_APP = 7

# Win32 窗口样式、快照与进程查询常量
_GWL_STYLE = -16
_GWL_EXSTYLE = -20
_GW_OWNER = 4
_WS_CAPTION = 0x00C00000
_WS_EX_TOOLWINDOW = 0x00000080
_MONITOR_DEFAULTTONEAREST = 2
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_VM_READ = 0x0010
_LIST_MODULES_ALL = 0x03
_ERROR_ACCESS_DENIED = 5
_STILL_ACTIVE = 259

# 最小游戏视口尺寸门槛，避免启动器小弹窗、悬浮工具栏或托盘通知误触发
_MIN_GAME_WINDOW_WIDTH = 320
_MIN_GAME_WINDOW_HEIGHT = 240
_MIN_LIBRARY_WINDOW_WIDTH = 640
_MIN_LIBRARY_WINDOW_HEIGHT = 480
_MIN_FULLSCREEN_3D_WORKING_SET_MB = 120.0
_DEEP_CACHE_TTL_S = 10.0
_DEFAULT_POLL_INTERVAL_MS = 750


# 桌面、系统与常见非游戏应用黑名单（优先排除，避免误把浏览器/IDE/播放器/启动器当成游戏）
_NON_GAME_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        # 系统与外壳
        "explorer.exe",
        "dwm.exe",
        "taskmgr.exe",
        "perfmon.exe",
        "mmc.exe",
        "regedit.exe",
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "windowsterminal.exe",
        "conhost.exe",
        "openconsole.exe",
        "searchhost.exe",
        "searchapp.exe",
        "startmenuexperiencehost.exe",
        "shellexperiencehost.exe",
        "lockapp.exe",
        "systemsettings.exe",
        "applicationframehost.exe",
        "snippingtool.exe",
        "screenclippinghost.exe",
        "msiexec.exe",
        "textinputhost.exe",
        "widgets.exe",
        # 浏览器
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "opera.exe",
        "brave.exe",
        "vivaldi.exe",
        "arc.exe",
        "360se.exe",
        "360chrome.exe",
        "360chromex.exe",
        "qqbrowser.exe",
        "baidubrowser.exe",
        "sogouexplorer.exe",
        "quark.exe",
        "ucbrowser.exe",
        "liebao.exe",
        "centbrowser.exe",
        "waterfox.exe",
        "librewolf.exe",
        "zen.exe",
        # IDE / 编辑器 / AI 桌面端
        "code.exe",
        "code - insiders.exe",
        "cursor.exe",
        "antigravity.exe",
        "windsurf.exe",
        "trae.exe",
        "devenv.exe",
        "idea64.exe",
        "pycharm64.exe",
        "webstorm64.exe",
        "clion64.exe",
        "rider64.exe",
        "goland64.exe",
        "datagrip64.exe",
        "androidstudio64.exe",
        "studio64.exe",
        "sublime_text.exe",
        "notepad.exe",
        "notepad++.exe",
        "zed.exe",
        "obsidian.exe",
        "typora.exe",
        "notion.exe",
        "gemini.exe",
        # 影音 / 直播 / 创作软件
        "vlc.exe",
        "mpv.exe",
        "potplayermini64.exe",
        "potplayermini.exe",
        "potplayer64.exe",
        "potplayer.exe",
        "mpc-hc64.exe",
        "mpc-hc.exe",
        "mpc-be64.exe",
        "iina.exe",
        "kodi.exe",
        "wmplayer.exe",
        "microsoft.media.player.exe",
        "video.ui.exe",
        "photos.exe",
        "photosapp.exe",
        "bilibili.exe",
        "iqiyi.exe",
        "qqlive.exe",
        "youkudesktop.exe",
        "douyin.exe",
        "cloudmusic.exe",
        "qqmusic.exe",
        "spotify.exe",
        "foobar2000.exe",
        "obs64.exe",
        "obs32.exe",
        "streamlabs obs.exe",
        "bandicam.exe",
        "capcut.exe",
        "jianyingpro.exe",
        "adobe premiere pro.exe",
        "afterfx.exe",
        "photoshop.exe",
        "illustrator.exe",
        "blender.exe",
        "maya.exe",
        "3dsmax.exe",
        "cinema 4d.exe",
        "resolve.exe",
        "figma.exe",
        "aseprite.exe",
        # 办公与文档
        "winword.exe",
        "excel.exe",
        "powerpnt.exe",
        "onenote.exe",
        "outlook.exe",
        "olk.exe",
        "wps.exe",
        "wpp.exe",
        "et.exe",
        "wpspdf.exe",
        "acrobat.exe",
        "acrord32.exe",
        "foxitpdfreader.exe",
        "sumatrapdf.exe",
        # 通讯与会议
        "wechat.exe",
        "weixin.exe",
        "qq.exe",
        "tim.exe",
        "feishu.exe",
        "lark.exe",
        "dingtalk.exe",
        "discord.exe",
        "telegram.exe",
        "slack.exe",
        "teams.exe",
        "ms-teams.exe",
        "zoom.exe",
        "wemeetapp.exe",
        "yy.exe",
        "kook.exe",
        "kaiheila.exe",
        "ts3client_win64.exe",
        # 远控与虚拟机
        "mstsc.exe",
        "sunloginclient.exe",
        "todesk.exe",
        "anydesk.exe",
        "teamviewer.exe",
        "rustdesk.exe",
        "parsec.exe",
        "moonlight.exe",
        "vmware.exe",
        "virtualboxvm.exe",
        # 游戏平台启动器、悬浮监控与常见桌面工具（非游戏本体）
        "steam.exe",
        "steamwebhelper.exe",
        "epicgameslauncher.exe",
        "epicwebhelper.exe",
        "riotclientux.exe",
        "riotclientservices.exe",
        "riotclientuxrender.exe",
        "wegame.exe",
        "tgp_daemon.exe",
        "battle.net.exe",
        "upc.exe",
        "ubisoftconnect.exe",
        "eadesktop.exe",
        "origin.exe",
        "galaxyclient.exe",
        "xboxpcapp.exe",
        "hyp.exe",
        "launcher.exe",
        "gamepp.exe",
        "gamepplite.exe",
        "nvidia overlay.exe",
        "nvcontainer.exe",
        "msiafterburner.exe",
        "rtss.exe",
        "playnite.desktopapp.exe",
        "playnite.fullscreenapp.exe",
        "wallpaper32.exe",
        "wallpaper64.exe",
        "ui32.exe",
        "losslessscaling.exe",
        "soundpad.exe",
        "vroidstudio.exe",
        "vtubestudio.exe",
        "live2dviewerex.exe",
        "desktopmate.exe",
        "hmcl.exe",
        "pcl2.exe",
    }
)

# 启动器/崩溃上报/安装器特征片段（命中时排除，Unreal Shipping 主程序除外）
_NON_GAME_PROCESS_SUBSTRINGS: tuple[str, ...] = (
    "crashhandler",
    "crashreporter",
    "crashpad",
    "webhelper",
    "cefsubprocess",
    "uninstall",
    "unins000",
    "updater",
    "redist",
    "prereq",
)

# 桌面外壳与常见非游戏框架类名
_SHELL_WINDOW_CLASSES: frozenset[str] = frozenset(
    {
        "progman",
        "workerw",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "notifyiconoverflowwindow",
        "cabinetwclass",
        "consolewindowclass",
        "cascadia_hosting_window_class",
        "pptframeclass",
        "screenclass",
    }
)

# 游戏引擎原生窗口类名（无需 OpenProcess，抗反作弊且兼容窗口化/无边框/独占全屏）
_GAME_ENGINE_WINDOW_CLASSES: frozenset[str] = frozenset(
    {
        "unrealwindow",
        "launchunrealuwindowsclient",
        "unitywndclass",
        "sdl_app",
        "valve001",
        "glfw30",
        "lwjgl",
        "riotwindowclass",
        "grcwindow",
        "gxwindowclass",
        "gxwindowclassd3d",
        "tankwindowclass",
        "d3 main window class",
        "cryengine",
        "frostbite",
        "redengine",
        "godot_engine",
        "direct3dwindowclass",
        "renpy",
        "cocos2d",
    }
)

# 高频热门游戏可执行文件名白名单（游戏进程刚拉起即可秒级命中，无需等渲染窗口就绪）
_KNOWN_GAME_EXECUTABLES: frozenset[str] = frozenset(
    {
        "yuanshen.exe",
        "genshinimpact.exe",
        "starrail.exe",
        "zenlesszonezero.exe",
        "wuthering waves.exe",
        "endfield.exe",
        "bh3.exe",
        "honkai3rd.exe",
        "league of legends.exe",
        "cs2.exe",
        "csgo.exe",
        "dota2.exe",
        "tslgame.exe",
        "r5apex.exe",
        "r5apex_dx12.exe",
        "overwatch.exe",
        "narakabladepoint.exe",
        "naraka.exe",
        "cyberpunk2077.exe",
        "eldenring.exe",
        "gta5.exe",
        "gta5_enhanced.exe",
        "rdr2.exe",
        "destiny2.exe",
        "cod.exe",
        "rainbowsix.exe",
        "rainbowsix_vulkan.exe",
        "minecraft.windows.exe",
        "df_client.exe",
        "crossfire.exe",
        "dnf.exe",
        "dnf_win10.exe",
        "wow.exe",
        "wowclassic.exe",
        "diablo iv.exe",
        "hearthstone.exe",
        "monsterhunterwilds.exe",
        "monsterhunterworld.exe",
        "mhworld.exe",
        "mhrise.exe",
        "helldivers2.exe",
        "bg3.exe",
        "bg3_dx11.exe",
        "witcher3.exe",
        "forzahorizon5.exe",
        "robloxplayerbeta.exe",
        "osu!.exe",
        "deadlock.exe",
        "escapefromtarkov.exe",
        "rustclient.exe",
        "valorant.exe",
        "nikke.exe",
        "bluearchive.exe",
        "terraria.exe",
        "stardew valley.exe",
        "hollow_knight.exe",
        "sekiro.exe",
        "darksoulsiii.exe",
        "armoredcore6.exe",
        "warframe.x64.exe",
        "pathofexile.exe",
        "pathofexile_x64.exe",
        "pathofexile_x64steam.exe",
        "ffxiv_dx11.exe",
        "lostark.exe",
        "blackdesert64.exe",
        "among us.exe",
        "phasmophobia.exe",
        "lethal company.exe",
        "balatro.exe",
        "hades.exe",
        "hades2.exe",
        "slaythespire.exe",
        "factorio.exe",
        "rimworldwin64.exe",
        "stellaris.exe",
        "hoi4.exe",
        "civilizationvi.exe",
        "aces.exe",
        "worldoftanks.exe",
        "worldofwarships.exe",
        "wows64.exe",
    }
)

_UNREAL_SHIPPING_SUFFIXES: tuple[str, ...] = (
    "-win64-shipping.exe",
    "-win32-shipping.exe",
    "-wingdk-shipping.exe",
)

# 常见 PC 游戏平台安装目录片段（结合可见主窗口尺寸与黑名单过滤识别库内游戏）
_GAME_LIBRARY_PATH_MARKERS: tuple[str, ...] = (
    "\\steamapps\\common\\",
    "\\epic games\\",
    "\\riot games\\",
    "\\wegameapps\\",
    "\\raildownload\\",
    "\\ubisoft game launcher\\games\\",
    "\\ea games\\",
    "\\origin games\\",
    "\\gog galaxy\\games\\",
    "\\xboxgames\\",
    "\\mihoyo\\",
    "\\hoyoverse\\",
    "\\kuro games\\",
)

# 强游戏特征 DLL（普通桌面软件极少加载）
_STRONG_GAME_MODULES: frozenset[str] = frozenset(
    {
        "unityplayer.dll",
        "gameassembly.dll",
        "steam_api.dll",
        "steam_api64.dll",
        "eossdk-win64-shipping.dll",
        "eossdk-win32-shipping.dll",
        "galaxy64.dll",
        "uplay_r1_loader64.dll",
        "upc_r2_loader64.dll",
        "nvngx_dlss.dll",
        "nvngx_dlssg.dll",
        "amd_ags_x64.dll",
        "libxess.dll",
        "sl.interposer.dll",
        "fmod.dll",
        "fmod64.dll",
        "fmodstudio.dll",
        "fmodstudio64.dll",
        "bink2w64.dll",
        "binkw32.dll",
        "bink2w32.dll",
        "dstorage.dll",
        "d3d12.dll",
        "d3d12core.dll",
        "vulkan-1.dll",
        "crysystem.dll",
        "gameinput.dll",
    }
)

_STRONG_GAME_MODULE_PREFIXES: tuple[str, ...] = (
    "oo2core_",
    "physx",
    "easyanticheat",
    "beclient",
    "ace-base",
)

# 通用 3D 图形运行时 DLL（需配合全屏窗口与内存门槛判定）
_GRAPHICS_3D_MODULES: frozenset[str] = frozenset(
    {
        "d3d9.dll",
        "d3d10.dll",
        "d3d10_1.dll",
        "d3d11.dll",
        "d3d12.dll",
        "d3d12core.dll",
        "dxgi.dll",
        "vulkan-1.dll",
        "opengl32.dll",
    }
)


@dataclass(frozen=True)
class WindowCandidate:
    """可见顶层窗口与所属进程的只读采样快照。"""

    hwnd: int
    pid: int
    process_name: str = ""
    exe_path: str = ""
    class_name: str = ""
    window_title: str = ""
    window_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    monitor_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    style: int = 0
    ex_style: int = 0
    is_visible: bool = True
    is_iconic: bool = False
    is_foreground: bool = False
    notification_state: int = QUNS_ACCEPTS_NOTIFICATIONS
    working_set_mb: Optional[float] = None
    loaded_modules: Optional[frozenset[str]] = None
    access_denied: bool = False


@dataclass(frozen=True)
class SystemGameSnapshot:
    """单次系统进程列表与可见顶层窗口的综合只读快照。"""

    processes: tuple[tuple[int, str], ...] = ()
    windows: tuple[WindowCandidate, ...] = ()
    notification_state: int = QUNS_ACCEPTS_NOTIFICATIONS


@dataclass(frozen=True)
class GameDetectionResult:
    """单个窗口或进程的游戏判定结果。"""

    is_game: bool
    hwnd: int = 0
    pid: int = 0
    process_name: str = ""
    reason: str = ""


def _rect_size(rect: tuple[int, int, int, int]) -> tuple[int, int]:
    return max(0, int(rect[2]) - int(rect[0])), max(0, int(rect[3]) - int(rect[1]))


def is_window_covering_monitor(
    window_rect: tuple[int, int, int, int],
    monitor_rect: tuple[int, int, int, int],
    *,
    tolerance_px: int = 4,
) -> bool:
    """判断窗口矩形是否完整覆盖所在显示器（兼容独占全屏与无边框全屏）。"""
    mon_w, mon_h = _rect_size(monitor_rect)
    if mon_w <= 0 or mon_h <= 0:
        return False
    win_l, win_t, win_r, win_b = window_rect
    mon_l, mon_t, mon_r, mon_b = monitor_rect
    return (
        win_l <= mon_l + tolerance_px
        and win_t <= mon_t + tolerance_px
        and win_r >= mon_r - tolerance_px
        and win_b >= mon_b - tolerance_px
    )


def _is_blacklisted_process(process_name_low: str, exe_path_low: str) -> bool:
    if not process_name_low:
        return False
    if process_name_low in _NON_GAME_PROCESS_NAMES:
        return True
    if process_name_low.endswith(_UNREAL_SHIPPING_SUFFIXES):
        return False
    if any(token in process_name_low for token in _NON_GAME_PROCESS_SUBSTRINGS):
        return True
    if exe_path_low and "\\windows\\" in exe_path_low:
        return True
    if process_name_low in {"setup.exe", "install.exe"}:
        return True
    return False


def _has_strong_game_module(modules: frozenset[str]) -> bool:
    if modules & _STRONG_GAME_MODULES:
        return True
    return any(mod.startswith(_STRONG_GAME_MODULE_PREFIXES) for mod in modules)


def classify_window_candidate(
    snapshot: WindowCandidate,
    *,
    self_pid: int = 0,
    deep_inspector: Optional[
        Callable[[int, str], tuple[Optional[float], Optional[frozenset[str]], bool]]
    ] = None,
) -> GameDetectionResult:
    """基于多层只读信号判定单个可见顶层窗口是否属于游戏进程。"""
    if (
        not snapshot.hwnd
        or snapshot.pid <= 4
        or (self_pid and snapshot.pid == self_pid)
        or not snapshot.is_visible
        or snapshot.is_iconic
    ):
        return GameDetectionResult(False)

    if snapshot.ex_style & _WS_EX_TOOLWINDOW:
        return GameDetectionResult(False)

    win_w, win_h = _rect_size(snapshot.window_rect)
    if win_w < _MIN_GAME_WINDOW_WIDTH or win_h < _MIN_GAME_WINDOW_HEIGHT:
        return GameDetectionResult(False)

    class_low = (snapshot.class_name or "").strip().lower()
    if class_low in _SHELL_WINDOW_CLASSES:
        return GameDetectionResult(False)

    proc_name = (snapshot.process_name or "").strip()
    proc_low = proc_name.lower()
    exe_low = (snapshot.exe_path or "").replace("/", "\\").strip().lower()
    if not proc_low and exe_low:
        proc_name = os.path.basename(snapshot.exe_path)
        proc_low = proc_name.lower()

    if _is_blacklisted_process(proc_low, exe_low):
        return GameDetectionResult(False)

    # 1. Windows 官方 D3D 独占全屏通知状态（仅针对当前前台窗口，抗提权与反作弊）
    if snapshot.is_foreground and snapshot.notification_state == QUNS_RUNNING_D3D_FULL_SCREEN:
        return GameDetectionResult(
            True, snapshot.hwnd, snapshot.pid, proc_name, "d3d_exclusive_fullscreen"
        )

    # 2. 游戏引擎专属窗口类名（支持非前台/窗口化游戏）
    if class_low in _GAME_ENGINE_WINDOW_CLASSES:
        return GameDetectionResult(True, snapshot.hwnd, snapshot.pid, proc_name, "game_engine_class")

    # 3. Unreal Shipping 规范命名与高频热门游戏白名单
    if proc_low.endswith(_UNREAL_SHIPPING_SUFFIXES):
        return GameDetectionResult(
            True, snapshot.hwnd, snapshot.pid, proc_name, "unreal_shipping_exe"
        )
    if proc_low in _KNOWN_GAME_EXECUTABLES:
        return GameDetectionResult(True, snapshot.hwnd, snapshot.pid, proc_name, "known_game_exe")

    # 4. 常见游戏库目录（要求达到主视口尺寸，过滤游戏目录内的小型配置弹窗）
    is_fullscreen = is_window_covering_monitor(snapshot.window_rect, snapshot.monitor_rect)
    is_large_window = (
        is_fullscreen
        or (win_w >= _MIN_LIBRARY_WINDOW_WIDTH and win_h >= _MIN_LIBRARY_WINDOW_HEIGHT)
    )
    if is_large_window and exe_low and any(m in exe_low for m in _GAME_LIBRARY_PATH_MARKERS):
        return GameDetectionResult(True, snapshot.hwnd, snapshot.pid, proc_name, "game_library_path")

    # 5. 惰性深度探测：仅对非黑名单的大尺寸/全屏窗口按需扫描已加载 DLL 与工作集内存
    if not is_large_window:
        return GameDetectionResult(False)

    ws_mb = snapshot.working_set_mb
    modules = snapshot.loaded_modules
    access_denied = snapshot.access_denied
    if deep_inspector is not None and modules is None and not access_denied:
        ws_mb, modules, access_denied = deep_inspector(snapshot.pid, exe_low)

    if modules:
        if _has_strong_game_module(modules):
            return GameDetectionResult(True, snapshot.hwnd, snapshot.pid, proc_name, "game_modules")

        is_chromium_window = class_low.startswith("chrome_widgetwin_")
        if (
            snapshot.is_foreground
            and is_fullscreen
            and not is_chromium_window
            and bool(modules & _GRAPHICS_3D_MODULES)
            and (ws_mb is None or ws_mb >= _MIN_FULLSCREEN_3D_WORKING_SET_MB)
        ):
            return GameDetectionResult(
                True, snapshot.hwnd, snapshot.pid, proc_name, "fullscreen_3d_app"
            )

    # 受反作弊/管理员提权保护无法读模块时，对前台无标题栏的无边框全屏窗口做兜底识别
    has_caption = (snapshot.style & _WS_CAPTION) == _WS_CAPTION
    is_chromium_window = class_low.startswith("chrome_widgetwin_")
    if (
        snapshot.is_foreground
        and access_denied
        and is_fullscreen
        and not has_caption
        and not is_chromium_window
    ):
        return GameDetectionResult(
            True, snapshot.hwnd, snapshot.pid, proc_name, "protected_borderless_fullscreen"
        )

    return GameDetectionResult(False)


def detect_running_games(
    snapshot: SystemGameSnapshot,
    *,
    self_pid: int = 0,
    deep_inspector: Optional[
        Callable[[int, str], tuple[Optional[float], Optional[frozenset[str]], bool]]
    ] = None,
) -> dict[int, GameDetectionResult]:
    """综合进程快照与可见顶层窗口，找出当前正在运行的所有游戏进程（按 PID 索引）。"""
    matches: dict[int, GameDetectionResult] = {}

    # 建立 PID -> 代表窗口映射（优先前台窗口，其次面积最大的可见窗口）
    best_win_by_pid: dict[int, WindowCandidate] = {}
    for win in snapshot.windows:
        if win.pid <= 4 or (self_pid and win.pid == self_pid):
            continue
        prev = best_win_by_pid.get(win.pid)
        if prev is None:
            best_win_by_pid[win.pid] = win
            continue
        if win.is_foreground and not prev.is_foreground:
            best_win_by_pid[win.pid] = win
            continue
        if not prev.is_foreground:
            pw, ph = _rect_size(prev.window_rect)
            ww, wh = _rect_size(win.window_rect)
            if ww * wh > pw * ph:
                best_win_by_pid[win.pid] = win

    # 第一层：按进程名直接捕获刚拉起的游戏主程序（无需等待游戏创建渲染窗口）
    for pid, raw_name in snapshot.processes:
        if pid <= 4 or (self_pid and pid == self_pid) or pid in matches:
            continue
        proc_name = (raw_name or "").strip()
        proc_low = proc_name.lower()
        if not proc_low or _is_blacklisted_process(proc_low, ""):
            continue
        win = best_win_by_pid.get(pid)
        hwnd = win.hwnd if win is not None else 0
        if proc_low.endswith(_UNREAL_SHIPPING_SUFFIXES):
            matches[pid] = GameDetectionResult(True, hwnd, pid, proc_name, "unreal_shipping_exe")
        elif proc_low in _KNOWN_GAME_EXECUTABLES:
            matches[pid] = GameDetectionResult(True, hwnd, pid, proc_name, "known_game_exe")

    # 第二层：扫描所有可见顶层窗口，识别引擎类名、游戏库目录、特征 DLL 及全屏 3D 游戏
    for win in snapshot.windows:
        if win.pid <= 4 or (self_pid and win.pid == self_pid):
            continue
        existing = matches.get(win.pid)
        if existing is not None:
            if not existing.hwnd and win.hwnd:
                matches[win.pid] = GameDetectionResult(
                    True, win.hwnd, existing.pid, existing.process_name, existing.reason
                )
            continue
        res = classify_window_candidate(win, self_pid=self_pid, deep_inspector=deep_inspector)
        if res.is_game:
            matches[win.pid] = res

    return matches


class GameModeStateMachine:
    """按游戏进程启停生命周期维护游戏模式状态：启动即锁定，进程全部退出后恢复置顶。"""

    def __init__(self) -> None:
        self.active: bool = False
        self.tracked_games: dict[int, GameDetectionResult] = {}
        self.game_hwnd: int = 0
        self.game_pid: int = 0
        self.game_process: str = ""
        self.game_reason: str = ""

    def reset(self) -> tuple[bool, bool, bool, str, int]:
        """复位状态；返回 (changed, entered, is_active, process_name, game_hwnd)。"""
        was_active = self.active
        self.active = False
        self.tracked_games.clear()
        self.game_hwnd = 0
        self.game_pid = 0
        self.game_process = ""
        self.game_reason = ""
        return (was_active, False, False, "", 0)

    def _select_primary(self, preferred_pid: int = 0) -> Optional[GameDetectionResult]:
        if not self.tracked_games:
            return None
        if preferred_pid and preferred_pid in self.tracked_games:
            return self.tracked_games[preferred_pid]
        with_hwnd = [g for g in self.tracked_games.values() if g.hwnd]
        if with_hwnd:
            return with_hwnd[0]
        return next(iter(self.tracked_games.values()))

    def update(
        self,
        detected_games: dict[int, GameDetectionResult],
        alive_pids: Iterable[int],
        *,
        foreground_pid: int = 0,
    ) -> tuple[bool, bool, bool, str, int]:
        """推进一次进程生命周期采样。

        返回值：(changed, entered, is_active, process_name, game_hwnd)
        - entered=True 仅在从「无游戏」跳变到「检测到游戏启动」时为 True，供上层弹出一次提示气泡。
        - 已锁定的游戏只要其 PID 仍在 alive_pids 中，即使用户切屏回桌面或最小化也保持游戏模式。
        """
        alive_set = set(alive_pids)
        was_active = self.active
        prev_hwnd = self.game_hwnd
        prev_pid = self.game_pid

        # 1. 移除已彻底退出的游戏进程；仍存活的继续锁定（若刚创建主窗口则同步刷新 hwnd）
        next_tracked: dict[int, GameDetectionResult] = {}
        for pid, prev in self.tracked_games.items():
            if pid not in alive_set and pid not in detected_games:
                continue
            refreshed = detected_games.get(pid)
            if refreshed is not None:
                next_tracked[pid] = GameDetectionResult(
                    True,
                    refreshed.hwnd or prev.hwnd,
                    pid,
                    refreshed.process_name or prev.process_name,
                    prev.reason or refreshed.reason,
                )
            else:
                next_tracked[pid] = prev

        # 2. 纳入本轮新发现的游戏进程
        for pid, match in detected_games.items():
            if pid not in next_tracked and match.is_game:
                next_tracked[pid] = match

        self.tracked_games = next_tracked
        if not self.tracked_games:
            if was_active:
                return self.reset()
            return (False, False, False, "", 0)

        primary = self._select_primary(preferred_pid=foreground_pid)
        assert primary is not None
        self.active = True
        self.game_pid = primary.pid
        self.game_hwnd = primary.hwnd
        self.game_process = primary.process_name
        self.game_reason = primary.reason

        entered = not was_active
        changed = entered or (self.game_hwnd != prev_hwnd) or (self.game_pid != prev_pid)
        return (changed, entered, True, self.game_process, self.game_hwnd)


# ==================== Win32 只读采样实现 ====================

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    try:
        _dwmapi: Optional[ctypes.WinDLL] = ctypes.WinDLL("dwmapi", use_last_error=True)
    except OSError:
        _dwmapi = None

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.MonitorFromWindow.restype = wintypes.HMONITOR
    _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.EnumChildWindows.argtypes = [wintypes.HWND, _WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumChildWindows.restype = wintypes.BOOL

    if _dwmapi is not None:
        _dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    _shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(ctypes.c_int)]
    _shell32.SHQueryUserNotificationState.restype = ctypes.c_long

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    _kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    _kernel32.K32EnumProcessModulesEx.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.HMODULE),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.DWORD,
    ]
    _kernel32.K32EnumProcessModulesEx.restype = wintypes.BOOL
    _kernel32.K32GetModuleBaseNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.HMODULE,
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    _kernel32.K32GetModuleBaseNameW.restype = wintypes.DWORD


def _snapshot_running_processes() -> tuple[tuple[int, str], ...]:
    """一次性通过 Win32 Toolhelp 快照枚举全部运行中进程的 (pid, exe_name)。"""
    if sys.platform != "win32":
        return ()
    snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE_VALUE:
        return ()
    entries: list[tuple[int, str]] = []
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if _kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                entries.append((int(pe.th32ProcessID), pe.szExeFile))
                if not _kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        _kernel32.CloseHandle(snap)
    return tuple(entries)


def _query_process_image_path(pid: int) -> tuple[str, bool]:
    """查询进程完整镜像路径；返回 (exe_path, access_denied)。"""
    if sys.platform != "win32" or pid <= 4:
        return ("", False)
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ("", ctypes.get_last_error() == _ERROR_ACCESS_DENIED)
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return (buf.value, False)
        return ("", False)
    finally:
        _kernel32.CloseHandle(handle)


def _query_process_working_set_mb(pid: int) -> tuple[Optional[float], bool]:
    """查询进程当前工作集内存（MB）；返回 (working_set_mb, access_denied)。"""
    if sys.platform != "win32" or pid <= 4:
        return (None, False)
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return (None, ctypes.get_last_error() == _ERROR_ACCESS_DENIED)
    try:
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        if _kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            return (float(pmc.WorkingSetSize) / (1024.0 * 1024.0), False)
        return (None, False)
    finally:
        _kernel32.CloseHandle(handle)


def _query_process_modules(pid: int) -> tuple[Optional[frozenset[str]], bool]:
    """枚举目标进程已加载的模块文件名（小写）；兼容 32/64 位进程。"""
    if sys.platform != "win32" or pid <= 4:
        return (None, False)
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_INFORMATION | _PROCESS_VM_READ, False, pid)
    if not handle:
        return (None, ctypes.get_last_error() == _ERROR_ACCESS_DENIED)
    try:
        capacity = 512
        modules_arr = (wintypes.HMODULE * capacity)()
        needed = wintypes.DWORD(0)
        ok = _kernel32.K32EnumProcessModulesEx(
            handle,
            modules_arr,
            ctypes.sizeof(modules_arr),
            ctypes.byref(needed),
            _LIST_MODULES_ALL,
        )
        if not ok:
            return (None, ctypes.get_last_error() == _ERROR_ACCESS_DENIED)
        mod_size = ctypes.sizeof(wintypes.HMODULE)
        count = int(needed.value // mod_size)
        if count > capacity:
            modules_arr = (wintypes.HMODULE * count)()
            ok = _kernel32.K32EnumProcessModulesEx(
                handle,
                modules_arr,
                ctypes.sizeof(modules_arr),
                ctypes.byref(needed),
                _LIST_MODULES_ALL,
            )
            if not ok:
                return (None, False)
            count = min(count, int(needed.value // mod_size))
        name_buf = ctypes.create_unicode_buffer(260)
        names: set[str] = set()
        for i in range(count):
            if _kernel32.K32GetModuleBaseNameW(handle, modules_arr[i], name_buf, len(name_buf)):
                names.add(name_buf.value.lower())
        return (frozenset(names), False)
    finally:
        _kernel32.CloseHandle(handle)


def is_process_alive(pid: int) -> bool:
    """检查指定 PID 是否仍存活（遇到反作弊拒绝访问按仍存活处理）。"""
    if sys.platform != "win32" or pid <= 4:
        return False
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD(0)
        if _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return int(code.value) == _STILL_ACTIVE
        return False
    finally:
        _kernel32.CloseHandle(handle)


def _resolve_uwp_child_pid(frame_hwnd: int, host_pid: int) -> int:
    """解析 UWP/Xbox 游戏在 ApplicationFrameHost 内的真实子进程 PID。"""
    if sys.platform != "win32" or not frame_hwnd:
        return host_pid
    found_pid = 0

    def _cb(child_hwnd: int, _lparam: int) -> bool:
        nonlocal found_pid
        cpid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(child_hwnd, ctypes.byref(cpid))
        if cpid.value and int(cpid.value) != host_pid:
            found_pid = int(cpid.value)
            return False
        return True

    try:
        _user32.EnumChildWindows(frame_hwnd, _WNDENUMPROC(_cb), 0)
    except Exception:
        pass
    return found_pid or host_pid


def _get_window_bounds(hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    if _dwmapi is not None:
        hr = _dwmapi.DwmGetWindowAttribute(
            hwnd,
            _DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0:
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    if _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    return (0, 0, 0, 0)


def _get_monitor_bounds(hwnd: int) -> tuple[int, int, int, int]:
    hmon = _user32.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST)
    if not hmon:
        return (0, 0, 0, 0)
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(mi)
    if _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        r = mi.rcMonitor
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    return (0, 0, 0, 0)


def _query_user_notification_state() -> int:
    state = ctypes.c_int(QUNS_ACCEPTS_NOTIFICATIONS)
    try:
        if _shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0:
            return int(state.value)
    except Exception:
        pass
    return QUNS_ACCEPTS_NOTIFICATIONS


def sample_system_game_snapshot(*, self_pid: int = 0) -> SystemGameSnapshot:
    """单次采集运行中进程快照与全部可见顶层主窗口，供游戏启停检测使用。"""
    if sys.platform != "win32":
        return SystemGameSnapshot()

    processes = _snapshot_running_processes()
    proc_name_by_pid = {pid: name for pid, name in processes}
    fg_hwnd = int(_user32.GetForegroundWindow() or 0)
    notif_state = _query_user_notification_state()

    windows: list[WindowCandidate] = []
    path_cache: dict[int, tuple[str, bool]] = {}

    def _get_path(pid: int) -> tuple[str, bool]:
        cached = path_cache.get(pid)
        if cached is not None:
            return cached
        val = _query_process_image_path(pid)
        path_cache[pid] = val
        return val

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        try:
            if not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd):
                return True
            if _user32.GetWindow(hwnd, _GW_OWNER) != 0:
                return True
            ex_style = int(_user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE))
            if ex_style & _WS_EX_TOOLWINDOW:
                return True

            pid_val = wintypes.DWORD(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
            pid = int(pid_val.value)
            if pid <= 4 or (self_pid and pid == self_pid):
                return True

            proc_name = proc_name_by_pid.get(pid, "")
            # 快速跳过纯外壳进程，减少不必要的路径与矩形查询
            if proc_name and proc_name.lower() in _NON_GAME_PROCESS_NAMES and proc_name.lower() != "applicationframehost.exe":
                return True

            win_rect = _get_window_bounds(hwnd)
            win_w, win_h = _rect_size(win_rect)
            if win_w < _MIN_GAME_WINDOW_WIDTH or win_h < _MIN_GAME_WINDOW_HEIGHT:
                return True

            cls_buf = ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(hwnd, cls_buf, len(cls_buf))
            class_name = cls_buf.value
            if class_name.lower() in _SHELL_WINDOW_CLASSES:
                return True

            exe_path, access_denied = _get_path(pid)
            if not proc_name and exe_path:
                proc_name = os.path.basename(exe_path)

            # UWP / Microsoft Store / Xbox 游戏由 ApplicationFrameHost 托管，需穿透到真实子进程
            if proc_name.lower() == "applicationframehost.exe":
                real_pid = _resolve_uwp_child_pid(hwnd, pid)
                if real_pid != pid:
                    pid = real_pid
                    exe_path, access_denied = _get_path(pid)
                    proc_name = proc_name_by_pid.get(pid) or (os.path.basename(exe_path) if exe_path else "")

            style = int(_user32.GetWindowLongPtrW(hwnd, _GWL_STYLE))
            mon_rect = _get_monitor_bounds(hwnd)
            is_fg = int(hwnd) == fg_hwnd
            windows.append(
                WindowCandidate(
                    hwnd=int(hwnd),
                    pid=pid,
                    process_name=proc_name,
                    exe_path=exe_path,
                    class_name=class_name,
                    window_rect=win_rect,
                    monitor_rect=mon_rect,
                    style=style,
                    ex_style=ex_style,
                    is_visible=True,
                    is_iconic=False,
                    is_foreground=is_fg,
                    notification_state=notif_state if is_fg else QUNS_ACCEPTS_NOTIFICATIONS,
                    access_denied=access_denied,
                )
            )
        except Exception:
            pass
        return True

    try:
        _user32.EnumWindows(_WNDENUMPROC(_enum_cb), 0)
    except Exception:
        pass

    # 确保前台窗口排在最前，优先作为代表窗口
    windows.sort(key=lambda w: (0 if w.is_foreground else 1))
    return SystemGameSnapshot(
        processes=processes,
        windows=tuple(windows),
        notification_state=notif_state,
    )


class _GameSignalBridge(QObject):
    """将后台轮询线程检测到的游戏启停事件安全转发回 Qt 主线程。"""

    # (is_active, entered, process_name, game_hwnd)
    game_state_changed = Signal(bool, bool, str, int)


class GameDetectionService:
    """后台游戏启动与退出监测服务，在游戏运行期间让桌宠退出始终置顶并弹出一次提示。"""

    def __init__(
        self,
        *,
        interval_ms: int = _DEFAULT_POLL_INTERVAL_MS,
        enabled_provider: Optional[Callable[[], bool]] = None,
        sample_fn: Optional[Callable[[], SystemGameSnapshot]] = None,
        deep_inspector: Optional[
            Callable[[int, str], tuple[Optional[float], Optional[frozenset[str]], bool]]
        ] = None,
        self_pid: Optional[int] = None,
    ) -> None:
        self._interval_sec = max(0.15, float(interval_ms) / 1000.0)
        self._enabled_provider = enabled_provider
        self._self_pid = os.getpid() if self_pid is None else int(self_pid)
        self._sample_fn = sample_fn or (lambda: sample_system_game_snapshot(self_pid=self._self_pid))
        self._custom_deep_inspector = deep_inspector

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state = GameModeStateMachine()
        # 按 (pid, exe_path) 短时缓存 DLL/内存扫描结果，避免重复扫描同一桌面进程
        self._deep_cache: dict[
            tuple[int, str], tuple[float, Optional[float], Optional[frozenset[str]], bool]
        ] = {}

        self._bridge = _GameSignalBridge()
        self._bridge.game_state_changed.connect(
            self._dispatch_state_changed, Qt.ConnectionType.QueuedConnection
        )
        # 回调签名：(is_active, entered, process_name, game_hwnd)
        self.on_game_state_changed: Optional[Callable[[bool, bool, str, int], None]] = None

    def _dispatch_state_changed(
        self, is_active: bool, entered: bool, process_name: str, game_hwnd: int
    ) -> None:
        if self.on_game_state_changed is not None:
            self.on_game_state_changed(is_active, entered, process_name, game_hwnd)

    def _is_enabled(self) -> bool:
        if self._enabled_provider is None:
            return True
        try:
            return bool(self._enabled_provider())
        except Exception:
            return True

    def _inspect_process_deep(
        self, pid: int, exe_path_low: str
    ) -> tuple[Optional[float], Optional[frozenset[str]], bool]:
        if self._custom_deep_inspector is not None:
            return self._custom_deep_inspector(pid, exe_path_low)

        now = time.monotonic()
        cache_key = (pid, exe_path_low)
        cached = self._deep_cache.get(cache_key)
        if cached is not None and (now - cached[0]) < _DEEP_CACHE_TTL_S:
            return cached[1], cached[2], cached[3]

        ws_mb, ws_denied = _query_process_working_set_mb(pid)
        modules, mod_denied = _query_process_modules(pid)
        denied = bool(ws_denied or mod_denied)

        if len(self._deep_cache) >= 64:
            self._deep_cache = {
                k: v for k, v in self._deep_cache.items() if (now - v[0]) < _DEEP_CACHE_TTL_S
            }
        self._deep_cache[cache_key] = (now, ws_mb, modules, denied)
        return ws_mb, modules, denied

    def start(self) -> None:
        self._stop_event.clear()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._background_loop,
                name="GeminiDesktopPetGameDetector",
                daemon=True,
            )
            self._thread.start()

    def _background_loop(self) -> None:
        # 桌宠刚启动时立即探测一次，游戏已在运行时立刻触发气泡提示与退出置顶
        if not self._stop_event.is_set():
            try:
                self._poll(emit_via_signal=True)
            except Exception as exc:
                AppLogger.warn("GameDetect", f"Initial game poll failed: {exc}")
        while not self._stop_event.wait(self._interval_sec):
            try:
                self._poll(emit_via_signal=True)
            except Exception as exc:
                AppLogger.warn("GameDetect", f"Background game poll failed: {exc}")

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.35)

    def dispose(self) -> None:
        self.stop()

    def reset_if_disabled(self) -> None:
        """用户关闭游戏检测开关时立即复位状态，确保置顶立刻恢复。"""
        if self._is_enabled():
            return
        with self._lock:
            changed, entered, is_active, proc_name, game_hwnd = self._state.reset()
        if changed:
            self._dispatch_state_changed(is_active, entered, proc_name, game_hwnd)

    def _poll(self, *, emit_via_signal: bool = False) -> None:
        if not self._is_enabled():
            with self._lock:
                changed, entered, is_active, proc_name, game_hwnd = self._state.reset()
            if changed:
                self._emit_change(is_active, entered, proc_name, game_hwnd, emit_via_signal)
            return

        snapshot = self._sample_fn()
        detected = detect_running_games(
            snapshot,
            self_pid=self._self_pid,
            deep_inspector=self._inspect_process_deep,
        )
        alive_pids = {pid for pid, _ in snapshot.processes} | {w.pid for w in snapshot.windows}
        fg_pid = next((w.pid for w in snapshot.windows if w.is_foreground), 0)

        with self._lock:
            changed, entered, is_active, proc_name, game_hwnd = self._state.update(
                detected,
                alive_pids,
                foreground_pid=fg_pid,
            )
            reason = self._state.game_reason

        if changed:
            if entered:
                AppLogger.info(
                    "GameDetect",
                    f"Game launch detected: process={proc_name!r}, reason={reason}, hwnd=0x{game_hwnd:x}",
                )
            elif not is_active:
                AppLogger.info("GameDetect", "All tracked games exited; restoring topmost.")
            self._emit_change(is_active, entered, proc_name, game_hwnd, emit_via_signal)

    def _emit_change(
        self,
        is_active: bool,
        entered: bool,
        process_name: str,
        game_hwnd: int,
        emit_via_signal: bool,
    ) -> None:
        if emit_via_signal:
            if not self._stop_event.is_set():
                self._bridge.game_state_changed.emit(is_active, entered, process_name, game_hwnd)
            return
        self._dispatch_state_changed(is_active, entered, process_name, game_hwnd)
