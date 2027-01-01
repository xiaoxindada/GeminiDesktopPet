"""运行日志：重复报错折叠。"""

from __future__ import annotations

from pathlib import Path

import pytest

from services import app_logger
from services.app_logger import AppLogger


@pytest.fixture
def log_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(AppLogger, "log_directory", classmethod(lambda cls: str(tmp_path)))
    AppLogger.initialize(True)
    yield lambda: [line for f in tmp_path.glob("*.log") for line in f.read_text("utf-8").splitlines()]
    AppLogger.initialize(False)


def test_repeated_errors_are_folded_and_counted(log_lines, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(app_logger.time, "monotonic", lambda: now[0])

    for _ in range(5):
        AppLogger.error("ChatSync", "采集失败", OSError("locked"))
    AppLogger.error("ChatSync", "采集失败", OSError("denied"))
    assert len(log_lines()) == 2  # 同一条只写一次，不同原因照常记录

    now[0] += app_logger._REPEAT_WINDOW_SEC
    AppLogger.error("ChatSync", "采集失败", OSError("locked"))
    lines = log_lines()
    assert len(lines) == 3
    assert lines[-1].endswith("OSError: locked（此前已重复 4 次）")


def test_reenabling_log_records_known_error_again(log_lines) -> None:
    AppLogger.warn("Update", "检查更新失败")
    AppLogger.set_enabled(False)
    AppLogger.warn("Update", "检查更新失败")
    AppLogger.set_enabled(True)
    AppLogger.warn("Update", "检查更新失败")
    assert sum("检查更新失败" in line for line in log_lines()) == 2
