"""Windows 零注入游戏启动检测服务：多层抗反作弊只读信号与进程生命周期状态机。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
import sys
import threading
import time
from typing import Callable, Iterable, Mapping, Optional

import psutil
from PySide6.QtCore import QObject, Qt, Signal

from services.app_logger import AppLogger
from services.game_detection_sources import (
    GameCatalog,
    GameCatalogCache,
    PdhGpuMonitor,
    ProcessGpuMetrics,
    StaticExeFingerprint,
    StaticFingerprintCache,
    get_system_root_low,
    is_non_game_catalog_path,
    normalize_win_path,
)


# SHQueryUserNotificationState 返回值常量
QUNS_NOT_PRESENT = 1
QUNS_BUSY = 2
QUNS_RUNNING_D3D_FULL_SCREEN = 3
QUNS_PRESENTATION_MODE = 4
QUNS_ACCEPTS_NOTIFICATIONS = 5
QUNS_QUIET_TIME = 6
QUNS_APP = 7

# Win32 窗口样式、DWM 属性、快照与进程查询常量
_GWL_STYLE = -16
_GWL_EXSTYLE = -20
_GW_OWNER = 4
_WS_CAPTION = 0x00C00000
_WS_EX_TOOLWINDOW = 0x00000080
_MONITOR_DEFAULTTONEAREST = 2
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_VM_READ = 0x0010
_LIST_MODULES_ALL = 0x03
_ERROR_ACCESS_DENIED = 5
_ERROR_PARTIAL_COPY = 299
_MAX_ENUM_MODULES = 8192

# 窗口门槛、加权得分阈值与缓存有效期
_MIN_GAME_WINDOW_WIDTH = 320
_MIN_GAME_WINDOW_HEIGHT = 240
_MIN_LIBRARY_WINDOW_WIDTH = 640
_MIN_LIBRARY_WINDOW_HEIGHT = 480
_MIN_FULLSCREEN_3D_WORKING_SET_MB = 120.0
_GAME_SCORE_THRESHOLD = 70
_DEEP_CACHE_ESTABLISHED_TTL_S = 10.0
_DEEP_CACHE_NEGATIVE_TTL_S = 1.5
_NEW_PROCESS_GRACE_S = 8.0
_DEFAULT_POLL_INTERVAL_MS = 750


# 桌面、系统、浏览器、IDE、影音、录屏、浮窗与平台启动器黑名单（优先排除，避免误判）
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
        "gamebar.exe",
        "gamebarftserver.exe",
        "gamebarpresencewriter.exe",
        "winstore.app.exe",
        "calculatorapp.exe",
        "screensketch.exe",
        "phoneexperiencehost.exe",
        "yourphone.exe",
        "rtkuwp.exe",
        "nvidiacontrolpanel.exe",
        # 浏览器与 WebView
        "chrome.exe",
        "msedge.exe",
        "msedgewebview2.exe",
        "cefsharp.browsersubprocess.exe",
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
        # 影音 / 直播 / 截图 / 创作软件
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
        "snipaste.exe",
        "pixpin.exe",
        "sharex.exe",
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
        "krita.exe",
        "kdenlive.exe",
        "unity.exe",
        "unity hub.exe",
        "unrealeditor.exe",
        "ue4editor.exe",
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
        "rail.exe",
        "battle.net.exe",
        "agent.exe",
        "upc.exe",
        "ubisoftconnect.exe",
        "ubisoftgamelauncher.exe",
        "eadesktop.exe",
        "eabackgroundservice.exe",
        "ealink.exe",
        "origin.exe",
        "galaxyclient.exe",
        "goggalaxy.exe",
        "xboxpcapp.exe",
        "hyp.exe",
        "launcher.exe",
        "gamepp.exe",
        "gamepplite.exe",
        "nvidia overlay.exe",
        "nvidia share.exe",
        "nvcontainer.exe",
        "msiafterburner.exe",
        "rtss.exe",
        "playnite.desktopapp.exe",
        "playnite.fullscreenapp.exe",
        "wallpaper32.exe",
        "wallpaper64.exe",
        "ui32.exe",
        "losslessscaling.exe",
        "borderlessgaming.exe",
        "3dmark.exe",
        "pcmark10.exe",
        "soundpad.exe",
        "vroidstudio.exe",
        "vtubestudio.exe",
        "live2dviewerex.exe",
        "desktopmate.exe",
        "hmcl.exe",
        "pcl2.exe",
        "curseforge.exe",
        "modrinth app.exe",
        "youdaodict.exe",
        "mailmaster.exe",
        "uu.exe",
    }
)

# 游戏目录内常见的引导器、反作弊守护、崩溃上报与内置浏览器（即使位于商店游戏目录也必须排除）
_GAME_HELPER_EXECUTABLES: frozenset[str] = frozenset(
    {
        "start_protected_game.exe",
        "zfgamebrowser.exe",
        "crashreportclient.exe",
        "unrealcefsubprocess.exe",
        "unitycrashhandler64.exe",
        "unitycrashhandler32.exe",
        "beservice.exe",
        "beclient.exe",
        "beclient_x64.exe",
        "sguard64.exe",
        "sguardsvc64.exe",
        "ace-tray.exe",
        "ace-guard.exe",
        "vgc.exe",
        "vgtray.exe",
        "setup.exe",
        "install.exe",
        "patcher.exe",
        "updater.exe",
        "dxsetup.exe",
        "leaguecrashhandler64.exe",
        "riotclientcrashhandler.exe",
        "eaclauncher.exe",
        "easyanticheat_eos_setup.exe",
    }
)

# 启动器/崩溃上报/安装器/反作弊服务特征片段（命中时排除，Unreal Shipping 主程序除外）
_NON_GAME_PROCESS_SUBSTRINGS: tuple[str, ...] = (
    "crashhandler",
    "crashreporter",
    "crashreport",
    "crashpad",
    "webhelper",
    "cefsubprocess",
    "uninstall",
    "unins000",
    "updater",
    "redist",
    "prereq",
    "vc_redist",
    "easyanticheat",
    "sguard",
    "beservice",
)

# Microsoft Store / WindowsApps 中非游戏系统或日常应用包前缀
_NON_GAME_WINDOWSAPPS_PREFIXES: tuple[str, ...] = (
    "microsoft.windows",
    "microsoft.ui.",
    "microsoft.vclibs",
    "microsoft.net.",
    "microsoft.desktopappinstaller",
    "microsoft.screensketch",
    "microsoft.paint",
    "microsoft.gamingapp",
    "microsoft.xboxgamingoverlay",
    "microsoft.yourphone",
    "microsoft.bing",
    "microsoft.office",
    "microsoft.outlook",
    "microsoft.todos",
    "microsoft.zune",
    "microsoft.media",
    "microsoft.photos",
    "microsoft.storepurchaseapp",
    "microsoft.sec",
    "microsoft.edge",
    "microsoft.teams",
    "microsoft.powerautomate",
    "microsoft.copilot",
    "realtek",
    "nvidiacorp.",
    "appup.intel",
    "advancedmicrodevices",
    "appleinc.",
    "spotifyab.",
    "bytedance",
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
        "oswindow",
        "tankwindowclass",
        "d3 main window class",
        "cryengine",
        "frostbite",
        "redengine",
        "godot_engine",
        "direct3dwindowclass",
        "renpy",
        "cocos2d",
        "yygamemakeryy",
        "warcraft iii",
        "sf_window",
        "tvpwindowclass",
        "creation",
    }
)

# 高频热门游戏可执行文件名白名单（游戏进程刚拉起即可秒级命中，无需等渲染窗口就绪）
_KNOWN_GAME_EXECUTABLES: frozenset[str] = frozenset(
    {
        # 二次元 / 国产热门 PC 与端游
        "yuanshen.exe",
        "genshinimpact.exe",
        "starrail.exe",
        "zenlesszonezero.exe",
        "wuthering waves.exe",
        "endfield.exe",
        "bh3.exe",
        "honkai3rd.exe",
        "nikke.exe",
        "bluearchive.exe",
        "narakabladepoint.exe",
        "naraka.exe",
        "yysls.exe",
        "jx3clientx64.exe",
        "nsh.exe",
        "dwrg.exe",
        "oncehuman.exe",
        "df_client.exe",
        "crossfire.exe",
        "cfhd.exe",
        "dnf.exe",
        "dnf_win10.exe",
        # 竞技 / FPS / MOBA / 战术射击
        "league of legends.exe",
        "cs2.exe",
        "csgo.exe",
        "dota2.exe",
        "tslgame.exe",
        "r5apex.exe",
        "r5apex_dx12.exe",
        "overwatch.exe",
        "valorant.exe",
        "deadlock.exe",
        "destiny2.exe",
        "cod.exe",
        "rainbowsix.exe",
        "rainbowsix_vulkan.exe",
        "bf2042.exe",
        "bfv.exe",
        "bf1.exe",
        "escapefromtarkov.exe",
        "rustclient.exe",
        "helldivers2.exe",
        "rocketleague.exe",
        "eternalreturn.exe",
        "aces.exe",
        "worldoftanks.exe",
        "worldofwarships.exe",
        "wows64.exe",
        # 暴雪 / MMO / ARPG
        "wow.exe",
        "wowclassic.exe",
        "diablo iv.exe",
        "diablo iii64.exe",
        "d2r.exe",
        "hearthstone.exe",
        "sc2_x64.exe",
        "warcraft iii.exe",
        "pathofexile.exe",
        "pathofexile_x64.exe",
        "pathofexile_x64steam.exe",
        "pathofexilesteam.exe",
        "ffxiv_dx11.exe",
        "lostark.exe",
        "blackdesert64.exe",
        "warframe.x64.exe",
        # 3A 单机 / 开放世界 / 魂系 / 动作 / 体育赛车
        "cyberpunk2077.exe",
        "eldenring.exe",
        "sekiro.exe",
        "darksoulsiii.exe",
        "armoredcore6.exe",
        "gta5.exe",
        "gta5_enhanced.exe",
        "rdr2.exe",
        "witcher3.exe",
        "bg3.exe",
        "bg3_dx11.exe",
        "monsterhunterwilds.exe",
        "monsterhunterworld.exe",
        "mhworld.exe",
        "mhrise.exe",
        "re4.exe",
        "re2.exe",
        "re3.exe",
        "re8.exe",
        "dd2.exe",
        "streetfighter6.exe",
        "skyrimse.exe",
        "fallout4.exe",
        "starfield.exe",
        "kingdomcome.exe",
        "kingdomcome2.exe",
        "splitfiction.exe",
        "forzahorizon5.exe",
        "forzahorizon4.exe",
        "fc24.exe",
        "fc25.exe",
        "eurotrucks2.exe",
        "amtrucks.exe",
        "beamng.drive.x64.exe",
        "flightsimulator.exe",
        "flightsimulator2024.exe",
        "dcs.exe",
        # 沙盒 / 策略 / 独立与联机热门
        "minecraft.windows.exe",
        "robloxplayerbeta.exe",
        "osu!.exe",
        "terraria.exe",
        "stardew valley.exe",
        "hollow_knight.exe",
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
        "civilizationvii.exe",
        "valheim.exe",
        "subnautica.exe",
        "dontstarve_steam_x64.exe",
        "oxygennotincluded.exe",
        "cities2.exe",
    }
)

_UNREAL_SHIPPING_SUFFIXES: tuple[str, ...] = (
    "-win64-shipping.exe",
    "-win32-shipping.exe",
    "-wingdk-shipping.exe",
)

# 严格商店游戏库子目录（可放行目录内 RPG Maker/NW.js 等游戏绕过 Electron 守卫）
_STRICT_GAME_LIBRARY_MARKERS: tuple[str, ...] = (
    "\\steamapps\\common\\",
    "\\xboxgames\\",
    "\\gog galaxy\\games\\",
    "\\ubisoft game launcher\\games\\",
    "\\ea games\\",
    "\\origin games\\",
)

# 常见 PC 游戏平台/厂商目录片段（仅作补充路径信号，不绕过 Electron/CEF 守卫）
_GAME_LIBRARY_PATH_MARKERS: tuple[str, ...] = (
    *_STRICT_GAME_LIBRARY_MARKERS,
    "\\epic games\\",
    "\\riot games\\",
    "\\wegameapps\\",
    "\\raildownload\\",
    "\\ubisoft\\",
    "\\mihoyo\\",
    "\\hoyoverse\\",
    "\\hoyoplay\\",
    "\\kuro games\\",
    "\\battle.net\\",
    "\\blizzard\\",
    "\\rockstar games\\",
    "\\tencent games\\",
    "\\seasungame\\",
)

# 强游戏特征 DLL（严格限定为游戏引擎/SDK/中间件，不包含可能被桌面应用加载的裸 d3d12/vulkan）
_STRONG_GAME_MODULES: frozenset[str] = frozenset(
    {
        "unityplayer.dll",
        "gameassembly.dll",
        "tier0.dll",
        "engine2.dll",
        "crysystem.dll",
        "steam_api.dll",
        "steam_api64.dll",
        "eossdk-win64-shipping.dll",
        "eossdk-win32-shipping.dll",
        "galaxy64.dll",
        "galaxy.dll",
        "rail_api.dll",
        "rail_api64.dll",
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
        "openvr_api.dll",
        "openxr_loader.dll",
        "gameinput.dll",
    }
)

_STRONG_GAME_MODULE_PREFIXES: tuple[str, ...] = (
    "oo2core_",
    "physx",
    "aksoundengine",
    "amd_fidelityfx_",
    "easyanticheat",
    "beclient",
    "ace-base",
    "ace-drv",
    "sguard",
)

# 通用 3D 图形运行时 DLL（需配合非 Electron 守卫及全屏/内存/GPU 等佐证判定）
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
    gpu_metrics: Optional[ProcessGpuMetrics] = None


@dataclass(frozen=True)
class SystemGameSnapshot:
    """单次系统进程列表、可见顶层窗口与 GPU 活跃度的综合只读快照。"""

    processes: tuple[tuple[int, str], ...] = ()
    windows: tuple[WindowCandidate, ...] = ()
    notification_state: int = QUNS_ACCEPTS_NOTIFICATIONS
    gpu_metrics: tuple[tuple[int, ProcessGpuMetrics], ...] = ()
    process_paths: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class GameDetectionResult:
    """单个窗口或进程的游戏判定结果。"""

    is_game: bool
    hwnd: int = 0
    pid: int = 0
    process_name: str = ""
    reason: str = ""
    score: int = 0
    display_name: str = ""


def _rect_size(rect: tuple[int, int, int, int]) -> tuple[int, int]:
    return max(0, int(rect[2]) - int(rect[0])), max(0, int(rect[3]) - int(rect[1]))


def is_window_covering_monitor(
    window_rect: tuple[int, int, int, int],
    monitor_rect: tuple[int, int, int, int],
    *,
    tolerance_px: int = 8,
) -> bool:
    """判断窗口矩形是否完整覆盖所在显示器（兼容独占全屏、无边框全屏及高 DPI 舍入）。"""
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


def _is_non_game_windowsapps_path(exe_path_low: str) -> bool:
    marker = "\\windowsapps\\"
    idx = exe_path_low.find(marker)
    if idx < 0:
        return False
    rest = exe_path_low[idx + len(marker) :]
    pkg_dir = rest.split("\\", 1)[0]
    if not pkg_dir:
        return False
    return pkg_dir.startswith(_NON_GAME_WINDOWSAPPS_PREFIXES)


def _is_blacklisted_process(process_name_low: str, exe_path_low: str) -> bool:
    """硬排除系统组件、常见桌面软件、商店启动器与游戏目录内辅助/崩溃/反作弊子进程。"""
    if exe_path_low:
        norm_exe = normalize_win_path(exe_path_low)
        sys_root = get_system_root_low()
        # 仅排除真正的 Windows 系统根目录（如 C:\Windows\...），不误杀 D:\Games\...\Windows\Game.exe
        if norm_exe == sys_root or norm_exe.startswith(sys_root + "\\"):
            return True
        if _is_non_game_windowsapps_path(norm_exe):
            return True

    if not process_name_low:
        return False
    if process_name_low in _NON_GAME_PROCESS_NAMES:
        return True
    if process_name_low in _GAME_HELPER_EXECUTABLES:
        return True
    if process_name_low.endswith(_UNREAL_SHIPPING_SUFFIXES):
        return False
    if any(token in process_name_low for token in _NON_GAME_PROCESS_SUBSTRINGS):
        return True
    return False


def _has_strong_game_module(modules: frozenset[str]) -> bool:
    if modules & _STRONG_GAME_MODULES:
        return True
    return any(mod.startswith(_STRONG_GAME_MODULE_PREFIXES) for mod in modules)


def _has_library_path_marker(exe_path_low: str) -> bool:
    if not exe_path_low or is_non_game_catalog_path(exe_path_low):
        return False
    return any(m in exe_path_low for m in _GAME_LIBRARY_PATH_MARKERS)


def _has_strict_library_path_marker(exe_path_low: str) -> bool:
    if not exe_path_low or is_non_game_catalog_path(exe_path_low):
        return False
    return any(m in exe_path_low for m in _STRICT_GAME_LIBRARY_MARKERS)


def classify_window_candidate(
    snapshot: WindowCandidate,
    *,
    self_pid: int = 0,
    deep_inspector: Optional[
        Callable[[int, str], tuple[Optional[float], Optional[frozenset[str]], bool]]
    ] = None,
    catalog: Optional[GameCatalog] = None,
    fingerprint_fn: Optional[Callable[[str], StaticExeFingerprint]] = None,
    gpu_metrics: Optional[ProcessGpuMetrics] = None,
) -> GameDetectionResult:
    """基于多层抗反作弊只读信号与加权决策判定单个可见顶层窗口是否属于游戏进程。"""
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
    exe_low = normalize_win_path(snapshot.exe_path) if snapshot.exe_path else ""
    if not proc_low and exe_low:
        proc_name = os.path.basename(snapshot.exe_path)
        proc_low = proc_name.lower()

    # 阶段 0：硬黑名单与辅助进程排除优先于一切正向规则
    if _is_blacklisted_process(proc_low, exe_low):
        return GameDetectionResult(False)

    # 阶段 1：高置信零误判直达规则（无需 OpenProcess / VM_READ）
    if snapshot.is_foreground and snapshot.notification_state == QUNS_RUNNING_D3D_FULL_SCREEN:
        return GameDetectionResult(
            True, snapshot.hwnd, snapshot.pid, proc_name, "d3d_exclusive_fullscreen", score=100
        )

    if class_low in _GAME_ENGINE_WINDOW_CLASSES:
        return GameDetectionResult(
            True, snapshot.hwnd, snapshot.pid, proc_name, "game_engine_class", score=95
        )

    if proc_low.endswith(_UNREAL_SHIPPING_SUFFIXES):
        return GameDetectionResult(
            True, snapshot.hwnd, snapshot.pid, proc_name, "unreal_shipping_exe", score=95
        )

    if proc_low in _KNOWN_GAME_EXECUTABLES:
        return GameDetectionResult(
            True, snapshot.hwnd, snapshot.pid, proc_name, "known_game_exe", score=90
        )

    # 阶段 2：零 VM_READ 的目录索引、磁盘/PE 静态指纹与 PDH GPU 信号
    store_entry = None
    gcs_entry = None
    if catalog is not None and exe_low:
        store_entry, gcs_entry = catalog.lookup(exe_low)

    is_fullscreen = is_window_covering_monitor(snapshot.window_rect, snapshot.monitor_rect)
    is_large_window = is_fullscreen or (
        win_w >= _MIN_LIBRARY_WINDOW_WIDTH and win_h >= _MIN_LIBRARY_WINDOW_HEIGHT
    )
    in_library_marker = _has_library_path_marker(exe_low)
    in_verified_storefront = (store_entry is not None) or (
        is_large_window and _has_strict_library_path_marker(exe_low)
    )

    static_fp = (
        fingerprint_fn(snapshot.exe_path)
        if (fingerprint_fn is not None and snapshot.exe_path)
        else StaticExeFingerprint()
    )
    gpu = gpu_metrics if gpu_metrics is not None else snapshot.gpu_metrics

    # Electron / CEF / Chromium 守卫：在图形/GPU/GameConfigStore 打分之前拦截普通 Web 壳应用
    # 仅对已验证商店目录内的游戏或自带强游戏引擎特征的目录放行（保护 RPG Maker/NW.js 游戏）
    is_chromium_window = class_low.startswith("chrome_widgetwin_")
    if (is_chromium_window or static_fp.is_electron_or_cef) and not (
        in_verified_storefront or static_fp.has_engine_marker
    ):
        return GameDetectionResult(False)

    # 阶段 3：加权综合评分（兼容窗口化、无边框全屏、FSO/DX12 与反作弊受保护游戏）
    score = 0
    primary_reason = ""
    display_name = ""

    def _add(points: int, reason_tag: str) -> None:
        nonlocal score, primary_reason
        if points <= 0:
            return
        score += points
        if not primary_reason:
            primary_reason = reason_tag

    if store_entry is not None:
        display_name = store_entry.display_name
        _add(55, f"storefront_{store_entry.source}")
    elif in_library_marker:
        _add(55 if is_large_window else 35, "game_library_path")

    if static_fp.has_engine_marker:
        _add(55, "on_disk_engine")

    if gcs_entry is not None:
        if not display_name and gcs_entry.display_name:
            display_name = gcs_entry.display_name
        _add(55 if gcs_entry.strong_game_flag else 40, "game_config_store")

    if static_fp.pe_graphics_imports and static_fp.pe_game_io_imports:
        _add(25, "pe_graphics_io")
    elif static_fp.pe_graphics_imports:
        _add(15, "pe_graphics")

    if gpu is not None:
        if gpu.is_strong_3d:
            _add(30, "gpu_3d_active")
        elif gpu.is_active_3d:
            _add(20, "gpu_3d_active")

    is_quns_busy = snapshot.is_foreground and snapshot.notification_state == QUNS_BUSY
    if is_fullscreen:
        _add(25, "fullscreen_window")
        if is_quns_busy:
            score += 10
    elif is_large_window:
        _add(15, "large_window")
    else:
        _add(10, "visible_window")

    if score >= _GAME_SCORE_THRESHOLD:
        return GameDetectionResult(
            True,
            snapshot.hwnd,
            snapshot.pid,
            proc_name,
            primary_reason or "weighted_game",
            score=score,
            display_name=display_name,
        )

    # 阶段 4：惰性运行态深度探测（仅当前置零 VM_READ 信号不足且窗口达到主视口尺寸时触发）
    if not is_large_window:
        return GameDetectionResult(False)

    ws_mb = snapshot.working_set_mb
    modules = snapshot.loaded_modules
    access_denied = snapshot.access_denied
    if deep_inspector is not None and modules is None and not access_denied:
        ws_mb, modules, access_denied = deep_inspector(snapshot.pid, exe_low)

    if modules:
        if _has_strong_game_module(modules):
            return GameDetectionResult(
                True,
                snapshot.hwnd,
                snapshot.pid,
                proc_name,
                "game_modules",
                score=max(score + 55, _GAME_SCORE_THRESHOLD),
                display_name=display_name,
            )

        if bool(modules & _GRAPHICS_3D_MODULES):
            if (
                snapshot.is_foreground
                and is_fullscreen
                and (ws_mb is None or ws_mb >= _MIN_FULLSCREEN_3D_WORKING_SET_MB)
            ):
                return GameDetectionResult(
                    True,
                    snapshot.hwnd,
                    snapshot.pid,
                    proc_name,
                    "fullscreen_3d_app",
                    score=max(score + 45, _GAME_SCORE_THRESHOLD),
                    display_name=display_name,
                )
            if (
                gpu is not None
                and gpu.util_3d_pct >= 10.0
                and gpu.vram_mb >= 200.0
                and (ws_mb is None or ws_mb >= 180.0)
            ):
                return GameDetectionResult(
                    True,
                    snapshot.hwnd,
                    snapshot.pid,
                    proc_name,
                    "gpu_3d_modules",
                    score=max(score + 25, _GAME_SCORE_THRESHOLD),
                    display_name=display_name,
                )

    # 阶段 5：受反作弊/管理员提权阻断模块枚举时的全屏游戏兜底
    # 兼容传统无标题栏无边框，以及保留 WS_CAPTION 但通过 WM_NCCALCSIZE 去框的现代无边框游戏
    has_caption = (snapshot.style & _WS_CAPTION) == _WS_CAPTION
    if snapshot.is_foreground and access_denied and is_fullscreen:
        if not has_caption:
            return GameDetectionResult(
                True,
                snapshot.hwnd,
                snapshot.pid,
                proc_name,
                "protected_borderless_fullscreen",
                score=max(score + 45, _GAME_SCORE_THRESHOLD),
                display_name=display_name,
            )
        if (
            is_quns_busy
            or (gpu is not None and gpu.is_active_3d)
            or static_fp.pe_graphics_imports
            or gcs_entry is not None
        ):
            return GameDetectionResult(
                True,
                snapshot.hwnd,
                snapshot.pid,
                proc_name,
                "protected_fullscreen_game",
                score=max(score + 35, _GAME_SCORE_THRESHOLD),
                display_name=display_name,
            )

    return GameDetectionResult(False)


def detect_running_games(
    snapshot: SystemGameSnapshot,
    *,
    self_pid: int = 0,
    deep_inspector: Optional[
        Callable[[int, str], tuple[Optional[float], Optional[frozenset[str]], bool]]
    ] = None,
    catalog: Optional[GameCatalog] = None,
    fingerprint_fn: Optional[Callable[[str], StaticExeFingerprint]] = None,
    path_resolver: Optional[Callable[[int], tuple[str, bool]]] = None,
) -> dict[int, GameDetectionResult]:
    """综合进程快照、可见顶层窗口、商店目录、静态指纹与 PDH GPU 信号，识别运行中的游戏。"""
    matches: dict[int, GameDetectionResult] = {}
    gpu_by_pid: dict[int, ProcessGpuMetrics] = dict(snapshot.gpu_metrics)
    path_by_pid: dict[int, str] = dict(snapshot.process_paths)

    # 建立 PID -> 代表窗口映射（优先前台窗口，其次面积最大的可见窗口）
    best_win_by_pid: dict[int, WindowCandidate] = {}
    for win in snapshot.windows:
        if win.pid <= 4 or (self_pid and win.pid == self_pid):
            continue
        if win.exe_path and win.pid not in path_by_pid:
            path_by_pid[win.pid] = win.exe_path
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

    # 第一层：按进程快照秒级捕获已启动游戏（无需等待渲染窗口就绪）
    for pid, raw_name in snapshot.processes:
        if pid <= 4 or (self_pid and pid == self_pid) or pid in matches:
            continue
        proc_name = (raw_name or "").strip()
        proc_low = proc_name.lower()
        exe_path = path_by_pid.get(pid, "")
        exe_low = normalize_win_path(exe_path) if exe_path else ""
        if not proc_low or _is_blacklisted_process(proc_low, exe_low):
            continue

        win = best_win_by_pid.get(pid)
        hwnd = win.hwnd if win is not None else 0

        if proc_low.endswith(_UNREAL_SHIPPING_SUFFIXES):
            matches[pid] = GameDetectionResult(
                True, hwnd, pid, proc_name, "unreal_shipping_exe", score=95
            )
            continue
        if proc_low in _KNOWN_GAME_EXECUTABLES:
            matches[pid] = GameDetectionResult(
                True, hwnd, pid, proc_name, "known_game_exe", score=90
            )
            continue

        # 对无可见主窗但已有真实 3D 渲染活跃的进程，结合目录与磁盘指纹提前命中（排除仅静态占显存的后台程序）
        gpu = gpu_by_pid.get(pid)
        if gpu is not None and gpu.is_actively_rendering_3d and win is None:
            if not exe_path and path_resolver is not None:
                exe_path, _ = path_resolver(pid)
                if exe_path:
                    path_by_pid[pid] = exe_path
                    exe_low = normalize_win_path(exe_path)
            if exe_low and _is_blacklisted_process(proc_low, exe_low):
                continue
            if exe_path:
                store_entry = None
                gcs_entry = None
                if catalog is not None:
                    store_entry, gcs_entry = catalog.lookup(exe_low)
                static_fp = (
                    fingerprint_fn(exe_path) if fingerprint_fn is not None else StaticExeFingerprint()
                )
                in_verified = (store_entry is not None) or _has_strict_library_path_marker(exe_low)
                if static_fp.is_electron_or_cef and not (in_verified or static_fp.has_engine_marker):
                    continue
                if store_entry is not None:
                    matches[pid] = GameDetectionResult(
                        True,
                        0,
                        pid,
                        proc_name,
                        f"storefront_{store_entry.source}_gpu",
                        score=85,
                        display_name=store_entry.display_name,
                    )
                elif static_fp.has_engine_marker:
                    matches[pid] = GameDetectionResult(
                        True, 0, pid, proc_name, "on_disk_engine_gpu", score=85
                    )
                elif gcs_entry is not None and (
                    gcs_entry.strong_game_flag
                    or (gpu.util_3d_pct >= 5.0 and static_fp.pe_graphics_imports)
                ):
                    matches[pid] = GameDetectionResult(
                        True,
                        0,
                        pid,
                        proc_name,
                        "game_config_store_gpu",
                        score=80 if gcs_entry.strong_game_flag else 70,
                        display_name=gcs_entry.display_name,
                    )

    # 第二层：扫描全部可见未遮蔽顶层窗口，综合引擎类名、商店目录、磁盘/PE指纹、GPU 与深度模块判定
    for win in snapshot.windows:
        if win.pid <= 4 or (self_pid and win.pid == self_pid):
            continue
        existing = matches.get(win.pid)
        best_win = best_win_by_pid.get(win.pid)
        best_hwnd = best_win.hwnd if best_win is not None else win.hwnd
        if existing is not None:
            if not existing.hwnd and best_hwnd:
                matches[win.pid] = GameDetectionResult(
                    True,
                    best_hwnd,
                    existing.pid,
                    existing.process_name,
                    existing.reason,
                    score=existing.score,
                    display_name=existing.display_name,
                )
            continue
        res = classify_window_candidate(
            win,
            self_pid=self_pid,
            deep_inspector=deep_inspector,
            catalog=catalog,
            fingerprint_fn=fingerprint_fn,
            gpu_metrics=gpu_by_pid.get(win.pid),
        )
        if res.is_game:
            matches[win.pid] = GameDetectionResult(
                True,
                best_hwnd or res.hwnd,
                res.pid,
                res.process_name,
                res.reason,
                score=res.score,
                display_name=res.display_name,
            )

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
        self.game_score: int = 0

    def reset(self) -> tuple[bool, bool, bool, str, int]:
        """复位状态；返回 (changed, entered, is_active, process_name, game_hwnd)。"""
        was_active = self.active
        self.active = False
        self.tracked_games.clear()
        self.game_hwnd = 0
        self.game_pid = 0
        self.game_process = ""
        self.game_reason = ""
        self.game_score = 0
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
        alive_pid_names: Optional[Mapping[int, str]] = None,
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
            # 防极端情况下的 PID 复用：若同 PID 进程名已变为其他程序则解除锁定
            if alive_pid_names is not None and pid in alive_pid_names and prev.process_name:
                live_name = (alive_pid_names.get(pid) or "").strip().lower()
                if live_name and live_name != prev.process_name.strip().lower():
                    continue
            refreshed = detected_games.get(pid)
            if refreshed is not None:
                next_tracked[pid] = GameDetectionResult(
                    True,
                    refreshed.hwnd or prev.hwnd,
                    pid,
                    refreshed.process_name or prev.process_name,
                    prev.reason or refreshed.reason,
                    score=max(prev.score, refreshed.score),
                    display_name=refreshed.display_name or prev.display_name,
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
        self.game_score = primary.score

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


def _query_process_image_path_fallback(pid: int) -> str:
    """无句柄回退解析镜像路径（psutil 在 OpenProcess 失败时自动走 NtQuerySystemInformation 0x58）。"""
    try:
        return str(psutil.Process(pid).exe() or "")
    except (psutil.Error, OSError):
        return ""


def _query_process_image_path(pid: int) -> tuple[str, bool]:
    """查询进程完整镜像路径；返回 (exe_path, access_denied)。

    当内核反作弊（ObRegisterCallbacks）或 UAC 提权拒绝 OpenProcess 时，保留
    access_denied=True 标记并通过无句柄回退继续解析镜像路径，确保目录与磁盘指纹可用。
    """
    if sys.platform != "win32" or pid <= 4:
        return ("", False)
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        denied = ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        fallback_path = _query_process_image_path_fallback(pid)
        return (fallback_path, denied)
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return (buf.value, False)
    finally:
        _kernel32.CloseHandle(handle)
    return (_query_process_image_path_fallback(pid), False)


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
    """枚举目标进程已加载的模块文件名（小写）；动态扩容缓冲并兼容 32/64 位进程。"""
    if sys.platform != "win32" or pid <= 4:
        return (None, False)
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_INFORMATION | _PROCESS_VM_READ, False, pid)
    if not handle:
        return (None, ctypes.get_last_error() == _ERROR_ACCESS_DENIED)
    try:
        mod_size = ctypes.sizeof(wintypes.HMODULE)
        capacity = 512
        modules_arr = (wintypes.HMODULE * capacity)()
        needed = wintypes.DWORD(0)

        for _attempt in range(3):
            ok = _kernel32.K32EnumProcessModulesEx(
                handle,
                modules_arr,
                ctypes.sizeof(modules_arr),
                ctypes.byref(needed),
                _LIST_MODULES_ALL,
            )
            if not ok:
                err = ctypes.get_last_error()
                return (None, err == _ERROR_ACCESS_DENIED)
            count = int(needed.value // mod_size)
            if count <= capacity or capacity >= _MAX_ENUM_MODULES:
                count = min(count, capacity)
                break
            capacity = min(_MAX_ENUM_MODULES, max(count + 64, capacity * 2))
            modules_arr = (wintypes.HMODULE * capacity)()
        else:
            count = min(int(needed.value // mod_size), capacity)

        name_buf = ctypes.create_unicode_buffer(260)
        names: set[str] = set()
        for i in range(count):
            if _kernel32.K32GetModuleBaseNameW(handle, modules_arr[i], name_buf, len(name_buf)):
                names.add(name_buf.value.lower())
        return (frozenset(names), False)
    finally:
        _kernel32.CloseHandle(handle)


def _is_window_cloaked(hwnd: int) -> bool:
    """检查窗口是否被 DWM 遮蔽（如后台挂起的 UWP 窗口或其他虚拟桌面窗口）。"""
    if sys.platform != "win32" or _dwmapi is None or not hwnd:
        return False
    cloaked = wintypes.DWORD(0)
    hr = _dwmapi.DwmGetWindowAttribute(
        hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
    )
    return hr == 0 and bool(cloaked.value)


def _resolve_uwp_child_info(frame_hwnd: int, host_pid: int) -> tuple[int, str]:
    """解析 UWP/Xbox 游戏在 ApplicationFrameHost 内的真实子进程 PID 与子窗口类名。"""
    if sys.platform != "win32" or not frame_hwnd:
        return (host_pid, "")
    found_pid = 0
    found_cls = ""

    def _cb(child_hwnd: int, _lparam: int) -> bool:
        nonlocal found_pid, found_cls
        cpid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(child_hwnd, ctypes.byref(cpid))
        if cpid.value and int(cpid.value) != host_pid:
            cls_buf = ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(child_hwnd, cls_buf, len(cls_buf))
            cls_name = cls_buf.value
            found_pid = int(cpid.value)
            found_cls = cls_name
            # 命中 CoreWindow 即可提前终止枚举，否则继续看是否有更精准的子窗口
            if cls_name.lower() == "windows.ui.core.corewindow":
                return False
        return True

    try:
        _user32.EnumChildWindows(frame_hwnd, _WNDENUMPROC(_cb), 0)
    except Exception as exc:
        AppLogger.warn("GameDetect", f"EnumChildWindows failed: {type(exc).__name__}")
    return (found_pid or host_pid, found_cls)


def _get_window_bounds(hwnd: int) -> tuple[int, int, int, int]:
    """优先使用 DWM 扩展边框，失败或返回空矩形时回退到 GetWindowRect。"""
    rect = wintypes.RECT()
    if _dwmapi is not None:
        hr = _dwmapi.DwmGetWindowAttribute(
            hwnd,
            _DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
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


def _should_skip_owned_window(hwnd: int, fg_hwnd: int) -> bool:
    """判断带 GW_OWNER 的窗口是否属于应跳过的普通附属弹窗。

    注意：ctypes 中 GetWindow 返回类型为 wintypes.HWND（c_void_p），无宿主时返回 None
    而非 0，必须用真值判断；此外仅跳过宿主本身可见且达到主窗尺寸的附属弹窗，以保留
    DX/SDL/国产引擎常见的「隐藏消息宿主 + 可见渲染主窗」结构。
    """
    owner_hwnd = _user32.GetWindow(hwnd, _GW_OWNER)
    if not owner_hwnd:
        return False
    if int(hwnd) == fg_hwnd:
        return False
    if not _user32.IsWindowVisible(owner_hwnd) or _user32.IsIconic(owner_hwnd):
        return False
    if _is_window_cloaked(int(owner_hwnd)):
        return False
    ow, oh = _rect_size(_get_window_bounds(int(owner_hwnd)))
    return ow >= _MIN_GAME_WINDOW_WIDTH and oh >= _MIN_GAME_WINDOW_HEIGHT


def sample_system_game_snapshot(
    *,
    self_pid: int = 0,
    gpu_monitor: Optional[PdhGpuMonitor] = None,
) -> SystemGameSnapshot:
    """单次采集运行中进程快照、可见未遮蔽顶层主窗口及可选 WDDM PDH GPU 指标。"""
    if sys.platform != "win32":
        return SystemGameSnapshot()

    processes = _snapshot_running_processes()
    proc_name_by_pid = {pid: name for pid, name in processes}
    fg_hwnd = int(_user32.GetForegroundWindow() or 0)
    notif_state = _query_user_notification_state()
    gpu_map: dict[int, ProcessGpuMetrics] = gpu_monitor.sample() if gpu_monitor is not None else {}

    windows: list[WindowCandidate] = []
    path_cache: dict[int, tuple[str, bool]] = {}
    enum_err_logged = False

    def _get_path(pid: int) -> tuple[str, bool]:
        cached = path_cache.get(pid)
        if cached is not None:
            return cached
        val = _query_process_image_path(pid)
        path_cache[pid] = val
        return val

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        nonlocal enum_err_logged
        try:
            if not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd):
                return True
            if _is_window_cloaked(int(hwnd)):
                return True
            if _should_skip_owned_window(int(hwnd), fg_hwnd):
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
            proc_low = proc_name.lower()
            # 快速跳过纯桌面外壳与明确非游戏进程（保留 ApplicationFrameHost 供 UWP 解包）
            if proc_low and proc_low != "applicationframehost.exe" and _is_blacklisted_process(proc_low, ""):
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

            # UWP / Microsoft Store / Xbox 游戏由 ApplicationFrameHost 托管，需穿透到真实子进程与子类名
            if proc_name.lower() == "applicationframehost.exe":
                real_pid, child_cls = _resolve_uwp_child_info(int(hwnd), pid)
                if real_pid == pid:
                    return True
                if self_pid and real_pid == self_pid:
                    return True
                pid = real_pid
                if child_cls:
                    class_name = child_cls
                exe_path, access_denied = _get_path(pid)
                proc_name = proc_name_by_pid.get(pid) or (
                    os.path.basename(exe_path) if exe_path else ""
                )
                if _is_blacklisted_process(proc_name.lower(), exe_path.lower()):
                    return True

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
                    gpu_metrics=gpu_map.get(pid),
                )
            )
        except Exception as exc:
            if not enum_err_logged:
                enum_err_logged = True
                AppLogger.warn("GameDetect", f"EnumWindows callback error: {type(exc).__name__}")
        return True

    try:
        _user32.EnumWindows(_WNDENUMPROC(_enum_cb), 0)
    except Exception as exc:
        AppLogger.warn("GameDetect", f"EnumWindows failed: {type(exc).__name__}")

    # 确保前台窗口排在最前，同级按窗口面积从大到小排序，优先选中主渲染窗口
    windows.sort(
        key=lambda w: (
            0 if w.is_foreground else 1,
            -(_rect_size(w.window_rect)[0] * _rect_size(w.window_rect)[1]),
        )
    )

    # 对有真实 3D 渲染活跃但未出现在窗口列表中的非黑名单进程补充解析路径，供第一层提前识别
    window_pids = {w.pid for w in windows}
    proc_paths: list[tuple[int, str]] = [
        (pid, path) for pid, (path, _ad) in path_cache.items() if path
    ]
    seen_path_pids = {pid for pid, _ in proc_paths}
    for pid, gm in gpu_map.items():
        if (
            pid <= 4
            or (self_pid and pid == self_pid)
            or pid in window_pids
            or pid in seen_path_pids
            or not gm.is_actively_rendering_3d
        ):
            continue
        pname = proc_name_by_pid.get(pid, "")
        if pname and _is_blacklisted_process(pname.lower(), ""):
            continue
        path, _ = _get_path(pid)
        if path:
            proc_paths.append((pid, path))
            seen_path_pids.add(pid)

    return SystemGameSnapshot(
        processes=processes,
        windows=tuple(windows),
        notification_state=notif_state,
        gpu_metrics=tuple(gpu_map.items()),
        process_paths=tuple(proc_paths),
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
        catalog_cache: Optional[GameCatalogCache] = None,
        fingerprint_cache: Optional[StaticFingerprintCache] = None,
        gpu_monitor: Optional[PdhGpuMonitor] = None,
        self_pid: Optional[int] = None,
    ) -> None:
        self._interval_sec = max(0.15, float(interval_ms) / 1000.0)
        self._enabled_provider = enabled_provider
        self._self_pid = os.getpid() if self_pid is None else int(self_pid)
        self._custom_sample = sample_fn is not None

        self._owns_gpu_monitor = gpu_monitor is None and sample_fn is None
        self._gpu_monitor: Optional[PdhGpuMonitor] = (
            gpu_monitor if gpu_monitor is not None else (PdhGpuMonitor() if sample_fn is None else None)
        )
        self._catalog_cache: Optional[GameCatalogCache] = (
            catalog_cache
            if catalog_cache is not None
            else (GameCatalogCache() if sample_fn is None else None)
        )
        self._fp_cache: StaticFingerprintCache = (
            fingerprint_cache if fingerprint_cache is not None else StaticFingerprintCache()
        )
        self._sample_fn = sample_fn or (
            lambda: sample_system_game_snapshot(
                self_pid=self._self_pid, gpu_monitor=self._gpu_monitor
            )
        )
        self._custom_deep_inspector = deep_inspector

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state = GameModeStateMachine()
        # (pid, exe_path) -> (sampled_mono, ttl_sec, ws_mb, modules, access_denied)
        self._deep_cache: dict[
            tuple[int, str],
            tuple[float, float, Optional[float], Optional[frozenset[str]], bool],
        ] = {}
        self._pid_first_seen: dict[int, float] = {}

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
        first_seen = self._pid_first_seen.setdefault(pid, now)
        cache_key = (pid, exe_path_low)
        cached = self._deep_cache.get(cache_key)
        if cached is not None and (now - cached[0]) < cached[1]:
            return cached[2], cached[3], cached[4]

        ws_mb, ws_denied = _query_process_working_set_mb(pid)
        modules, mod_denied = _query_process_modules(pid)
        denied = bool(ws_denied or mod_denied)

        # 新启动进程或瞬时读取失败（如 ERROR_PARTIAL_COPY / 模块尚未加载完）仅短缓存 1.5s，
        # 避免把冷启动阶段的空结果锁死 10 秒而漏检游戏。
        is_established = (
            modules is not None
            and not denied
            and (now - first_seen) >= _NEW_PROCESS_GRACE_S
        )
        ttl_sec = _DEEP_CACHE_ESTABLISHED_TTL_S if is_established else _DEEP_CACHE_NEGATIVE_TTL_S

        if len(self._deep_cache) >= 64:
            self._deep_cache = {
                k: v for k, v in self._deep_cache.items() if (now - v[0]) < v[1]
            }
        self._deep_cache[cache_key] = (now, ttl_sec, ws_mb, modules, denied)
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
                AppLogger.warn("GameDetect", f"Initial game poll failed: {type(exc).__name__}")
        while not self._stop_event.wait(self._interval_sec):
            try:
                self._poll(emit_via_signal=True)
            except Exception as exc:
                AppLogger.warn("GameDetect", f"Background game poll failed: {type(exc).__name__}")

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.35)
        if self._owns_gpu_monitor and self._gpu_monitor is not None:
            self._gpu_monitor.close()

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
        catalog = self._catalog_cache.get() if self._catalog_cache is not None else None
        detected = detect_running_games(
            snapshot,
            self_pid=self._self_pid,
            deep_inspector=self._inspect_process_deep,
            catalog=catalog,
            fingerprint_fn=self._fp_cache.get,
            path_resolver=None if self._custom_sample else _query_process_image_path,
        )
        alive_pids = {pid for pid, _ in snapshot.processes} | {w.pid for w in snapshot.windows}
        alive_pid_names = {pid: name for pid, name in snapshot.processes}
        fg_pid = next((w.pid for w in snapshot.windows if w.is_foreground), 0)

        # 清理已退出 PID 的首见时间戳，防止字典随运行时间增长
        if len(self._pid_first_seen) > 256:
            self._pid_first_seen = {
                pid: ts for pid, ts in self._pid_first_seen.items() if pid in alive_pids
            }

        with self._lock:
            changed, entered, is_active, proc_name, game_hwnd = self._state.update(
                detected,
                alive_pids,
                foreground_pid=fg_pid,
                alive_pid_names=alive_pid_names,
            )
            reason = self._state.game_reason
            score = self._state.game_score

        if changed:
            if entered:
                AppLogger.info(
                    "GameDetect",
                    f"Game launch detected: process={proc_name!r}, reason={reason}, "
                    f"score={score}, hwnd=0x{game_hwnd:x}",
                )
            elif not is_active:
                AppLogger.info("GameDetect", "All tracked games exited; restoring topmost.")
            else:
                AppLogger.info(
                    "GameDetect",
                    f"Tracked game window updated: process={proc_name!r}, reason={reason}, "
                    f"hwnd=0x{game_hwnd:x}",
                )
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
