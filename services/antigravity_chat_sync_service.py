"""读取 Antigravity 本地会话数据库，生成气泡里实时展示的同步事件。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Callable, Iterator, NamedTuple, Optional
from urllib.parse import quote

from services.app_logger import AppLogger
from services.chat_images import local_image_path, split_local_images

_CONVERSATION_DIRS = (
    Path.home() / ".gemini" / "antigravity" / "conversations",
    Path.home() / ".gemini" / "antigravity-cli" / "conversations",
)
# 会话库里的步骤类型：14 是用户输入，15 是助手回复，132 是工具调用。
_TOOL_STEP_TYPE = 132
# steps.status 终态集合：0 未指定（精简库），3 已完成，4 错误终止，5 历史归档/清理，6 用户取消，7 跳过。
# 其余非零状态（如 1 待执行、2 执行中、8 等待、9 流式生成中）均属于活跃运行中步骤。
_TERMINAL_STEP_STATUSES = (0, 3, 4, 5, 6, 7)
_STOPPED_STEP_STATUSES = (4, 6)
# 一次追赶的步数上限：落后太多说明中间被大改过，重新全解比逐段拼更稳。
_MAX_CATCHUP_STEPS = 64
# 同时生成多张图片时，先发起的可能后完成。增量读取时在最近这些步骤里找未完成的一并重解。
_IMAGE_TOOL = "generate_image"
_IMAGE_LOOKBACK = 16
# 直接展示给用户的内容；其余类型是思考、工具等过程信息。
CHAT_KINDS = ("message", "image")
# 只读连接的等锁上限：采集跑在界面线程里，宁可这一拍读不到也不能卡住界面。
_READ_TIMEOUT = 0.5
# 桌面端为每个对话单独保存标注，其中的查看时间会在切换窗口或重新聚焦时立即更新。
_ANNOTATION_MAX_BYTES = 64 * 1024
_QUOTED_TEXT = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', re.DOTALL)
_VIEW_TIME = re.compile(r"\blast_user_view_time\s*:?\s*[{<]([^}>]*)[}>]")
_TIME_FIELD = re.compile(r"\b(seconds|nanos)\s*:\s*(\d{1,19})\b")


def _is_wal_header(path: Path) -> bool:
    """检查 SQLite 文件头 18/19 字节是否为 WAL 模式（2, 2），避免打开已关闭的 WAL 库产生空边车文件。"""
    try:
        with open(path, "rb") as fh:
            header = fh.read(20)
        return len(header) >= 20 and header[18] == 2 and header[19] == 2
    except OSError:
        return False


def _open_readonly_connection(path: Path, *, timeout: float) -> sqlite3.Connection:
    """以只读方式打开会话库；已关闭且无 -wal 的 WAL 库附加 immutable=1，防止读探测在磁盘生成空 -wal/-shm。"""
    encoded = quote(path.as_posix(), safe="/:")
    uri = f"file:{encoded}?mode=ro"
    if not os.path.exists(f"{path}-wal") and _is_wal_header(path):
        uri += "&immutable=1"
    return sqlite3.connect(uri, uri=True, timeout=timeout)


@dataclass(frozen=True)
class SyncedMessage:
    role: str
    text: str
    time: str
    kind: str = "message"
    images: tuple[str, ...] = ()  # 随消息显示的本机图片路径


def sync_source_key(source_id: str, source_app: str) -> str:
    # 两个应用可能持有同名数据库。只有内部事件与工作集合使用带来源的标识。
    return f"cli:{source_id}" if source_app == "antigravity-cli" else source_id


@dataclass(frozen=True)
class SyncedConversation:
    source_id: str
    title: str
    messages: list[SyncedMessage]
    db_path: Path
    mtime_ns: int
    size: int
    is_working: bool = False
    has_running_step: bool = False
    is_completed: bool = False
    source_app: str = "antigravity"

    @property
    def sync_key(self) -> str:
        return sync_source_key(self.source_id, self.source_app)


class RecentConversation(NamedTuple):
    source_id: str
    title: str
    db_path: Path
    source_app: str


class ViewedConversation(NamedTuple):
    """用户在桌面端最近一次查看某个对话的记录。"""

    source_id: str
    time_ns: int
    stamp_ns: int  # 标注文件的写入时刻，用于区分查看时间完全相同的两条记录
    db_path: Path


def _parse_view_time(text: str) -> int:
    """从标注文本取出查看时间（纳秒）；没有或尚未写完整时返回 0。"""
    # 标题由用户自由命名，先清空引号内容，避免其中的同名文字被当成字段。
    match = _VIEW_TIME.search(_QUOTED_TEXT.sub('""', text))
    if match is None:
        return 0
    fields = dict(_TIME_FIELD.findall(match.group(1)))
    return int(fields.get("seconds", 0)) * 1_000_000_000 + int(fields.get("nanos", 0))


def last_user_time(conversation: SyncedConversation) -> float:
    """末条用户提问的时间戳；没有提问或时间未知时返回 0。"""
    for message in reversed(conversation.messages):
        if message.role == "user":
            try:
                return datetime.strptime(message.time, "%Y-%m-%dT%H:%M:%S").timestamp()
            except (ValueError, OSError, OverflowError):
                return 0.0
    return 0.0


def source_app_of(path: Path) -> str:
    # 兼容直接传入应用目录、标准 conversations 子目录及旧的自定义单目录。
    folder = path.parent
    if folder.name.casefold() == "conversations":
        folder = folder.parent
    return "antigravity-cli" if folder.name.casefold() == "antigravity-cli" else "antigravity"


def _title(first_user: str) -> str:
    return " ".join(first_user.split())[:40] or "Antigravity 对话"


@dataclass
class ConversationCache:
    """逐步骤的解析结果，让下一次只重解尾部变动的那几行。

    一条助手回复在库里始终是同一行原地 REPLACE，所以「尾部」既可能是追加，
    也可能是最后一行被改写；两种情况都从最后一个已解析的 idx 开始重解。
    """

    path: str
    rows: int  # 已解析的行数，用来判断中间是否被删改
    max_idx: int
    # 每项：(idx, step_type, status, 该步产出的消息, 该步新增的思考文本)；思考文本供全局去重集合重建。
    steps: list[tuple[int, int, int, list[SyncedMessage], tuple[str, ...]]] = field(default_factory=list)


def _read_varint(data: bytes, index: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while index < len(data):
        byte = data[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, index
        shift += 7
        if shift > 63:
            break
    raise ValueError("varint 越界")


def _iter_fields(data: bytes) -> Iterator[tuple[int, int, object]]:
    """按 protobuf 线格式遍历字段，只取定长与长度前缀两类。"""
    index = 0
    while index < len(data):
        key, index = _read_varint(data, index)
        field, wire = key >> 3, key & 0x07
        if wire == 0:
            value, index = _read_varint(data, index)
            yield field, wire, value
        elif wire == 2:
            length, index = _read_varint(data, index)
            end = index + length
            if end > len(data):
                return
            yield field, wire, data[index:end]
            index = end
        elif wire == 5:
            yield field, wire, data[index : index + 4]
            index += 4
        elif wire == 1:
            yield field, wire, data[index : index + 8]
            index += 8
        else:
            return


def _path_values(payload: bytes, path: tuple[int, ...]) -> list[bytes]:
    """按字段路径逐层取出全部长度前缀值。"""
    current: list[bytes] = [payload]
    for field in path:
        next_level: list[bytes] = []
        for data in current:
            for candidate, wire, value in _iter_fields(data):
                if candidate == field and wire == 2 and isinstance(value, bytes):
                    next_level.append(value)
        current = next_level
        if not current:
            break
    return current


def _path_text(payload: bytes, path: tuple[int, ...]) -> Optional[str]:
    """按字段路径逐层取值并解成 UTF-8 文本。"""
    for data in _path_values(payload, path):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if text.strip():
            return text
    return None


def _payload_images(
    payload: bytes, path: tuple[int, ...], *, mime_field: int, target_field: int
) -> tuple[str, ...]:
    """取出附件列表里的本机图片路径。"""
    images: list[str] = []
    try:
        for entry in _path_values(payload, path):
            mime = _path_text(entry, (mime_field,)) or ""
            image = local_image_path(_path_text(entry, (target_field,)) or "")
            if image is not None and mime.startswith("image/"):
                images.append(image)
    except ValueError:
        # 不同工具会在同一位置存放其他格式的数据，解不开只代表没有图片，不能丢掉整个步骤。
        pass
    return tuple(dict.fromkeys(images))


def _step_time(payload: bytes) -> str:
    for field, wire, value in _iter_fields(payload):
        if field != 5 or wire != 2 or not isinstance(value, bytes):
            continue
        seconds = 0
        for outer_field, outer_wire, outer_value in _iter_fields(value):
            if outer_field != 1 or outer_wire != 2 or not isinstance(outer_value, bytes):
                continue
            for inner_field, inner_wire, inner_value in _iter_fields(outer_value):
                if inner_field == 1 and inner_wire == 0 and isinstance(inner_value, int):
                    seconds = inner_value
            break
        if seconds:
            try:
                return datetime.fromtimestamp(seconds).strftime("%Y-%m-%dT%H:%M:%S")
            except (OverflowError, OSError, ValueError):
                return ""
    return ""


def _tool_event(metadata: bytes, payload: bytes, time: str) -> Optional[SyncedMessage]:
    tool_name = _path_text(metadata, (4, 2)) or "tool"
    summary = ""
    args_text = _path_text(metadata, (4, 3))
    if args_text:
        try:
            args = json.loads(args_text)
        except ValueError:
            args = None
        if isinstance(args, dict):
            summary = str(args.get("toolSummary") or args.get("CommandLine") or "").strip()

    result = _path_text(payload, (140, 2, 1)) or ""
    exit_note = ""
    exit_match = re.search(r"exited with code (-?\d+)", result)
    if exit_match:
        exit_note = f" · 退出码 {exit_match.group(1)}"
    detail = ""
    marker = "Command output:"
    if marker in result:
        detail = result.split(marker, 1)[1].strip()

    text = tool_name
    if summary:
        text += f" · {summary}"
    text += exit_note
    if detail:
        text += f"\n{detail}"
    if not text.strip():
        return None
    return SyncedMessage("system", text.strip(), time, "tool")


def _decode_step(
    step_type: object,
    metadata: object,
    payload: object,
    seen_thinking: set[str],
) -> tuple[list[SyncedMessage], list[str]]:
    """解一步；返回（产出的消息，这一步新记入去重集合的思考文本）。"""
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        return [], []
    raw_payload = bytes(payload)
    raw_metadata = bytes(metadata) if isinstance(metadata, (bytes, bytearray)) else b""
    time = _step_time(raw_payload)
    produced: list[SyncedMessage] = []
    added: list[str] = []
    if step_type == 14:
        text = (_path_text(raw_payload, (19, 2)) or _path_text(raw_payload, (19, 3)) or "").strip()
        images = _payload_images(raw_payload, (19, 9), mime_field=1, target_field=5)
        # 可以只发图片、不写文字。
        if text or images:
            produced.append(SyncedMessage("user", text, time, images=images))
    elif step_type == 15:
        thinking = _path_text(raw_payload, (20, 3))
        if thinking and thinking.strip():
            # 保留完整思维及换行；按全文去重，避免相同开头的续写被吞掉。
            cleaned = thinking.strip()
            # 同一段思考会在多个步骤里重复出现，只保留首次。
            if cleaned not in seen_thinking:
                seen_thinking.add(cleaned)
                added.append(cleaned)
                produced.append(SyncedMessage("system", cleaned, time, "thinking"))
        answer = _path_text(raw_payload, (20, 1)) or _path_text(raw_payload, (20, 8))
        answer, images = split_local_images((answer or "").strip())
        if answer or images:
            produced.append(SyncedMessage("assistant", answer, time, images=images))
    elif step_type == _TOOL_STEP_TYPE:
        event = _tool_event(raw_metadata, raw_payload, time)
        if event is not None:
            produced.append(event)
        # 生成的图片单独成条，不混进工具输出；读取图片等中间过程不在这个字段里，不会刷屏。
        images = _payload_images(raw_payload, (140, 2, 3, 10, 2), mime_field=2, target_field=1)
        if images:
            produced.append(SyncedMessage("assistant", "", time, "image", images))
    return produced, added


def _payload_status(payload: object) -> int:
    """从 step_payload 顶层 4 号 varint 字段读取步骤状态（兼容无 status 列的测试库）。"""
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        return 0
    try:
        for field_no, wire, value in _iter_fields(bytes(payload)):
            if field_no == 4 and wire == 0 and isinstance(value, int):
                return value
    except ValueError:
        return 0
    return 0


def _is_running_step_status(status: int) -> bool:
    """除明确终态与未指定外，其余状态（PENDING/RUNNING/GENERATING 等）均视为活跃运行中。"""
    return status not in _TERMINAL_STEP_STATUSES


def _reusable_prefix(
    steps: list[tuple[int, int, int, list[SyncedMessage], tuple[str, ...]]],
) -> int:
    """增量读取可以沿用的步数。末步随时会续写，之前仍在生成的图片也要重解才能拿到结果。"""
    for position in range(max(0, len(steps) - _IMAGE_LOOKBACK), len(steps)):
        _idx, _st_type, status, produced, _added = steps[position]
        if _is_running_step_status(status) and any(
            message.kind == "tool" and message.text.startswith(_IMAGE_TOOL) for message in produced
        ):
            return position
    return len(steps) - 1


def _compute_work_state(
    steps: list[tuple[int, int, int, list[SyncedMessage], tuple[str, ...]]],
    has_running_step: bool,
) -> tuple[bool, bool]:
    """判定会话工作状态，返回 (is_working, is_completed)。

    优先依据数据库显式的活跃运行状态（涵盖流式思考、流式回答与并行工具）；
    若无运行中步骤，则区分正常以助手回复结束（completed=True）、取消/错误终止（均 False）
    以及步骤衔接间隙（is_working=True, is_completed=False）。
    """
    if has_running_step:
        return True, False
    if not steps:
        return False, False
    _idx, _last_type, last_status, last_produced, _added = steps[-1]
    if last_status in _STOPPED_STEP_STATUSES:
        return False, False
    if any(msg.role == "assistant" and msg.kind == "message" for msg in last_produced):
        return False, True
    for _i, s_type, s_status, produced, _a in reversed(steps):
        if s_status in _STOPPED_STEP_STATUSES:
            return False, False
        if produced:
            last_msg = produced[-1]
            if last_msg.role == "assistant" and last_msg.kind == "message":
                return False, True
            return True, False
        # step_type=17/101 等无消息文本的上下文/元信息步骤既可能出现在提问后思考前，也可能追加在回复后，
        # 因此不直接定性，继续向前追溯最近的有效对话或执行步骤。
        if s_type in (14, 15, _TOOL_STEP_TYPE):
            return True, False
    return False, False


def _query_steps(
    connection: sqlite3.Connection, start_idx: Optional[int] = None
) -> tuple[list[tuple[int, int, int, object, object]], bool, bool]:
    """读取步骤行与是否存在活跃运行/生成中的步骤；自动兼容无 status 列的精简库结构。"""
    try:
        running_row = connection.execute(
            "select count(*) from steps where status not in (0, 3, 4, 5, 6, 7)"
        ).fetchone()
        has_running = bool(running_row and int(running_row[0] or 0) > 0)
        if start_idx is None:
            raw_rows = connection.execute(
                "select idx, step_type, status, metadata, step_payload from steps order by idx"
            ).fetchall()
        else:
            raw_rows = connection.execute(
                "select idx, step_type, status, metadata, step_payload from steps "
                "where idx >= ? order by idx",
                (start_idx,),
            ).fetchall()
        rows = [
            (int(idx), int(st_type or 0), int(st_col or 0), meta, payload)
            for idx, st_type, st_col, meta, payload in raw_rows
        ]
        return rows, has_running, True
    except sqlite3.OperationalError:
        if start_idx is None:
            raw_rows = connection.execute(
                "select idx, step_type, metadata, step_payload from steps order by idx"
            ).fetchall()
        else:
            raw_rows = connection.execute(
                "select idx, step_type, metadata, step_payload from steps "
                "where idx >= ? order by idx",
                (start_idx,),
            ).fetchall()
        rows = []
        has_running = False
        for idx, st_type, meta, payload in raw_rows:
            st_val = _payload_status(payload)
            if _is_running_step_status(st_val):
                has_running = True
            rows.append((int(idx), int(st_type or 0), st_val, meta, payload))
        return rows, has_running, False


def _build_conversation(
    path: Path,
    steps: list[tuple[int, int, int, list[SyncedMessage], tuple[str, ...]]],
    mtime_ns: int,
    size: int,
    has_running_step: bool = False,
    *,
    authoritative_running: bool = False,
) -> SyncedConversation:
    messages: list[SyncedMessage] = []
    for _idx, _st_type, _st_status, produced, _added in steps:
        messages.extend(produced)
    first_user = next(
        (message.text for message in messages if message.role == "user" and message.text), ""
    )
    title = _title(first_user)
    running = (
        has_running_step
        if authoritative_running
        else (
            has_running_step
            or any(
                _is_running_step_status(st_status)
                for _i, _t, st_status, _p, _a in steps
            )
        )
    )
    is_working, is_completed = _compute_work_state(steps, running)
    return SyncedConversation(
        path.stem,
        title,
        messages,
        path,
        mtime_ns,
        size,
        is_working=is_working,
        has_running_step=running,
        is_completed=is_completed,
        source_app=source_app_of(path),
    )


class AntigravityChatSyncService:
    """把 Antigravity 会话库中的对话转成桌宠气泡可展示的事件列表。"""

    def __init__(
        self,
        conversation_dirs: Optional[tuple[Path, ...]] = None,
        *,
        blank_page_probe: Optional[Callable[[], Optional[bool]]] = None,
    ) -> None:
        self._dirs = conversation_dirs or _CONVERSATION_DIRS
        self._blank_page_probe = blank_page_probe
        # 标注文件通常有上百个，按 (修改时间, 大小) 缓存，每次只重读刚变动的几个。
        self._view_cache: dict[str, tuple[tuple[int, int], int]] = {}

    @staticmethod
    def read_conversation(path: Path, mtime_ns: int = 0, size: int = 0) -> SyncedConversation:
        try:
            stat = path.stat()
            mtime_ns = mtime_ns or stat.st_mtime_ns
            size = size or stat.st_size
        except OSError:
            pass
        connection = _open_readonly_connection(path, timeout=_READ_TIMEOUT)
        try:
            rows, has_running, has_status_col = _query_steps(connection)
        finally:
            connection.close()

        seen_thinking: set[str] = set()
        steps: list[tuple[int, int, int, list[SyncedMessage], tuple[str, ...]]] = []
        for idx, step_type, step_status, metadata, payload in rows:
            try:
                produced, added = _decode_step(step_type, metadata, payload, seen_thinking)
            except ValueError:
                # 半截写入的载荷解不开，跳过这一步，别让整个会话读不出来。
                continue
            steps.append((idx, step_type, step_status, produced, tuple(added)))
        return _build_conversation(
            path,
            steps,
            mtime_ns,
            size,
            has_running_step=has_running,
            authoritative_running=has_status_col,
        )

    @staticmethod
    def read_incremental(
        path: Path,
        cache: Optional[ConversationCache] = None,
        mtime_ns: int = 0,
        size: int = 0,
    ) -> tuple[SyncedConversation, ConversationCache]:
        """优先复用缓存，只重解尾部变动的步骤；结构对不上时退回全解。"""
        try:
            stat = path.stat()
            mtime_ns = mtime_ns or stat.st_mtime_ns
            size = size or stat.st_size
        except OSError:
            pass
        connection = _open_readonly_connection(path, timeout=_READ_TIMEOUT)
        try:
            total, max_idx = connection.execute("select count(*), max(idx) from steps").fetchone()
            total = int(total or 0)
            max_idx = int(max_idx or 0)
            reusable = (
                cache is not None
                and cache.path == str(path)
                and bool(cache.steps)
                and total >= cache.rows
                and max_idx >= cache.max_idx
                and total - cache.rows <= _MAX_CATCHUP_STEPS
            )
            if reusable:
                # 从第一个可能变动的步骤开始重解，通常就是被原地改写的末条助手回复。
                keep = _reusable_prefix(cache.steps)
                start = cache.steps[keep][0]
                rows, has_running, has_status_col = _query_steps(connection, start_idx=start)
            else:
                rows, has_running, has_status_col = _query_steps(connection)
        finally:
            connection.close()

        if not total:
            return (
                _build_conversation(
                    path, [], mtime_ns, size, has_running_step=False, authoritative_running=True
                ),
                ConversationCache(str(path), 0, 0),
            )

        seen_thinking: set[str] = set()
        if reusable:
            prefix = cache.steps[:keep]
            # 重建「被重解区间之前」的去重集合，否则思考会被重复收进去。
            for _idx, _st_type, _st_status, _produced, added in prefix:
                seen_thinking.update(added)
        else:
            prefix = []

        steps = list(prefix)
        for idx, step_type, step_status, metadata, payload in rows:
            try:
                produced, added = _decode_step(step_type, metadata, payload, seen_thinking)
            except ValueError:
                # 同 read_conversation：单步损坏只丢这一步。
                continue
            steps.append((idx, step_type, step_status, produced, tuple(added)))

        return (
            _build_conversation(
                path,
                steps,
                mtime_ns,
                size,
                has_running_step=has_running,
                authoritative_running=has_status_col,
            ),
            ConversationCache(str(path), total, max_idx, steps),
        )

    @staticmethod
    def probe_session_activity(path: Path) -> tuple[int, int, bool]:
        """轻量探测会话库的 (总行数, 最大 idx, 是否存在活跃运行步骤)，绕过 NTFS WAL stat 缓存。"""
        connection = _open_readonly_connection(path, timeout=0.05)
        try:
            total, max_idx = connection.execute(
                "select count(*), max(idx) from steps"
            ).fetchone()
            total = int(total or 0)
            max_idx = int(max_idx or 0)
            try:
                running_row = connection.execute(
                    "select count(*) from steps where status not in (0, 3, 4, 5, 6, 7)"
                ).fetchone()
                has_running = bool(running_row and int(running_row[0] or 0) > 0)
            except sqlite3.OperationalError:
                has_running = False
            return total, max_idx, has_running
        finally:
            connection.close()

    def _scan(self) -> list[tuple[int, int, str, int]]:
        """列举全部会话库，按最近活跃倒序返回 (mtime, 总大小, 路径, WAL 大小)。

        历史库直接用目录列举自带的元数据，不再逐个查询；只有带 -wal 的库可能正被写入、
        目录元数据会滞后，才单独查询实时状态。
        """
        ranked: list[tuple[int, int, str, int]] = []
        for directory in self._dirs:
            try:
                with os.scandir(directory) as it:
                    # Windows 上 SQLite 可能用另一种大小写打开主库。索引按系统规则匹配，
                    # 实际读取仍用目录列出的原始路径。
                    entries = {os.path.normcase(entry.name): entry for entry in it}
            except OSError:
                continue
            for key, entry in entries.items():
                if not key.lower().endswith(".db"):
                    continue
                wal_entry = entries.get(f"{key}-wal")
                try:
                    stat = os.stat(entry.path) if wal_entry is not None else entry.stat()
                except OSError:
                    continue
                mtime_ns, size, wal_size = stat.st_mtime_ns, stat.st_size, 0
                if wal_entry is not None:
                    try:
                        wal = os.stat(wal_entry.path)
                        wal_size = wal.st_size
                        # 空 -wal 不含任何未提交帧（常见于只读打开或 checkpoint 残留），不能把旧会话抬成最新活跃。
                        if wal_size > 0:
                            mtime_ns = max(mtime_ns, wal.st_mtime_ns)
                    except OSError:
                        pass
                ranked.append((mtime_ns, size + wal_size, entry.path, wal_size))
        ranked.sort(reverse=True)
        return ranked

    def candidate_paths(self, limit: int = 12) -> list[Path]:
        """按最近活跃时间倒序返回候选会话库路径，并额外保留非空 WAL 活跃库。"""
        top = max(1, limit)
        return [
            Path(path)
            for index, (_mtime, _size, path, wal_size) in enumerate(self._scan())
            if index < top or wal_size > 0
        ]

    def is_blank_page(self) -> Optional[bool]:
        """桌面端当前是否没有打开任何对话；无法判断时返回 None。"""
        return self._blank_page_probe() if self._blank_page_probe is not None else None

    def desktop_dir(self) -> Optional[Path]:
        """桌面端会话目录。首个对话产生前该目录可能尚未建立，应用数据目录存在即视为可用。"""
        for directory in self._dirs:
            if (
                directory.name.casefold() == "conversations"
                and source_app_of(directory / "_") == "antigravity"
                and directory.parent.is_dir()
            ):
                return directory
        return None

    def desktop_conversation_path(self, conversation_id: str) -> Optional[Path]:
        directory = self.desktop_dir()
        # 标识来自外部回执，只接受单个文件名，不能借此指向其他目录。
        if directory is None or not re.fullmatch(r"[A-Za-z0-9_-]+", conversation_id):
            return None
        return directory / f"{conversation_id}.db"

    def viewed_conversations(self) -> list[ViewedConversation]:
        """桌面端各对话的最近查看记录，按从新到旧排列；旧版本没有该信息时返回空列表。"""
        directory = self.desktop_dir()
        if directory is None:
            return []
        viewed = []
        try:
            with os.scandir(directory.parent / "annotations") as entries:
                for entry in entries:
                    source_id, extension = os.path.splitext(entry.name)
                    if extension.lower() != ".pbtxt":
                        continue
                    try:
                        stat = entry.stat()
                        stamp = (stat.st_mtime_ns, stat.st_size)
                        cached = self._view_cache.get(entry.path)
                        if cached is None or cached[0] != stamp:
                            text = (
                                Path(entry.path).read_text(encoding="utf-8", errors="replace")
                                if stat.st_size <= _ANNOTATION_MAX_BYTES else ""
                            )
                            cached = (stamp, _parse_view_time(text))
                            self._view_cache[entry.path] = cached
                    except OSError:
                        continue
                    if cached[1]:
                        viewed.append(ViewedConversation(
                            source_id, cached[1], stamp[0], directory / f"{source_id}.db"
                        ))
        except OSError:
            return []
        viewed.sort(key=lambda item: (item.time_ns, item.stamp_ns), reverse=True)
        return viewed

    def newest_path(self) -> Optional[Path]:
        ranked = self._scan()
        return Path(ranked[0][2]) if ranked else None

    @staticmethod
    def _recent_title(path: Path) -> str | None:
        """优先只解首条有效提问，不加载整段历史或工具输出。"""
        connection = _open_readonly_connection(path, timeout=0.05)
        try:
            for step_type in (14, 15, _TOOL_STEP_TYPE):
                rows = connection.execute(
                    "select step_payload from steps where step_type = ? order by idx", (step_type,)
                )
                for (payload,) in rows:
                    try:
                        messages, _ = _decode_step(step_type, None, payload, set())
                    except ValueError:
                        continue
                    # 只有图片的提问没有可用作标题的文字，继续找下一条。
                    if messages and (messages[0].text or step_type != 14):
                        return _title(messages[0].text if step_type == 14 else "")
            return None
        finally:
            connection.close()

    def list_recent_conversations(
        self, limit: int = 8, *, source_app: Optional[str] = "antigravity"
    ) -> list[RecentConversation]:
        recent = []
        if limit <= 0:
            return recent
        for _, _, path_str, _ in self._scan():
            path = Path(path_str)
            app = source_app_of(path)
            if source_app is not None and source_app != app:
                continue
            try:
                title = self._recent_title(path)
            except (sqlite3.Error, OSError, ValueError):
                continue
            if title:
                recent.append(RecentConversation(path.stem, title, path, app))
                if len(recent) >= limit:
                    break
        return recent

    def latest_conversation(self) -> Optional[SyncedConversation]:
        """优先返回桌面端当前打开的对话；用户随后在别处有新提问时，以新提问为准。"""
        active = self._latest_active_conversation()
        viewed = self.viewed_conversations()
        if active is None or not viewed or active.db_path == viewed[0].db_path:
            return active
        if last_user_time(active) > viewed[0].time_ns / 1e9:
            return active
        try:
            conversation = self.read_conversation(viewed[0].db_path)
        except (sqlite3.Error, OSError, ValueError):
            return active
        return conversation if conversation.messages else active

    def _latest_active_conversation(self) -> Optional[SyncedConversation]:
        for mtime_ns, size, path_str, _wal_size in self._scan():
            path = Path(path_str)
            try:
                conversation = self.read_conversation(path, mtime_ns, size)
            except (sqlite3.Error, OSError, ValueError):
                AppLogger.warn("ChatSync", "跳过无法读取的会话")
                continue
            if conversation.messages:
                return conversation
        return None
