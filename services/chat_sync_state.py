"""带版本号的状态叶子：采集器写入，界面按 counter 读差量。

状态只有一个出口——采集器写叶子，界面拉「自上次以来变过的叶子」，
不再各自维护游标。首次读取只记基线不消费，避免把历史重放一遍。
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock


@dataclass(frozen=True)
class StateLeaf:
    """一次写入：整份状态里递增的编号 + 载荷。"""

    counter: int
    data: object


class ChatSyncState:
    """状态叶子保留最新快照；事件批次按写入顺序交给界面。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._counter = 0
        self._leaves: dict[str, StateLeaf] = {}
        # 发送后立即复查可能紧跟常规轮询，不能让回复覆盖界面尚未取走的提问。
        self._pending_events: list[StateLeaf] = []

    def write(self, name: str, data: object) -> int:
        with self._lock:
            self._counter += 1
            self._leaves[name] = StateLeaf(self._counter, data)
            if name == "events":
                self._pending_events.append(self._leaves[name])
            elif name == "status" and isinstance(data, dict) and data.get("switched"):
                # 切换之前尚未消费的事件不能与新目标的状态一起交付。
                self._pending_events.clear()
            return self._counter

    def counters(self) -> dict[str, int]:
        """各叶子的当前编号，用作差量基线。"""
        with self._lock:
            return {name: leaf.counter for name, leaf in self._leaves.items()}

    def has_changes_since(self, baseline: dict[str, int]) -> bool:
        """基线之后是否还有未消费的变化。"""
        return self.counters() != baseline

    def take_since(self, baseline: dict[str, int]) -> list[tuple[str, object]]:
        """返回基线之后变化过的叶子，并就地推进基线。"""
        with self._lock:
            changes = []
            for name, leaf in self._leaves.items():
                if name == "events":
                    changes.extend(
                        (name, item.data) for item in self._pending_events
                        if item.counter > baseline.get(name, 0)
                    )
                    self._pending_events.clear()
                elif baseline.get(name) != leaf.counter:
                    changes.append((name, leaf.data))
                baseline[name] = leaf.counter
        return changes
