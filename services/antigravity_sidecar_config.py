"""桌宠 Sidecar 注册文件操作。清理工具与桥接共用，仅依赖标准库。"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time


SIDECAR_NAME = "gemini-desktop-pet-bridge"


@contextmanager
def _registration_lock(directory: Path):
    """串行化桌宠与清理工具的读改写，不在宿主配置中遗留锁文件。"""
    if os.name == "nt":
        from services.win32_ipc import Win32Mutex

        mutex = Win32Mutex("GeminiDesktopPet_SidecarRegistration")
        deadline = time.monotonic() + 1.0
        while not mutex.acquire():
            mutex.release()
            if time.monotonic() >= deadline:
                raise TimeoutError("配置正在使用中")
            time.sleep(0.025)
        try:
            yield
        finally:
            mutex.release()
    else:
        import fcntl

        fd = os.open(directory, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def is_link_or_junction(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _registration_folder(directory: Path) -> Path:
    folder = directory / "sidecars" / SIDECAR_NAME
    # 不能跟随注册目录内的链接或 Windows 目录联接去写入、清理其他位置。
    for path in (directory / "config.json", folder.parent, folder, folder / "sidecar.json"):
        try:
            linked = is_link_or_junction(path)
        except FileNotFoundError:
            continue
        if linked:
            raise ValueError("配置路径包含链接")
    return folder


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _encoded_json(data: dict) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def atomic_write_json(
    path: Path, data: dict | bytes, *, expected: bytes | None = None, check_previous: bool = False
) -> None:
    """同目录临时文件写完再替换，读者不会看到半份配置或端点。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_encoded_json(data) if isinstance(data, dict) else data)
            stream.flush()
            os.fsync(stream.fileno())
        if not check_previous:
            os.replace(name, path)
        elif expected is None:
            # 首次创建也不能覆盖在此期间由宿主新建的文件。
            if os.name == "nt":
                os.rename(name, path)
            else:
                os.link(name, path)
        else:
            # 宿主不参与桌宠互斥锁。临替换前复核，Windows 上必须先关闭读取句柄。
            if _read_bytes(path) != expected:
                raise ValueError("Antigravity 配置已变更，请重试")
            os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _unique_object(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("配置存在重复键")
    return obj


def _invalid_number(_value: str):
    raise ValueError("配置包含非法数值")


_DECODER = json.JSONDecoder(object_pairs_hook=_unique_object, parse_constant=_invalid_number)


def _edit_member(text: str, keys: tuple[str, ...], value: str | None) -> str:
    """在已验证的 JSON 对象内定位成员。保留其他字段原文，避免浮点精度、转义和格式变化。"""
    def skip_space(index: int) -> int:
        while text[index] in " \r\n\t":
            index += 1
        return index

    start = skip_space(text.index("{") + 1)
    comma = None
    while text[start] != "}":
        key, end = _DECODER.raw_decode(text, start)
        pos = skip_space(skip_space(end) + 1)
        _, end = _DECODER.raw_decode(text, pos)
        delimiter = skip_space(end)
        if key == keys[0]:
            if len(keys) > 1:
                value = _edit_member(text[pos:end], keys[1:], value)
            if value is not None:
                return text[:pos] + value + text[end:]
            if text[delimiter] == ",":
                return text[:start] + text[delimiter + 1:]
            return text[:comma if comma is not None else start] + text[end:]
        if text[delimiter] == "}":
            start = delimiter
            break
        comma = delimiter
        start = skip_space(delimiter + 1)
    if value is None:
        return text
    for key in reversed(keys[1:]):
        value = "{" + json.dumps(key) + ": " + value + "}"
    prefix = "" if text[:start].rstrip().endswith("{") else ", "
    return text[:start] + prefix + json.dumps(keys[0]) + ": " + value + text[start:]


def _registration_change(previous: bytes | None, *, enable: bool) -> bytes | None:
    text = previous.decode("utf-8-sig") if previous is not None else "{}\n"
    config = _DECODER.decode(text)
    if not isinstance(config, dict) or not isinstance(config.get("sidecars", {}), dict):
        raise ValueError("无法识别 Antigravity 配置")
    sidecars = config.get("sidecars", {})
    keys = ("sidecars", SIDECAR_NAME)
    if enable:
        entry = sidecars.get(SIDECAR_NAME, {})
        if not isinstance(entry, dict):
            raise ValueError("无法识别桌宠桥接配置")
        if entry.get("enabled") is True:
            return None
        updated = _edit_member(text, (*keys, "enabled"), "true")
        config.setdefault("sidecars", {}).setdefault(SIDECAR_NAME, {})["enabled"] = True
    elif SIDECAR_NAME in sidecars:
        updated = _edit_member(text, keys, None)
        del sidecars[SIDECAR_NAME]
    else:
        return None
    # 将局部编辑的结果与预期对象比对通过后才允许落盘。
    if _DECODER.decode(updated) != config:
        raise ValueError("配置校验失败")
    return updated.encode("utf-8-sig" if previous and previous.startswith(b"\xef\xbb\xbf") else "utf-8")


def register_sidecar(config_dir: Path, command: str, args: list[str]) -> None:
    spec = {
        "display_name": "Gemini Desktop Pet",
        "description": "将桌宠实时对话中的消息发送到选定的 Antigravity 桌面会话。",
        "command": command,
        "args": args,
        "restart_policy": "always",
    }
    config_dir.mkdir(parents=True, exist_ok=True)
    with _registration_lock(config_dir):
        manifest = _registration_folder(config_dir) / "sidecar.json"
        path = config_dir / "config.json"
        previous = _read_bytes(path)
        updated = _registration_change(previous, enable=True)
        original = _read_bytes(manifest)
        changed = original is None or _DECODER.decode(original.decode("utf-8-sig")) != spec
        if changed:
            atomic_write_json(manifest, spec, expected=original, check_previous=True)
        if updated is not None:
            try:
                atomic_write_json(path, updated, expected=previous, check_previous=True)
            except (ValueError, OSError):
                # 全局配置发生冲突，回滚本次写入的清单，保留随后由其他程序写入的版本。
                if changed and _read_bytes(manifest) == _encoded_json(spec):
                    if original is None:
                        manifest.unlink()
                    else:
                        atomic_write_json(manifest, original, expected=_encoded_json(spec), check_previous=True)
                raise


def uninstall_sidecar_registration(config_dir: Path) -> Path | None:
    """先通知宿主停用，再仅删除桌宠专属注册目录。"""
    if not config_dir.exists():
        return None
    with _registration_lock(config_dir):
        folder = _registration_folder(config_dir)
        path = config_dir / "config.json"
        previous = _read_bytes(path)
        updated = _registration_change(previous, enable=False)
        if updated is not None:
            atomic_write_json(path, updated, expected=previous, check_previous=True)
        if folder.is_dir():
            for attempt in range(13):
                try:
                    shutil.rmtree(folder)
                    return folder
                except PermissionError:
                    if attempt == 12:
                        raise
                    time.sleep(0.25)
    return None
