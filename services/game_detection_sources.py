"""游戏检测外部信息源：商店目录发现、GameConfigStore、磁盘/PE 静态指纹与 WDDM PDH GPU 采样。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import struct
import sys
import threading
import time
from typing import Callable, Iterable, Optional
import xml.etree.ElementTree as ET

if sys.platform == "win32":
    import winreg
else:
    winreg = None  # type: ignore[assignment]


_CATALOG_DEFAULT_TTL_S = 480.0
_STATIC_FP_CACHE_MAX = 256
_DIR_SCAN_LIMIT = 512
_PE_MAX_IMPORTS = 512
_PE_MAX_SECTIONS = 96

# 商店内常见非游戏工具/运行时（即使出现在 Steam/Epic 目录中也不作为游戏目录纳入）
_NON_GAME_CATALOG_NAMES: tuple[str, ...] = (
    "steamworks common redistributables",
    "wallpaper engine",
    "lossless scaling",
    "vtube studio",
    "live2dviewerex",
    "desktop mate",
    "soundpad",
    "borderless gaming",
    "steamvr",
    "proton ",
    "unreal engine",
    "blender",
    "aseprite",
    "obs studio",
    "kdenlive",
    "krita",
    "rpg maker",
    "3dmark",
    "pcmark",
)

# 商店/厂商卸载注册表归类（仅匹配已知游戏发行商或游戏平台）
_KNOWN_GAME_PUBLISHER_KEYWORDS: tuple[str, ...] = (
    "blizzard entertainment",
    "mihoyo",
    "cognosphere",
    "hoyoverse",
    "kuro games",
    "riot games",
    "ubisoft",
    "electronic arts",
    "rockstar games",
    "valve",
    "epic games",
    "cd projekt",
    "fromsoftware",
    "capcom",
    "bandai namco",
    "square enix",
    "sega",
    "bethesda",
    "activision",
    "seasun",
    "netease games",
    "tencent games",
    "wegame",
    "perfect world",
    "wargaming",
    "gaijin",
    "grinding gear games",
    "larian studios",
    "digital extremes",
    "bungie",
)

# 卸载注册表中属于启动器/平台客户端本身的名称，不纳入游戏目录
_LAUNCHER_APP_NAME_TOKENS: tuple[str, ...] = (
    "battle.net",
    "steam",
    "epic games launcher",
    "epic online services",
    "riot client",
    "riot vanguard",
    "ubisoft connect",
    "uplay",
    "ea app",
    "origin",
    "gog galaxy",
    "wegame",
    "hoyoplay",
    "mihoyo launcher",
    "kuro games launcher",
    "rockstar games launcher",
    "rockstar games social club",
    "xbox",
    "gaming services",
    "easyanticheat",
    "battleye",
    "anticheatexpert",
    "tenprotect",
    "directx",
    "visual c++",
    "redistributable",
)

# 磁盘侧强游戏引擎/SDK/反作弊特征文件（零 OpenProcess，抗提权与反作弊）
_ON_DISK_STRONG_FILES: frozenset[str] = frozenset(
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
        "fmod.dll",
        "fmod64.dll",
        "fmodstudio.dll",
        "fmodstudio64.dll",
        "bink2w64.dll",
        "binkw32.dll",
        "bink2w32.dll",
        "nvngx_dlss.dll",
        "nvngx_dlssg.dll",
        "amd_ags_x64.dll",
        "libxess.dll",
        "sl.interposer.dll",
        "dstorage.dll",
        "openvr_api.dll",
        "openxr_loader.dll",
        "gameinput.dll",
        "data.win",
    }
)

_ON_DISK_STRONG_PREFIXES: tuple[str, ...] = (
    "oo2core_",
    "physx",
    "aksoundengine",
    "amd_fidelityfx_",
    "easyanticheat",
    "beclient",
    "ace-base",
    "ace-drv",
    "ace-game",
    "sguard",
    "rgss",
)

_ON_DISK_STRONG_DIR_NAMES: frozenset[str] = frozenset(
    {
        "easyanticheat",
        "easyanticheat_eos",
        "battleye",
        "anticheatexpert",
    }
)

# Electron / CEF 桌面应用磁盘特征（避免误判未列入黑名单的 Web 壳工具）
_ELECTRON_CEF_FILES: frozenset[str] = frozenset(
    {
        "chrome_elf.dll",
        "libcef.dll",
        "electron_resources.pak",
    }
)

# PE 静态导入表识别：图形 API 与游戏输入/音频 API
_PE_GRAPHICS_DLLS: frozenset[str] = frozenset(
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

_PE_GAME_IO_DLLS: frozenset[str] = frozenset(
    {
        "dinput8.dll",
        "dinput.dll",
        "dsound.dll",
        "openal32.dll",
        "sdl2.dll",
        "sdl3.dll",
        "glfw3.dll",
        "steam_api.dll",
        "steam_api64.dll",
        "fmod.dll",
        "fmod64.dll",
        "fmodstudio.dll",
        "fmodstudio64.dll",
        "gameinput.dll",
    }
)

_PE_GAME_IO_PREFIXES: tuple[str, ...] = (
    "xinput",
    "xaudio2_",
    "aksoundengine",
)

_PDH_PID_RE = re.compile(r"pid_(\d+)_", re.IGNORECASE)
_VDF_KV_RE = re.compile(r'"([^"]+)"\s+"([^"]*)"')
_RIOT_PATH_RE = re.compile(r'product_install_full_path\s*:\s*["\']?([^"\'\r\n]+)["\']?', re.IGNORECASE)
_BNET_PATH_RE = re.compile(rb"([A-Za-z]:[/\\][^:\x00-\x1f\x7f\"<>|*?\r\n]{3,180})")
_ICON_INDEX_SUFFIX_RE = re.compile(r",\s*-?\d+$")

# Windows GameConfigStore 的 ExeParentDirectory 常为裸目录名，以下通用目录名不得参与裸名匹配
_GENERIC_PARENT_DIR_NAMES: frozenset[str] = frozenset(
    {
        "bin",
        "bin32",
        "bin64",
        "win32",
        "win64",
        "x64",
        "x86",
        "windows",
        "system32",
        "syswow64",
        "app",
        "application",
        "applications",
        "release",
        "debug",
        "game",
        "games",
        "client",
        "launcher",
        "content",
        "binaries",
        "tools",
        "common",
        "desktop",
        "downloads",
        "temp",
        "tmp",
        "program files",
        "program files (x86)",
        "programdata",
        "users",
        "appdata",
        "local",
        "roaming",
        "programs",
        "steamapps",
        "xboxgames",
    }
)


def normalize_win_path(raw_path: str) -> str:
    """将 Windows 路径规范化为小写反斜杠形式（展开环境变量、去除 \\\\?\\ 前缀与引号）。"""
    cleaned = (raw_path or "").strip().strip('"').strip("'")
    if not cleaned:
        return ""
    if "%" in cleaned:
        cleaned = os.path.expandvars(cleaned).strip().strip('"').strip("'")
    cleaned = cleaned.replace("/", "\\")
    if cleaned.startswith("\\\\?\\UNC\\") or cleaned.startswith("\\\\?\\unc\\"):
        cleaned = "\\\\" + cleaned[8:]
    elif cleaned.startswith("\\\\?\\"):
        cleaned = cleaned[4:]
    while "\\\\" in cleaned and not cleaned.startswith("\\\\"):
        cleaned = cleaned.replace("\\\\", "\\")
    if len(cleaned) > 3:
        cleaned = cleaned.rstrip("\\")
    return cleaned.lower()


def get_system_root_low() -> str:
    """获取规范化后的 Windows 系统目录（如 c:\\windows），用于精确排除系统组件。"""
    raw = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return normalize_win_path(raw)


def _is_non_game_catalog_title(title: str) -> bool:
    low = (title or "").strip().lower()
    if not low:
        return False
    return any(tok in low for tok in _NON_GAME_CATALOG_NAMES)


def is_non_game_catalog_path(path_low: str) -> bool:
    """判断路径段中是否包含商店内非游戏工具目录或 Unreal 编辑器目录（如 UE_5.4）。"""
    norm = normalize_win_path(path_low)
    if not norm:
        return False
    for seg in norm.split("\\"):
        if not seg:
            continue
        if seg.startswith("ue_") or _is_non_game_catalog_title(seg):
            return True
    return False


def _is_launcher_app_name(title: str) -> bool:
    low = (title or "").strip().lower()
    if not low:
        return False
    return any(tok in low for tok in _LAUNCHER_APP_NAME_TOKENS)


def _is_usable_bare_parent_dir(name_low: str) -> bool:
    """判断裸目录名是否足够具体，可用于 GameConfigStore ExeParentDirectory 辅助匹配。"""
    if not name_low or "\\" in name_low or "/" in name_low or ":" in name_low:
        return False
    if len(name_low) < 4 or name_low in _GENERIC_PARENT_DIR_NAMES:
        return False
    if _is_non_game_catalog_title(name_low) or _is_launcher_app_name(name_low):
        return False
    return True


def _path_has_dir_prefix(path_low: str, dir_prefix_low: str) -> bool:
    """判断路径是否位于指定目录前缀之下（严格按目录分隔符边界匹配）。"""
    if not path_low or not dir_prefix_low:
        return False
    if path_low == dir_prefix_low:
        return True
    prefix = dir_prefix_low if dir_prefix_low.endswith("\\") else (dir_prefix_low + "\\")
    return path_low.startswith(prefix)


@dataclass(frozen=True)
class GameCatalogEntry:
    """商店清单或 Windows GameConfigStore 中的单条游戏记录。"""

    display_name: str
    source: str
    install_dir: str = ""
    exe_path: str = ""
    is_verified_storefront: bool = True
    strong_game_flag: bool = False


class GameCatalog:
    """已安装游戏目录与可执行路径的内存索引，支持 O(1) 精确查找、目录前缀与裸父目录匹配。"""

    def __init__(self, entries: Iterable[GameCatalogEntry] = ()) -> None:
        self._store_exes: dict[str, GameCatalogEntry] = {}
        self._gcs_exes: dict[str, GameCatalogEntry] = {}
        self._gcs_bare_dirs: dict[str, GameCatalogEntry] = {}
        store_dirs: dict[str, GameCatalogEntry] = {}
        gcs_dirs: dict[str, GameCatalogEntry] = {}

        for entry in entries:
            exe_key = normalize_win_path(entry.exe_path) if entry.exe_path else ""
            dir_key = normalize_win_path(entry.install_dir) if entry.install_dir else ""
            if entry.is_verified_storefront:
                if exe_key and exe_key.endswith(".exe"):
                    self._store_exes.setdefault(exe_key, entry)
                if dir_key and len(dir_key) >= 4 and ("\\" in dir_key):
                    store_dirs.setdefault(dir_key, entry)
            else:
                if exe_key and exe_key.endswith(".exe"):
                    prev = self._gcs_exes.get(exe_key)
                    if prev is None or (entry.strong_game_flag and not prev.strong_game_flag):
                        self._gcs_exes[exe_key] = entry
                if dir_key:
                    if "\\" in dir_key:
                        if len(dir_key) >= 4:
                            prev = gcs_dirs.get(dir_key)
                            if prev is None or (
                                entry.strong_game_flag and not prev.strong_game_flag
                            ):
                                gcs_dirs[dir_key] = entry
                    elif _is_usable_bare_parent_dir(dir_key):
                        # Windows GameConfigStore 的 ExeParentDirectory 常见裸目录名仅作弱辅助信号
                        bare_entry = GameCatalogEntry(
                            display_name=entry.display_name,
                            source=entry.source,
                            install_dir=dir_key,
                            exe_path="",
                            is_verified_storefront=False,
                            strong_game_flag=False,
                        )
                        self._gcs_bare_dirs.setdefault(dir_key, bare_entry)

        # 最长目录前缀优先，避免父级公共目录覆盖具体游戏目录
        self._store_dirs: tuple[tuple[str, GameCatalogEntry], ...] = tuple(
            sorted(store_dirs.items(), key=lambda kv: len(kv[0]), reverse=True)
        )
        self._gcs_dirs: tuple[tuple[str, GameCatalogEntry], ...] = tuple(
            sorted(gcs_dirs.items(), key=lambda kv: len(kv[0]), reverse=True)
        )

    @property
    def storefront_count(self) -> int:
        return len(self._store_exes) + len(self._store_dirs)

    @property
    def game_config_store_count(self) -> int:
        return len(self._gcs_exes) + len(self._gcs_dirs) + len(self._gcs_bare_dirs)

    def lookup(
        self, exe_path: str
    ) -> tuple[Optional[GameCatalogEntry], Optional[GameCatalogEntry]]:
        """按规范化路径查找：(已验证商店匹配, Windows GameConfigStore 匹配)。"""
        exe_low = normalize_win_path(exe_path)
        if not exe_low:
            return (None, None)

        store_match = self._store_exes.get(exe_low)
        if store_match is None:
            for prefix, entry in self._store_dirs:
                if _path_has_dir_prefix(exe_low, prefix):
                    store_match = entry
                    break

        gcs_match = self._gcs_exes.get(exe_low)
        if gcs_match is None:
            for prefix, entry in self._gcs_dirs:
                if _path_has_dir_prefix(exe_low, prefix):
                    gcs_match = entry
                    break
        if gcs_match is None and self._gcs_bare_dirs:
            # 向上检查至多 3 层具体父目录名（覆盖 <Game>\Game.exe 与 <Game>\Binaries\Win64\Game.exe）
            parts = [p for p in exe_low.split("\\") if p]
            checked = 0
            for seg in reversed(parts[:-1]):
                if ":" in seg:
                    break
                checked += 1
                if _is_usable_bare_parent_dir(seg):
                    hit = self._gcs_bare_dirs.get(seg)
                    if hit is not None:
                        gcs_match = hit
                        break
                if checked >= 3:
                    break

        return (store_match, gcs_match)


# ==================== 商店清单纯解析函数（便于独立单测） ====================


def parse_steam_libraryfolders_vdf(text: str) -> list[str]:
    """解析 Steam libraryfolders.vdf，提取所有游戏库根目录路径。"""
    paths: list[str] = []
    seen: set[str] = set()
    for key, val in _VDF_KV_RE.findall(text or ""):
        key_low = key.strip().lower()
        cleaned = val.replace("\\\\", "\\").strip()
        if not cleaned:
            continue
        if key_low == "path" or (key_low.isdigit() and (":\\" in cleaned or ":/" in cleaned)):
            norm = normalize_win_path(cleaned)
            if norm and norm not in seen:
                seen.add(norm)
                paths.append(cleaned)
    return paths


def parse_steam_appmanifest_acf(text: str) -> Optional[tuple[str, str, str]]:
    """解析 Steam appmanifest_*.acf，返回 (appid, name, installdir)。"""
    appid = ""
    name = ""
    installdir = ""
    for key, val in _VDF_KV_RE.findall(text or ""):
        kl = key.strip().lower()
        if kl == "appid" and not appid:
            appid = val.strip()
        elif kl == "name" and not name:
            name = val.strip()
        elif kl == "installdir" and not installdir:
            installdir = val.strip()
    if not installdir:
        return None
    return (appid, name or installdir, installdir)


def parse_epic_manifest_item(text: str) -> Optional[GameCatalogEntry]:
    """解析 Epic Games Launcher 的 Manifests/*.item JSON 文件。"""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("bIsIncompleteInstall"):
        return None

    app_name = str(data.get("AppName") or "").strip()
    display_name = str(data.get("DisplayName") or app_name).strip()
    install_loc = str(data.get("InstallLocation") or "").strip()
    launch_exe = str(data.get("LaunchExecutable") or "").strip()
    if not install_loc:
        return None
    # 过滤 Unreal Engine 编辑器本身（AppName 通常为 UE_5.x）及非游戏工具
    if app_name.upper().startswith("UE_") or _is_non_game_catalog_title(display_name):
        return None
    categories = data.get("AppCategories")
    if isinstance(categories, list) and categories:
        cat_low = {str(c).strip().lower() for c in categories}
        if "engines" in cat_low or ("plugins" in cat_low and "games" not in cat_low):
            return None

    full_exe = ""
    if launch_exe:
        full_exe = os.path.join(install_loc, launch_exe)
    return GameCatalogEntry(
        display_name=display_name,
        source="epic",
        install_dir=install_loc,
        exe_path=full_exe,
        is_verified_storefront=True,
        strong_game_flag=True,
    )


def parse_xbox_microsoft_game_config(text: str, content_dir: str) -> list[GameCatalogEntry]:
    """解析 Xbox / PC Game Pass 的 MicrosoftGame.config XML，提取游戏标题与可执行文件。"""
    if not text or not content_dir:
        return []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []

    display_name = ""
    exe_rel_paths: list[str] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1].lower()
        if tag == "shellvisuals" and not display_name:
            display_name = (elem.attrib.get("DefaultDisplayName") or "").strip()
        elif tag == "executable":
            rel = (elem.attrib.get("Name") or "").strip()
            if rel.lower().endswith(".exe"):
                exe_rel_paths.append(rel)

    if not display_name:
        # 回退到 XboxGames/<Game>/Content 的上层目录名
        parent = Path(content_dir).parent.name
        display_name = parent if parent and parent.lower() != "xboxgames" else Path(content_dir).name
    if _is_non_game_catalog_title(display_name) or _is_launcher_app_name(display_name):
        return []

    entries: list[GameCatalogEntry] = []
    if exe_rel_paths:
        for rel in exe_rel_paths:
            entries.append(
                GameCatalogEntry(
                    display_name=display_name,
                    source="xbox",
                    install_dir=content_dir,
                    exe_path=os.path.join(content_dir, rel),
                    is_verified_storefront=True,
                    strong_game_flag=True,
                )
            )
    else:
        entries.append(
            GameCatalogEntry(
                display_name=display_name,
                source="xbox",
                install_dir=content_dir,
                is_verified_storefront=True,
                strong_game_flag=True,
            )
        )
    return entries


def parse_riot_product_settings_yaml(text: str) -> Optional[str]:
    """从 Riot Metadata/*.live/*.product_settings.yaml 提取游戏安装目录。"""
    match = _RIOT_PATH_RE.search(text or "")
    if not match:
        return None
    raw = match.group(1).strip()
    return raw if raw else None


def parse_riot_client_installs_json(text: str) -> list[str]:
    """从 RiotClientInstalls.json 提取非启动器的游戏安装目录。"""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    dirs: list[str] = []
    associated = data.get("associated_client")
    if isinstance(associated, dict):
        for raw_dir in associated.keys():
            if isinstance(raw_dir, str) and raw_dir.strip():
                dirs.append(raw_dir.strip())
    return dirs


def _read_protobuf_varint(data: bytes, offset: int) -> tuple[Optional[int], int]:
    """从字节流 offset 读取无符号 protobuf varint，返回 (value, next_offset)。"""
    result = 0
    shift = 0
    pos = offset
    limit = min(len(data), offset + 5)
    while pos < limit:
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return (result, pos)
        shift += 7
    return (None, offset)


def _is_valid_bnet_install_path(candidate: str) -> bool:
    if len(candidate) < 4 or candidate[1] != ":" or candidate[2] not in ("\\", "/"):
        return False
    if not candidate[0].isascii() or not candidate[0].isalpha():
        return False
    if ":" in candidate[2:] or any(ch in '"<>|*?\r\n' or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
        return False
    return True


def parse_battlenet_product_db(raw_bytes: bytes) -> list[str]:
    """从 Battle.net product.db（protobuf）提取暴雪游戏安装目录，避免后续 wire tag 污染路径。"""
    if not raw_bytes:
        return []

    dirs: list[str] = []
    seen: set[str] = set()

    def _record(candidate: str) -> None:
        cleaned = candidate.strip()
        if not _is_valid_bnet_install_path(cleaned):
            return
        norm = normalize_win_path(cleaned)
        if not norm or norm in seen:
            return
        if norm.endswith(("\\battle.net", "\\agent")) or "\\battle.net\\agent" in norm:
            return
        seen.add(norm)
        dirs.append(cleaned)

    # 优先按 protobuf length-delimited 字段精确边界提取，防止后续 tag 字节（如 0x32 '2'）粘连到路径末尾
    n = len(raw_bytes)
    pos = 0
    while pos + 5 < n:
        tag = raw_bytes[pos]
        if (tag & 0x07) == 2 and tag >= 0x0A:
            str_len, next_pos = _read_protobuf_varint(raw_bytes, pos + 1)
            if str_len is not None and 4 <= str_len <= 260 and next_pos + str_len <= n:
                chunk = raw_bytes[next_pos : next_pos + str_len]
                if (
                    len(chunk) >= 4
                    and chunk[1] == ord(":")
                    and chunk[2] in (ord("\\"), ord("/"))
                    and not any(b < 0x20 or b == 0x7F for b in chunk)
                ):
                    try:
                        decoded = chunk.decode("utf-8")
                    except UnicodeDecodeError:
                        decoded = ""
                    if decoded and _is_valid_bnet_install_path(decoded):
                        _record(decoded)
                        pos = next_pos + str_len
                        continue
        pos += 1

    if dirs:
        return dirs

    # 非标准 protobuf 测试数据回退到控制字符分隔扫描
    for match in _BNET_PATH_RE.finditer(raw_bytes):
        try:
            _record(match.group(1).decode("utf-8", errors="ignore"))
        except Exception:
            continue
    return dirs


# ==================== Windows 商店与 GameConfigStore 自动发现 ====================


def _reg_read_str(root: int, subkey: str, value_name: str) -> str:
    if winreg is None:
        return ""
    try:
        with winreg.OpenKey(root, subkey) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return str(val).strip() if val is not None else ""
    except OSError:
        return ""


def _reg_enum_subkeys(root: int, subkey: str) -> list[str]:
    if winreg is None:
        return []
    names: list[str] = []
    try:
        with winreg.OpenKey(root, subkey) as key:
            idx = 0
            while True:
                try:
                    names.append(winreg.EnumKey(key, idx))
                    idx += 1
                except OSError:
                    break
    except OSError:
        pass
    return names


def _extract_dir_from_icon_or_path(raw: str) -> tuple[str, str]:
    """从 Uninstall 的 DisplayIcon / InstallLocation 解析 (install_dir, exe_path)。"""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ("", "")
    # 仅剥离末尾的资源索引（如 ",0" / ",-101"），保留目录名中的合法逗号
    cleaned = _ICON_INDEX_SUFFIX_RE.sub("", cleaned).strip().strip('"').strip("'")
    if "%" in cleaned:
        cleaned = os.path.expandvars(cleaned).strip().strip('"').strip("'")
    low = cleaned.lower()
    if low.endswith(".exe"):
        return (os.path.dirname(cleaned), cleaned)
    if low.endswith((".ico", ".dll", ".icl", ".mun", ".cpl")):
        return (os.path.dirname(cleaned), "")
    return (cleaned, "")


def _discover_steam_entries() -> list[GameCatalogEntry]:
    if winreg is None:
        return []
    steam_roots: list[str] = []
    for root, subkey, val_name in (
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamExe"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
    ):
        p = _reg_read_str(root, subkey, val_name)
        if p.lower().endswith(".exe"):
            p = os.path.dirname(p)
        if p and normalize_win_path(p) not in {normalize_win_path(x) for x in steam_roots}:
            steam_roots.append(p)

    lib_dirs: list[str] = []
    seen_libs: set[str] = set()
    for sr in steam_roots:
        for candidate in (sr,):
            norm = normalize_win_path(candidate)
            if norm and norm not in seen_libs:
                seen_libs.add(norm)
                lib_dirs.append(candidate)
        for vdf_rel in (r"steamapps\libraryfolders.vdf", r"config\libraryfolders.vdf"):
            vdf_path = os.path.join(sr, vdf_rel)
            if not os.path.isfile(vdf_path):
                continue
            try:
                text = Path(vdf_path).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for lib in parse_steam_libraryfolders_vdf(text):
                norm = normalize_win_path(lib)
                if norm and norm not in seen_libs:
                    seen_libs.add(norm)
                    lib_dirs.append(lib)

    entries: list[GameCatalogEntry] = []
    for lib in lib_dirs:
        steamapps = os.path.join(lib, "steamapps")
        if not os.path.isdir(steamapps):
            continue
        try:
            with os.scandir(steamapps) as it:
                for de in it:
                    name_low = de.name.lower()
                    if not (name_low.startswith("appmanifest_") and name_low.endswith(".acf")):
                        continue
                    try:
                        text = Path(de.path).read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        continue
                    parsed = parse_steam_appmanifest_acf(text)
                    if parsed is None:
                        continue
                    _appid, title, installdir = parsed
                    if _is_non_game_catalog_title(title):
                        continue
                    game_dir = os.path.join(steamapps, "common", installdir)
                    entries.append(
                        GameCatalogEntry(
                            display_name=title,
                            source="steam",
                            install_dir=game_dir,
                            is_verified_storefront=True,
                            strong_game_flag=True,
                        )
                    )
        except OSError:
            continue
    return entries


def _discover_epic_entries() -> list[GameCatalogEntry]:
    program_data = os.environ.get("ProgramData") or r"C:\ProgramData"
    manifests_dir = os.path.join(program_data, "Epic", "EpicGamesLauncher", "Data", "Manifests")
    if not os.path.isdir(manifests_dir):
        return []
    entries: list[GameCatalogEntry] = []
    try:
        with os.scandir(manifests_dir) as it:
            for de in it:
                if not de.name.lower().endswith(".item"):
                    continue
                try:
                    text = Path(de.path).read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                entry = parse_epic_manifest_item(text)
                if entry is not None:
                    entries.append(entry)
    except OSError:
        pass
    return entries


def _list_fixed_drive_roots() -> list[str]:
    if sys.platform != "win32":
        return []
    roots: list[str] = []
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetLogicalDrives.argtypes = []
        kernel32.GetLogicalDrives.restype = wintypes.DWORD
        kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetDriveTypeW.restype = wintypes.UINT
        mask = int(kernel32.GetLogicalDrives())
        for idx in range(26):
            if mask & (1 << idx):
                root = f"{chr(ord('A') + idx)}:\\"
                # DRIVE_FIXED = 3
                if int(kernel32.GetDriveTypeW(root)) == 3:
                    roots.append(root)
    except Exception:
        pass
    return roots


def _parse_gaming_root_folder(gaming_root_path: str) -> str:
    """解析驱动器根目录下的 .GamingRoot 文件（头 8 字节后为 UTF-16LE 相对目录名）。"""
    try:
        raw = Path(gaming_root_path).read_bytes()
    except OSError:
        return ""
    if len(raw) <= 8:
        return ""
    try:
        rel = raw[8:].decode("utf-16-le", errors="ignore").split("\x00", 1)[0].strip("\\/")
        return rel
    except Exception:
        return ""


def _discover_xbox_entries() -> list[GameCatalogEntry]:
    entries: list[GameCatalogEntry] = []
    seen_roots: set[str] = set()
    for drive in _list_fixed_drive_roots():
        candidates: list[str] = []
        gr_file = os.path.join(drive, ".GamingRoot")
        if os.path.isfile(gr_file):
            rel = _parse_gaming_root_folder(gr_file)
            if rel:
                candidates.append(os.path.join(drive, rel))
        candidates.append(os.path.join(drive, "XboxGames"))

        for xbox_root in candidates:
            norm = normalize_win_path(xbox_root)
            if not norm or norm in seen_roots or not os.path.isdir(xbox_root):
                continue
            seen_roots.add(norm)
            try:
                with os.scandir(xbox_root) as it:
                    for de in it:
                        if not de.is_dir():
                            continue
                        content_dir = os.path.join(de.path, "Content")
                        cfg_path = os.path.join(content_dir, "MicrosoftGame.config")
                        if os.path.isfile(cfg_path):
                            try:
                                text = Path(cfg_path).read_text(encoding="utf-8", errors="ignore")
                            except OSError:
                                continue
                            entries.extend(parse_xbox_microsoft_game_config(text, content_dir))
                        elif os.path.isdir(content_dir):
                            entries.append(
                                GameCatalogEntry(
                                    display_name=de.name,
                                    source="xbox",
                                    install_dir=content_dir,
                                    is_verified_storefront=True,
                                    strong_game_flag=True,
                                )
                            )
            except OSError:
                continue
    return entries


def _discover_riot_entries() -> list[GameCatalogEntry]:
    program_data = os.environ.get("ProgramData") or r"C:\ProgramData"
    riot_dir = os.path.join(program_data, "Riot Games")
    if not os.path.isdir(riot_dir):
        return []
    entries: list[GameCatalogEntry] = []
    seen_dirs: set[str] = set()

    installs_json = os.path.join(riot_dir, "RiotClientInstalls.json")
    if os.path.isfile(installs_json):
        try:
            text = Path(installs_json).read_text(encoding="utf-8", errors="ignore")
            for d in parse_riot_client_installs_json(text):
                norm = normalize_win_path(d)
                if norm and norm not in seen_dirs and "riot client" not in norm:
                    seen_dirs.add(norm)
                    entries.append(
                        GameCatalogEntry(
                            display_name=Path(d).name or "Riot Game",
                            source="riot",
                            install_dir=d,
                            is_verified_storefront=True,
                            strong_game_flag=True,
                        )
                    )
        except OSError:
            pass

    meta_dir = os.path.join(riot_dir, "Metadata")
    if os.path.isdir(meta_dir):
        try:
            with os.scandir(meta_dir) as it:
                for sub in it:
                    if not sub.is_dir() or not sub.name.lower().endswith(".live"):
                        continue
                    try:
                        with os.scandir(sub.path) as sub_it:
                            for f in sub_it:
                                if not f.name.lower().endswith(".product_settings.yaml"):
                                    continue
                                text = Path(f.path).read_text(encoding="utf-8", errors="ignore")
                                inst = parse_riot_product_settings_yaml(text)
                                if not inst:
                                    continue
                                norm = normalize_win_path(inst)
                                if norm and norm not in seen_dirs and "riot client" not in norm:
                                    seen_dirs.add(norm)
                                    entries.append(
                                        GameCatalogEntry(
                                            display_name=Path(inst).name or sub.name,
                                            source="riot",
                                            install_dir=inst,
                                            is_verified_storefront=True,
                                            strong_game_flag=True,
                                        )
                                    )
                    except OSError:
                        continue
        except OSError:
            pass
    return entries


def _discover_battlenet_entries() -> list[GameCatalogEntry]:
    program_data = os.environ.get("ProgramData") or r"C:\ProgramData"
    db_path = os.path.join(program_data, "Battle.net", "Agent", "product.db")
    if not os.path.isfile(db_path):
        return []
    try:
        raw = Path(db_path).read_bytes()
    except OSError:
        return []
    entries: list[GameCatalogEntry] = []
    for d in parse_battlenet_product_db(raw):
        if os.path.isdir(d):
            entries.append(
                GameCatalogEntry(
                    display_name=Path(d).name or "Battle.net Game",
                    source="battlenet",
                    install_dir=d,
                    is_verified_storefront=True,
                    strong_game_flag=True,
                )
            )
    return entries


def _discover_registry_storefront_entries() -> list[GameCatalogEntry]:
    """发现 Ubisoft / EA / GOG / WeGame / HoYoPlay 及已知游戏厂商卸载注册表中的安装目录。"""
    if winreg is None:
        return []
    entries: list[GameCatalogEntry] = []

    # Ubisoft Connect
    for sub_root in (
        r"SOFTWARE\WOW6432Node\Ubisoft\Launcher\Installs",
        r"SOFTWARE\Ubisoft\Launcher\Installs",
    ):
        for sub in _reg_enum_subkeys(winreg.HKEY_LOCAL_MACHINE, sub_root):
            inst = _reg_read_str(winreg.HKEY_LOCAL_MACHINE, f"{sub_root}\\{sub}", "InstallDir")
            if inst:
                entries.append(
                    GameCatalogEntry(
                        display_name=Path(inst).name or f"Ubisoft {sub}",
                        source="ubisoft",
                        install_dir=inst,
                        is_verified_storefront=True,
                        strong_game_flag=True,
                    )
                )

    # EA App / Origin
    for sub_root in (
        r"SOFTWARE\EA Games",
        r"SOFTWARE\WOW6432Node\EA Games",
        r"SOFTWARE\Electronic Arts",
        r"SOFTWARE\WOW6432Node\Electronic Arts",
    ):
        for sub in _reg_enum_subkeys(winreg.HKEY_LOCAL_MACHINE, sub_root):
            if _is_launcher_app_name(sub):
                continue
            inst = _reg_read_str(winreg.HKEY_LOCAL_MACHINE, f"{sub_root}\\{sub}", "Install Dir")
            if inst:
                entries.append(
                    GameCatalogEntry(
                        display_name=sub,
                        source="ea",
                        install_dir=inst,
                        is_verified_storefront=True,
                        strong_game_flag=True,
                    )
                )

    # GOG Galaxy
    for sub_root in (r"SOFTWARE\WOW6432Node\GOG.com\Games", r"SOFTWARE\GOG.com\Games"):
        for sub in _reg_enum_subkeys(winreg.HKEY_LOCAL_MACHINE, sub_root):
            full_key = f"{sub_root}\\{sub}"
            inst = _reg_read_str(winreg.HKEY_LOCAL_MACHINE, full_key, "path")
            exe = _reg_read_str(winreg.HKEY_LOCAL_MACHINE, full_key, "exe")
            name = _reg_read_str(winreg.HKEY_LOCAL_MACHINE, full_key, "gameName") or sub
            if inst or exe:
                entries.append(
                    GameCatalogEntry(
                        display_name=name,
                        source="gog",
                        install_dir=inst,
                        exe_path=exe,
                        is_verified_storefront=True,
                        strong_game_flag=True,
                    )
                )

    # WeGame (Tencent)
    for root, sub_root in (
        (winreg.HKEY_CURRENT_USER, r"Software\Tencent\WeGame\rail_apps"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Tencent\WeGame\rail_apps"),
    ):
        for sub in _reg_enum_subkeys(root, sub_root):
            full_key = f"{sub_root}\\{sub}"
            inst = (
                _reg_read_str(root, full_key, "install_path")
                or _reg_read_str(root, full_key, "InstallPath")
                or _reg_read_str(root, full_key, "Path")
            )
            name = _reg_read_str(root, full_key, "name") or Path(inst).name or sub
            if inst and not _is_launcher_app_name(name):
                entries.append(
                    GameCatalogEntry(
                        display_name=name,
                        source="wegame",
                        install_dir=inst,
                        is_verified_storefront=True,
                        strong_game_flag=True,
                    )
                )

    # HoYoPlay / miHoYo / Cognosphere 注册表游戏目录
    for sub_root in (
        r"Software\miHoYo",
        r"Software\Cognosphere",
        r"Software\HoYoPlay",
    ):
        for sub in _reg_enum_subkeys(winreg.HKEY_CURRENT_USER, sub_root):
            if _is_launcher_app_name(sub):
                continue
            full_key = f"{sub_root}\\{sub}"
            inst = (
                _reg_read_str(winreg.HKEY_CURRENT_USER, full_key, "InstallPath")
                or _reg_read_str(winreg.HKEY_CURRENT_USER, full_key, "GameInstallPath")
                or _reg_read_str(winreg.HKEY_CURRENT_USER, full_key, "MIHOYOSDK_INSTALL_PATH")
            )
            if inst:
                entries.append(
                    GameCatalogEntry(
                        display_name=sub,
                        source="hoyoplay",
                        install_dir=inst,
                        is_verified_storefront=True,
                        strong_game_flag=True,
                    )
                )

    # 标准 Uninstall 分支：补充 Battle.net / WeGame / HoYoPlay / 独立安装器游戏
    uninstall_hives = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
        ),
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for root, hive in uninstall_hives:
        for sub in _reg_enum_subkeys(root, hive):
            full_key = f"{hive}\\{sub}"
            display_name = _reg_read_str(root, full_key, "DisplayName")
            if not display_name or _is_launcher_app_name(display_name) or _is_non_game_catalog_title(display_name):
                continue
            publisher = _reg_read_str(root, full_key, "Publisher").lower()
            sub_low = sub.lower()
            matched_pub = any(k in publisher for k in _KNOWN_GAME_PUBLISHER_KEYWORDS)
            is_hoyo_key = sub_low.startswith(("hyp_", "mihoyo", "genshin", "starrail", "zzz", "nap_"))
            is_wegame_key = "wegame" in sub_low or "rail_app" in sub_low
            if not (matched_pub or is_hoyo_key or is_wegame_key):
                continue

            inst_loc = _reg_read_str(root, full_key, "InstallLocation") or _reg_read_str(
                root, full_key, "InstallPath"
            )
            icon_dir, icon_exe = _extract_dir_from_icon_or_path(
                _reg_read_str(root, full_key, "DisplayIcon")
            )
            install_dir = inst_loc or icon_dir
            if not install_dir:
                continue
            norm_dir = normalize_win_path(install_dir)
            # 过滤纯盘符根目录或系统公共目录，防止大范围误匹配
            if len(norm_dir) <= 3 or norm_dir.endswith(("\\program files", "\\program files (x86)")):
                continue
            source = (
                "hoyoplay"
                if (is_hoyo_key or "mihoyo" in publisher or "cognosphere" in publisher or "hoyoverse" in publisher)
                else "wegame"
                if (is_wegame_key or "tencent" in publisher or "wegame" in publisher)
                else "battlenet"
                if "blizzard" in publisher
                else "storefront_uninstall"
            )
            entries.append(
                GameCatalogEntry(
                    display_name=display_name,
                    source=source,
                    install_dir=install_dir,
                    exe_path=icon_exe,
                    is_verified_storefront=True,
                    strong_game_flag=True,
                )
            )
    return entries


def _discover_game_config_store_entries() -> list[GameCatalogEntry]:
    """读取 Windows GameDVR/FSO 维护的 HKCU\\System\\GameConfigStore\\Children 记录。"""
    if winreg is None:
        return []
    base = r"System\GameConfigStore\Children"
    entries: list[GameCatalogEntry] = []
    for sub in _reg_enum_subkeys(winreg.HKEY_CURRENT_USER, base):
        full_key = f"{base}\\{sub}"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, full_key) as key:
                def _q(name: str, default=None):
                    try:
                        val, _ = winreg.QueryValueEx(key, name)
                        return val
                    except OSError:
                        return default

                matched_exe = str(_q("MatchedExeFullPath", "") or "").strip()
                parent_dir = str(_q("ExeParentDirectory", "") or "").strip()
                display_name = str(_q("DisplayName", "") or "").strip()
                title_id = str(_q("TitleId", "") or "").strip()
                is_game_val = _q("IsGame", None)
        except OSError:
            continue

        if not matched_exe and not parent_dir:
            continue
        if _is_non_game_catalog_title(display_name) or _is_launcher_app_name(display_name):
            continue
        norm_parent = normalize_win_path(parent_dir) if parent_dir else ""
        if not matched_exe:
            if "\\" in norm_parent:
                if len(norm_parent) <= 3 or norm_parent.endswith(
                    ("\\program files", "\\program files (x86)", "\\windows", "\\system32")
                ):
                    continue
            elif not _is_usable_bare_parent_dir(norm_parent):
                continue
        # TitleId 或 IsGame=1 表示 Windows 游戏库已明确认定该程序为游戏，置信度高于普通记录
        strong_flag = bool(
            (isinstance(is_game_val, int) and is_game_val == 1) or bool(title_id)
        )
        entries.append(
            GameCatalogEntry(
                display_name=display_name or (parent_dir if not matched_exe else ""),
                source="game_config_store",
                install_dir=parent_dir if not matched_exe else "",
                exe_path=matched_exe,
                is_verified_storefront=False,
                strong_game_flag=strong_flag if matched_exe else False,
            )
        )
    return entries


def discover_installed_game_catalog() -> GameCatalog:
    """一次性安全汇聚各商店清单与 Windows GameConfigStore（单源异常不影响其他源）。"""
    if sys.platform != "win32":
        return GameCatalog()
    entries: list[GameCatalogEntry] = []
    for fn in (
        _discover_steam_entries,
        _discover_epic_entries,
        _discover_xbox_entries,
        _discover_riot_entries,
        _discover_battlenet_entries,
        _discover_registry_storefront_entries,
        _discover_game_config_store_entries,
    ):
        try:
            entries.extend(fn())
        except Exception:
            continue
    return GameCatalog(entries)


class GameCatalogCache:
    """带惰性刷新周期的线程安全游戏目录缓存。"""

    def __init__(
        self,
        *,
        ttl_sec: float = _CATALOG_DEFAULT_TTL_S,
        loader: Optional[Callable[[], GameCatalog]] = None,
    ) -> None:
        self._ttl_sec = max(30.0, float(ttl_sec))
        self._loader = loader or discover_installed_game_catalog
        self._lock = threading.Lock()
        self._catalog: Optional[GameCatalog] = None
        self._loaded_mono: float = 0.0

    def get(self, *, force_refresh: bool = False) -> GameCatalog:
        now = time.monotonic()
        with self._lock:
            if (
                not force_refresh
                and self._catalog is not None
                and (now - self._loaded_mono) < self._ttl_sec
            ):
                return self._catalog
        loaded = self._loader()
        with self._lock:
            self._catalog = loaded
            self._loaded_mono = time.monotonic()
            return self._catalog


# ==================== 磁盘静态引擎与 PE 导入表指纹（零 OpenProcess） ====================


@dataclass(frozen=True)
class StaticExeFingerprint:
    """目标可执行文件的只读静态磁盘指纹，无需 OpenProcess / VM_READ。"""

    has_engine_marker: bool = False
    engine_markers: tuple[str, ...] = ()
    pe_graphics_imports: bool = False
    pe_game_io_imports: bool = False
    is_electron_or_cef: bool = False


def inspect_pe_imports(exe_path: str) -> frozenset[str]:
    """轻量纯 Python PE 静态导入表解析器（仅读取头部与导入目录，严格有界防大文件卡顿）。"""
    if not exe_path or not os.path.isfile(exe_path):
        return frozenset()
    try:
        file_size = os.path.getsize(exe_path)
        if file_size < 128:
            return frozenset()
        with open(exe_path, "rb") as fp:
            dos = fp.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return frozenset()
            pe_offset = struct.unpack_from("<I", dos, 60)[0]
            if pe_offset <= 0 or pe_offset + 24 >= file_size:
                return frozenset()

            fp.seek(pe_offset)
            pe_hdr = fp.read(24)
            if len(pe_hdr) < 24 or pe_hdr[:4] != b"PE\x00\x00":
                return frozenset()
            num_sections = struct.unpack_from("<H", pe_hdr, 6)[0]
            opt_size = struct.unpack_from("<H", pe_hdr, 20)[0]
            if num_sections <= 0 or num_sections > _PE_MAX_SECTIONS or opt_size < 96:
                return frozenset()

            opt = fp.read(min(opt_size, 512))
            if len(opt) < 96:
                return frozenset()
            magic = struct.unpack_from("<H", opt, 0)[0]
            if magic == 0x10B:  # PE32
                dd_offset = 96
            elif magic == 0x20B:  # PE32+
                dd_offset = 112
            else:
                return frozenset()
            # DataDirectory[1] 为 Import Table (offset +8, size +12)
            if len(opt) < dd_offset + 16:
                return frozenset()
            import_rva, import_size = struct.unpack_from("<II", opt, dd_offset + 8)
            if import_rva == 0 or import_size == 0:
                return frozenset()

            fp.seek(pe_offset + 24 + opt_size)
            sec_raw = fp.read(num_sections * 40)
            if len(sec_raw) < num_sections * 40:
                return frozenset()

            sections: list[tuple[int, int, int, int]] = []
            for i in range(num_sections):
                off = i * 40
                vsize, vaddr, raw_sz, raw_ptr = struct.unpack_from("<IIII", sec_raw, off + 8)
                span = max(vsize, raw_sz)
                if span > 0:
                    sections.append((vaddr, vaddr + span, raw_ptr, raw_sz))

            def _rva_to_offset(rva: int) -> Optional[int]:
                for va_start, va_end, raw_ptr, raw_sz in sections:
                    if va_start <= rva < va_end:
                        delta = rva - va_start
                        if delta < raw_sz:
                            pos = raw_ptr + delta
                            return pos if pos < file_size else None
                return None

            imp_file_off = _rva_to_offset(import_rva)
            if imp_file_off is None:
                return frozenset()

            max_desc = min(_PE_MAX_IMPORTS, max(1, (import_size // 20) + 1))
            fp.seek(imp_file_off)
            desc_buf = fp.read(max_desc * 20)
            names: set[str] = set()
            for i in range(len(desc_buf) // 20):
                orig_first, _ts, _fwd, name_rva, first_thunk = struct.unpack_from(
                    "<IIIII", desc_buf, i * 20
                )
                if orig_first == 0 and name_rva == 0 and first_thunk == 0:
                    break
                if name_rva == 0:
                    continue
                name_off = _rva_to_offset(name_rva)
                if name_off is None:
                    continue
                fp.seek(name_off)
                raw_name = fp.read(128).split(b"\x00", 1)[0]
                if raw_name:
                    try:
                        decoded = raw_name.decode("ascii", errors="ignore").strip().lower()
                        if decoded:
                            names.add(decoded)
                    except Exception:
                        continue
            return frozenset(names)
    except OSError:
        return frozenset()


def _scan_dir_for_markers(
    directory: str,
    exe_stem_low: str,
    *,
    is_exe_dir: bool,
) -> tuple[set[str], bool]:
    """扫描单个目录内是否存在游戏引擎/SDK/反作弊特征或 Electron/CEF 特征。"""
    markers: set[str] = set()
    has_electron_cef = False
    if not directory or not os.path.isdir(directory):
        return (markers, False)
    try:
        with os.scandir(directory) as it:
            for idx, entry in enumerate(it):
                if idx >= _DIR_SCAN_LIMIT:
                    break
                name_low = entry.name.lower()
                if entry.is_file(follow_symlinks=False):
                    if name_low in _ON_DISK_STRONG_FILES:
                        markers.add(name_low)
                    elif name_low.startswith(_ON_DISK_STRONG_PREFIXES):
                        markers.add(name_low)
                    elif is_exe_dir and name_low.endswith(".pck") and exe_stem_low:
                        # Godot 游戏典型结构：与 exe 同名的 .pck 资源包
                        if name_low == f"{exe_stem_low}.pck":
                            markers.add("godot_pck")
                    if is_exe_dir and name_low in _ELECTRON_CEF_FILES:
                        has_electron_cef = True
                elif entry.is_dir(follow_symlinks=False):
                    if name_low in _ON_DISK_STRONG_DIR_NAMES:
                        markers.add(name_low)
                    elif name_low.endswith("_data"):
                        # Unity 游戏典型目录：<Game>_Data/Managed 或 il2cpp_data 或 globalgamemanagers
                        p_dir = entry.path
                        if (
                            os.path.isdir(os.path.join(p_dir, "Managed"))
                            or os.path.isdir(os.path.join(p_dir, "il2cpp_data"))
                            or os.path.isfile(os.path.join(p_dir, "globalgamemanagers"))
                            or os.path.isfile(os.path.join(p_dir, "data.unity3d"))
                        ):
                            markers.add("unity_data_dir")
                    elif name_low == "content":
                        if os.path.isdir(os.path.join(entry.path, "Paks")):
                            markers.add("unreal_content_paks")
                    elif name_low == "engine":
                        if os.path.isdir(os.path.join(entry.path, "Binaries")):
                            markers.add("unreal_engine_binaries")
                    elif is_exe_dir and name_low == "resources":
                        if os.path.isfile(os.path.join(entry.path, "app.asar")):
                            has_electron_cef = True
    except OSError:
        pass
    return (markers, has_electron_cef)


def inspect_exe_on_disk(exe_path: str) -> StaticExeFingerprint:
    """结合同目录/两级父目录结构与 PE 静态导入表提取游戏指纹，零 OpenProcess 权限需求。"""
    if not exe_path or not os.path.isfile(exe_path):
        return StaticExeFingerprint()

    exe_dir = os.path.dirname(exe_path)
    exe_stem_low = Path(exe_path).stem.lower()
    markers: set[str] = set()

    dir_markers, has_electron_cef = _scan_dir_for_markers(
        exe_dir, exe_stem_low, is_exe_dir=True
    )
    markers.update(dir_markers)

    # 向上检查最多 2 级父目录（覆盖 Unreal <Game>\Binaries\Win64\*.exe 布局）
    cur_dir = exe_dir
    for _ in range(2):
        parent = os.path.dirname(cur_dir)
        if not parent or parent == cur_dir or len(parent) <= 3:
            break
        parent_low = normalize_win_path(parent)
        # 避免扫到公共安装根目录或用户公共目录造成误判（如 C:\Program Files、AppData、D:\Games）
        if parent_low.endswith(
            (
                "\\program files",
                "\\program files (x86)",
                "\\programdata",
                "\\users",
                "\\windows",
                "\\appdata",
                "\\appdata\\local",
                "\\appdata\\roaming",
                "\\appdata\\local\\programs",
                "\\desktop",
                "\\downloads",
                "\\games",
                "\\steamapps\\common",
                "\\xboxgames",
            )
        ):
            break
        cur_dir = parent
        p_markers, _ = _scan_dir_for_markers(cur_dir, exe_stem_low, is_exe_dir=False)
        markers.update(p_markers)

    pe_imports = inspect_pe_imports(exe_path)
    pe_graphics = bool(pe_imports & _PE_GRAPHICS_DLLS)
    pe_game_io = bool(pe_imports & _PE_GAME_IO_DLLS) or any(
        imp.startswith(_PE_GAME_IO_PREFIXES) for imp in pe_imports
    )
    if pe_imports & _ON_DISK_STRONG_FILES:
        markers.update(pe_imports & _ON_DISK_STRONG_FILES)

    # 仅在没有强游戏引擎特征时才将含 libcef/chrome_elf/app.asar 的目录标记为 Electron/CEF 桌面端，
    # 避免误伤自带内置公告浏览器的游戏本体目录。
    is_electron_or_cef = bool(has_electron_cef and not markers)
    return StaticExeFingerprint(
        has_engine_marker=bool(markers),
        engine_markers=tuple(sorted(markers)),
        pe_graphics_imports=pe_graphics,
        pe_game_io_imports=pe_game_io,
        is_electron_or_cef=is_electron_or_cef,
    )


class StaticFingerprintCache:
    """按 (exe_path_low, mtime_ns) 缓存磁盘静态指纹，避免每轮重复磁盘 I/O。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, int], StaticExeFingerprint] = {}

    def get(self, exe_path: str) -> StaticExeFingerprint:
        if not exe_path:
            return StaticExeFingerprint()
        try:
            st = os.stat(exe_path)
            key = (normalize_win_path(exe_path), int(st.st_mtime_ns))
        except OSError:
            return StaticExeFingerprint()

        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                return cached

        fp = inspect_exe_on_disk(exe_path)
        with self._lock:
            if len(self._cache) >= _STATIC_FP_CACHE_MAX:
                self._cache.clear()
            self._cache[key] = fp
        return fp


# ==================== Windows WDDM PDH GPU 信号采样（零提权/抗反作弊） ====================


@dataclass(frozen=True)
class ProcessGpuMetrics:
    """单个进程在 WDDM PDH 中的 GPU 显存与 3D 引擎活跃度快照。"""

    dedicated_mb: float = 0.0
    local_mb: float = 0.0
    util_3d_pct: float = 0.0

    @property
    def vram_mb(self) -> float:
        return max(self.dedicated_mb, self.local_mb)

    @property
    def is_actively_rendering_3d(self) -> bool:
        """用于无可见窗口的 Layer 1 提前命中，要求真实 3D 引擎活跃渲染而非静态常驻显存。"""
        return self.util_3d_pct >= 5.0 or (self.util_3d_pct >= 2.0 and self.vram_mb >= 200.0)

    @property
    def is_strong_3d(self) -> bool:
        return (
            self.util_3d_pct >= 5.0
            or self.vram_mb >= 200.0
            or (self.util_3d_pct >= 2.0 and self.vram_mb >= 100.0)
        )

    @property
    def is_active_3d(self) -> bool:
        return self.util_3d_pct >= 2.0 or self.vram_mb >= 120.0


def parse_pdh_pid(instance_name: str) -> int:
    """从 PDH GPU 计数器实例名（如 pid_1234_luid_...）解析 PID。"""
    match = _PDH_PID_RE.search(instance_name or "")
    if not match:
        return 0
    try:
        return int(match.group(1))
    except ValueError:
        return 0


if sys.platform == "win32":
    try:
        _pdh: Optional[ctypes.WinDLL] = ctypes.WinDLL("pdh", use_last_error=True)
    except OSError:
        _pdh = None

    class _PDH_FMT_COUNTERVALUE_UNION(ctypes.Union):
        _fields_ = [
            ("longValue", ctypes.c_long),
            ("doubleValue", ctypes.c_double),
            ("largeValue", ctypes.c_longlong),
            ("AnsiStringValue", ctypes.c_char_p),
            ("WideStringValue", wintypes.LPWSTR),
        ]

    class _PDH_FMT_COUNTERVALUE(ctypes.Structure):
        _fields_ = [
            ("CStatus", wintypes.DWORD),
            ("u", _PDH_FMT_COUNTERVALUE_UNION),
        ]

    class _PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
        _fields_ = [
            ("szName", wintypes.LPWSTR),
            ("FmtValue", _PDH_FMT_COUNTERVALUE),
        ]

    _PDH_HQUERY = ctypes.c_void_p
    _PDH_HCOUNTER = ctypes.c_void_p
    _PDH_FMT_DOUBLE = 0x00000200
    _PDH_FMT_LARGE = 0x00000400
    _PDH_FMT_NOCAP100 = 0x00008000
    _PDH_MORE_DATA = 0x800007D2

    if _pdh is not None:
        _pdh.PdhOpenQueryW.argtypes = [
            wintypes.LPCWSTR,
            ctypes.c_void_p,
            ctypes.POINTER(_PDH_HQUERY),
        ]
        _pdh.PdhOpenQueryW.restype = wintypes.DWORD
        _pdh.PdhAddEnglishCounterW.argtypes = [
            _PDH_HQUERY,
            wintypes.LPCWSTR,
            ctypes.c_void_p,
            ctypes.POINTER(_PDH_HCOUNTER),
        ]
        _pdh.PdhAddEnglishCounterW.restype = wintypes.DWORD
        _pdh.PdhCollectQueryData.argtypes = [_PDH_HQUERY]
        _pdh.PdhCollectQueryData.restype = wintypes.DWORD
        _pdh.PdhGetFormattedCounterArrayW.argtypes = [
            _PDH_HCOUNTER,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        _pdh.PdhGetFormattedCounterArrayW.restype = wintypes.DWORD
        _pdh.PdhCloseQuery.argtypes = [_PDH_HQUERY]
        _pdh.PdhCloseQuery.restype = wintypes.DWORD
else:
    _pdh = None


class PdhGpuMonitor:
    """持久化 WDDM PDH GPU 查询器，使用英文计数器名兼容中文系统且全程零 OpenProcess。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._query: Optional[ctypes.c_void_p] = None
        self._c_dedicated: Optional[ctypes.c_void_p] = None
        self._c_local: Optional[ctypes.c_void_p] = None
        self._c_eng3d: Optional[ctypes.c_void_p] = None
        self._primed: bool = False
        self._disabled: bool = False

    def _ensure_open_locked(self) -> bool:
        if self._disabled or sys.platform != "win32" or _pdh is None:
            return False
        if self._query is not None:
            return True
        try:
            hq = _PDH_HQUERY()
            if _pdh.PdhOpenQueryW(None, None, ctypes.byref(hq)) != 0 or not hq.value:
                self._disabled = True
                return False

            c_ded = _PDH_HCOUNTER()
            c_loc = _PDH_HCOUNTER()
            c_eng = _PDH_HCOUNTER()
            ok_ded = (
                _pdh.PdhAddEnglishCounterW(
                    hq, r"\GPU Process Memory(*)\Dedicated Usage", None, ctypes.byref(c_ded)
                )
                == 0
            )
            ok_loc = (
                _pdh.PdhAddEnglishCounterW(
                    hq, r"\GPU Process Memory(*)\Local Usage", None, ctypes.byref(c_loc)
                )
                == 0
            )
            ok_eng = (
                _pdh.PdhAddEnglishCounterW(
                    hq, r"\GPU Engine(*engtype_3D)\Utilization Percentage", None, ctypes.byref(c_eng)
                )
                == 0
            )
            if not (ok_ded or ok_loc or ok_eng):
                _pdh.PdhCloseQuery(hq)
                self._disabled = True
                return False

            self._query = hq
            self._c_dedicated = c_ded if ok_ded else None
            self._c_local = c_loc if ok_loc else None
            self._c_eng3d = c_eng if ok_eng else None
            self._primed = False
            return True
        except Exception:
            self._disabled = True
            return False

    @staticmethod
    def _read_counter_array(counter: Optional[ctypes.c_void_p], fmt: int) -> list[tuple[int, float]]:
        if counter is None or _pdh is None:
            return []
        buf_size = wintypes.DWORD(0)
        count = wintypes.DWORD(0)
        st = _pdh.PdhGetFormattedCounterArrayW(
            counter, fmt, ctypes.byref(buf_size), ctypes.byref(count), None
        )
        if st != _PDH_MORE_DATA or buf_size.value == 0:
            return []
        buf = (ctypes.c_byte * buf_size.value)()
        st = _pdh.PdhGetFormattedCounterArrayW(
            counter, fmt, ctypes.byref(buf_size), ctypes.byref(count), ctypes.byref(buf)
        )
        if st != 0 or count.value == 0:
            return []
        arr = ctypes.cast(buf, ctypes.POINTER(_PDH_FMT_COUNTERVALUE_ITEM_W))
        is_large = bool(fmt & _PDH_FMT_LARGE)
        results: list[tuple[int, float]] = []
        for i in range(int(count.value)):
            item = arr[i]
            # PDH_CSTATUS_VALID_DATA (0) / PDH_CSTATUS_NEW_DATA (1)
            if item.FmtValue.CStatus not in (0, 1):
                continue
            val = float(item.FmtValue.u.largeValue if is_large else item.FmtValue.u.doubleValue)
            if val <= 0.0:
                continue
            pid = parse_pdh_pid(item.szName or "")
            if pid > 4:
                results.append((pid, val))
        return results

    def sample(self) -> dict[int, ProcessGpuMetrics]:
        """采集各 PID 当前 GPU 专用/本地显存（MB）与 3D 引擎占用率（%）。"""
        with self._lock:
            if not self._ensure_open_locked():
                return {}
            assert self._query is not None and _pdh is not None
            try:
                if _pdh.PdhCollectQueryData(self._query) != 0:
                    return {}
                ded_by_pid: dict[int, float] = {}
                loc_by_pid: dict[int, float] = {}
                eng_by_pid: dict[int, float] = {}

                for pid, raw_bytes in self._read_counter_array(self._c_dedicated, _PDH_FMT_LARGE):
                    ded_by_pid[pid] = ded_by_pid.get(pid, 0.0) + (raw_bytes / (1024.0 * 1024.0))
                for pid, raw_bytes in self._read_counter_array(self._c_local, _PDH_FMT_LARGE):
                    loc_by_pid[pid] = loc_by_pid.get(pid, 0.0) + (raw_bytes / (1024.0 * 1024.0))
                if self._primed:
                    for pid, pct in self._read_counter_array(
                        self._c_eng3d, _PDH_FMT_DOUBLE | _PDH_FMT_NOCAP100
                    ):
                        eng_by_pid[pid] = eng_by_pid.get(pid, 0.0) + pct
                self._primed = True

                all_pids = set(ded_by_pid) | set(loc_by_pid) | set(eng_by_pid)
                return {
                    pid: ProcessGpuMetrics(
                        dedicated_mb=ded_by_pid.get(pid, 0.0),
                        local_mb=loc_by_pid.get(pid, 0.0),
                        util_3d_pct=eng_by_pid.get(pid, 0.0),
                    )
                    for pid in all_pids
                }
            except Exception:
                return {}

    def close(self) -> None:
        """关闭持久化 PDH 查询句柄，释放系统性能计数器资源。"""
        with self._lock:
            hq = self._query
            self._query = None
            self._c_dedicated = None
            self._c_local = None
            self._c_eng3d = None
            self._primed = False
            if hq is not None and _pdh is not None:
                try:
                    _pdh.PdhCloseQuery(hq)
                except Exception:
                    pass
