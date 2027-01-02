"""从 Antigravity 会话库采集增量事件，写进状态叶子。

采集与展示分开：这里只判断「哪条是新的」「哪条在续写」「哪条该压掉」，
气泡怎么排队、显示多久由消费端决定。库结构决定了助手回复是同一行原地续写，
所以增量判断必须同时看条数和末条文本，只看条数会漏掉流式增长。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Optional

from services.antigravity_chat_sync_service import (
    CHAT_KINDS,
    AntigravityChatSyncService,
    ConversationCache,
    SyncedConversation,
    SyncedMessage,
    ViewedConversation,
    last_user_time,
    source_app_of,
)
from services.app_logger import AppLogger
from services.chat_sync_state import ChatSyncState

_EXIT_CODE = re.compile(r"(?:exited with code|退出码)\s*(-?\d+)", re.IGNORECASE)
# 切换目标时一并交给界面的近期消息条数，让聊天面板立即有上下文可看。
_RECENT_MESSAGES = 12
# 判断两次读取之间同一条消息是否变化的依据：角色、类型、正文与图片。
_MessageKey = tuple[str, str, str, tuple[str, ...]]
_FAILURE_WORDS = ("error", "failed", "denied", "timeout", "timed out", "失败", "拒绝", "超时", "不存在")


@dataclass(frozen=True)
class SyncEvent:
    """一条待展示的同步事件。"""

    role: str
    text: str
    kind: str
    time: str = ""
    replace: bool = False  # True = 同一条消息的续写，消费端应就地刷新
    source_id: str = ""    # 所属会话标识，用于多对话并发工作状态追踪
    in_progress: bool = False  # True = 该步骤仍在生成/执行中（如流式回复尚未落盘 DONE）
    stopped: bool = False      # True = 该会话已被取消/异常终止，应回归常态而非保持工作态
    images: tuple[str, ...] = ()  # 随消息显示的本机图片路径


@dataclass
class _PeerSession:
    """除当前主播报会话外的并发工作会话追踪状态。"""

    path: str
    source_id: str
    stamp: tuple[int, int, int, int]
    cache: Optional[ConversationCache]
    snapshot: list[_MessageKey]


def _is_conversation_working(conversation: SyncedConversation) -> bool:
    """优先依据会话库步骤执行状态判定是否工作中，兼容无步骤状态信息的精简会话。"""
    if conversation.has_running_step or conversation.is_working:
        return True
    return False


def _is_recent_message_time(messages: list[SyncedMessage], max_age_sec: float = 300.0) -> bool:
    """判断末条消息时间是否为近期写入，防止旧会话仅因 WAL checkpoint 变更 mtime 被误判为工作中。"""
    if not messages:
        return False
    raw_time = (messages[-1].time or "").strip()
    if not raw_time:
        return True
    try:
        from datetime import datetime

        dt = datetime.strptime(raw_time, "%Y-%m-%dT%H:%M:%S")
        age = abs(time.time() - dt.timestamp())
        return age <= max_age_sec
    except (ValueError, OSError, OverflowError):
        return True


def _keyword_reason(lower: str, text: str) -> str:
    if "timeout" in lower or "timed out" in lower or "超时" in text:
        return "请求超时"
    if "no such file" in lower or "不存在" in text:
        return "文件或路径不存在"
    if "permission" in lower or "denied" in lower or "权限" in text or "拒绝" in text:
        return "权限不足或访问被拒绝"
    return ""


def failure_reason(text: str) -> str:
    """从工具输出里认出失败原因；没有失败迹象返回空串。"""
    lower = text.lower()
    code = _EXIT_CODE.search(text)
    if code is not None:
        if code.group(1) == "0":
            # 返回码为 0 就是成功，输出里出现 error 字样（比如日志正文）不算失败。
            return ""
        return _keyword_reason(lower, text) or f"命令返回码 {code.group(1)}"
    if not any(word in lower for word in _FAILURE_WORDS):
        return ""
    return _keyword_reason(lower, text) or "工具执行异常"


def _signature(messages: list[SyncedMessage]) -> list[_MessageKey]:
    return [(message.role, message.kind, message.text, message.images) for message in messages]


def _common_prefix(previous: list[_MessageKey], current: list[_MessageKey]) -> int:
    """两段快照从头开始相同的条数。"""
    limit = min(len(previous), len(current))
    index = 0
    while index < limit and previous[index] == current[index]:
        index += 1
    return index


class AntigravityChatCollector:
    """轮询会话库并把增量事件写进状态叶子。"""

    def __init__(
        self,
        service: AntigravityChatSyncService,
        state: ChatSyncState,
        *,
        follow_interval: int = 25,
        scan_interval: int = 5,
        view_interval: int = 3,
        repeat_cooldown: float = 300.0,
        force_interval: int = 40,
        idle_work_timeout: float = 20.0,
        clock=time.monotonic,
        wall_clock=time.time,
    ) -> None:
        self._service = service
        self._state = state
        self._follow_interval = max(1, follow_interval)
        self._scan_interval = max(1, min(scan_interval, self._follow_interval))
        self._view_interval = max(1, view_interval)
        self._force_interval = max(1, force_interval)
        self._idle_work_timeout = max(1.0, float(idle_work_timeout))
        self._cooldown = repeat_cooldown
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.RLock()
        self._ticks = 0
        self._path: Optional[str] = None
        self._source_id = ""
        self._manual_target = False
        # 主库与 -wal 的 (mtime, size) 四元组；WAL 模式下新内容可能还没落进主库。
        self._stamp: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._cache: Optional[ConversationCache] = None
        self._snapshot: list[_MessageKey] = []
        # 与增量快照同一次读取的会话内容，重新交付目标时使用，避免与后续增量重复。
        self._conversation: Optional[SyncedConversation] = None
        # 仅追踪建基线后产生新写入的并发会话，避免把历史残留会话误判为工作中。
        self._known_stamps: dict[str, tuple[int, int, int, int]] = {}
        self._known_progress: dict[str, tuple[int, int]] = {}
        # 记录各已知会话在建基线/上次绑定时的内容进度，防止外部触碰旧库 mtime 导致 _follow_newest 反复误切。
        self._baseline_progress: dict[str, tuple[int, int]] = {}
        self._baseline_tail: dict[str, _MessageKey] = {}
        self._peers: dict[str, _PeerSession] = {}
        self._working_sessions: set[str] = set()
        # 记录各会话最近一次确认存在运行步骤或写入变动的时间，用于无工作流程时自动退出。
        self._session_active_at: dict[str, float] = {}
        self._published_working: Optional[tuple[str, ...]] = None
        self._shown: dict[tuple[str, str, str], float] = {}
        # 尚无任何对话时等待首个对话出现。
        self._discovering = False
        # 桌面端窗口跟随：各对话已知的查看时间、客户端所在对话，以及等待其内容落库的切换目标。
        self._seen_views: dict[str, int] = {}
        self._client_view = ""
        self._left_view = ""
        self._entered_at = 0
        self._pending_view: Optional[ViewedConversation] = None
        # 本次运行中确实观察到查看时间变化才算可用，宿主不再写入该信息时仍按会话活跃度跟随。
        self._views_live = False
        # 客户端停在空对话页；_new_target 表示已通知界面当前没有目标，首条消息应新建对话。
        self._blank_page = False
        self._new_target = False
        # 最近一次切换目标的时刻（系统时间），只有此后的 CLI 提问才能再次改变目标。
        self._target_since = 0.0

    @property
    def is_watching(self) -> bool:
        """是否已绑定至少一个真实会话库进行轮询。"""
        return self._path is not None

    @property
    def working_ids(self) -> tuple[str, ...]:
        """最近一次公布的工作中会话标识。

        采集线程扫描目录时会持锁数十毫秒，界面线程每拍都要读这里，因此只读不可变快照、绝不等锁。
        """
        return self._published_working or ()

    @staticmethod
    def _read_stamp(path: str) -> Optional[tuple[int, int, int, int]]:
        try:
            stat = os.stat(path)
        except OSError:
            return None
        try:
            wal = os.stat(path + "-wal")
        except OSError:
            wal = None
        wal_size = wal.st_size if wal else 0
        wal_mtime = wal.st_mtime_ns if (wal and wal_size > 0) else 0
        return (
            stat.st_mtime_ns,
            stat.st_size,
            wal_mtime,
            wal_size,
        )

    @staticmethod
    def _path_key(path: str) -> str:
        return os.path.normcase(path)

    def _record_baseline(
        self,
        path_str: str,
        progress: tuple[int, int],
        messages: Optional[list[SyncedMessage]] = None,
    ) -> None:
        key = self._path_key(path_str)
        self._baseline_progress[key] = progress
        if messages:
            self._baseline_tail[key] = _signature(messages[-1:])[0]

    def _seed_known_stamps(self, primary_path: Optional[str] = None) -> None:
        """建基线时记录现有会话文件戳与行数，并纳管启动当下已有 RUNNING 步骤的并发会话。"""
        self._known_stamps.clear()
        self._known_progress.clear()
        self._baseline_progress.clear()
        self._baseline_tail.clear()
        for path in self._service.candidate_paths(12):
            path_str = str(path)
            stamp = self._read_stamp(path_str)
            if stamp is None:
                continue
            self._known_stamps[path_str] = stamp
            try:
                total, max_idx, has_running = AntigravityChatSyncService.probe_session_activity(path)
            except (sqlite3.Error, OSError, ValueError):
                continue
            self._known_progress[path_str] = (total, max_idx)
            self._record_baseline(path_str, (total, max_idx))
            if path_str == primary_path or not has_running:
                continue
            try:
                conv, cache = AntigravityChatSyncService.read_incremental(path)
            except (sqlite3.Error, OSError, ValueError):
                continue
            # 仅把当前存在活跃运行步骤的并发会话纳入初始工作集。
            if conv.has_running_step:
                self._peers[path_str] = _PeerSession(
                    path=path_str,
                    source_id=conv.sync_key,
                    stamp=stamp,
                    cache=cache,
                    snapshot=_signature(conv.messages),
                )
                self._working_sessions.add(conv.sync_key)
                self._session_active_at[conv.sync_key] = self._clock()

    def watch(self, conversation: SyncedConversation) -> None:
        """绑定会话并按当前内容建基线：已有历史只作快照，同时接管已在运行中的并发会话。"""
        with self._lock:
            self._manual_target = False
            self._peers.clear()
            self._working_sessions.clear()
            self._session_active_at.clear()
            self._published_working = None
            self._discovering = False
            # 从“未在空页面”开始，客户端此刻若停在空页面，首次轮询就会识别为进入。
            self._blank_page = self._new_target = False
            self._seed_known_stamps(primary_path=str(conversation.db_path))
            self._seed_views()
            self._bind(conversation, switched=False)
            if conversation.has_running_step:
                self._working_sessions.add(conversation.sync_key)
                self._session_active_at[conversation.sync_key] = self._clock()
            if self._working_sessions:
                self._publish_working(completed=False)

    def watch_empty(self) -> None:
        """宿主机上还没有对话时进入等待，首个对话出现后自动接入。"""
        with self._lock:
            self.reset()
            self._seed_views()
            self._discovering = True

    def _discover_first(self) -> None:
        conversation = self._service.latest_conversation()
        if conversation is None:
            return
        self._leave_discovery(conversation)
        self._accept_current_page()
        self._bind(conversation, switched=True)
        if self._working_sessions:
            self._publish_working(completed=False)

    def _leave_discovery(self, conversation: SyncedConversation) -> None:
        if self._discovering:
            self._discovering = False
            self._seed_known_stamps(primary_path=str(conversation.db_path))

    def bind_created(
        self, conversation_id: str, stop: threading.Event, *, timeout: float = 12.0
    ) -> bool:
        """等待刚在宿主机新建的对话落库后接入，并保持当前的跟随方式。

        等待期间不持锁，也不影响连接断开：stop 置位后立即返回。
        """
        path = self._service.desktop_conversation_path(conversation_id)
        if path is None:
            return False
        deadline = time.monotonic() + timeout
        while not stop.is_set():
            if path.is_file() and self.bind_target(path, manual=self._manual_target):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            stop.wait(min(0.15, remaining))
        return False

    def _accept_current_page(self) -> None:
        """刚指定或新建了目标。客户端即使仍停在空页面也不算再次进入，不能立刻把目标清掉。"""
        self._blank_page = self._service.is_blank_page() is True

    def resume(self) -> None:
        """界面放弃自己的新对话草稿后，按客户端当前页面恢复显示。"""
        with self._lock:
            if self._new_target:
                self._publish_new_target()
            else:
                self._republish()

    def _publish_new_target(self) -> None:
        self._new_target = True
        self._target_since = self._wall_clock()
        self._state.write("status", {"new": True, "manual": self._manual_target, "switched": False})

    def _republish(self) -> None:
        if self._path is not None:
            self._poll_primary(force=True)
            if self._conversation is not None:
                self._publish_status(self._conversation, switched=False)

    def bind_target(self, db_path: Optional[Path], *, manual: Optional[bool] = None) -> bool:
        """指定会话时暂停自动切换，传入 None 时立即回到客户端当前的页面或最新的有效会话。"""
        with self._lock:
            if db_path is None and self._service.is_blank_page():
                self._manual_target = False
                self._blank_page = True
                self._pending_view = None
                self._publish_new_target()
                return True
            try:
                if db_path is None:
                    conversation = self._service.latest_conversation()
                    if conversation is None:
                        return False
                    cache = None
                else:
                    conversation, cache = self._service.read_incremental(Path(db_path))
                if not conversation.messages:
                    return False
            except (sqlite3.Error, OSError, ValueError):
                return False
            self._manual_target = db_path is not None if manual is None else manual
            self._pending_view = None
            self._leave_discovery(conversation)
            self._accept_current_page()
            if self._path_key(str(conversation.db_path)) == self._path_key(self._path or ""):
                # 仅更改跟随方式，保留尚未播报的增量。
                self._republish()
            else:
                self._bind(conversation, switched=True, cache=cache)
            return True

    def reset(self) -> None:
        with self._lock:
            self._path = None
            self._manual_target = False
            self._source_id = ""
            self._stamp = (0, 0, 0, 0)
            self._cache = None
            self._snapshot = []
            self._conversation = None
            self._known_stamps.clear()
            self._known_progress.clear()
            self._baseline_progress.clear()
            self._baseline_tail.clear()
            self._peers.clear()
            self._working_sessions.clear()
            self._session_active_at.clear()
            self._published_working = None
            self._shown.clear()
            self._ticks = 0
            self._discovering = False
            self._seen_views.clear()
            self._client_view = self._left_view = ""
            self._entered_at = 0
            self._pending_view = None
            self._views_live = False
            self._blank_page = self._new_target = False
            self._target_since = 0.0

    def poll(self, *, force: bool = False) -> None:
        """采集一次；主会话和并发工作会话按 stat 差量增量读取，无变化不触库。"""
        with self._lock:
            if self._path is None and not self._discovering:
                return
            self._ticks += 1
            if self._discovering:
                if force or self._ticks % self._scan_interval == 0:
                    self._discover_first()
                return
            if force or self._ticks % self._view_interval == 0:
                self._track_client_view()
            if not self._manual_target and not force and self._ticks % self._follow_interval == 0:
                self._follow_newest()
            if self._ticks % self._scan_interval == 0:
                self._scan_other_sessions(force_probe=(self._ticks % (self._scan_interval * 3) == 0))
            self._poll_primary(force=force)
            self._poll_peers()

    def _poll_primary(self, *, force: bool = False) -> None:
        if self._path is None:
            return
        stamp = self._read_stamp(self._path)
        if stamp is None:
            if self._source_id in self._working_sessions:
                self._working_sessions.discard(self._source_id)
                if not self._working_sessions:
                    self._scan_other_sessions(force_probe=True)
                self._publish_working(completed=False)
            return
        # 工作中每 4 拍、平时每 force_interval 拍兜底复核，绕过 Windows NTFS 对打开中 WAL 的 stat 缓存。
        active_primary = self._source_id in self._working_sessions
        due_recheck = (
            (active_primary and self._ticks % 4 == 0)
            or self._ticks % self._force_interval == 0
        )
        if stamp == self._stamp and not due_recheck and not force:
            return
        try:
            conversation, cache = AntigravityChatSyncService.read_incremental(
                Path(self._path), self._cache
            )
        except (sqlite3.Error, OSError, ValueError):
            AppLogger.warn("ChatSync", "采集会话失败")
            return
        self._stamp = stamp
        self._known_stamps[self._path] = stamp
        self._known_progress[self._path] = (cache.rows, cache.max_idx)
        self._record_baseline(self._path, (cache.rows, cache.max_idx), conversation.messages)
        self._cache = cache
        self._conversation = conversation
        self._publish(conversation)

    def _scan_other_sessions(self, *, force_probe: bool = False) -> None:
        """发现并纳管建基线后新产生写入或正在执行中的其他并发工作会话。"""
        for path in self._service.candidate_paths(12):
            path_str = str(path)
            if path_str == self._path or path_str in self._peers:
                continue
            stamp = self._read_stamp(path_str)
            if stamp is None:
                continue
            had_known = path_str in self._known_stamps
            stamp_changed = (not had_known) or (self._known_stamps[path_str] != stamp)
            has_nonempty_wal = stamp[3] > 0
            if not stamp_changed and not force_probe and not has_nonempty_wal:
                continue

            # 若 stat 未变（例如 Windows NTFS 缓存打开中的 WAL 元数据），先轻量探测行数与 RUNNING 状态。
            if not stamp_changed:
                try:
                    total, max_idx, has_running = AntigravityChatSyncService.probe_session_activity(path)
                except (sqlite3.Error, OSError, ValueError):
                    continue
                prev_prog = self._known_progress.get(path_str)
                self._known_progress[path_str] = (total, max_idx)
                if not has_running and prev_prog == (total, max_idx):
                    continue

            self._known_stamps[path_str] = stamp
            try:
                conversation, cache = AntigravityChatSyncService.read_incremental(path)
            except (sqlite3.Error, OSError, ValueError):
                continue
            prev_prog = self._known_progress.get(path_str)
            self._known_progress[path_str] = (cache.rows, cache.max_idx)
            if not conversation.messages and not conversation.has_running_step:
                continue
            progressed = prev_prog is None or prev_prog != (cache.rows, cache.max_idx)
            is_working = conversation.has_running_step or (
                _is_conversation_working(conversation)
                and (
                    not had_known
                    or progressed
                    or _is_recent_message_time(
                        conversation.messages, max_age_sec=self._idle_work_timeout
                    )
                )
            )
            if is_working:
                self._peers[path_str] = _PeerSession(
                    path=path_str,
                    source_id=conversation.sync_key,
                    stamp=stamp,
                    cache=cache,
                    snapshot=_signature(conversation.messages),
                )
                self._working_sessions.add(conversation.sync_key)
                self._session_active_at[conversation.sync_key] = self._clock()
                self._publish_working(completed=False)
            elif conversation.sync_key in self._working_sessions:
                self._working_sessions.discard(conversation.sync_key)
                self._session_active_at.pop(conversation.sync_key, None)
                self._publish_working(completed=conversation.is_completed)

    def _is_idle_without_workflow(
        self, source_id: str, conversation: SyncedConversation, changed: bool
    ) -> bool:
        """无任何 PENDING/RUNNING 步骤且长时间无新写入时，视为取消或无工作流程并自动退出。"""
        now = self._clock()
        if conversation.has_running_step or changed:
            self._session_active_at[source_id] = now
            return False
        last_active = self._session_active_at.setdefault(source_id, now)
        return (now - last_active) >= self._idle_work_timeout

    def _poll_peers(self) -> None:
        """持续轮询所有并发工作中的后台会话，直到它们全部完成或取消空闲超时才释放工作态。"""
        if not self._peers:
            return
        for path_str, peer in list(self._peers.items()):
            stamp = self._read_stamp(path_str)
            if stamp is None:
                self._peers.pop(path_str, None)
                self._working_sessions.discard(peer.source_id)
                self._session_active_at.pop(peer.source_id, None)
                if not self._working_sessions:
                    self._scan_other_sessions(force_probe=True)
                self._publish_working(completed=False)
                continue
            # 后台工作会话每 4 拍复核一次，避免 NTFS WAL stat 缓存拖慢完成或取消检测。
            if stamp == peer.stamp and self._ticks % 4 != 0:
                continue
            try:
                conversation, cache = AntigravityChatSyncService.read_incremental(
                    Path(path_str), peer.cache
                )
            except (sqlite3.Error, OSError, ValueError):
                continue
            peer.stamp = stamp
            peer.cache = cache
            self._known_stamps[path_str] = stamp
            self._known_progress[path_str] = (cache.rows, cache.max_idx)
            previous = peer.snapshot
            current = _signature(conversation.messages)
            peer.snapshot = current
            if _is_conversation_working(conversation) and not self._is_idle_without_workflow(
                peer.source_id, conversation, changed=(current != previous)
            ):
                self._working_sessions.add(peer.source_id)
                self._publish_working(completed=False)
                continue
            self._peers.pop(path_str, None)
            self._record_baseline(path_str, (cache.rows, cache.max_idx), conversation.messages)
            self._working_sessions.discard(peer.source_id)
            self._session_active_at.pop(peer.source_id, None)
            if not self._working_sessions:
                # 即将宣告全部结束前立刻穿透 stat 复查其他会话库，防止并发会话漏扫。
                self._scan_other_sessions(force_probe=True)
            finished_ok = bool(conversation.is_completed and not self._working_sessions)
            self._publish_working(completed=finished_ok)
            # 仅正常完成且成为最后一个结束的后台会话时，补发其最终回复刷新气泡并衔接开心动作。
            if finished_ok and conversation.messages:
                newest = conversation.messages[-1]
                if self._allow(newest, peer.source_id):
                    self._emit(
                        [self._event(newest, source_id=peer.source_id, in_progress=False)],
                        replace=False,
                    )

    def _publish_working(self, *, completed: bool) -> None:
        active = tuple(sorted(self._working_sessions))
        if active == self._published_working:
            return
        # 开工先更新快照、收工先写叶子：界面看到「无人工作」时，完成事件必定已可消费，不会被兜底巡检抢先清掉
        if active:
            self._published_working = active
        self._state.write("work", {"active_ids": list(active), "completed": completed})
        self._published_working = active

    def _bind(
        self,
        conversation: SyncedConversation,
        *,
        switched: bool,
        cache: Optional[ConversationCache] = None,
    ) -> None:
        path = conversation.db_path
        path_str = str(path)
        if switched and self._path and self._path != path_str and self._source_id in self._working_sessions:
            # 切去跟踪新活跃会话时，把仍在工作中的旧主会话移入后台并发追踪，不丢其工作态。
            self._peers[self._path] = _PeerSession(
                path=self._path,
                source_id=self._source_id,
                stamp=self._stamp,
                cache=self._cache,
                snapshot=list(self._snapshot),
            )
        reused_peer = self._peers.pop(path_str, None)
        if cache is None and reused_peer is not None:
            cache = reused_peer.cache
        if cache is None:
            # 建基线时顺手把逐步骤缓存一起建好，之后流式刷新就只解尾部。
            try:
                conversation, cache = AntigravityChatSyncService.read_incremental(path)
            except (sqlite3.Error, OSError, ValueError):
                cache = None
        self._path = path_str
        self._target_since = self._wall_clock()
        self._source_id = conversation.sync_key
        self._cache = cache
        self._stamp = self._read_stamp(self._path) or (
            conversation.mtime_ns,
            conversation.size,
            0,
            0,
        )
        self._known_stamps[self._path] = self._stamp
        if cache is not None:
            self._known_progress[self._path] = (cache.rows, cache.max_idx)
            self._record_baseline(self._path, (cache.rows, cache.max_idx), conversation.messages)
        self._snapshot = _signature(conversation.messages)
        self._conversation = conversation
        if switched:
            if _is_conversation_working(conversation):
                self._working_sessions.add(conversation.sync_key)
                self._session_active_at[conversation.sync_key] = self._clock()
                self._publish_working(completed=False)
            elif conversation.sync_key in self._working_sessions:
                self._working_sessions.discard(conversation.sync_key)
                self._session_active_at.pop(conversation.sync_key, None)
                if not self._working_sessions:
                    self._scan_other_sessions(force_probe=True)
                self._publish_working(
                    completed=bool(conversation.is_completed and not self._working_sessions)
                )
        self._publish_status(conversation, switched=switched)

    def _publish_status(self, conversation: SyncedConversation, *, switched: bool) -> None:
        self._new_target = False
        self._state.write(
            "status",
            {
                "source_id": conversation.source_id,
                "title": conversation.title,
                "source_app": conversation.source_app,
                "db_path": str(conversation.db_path),
                "manual": self._manual_target,
                "switched": switched,
                "recent": self._recent_events(conversation),
            },
        )

    def _recent_events(self, conversation: SyncedConversation) -> list[SyncEvent]:
        """近期的提问与回复。仅供聊天面板补上下文，不进入气泡播报。"""
        messages = [message for message in conversation.messages if message.kind in CHAT_KINDS]
        return [
            self._event(message, source_id=conversation.sync_key)
            for message in messages[-_RECENT_MESSAGES:]
        ]

    def _seed_views(self) -> None:
        viewed = self._service.viewed_conversations()
        self._seen_views = {item.source_id: item.time_ns for item in viewed}
        self._client_view = viewed[0].source_id if viewed else ""
        self._left_view = ""
        self._entered_at = 0
        self._pending_view = None
        self._views_live = False

    def _track_client_view(self) -> None:
        """识别用户在桌面端切换到的对话，仅切换窗口、没有新消息时也能跟随。

        从 A 切到 B 时，客户端用同一时刻更新 A 和 B；重新聚焦窗口只更新当前对话；
        全部标为已读会一次更新多个。因此不能只取时间最大的一条，要先排除客户端原来所在的对话。
        """
        # 离开对话回到空页面与重新聚焦窗口写入的记录完全相同，只能借助窗口标题区分。
        blank = self._service.is_blank_page()
        entered_blank = blank is True and not self._blank_page
        if blank is not None:
            self._blank_page = blank
        updated = [
            item for item in self._service.viewed_conversations()
            if item.time_ns > self._seen_views.get(item.source_id, 0)
        ]
        self._seen_views.update((item.source_id, item.time_ns) for item in updated)
        # A、B 的文件先后落盘，可能先读到 B；随后才出现的 A 仍属于同一次切换，不能再切回去。
        changed = [
            item for item in updated
            if item.source_id != self._left_view or item.time_ns != self._entered_at
        ]
        if changed:
            self._views_live = True
            newest = [item for item in changed if item.time_ns == changed[0].time_ns]
            entered = [item for item in newest if item.source_id != self._client_view]
            left_current = any(item.source_id == self._client_view for item in changed)
            # 两次检查之间连续切换时会同时看到两个陌生对话，但原对话必然也有更新；否则就是批量标为已读。
            bulk_read = len(entered) > 2 or (
                len(entered) == 2 and bool(self._client_view) and not left_current
            )
            if not bulk_read:
                target = (entered or newest)[0]
                if target.source_id != self._client_view:
                    self._left_view, self._client_view = self._client_view, target.source_id
                    self._entered_at = target.time_ns
                self._pending_view = target
        if entered_blank:
            self._pending_view = None
            if not self._manual_target:
                self._publish_new_target()
        elif not self._blank_page:
            # 标题可能晚于查看记录更新，仍显示空页面时先保留目标，离开后再跟随。
            self._follow_pending_view()

    def _follow_pending_view(self) -> None:
        view = self._pending_view
        if view is None or self._manual_target:
            return
        path_str = str(view.db_path)
        if self._path_key(path_str) == self._path_key(self._path or ""):
            self._pending_view = None
            self._target_since = self._wall_clock()
            if self._new_target:
                # 从空页面回到原来的对话，路径没变但界面需要退出新对话状态。
                self._republish()
            return
        # 刚新建的对话可能还没写入内容，保留目标等下一次检查。
        if not view.db_path.is_file():
            return
        peer = self._peers.get(path_str)
        try:
            conversation, cache = self._service.read_incremental(
                view.db_path, peer.cache if peer else None
            )
        except (sqlite3.Error, OSError, ValueError):
            return
        if not conversation.messages:
            return
        self._pending_view = None
        self._bind(conversation, switched=True, cache=cache)

    def _follow_newest(self) -> None:
        """在 Antigravity 里新建对话或切回旧对话发新消息后自动切换。"""
        # 新建的空库或临时损坏的库不能挡住下一条有效对话。
        for newest in self._service.candidate_paths(12):
            # 已能识别客户端窗口时，桌面端只跟随窗口，后台任务和子对话的写入不再抢占目标。
            if (self._views_live or self._blank_page) and source_app_of(newest) == "antigravity":
                continue
            if self._path_key(str(newest)) == self._path_key(self._path or ""):
                return
            try:
                conversation, cache = self._service.read_incremental(newest)
            except (sqlite3.Error, OSError, ValueError):
                continue
            if conversation.messages:
                break
        else:
            return
        # CLI 没有窗口信息，以切换之后的新提问为准，避免它持续输出时与桌面端来回切换。
        if (self._views_live or self._blank_page) and 0 < last_user_time(conversation) <= int(self._target_since):
            return
        newest_key = self._path_key(str(newest))
        cur_prog = (cache.rows, cache.max_idx)
        cur_tail = _signature(conversation.messages[-1:])[0]
        prev_prog = self._baseline_progress.get(newest_key)
        prev_tail = self._baseline_tail.get(newest_key)
        # 已知历史会话在行数、末条内容与运行态均无变化时，仅因文件时间戳变动不得误切。
        if (
            prev_prog is not None
            and cur_prog == prev_prog
            and (prev_tail is None or cur_tail == prev_tail)
            and not conversation.has_running_step
        ):
            self._baseline_tail[newest_key] = cur_tail
            return
        self._bind(conversation, switched=True, cache=cache)

    def _publish(self, conversation: SyncedConversation) -> None:
        messages = conversation.messages
        source_id = conversation.sync_key
        was_in_working = source_id in self._working_sessions
        current = _signature(messages)
        previous = self._snapshot
        changed = current != previous
        raw_working = _is_conversation_working(conversation)
        timed_out_idle = (
            raw_working
            and was_in_working
            and self._is_idle_without_workflow(source_id, conversation, changed=changed)
        )
        working = raw_working and not timed_out_idle
        stopped = (not working) and (not conversation.is_completed)

        # 步骤状态从活跃变为完成/取消或空闲无流程超时时，先同步工作状态再做文本去重。
        if working:
            if changed or conversation.has_running_step or was_in_working:
                self._working_sessions.add(source_id)
                if changed or conversation.has_running_step or source_id not in self._session_active_at:
                    self._session_active_at[source_id] = self._clock()
                self._publish_working(completed=False)
        elif was_in_working or changed:
            self._working_sessions.discard(source_id)
            self._session_active_at.pop(source_id, None)
            if not self._working_sessions:
                # 即将宣告全部结束前先穿透 stat 复查其他会话库，确保刚启动或 WAL 未刷新 stat 的并发会话已被纳入。
                self._scan_other_sessions(force_probe=True)
                self._poll_peers()
            if was_in_working or self._working_sessions:
                finished_ok = bool(conversation.is_completed and not self._working_sessions)
                self._publish_working(completed=finished_ok)

        if not messages or not changed:
            return

        common = _common_prefix(previous, current)
        if len(current) > len(previous) and common >= len(previous) - 1:
            # 追加：从第一个不同处开始播（末条可能刚好续写完成），界面自己排队。
            self._snapshot = current
            fresh = [message for message in messages[common:] if self._allow(message, source_id)]
            if fresh:
                last_idx = len(fresh) - 1
                self._emit(
                    [
                        self._event(
                            message,
                            # 同一次读取可能同时看到上一条的最终文本和下一轮提问。
                            replace=common < len(previous) and message is messages[common],
                            source_id=source_id,
                            in_progress=working and idx == last_idx,
                            stopped=stopped and idx == last_idx,
                        )
                        for idx, message in enumerate(fresh)
                    ],
                    replace=False,
                )
            return

        if len(current) == len(previous) and common == len(previous) - 1:
            # 条数不变、只有末条文本变了 = 助手在原地续写，就地刷新同一条。
            self._snapshot = current
            newest = messages[-1]
            if self._allow(newest, source_id):
                self._emit(
                    [
                        self._event(
                            newest,
                            replace=True,
                            source_id=source_id,
                            in_progress=working,
                            stopped=stopped,
                        )
                    ],
                    replace=True,
                )
            return

        # 结构对不上时重建基线。原有消息都还在，说明只是中间插入了较晚完成的图片，补上新增的即可；
        # 否则是会话被重写或切换，只补最后一条，不重放历史。
        self._snapshot = current
        remaining = Counter(previous)
        fresh = []
        for message, key in zip(messages, current):
            if remaining[key]:
                remaining[key] -= 1
            else:
                fresh.append(message)
        if remaining.total():
            fresh = messages[-1:]
        fresh = [message for message in fresh if self._allow(message, source_id)]
        if fresh:
            last_idx = len(fresh) - 1
            self._emit(
                [
                    self._event(
                        message,
                        source_id=source_id,
                        in_progress=working and idx == last_idx,
                        stopped=stopped and idx == last_idx,
                    )
                    for idx, message in enumerate(fresh)
                ],
                replace=False,
            )

    def _emit(self, items: list[SyncEvent], *, replace: bool) -> None:
        self._state.write("events", {"items": items, "replace": replace})

    def _allow(self, message: SyncedMessage, source_id: str) -> bool:
        """同一句提示在冷却期内不重复弹；文本一变就是新内容，自然放行。"""
        # 正文由步骤快照去重。不同轮次可以有完全相同的提问和回答。
        if message.kind in CHAT_KINDS:
            return True
        key = (source_id, message.kind, message.text)
        now = self._clock()
        last = self._shown.get(key)
        if last is not None and now - last < self._cooldown:
            return False
        if len(self._shown) > 200:
            self._shown = {k: v for k, v in self._shown.items() if now - v < self._cooldown}
        self._shown[key] = now
        return True

    @staticmethod
    def _event(
        message: SyncedMessage,
        *,
        replace: bool = False,
        source_id: str = "",
        in_progress: bool = False,
        stopped: bool = False,
    ) -> SyncEvent:
        kind, text = message.kind, message.text
        if kind == "tool":
            reason = failure_reason(text)
            if reason:
                kind, text = "error", f"{text}\n原因：{reason}"
        return SyncEvent(
            role=message.role,
            text=text,
            kind=kind,
            time=message.time,
            replace=replace,
            source_id=source_id,
            in_progress=in_progress,
            stopped=stopped,
            images=message.images,
        )
