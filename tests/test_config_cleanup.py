"""配置清理：只删除给定范围，且不依赖主程序模块。"""

from __future__ import annotations

import json
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

from services import pet_process_service as process
from services.antigravity_sidecar_config import SIDECAR_NAME
from services.config_cleanup_service import CleanupTargets, run_cleanup


def test_cleanup_removes_only_given_targets(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    (config_dir / "Logs").mkdir(parents=True)
    readonly = config_dir / "Logs" / "readonly.log"
    readonly.write_text("x", encoding="utf-8")
    readonly.chmod(stat.S_IREAD)
    shortcut = tmp_path / "pet.lnk"
    shortcut.write_text("x", encoding="utf-8")
    other = tmp_path / "other.lnk"
    other.write_text("x", encoding="utf-8")
    targets = CleanupTargets(config_dir, (shortcut, tmp_path / "absent.lnk"))

    report = run_cleanup(targets, stop_instances=False)
    assert (report.removed, report.missing, report.failed) == ([config_dir, shortcut], [], [])
    assert list(tmp_path.iterdir()) == [other]

    assert run_cleanup(targets, stop_instances=False).missing == [config_dir]


def test_cleanup_only_unregisters_our_sidecar(tmp_path: Path) -> None:
    config = tmp_path / "config"
    own = config / "sidecars" / SIDECAR_NAME
    other = config / "sidecars" / "other"
    for folder in (own, other):
        folder.mkdir(parents=True)
        (folder / "sidecar.json").write_text("{}", encoding="utf-8")
    path = config / "config.json"
    original = {"preferences": {"theme": "浅色"}, "sidecars": {"other": {"enabled": False}}}
    data = json.loads(json.dumps(original))
    data["sidecars"][SIDECAR_NAME] = {"enabled": True}
    path.write_text(json.dumps(data), encoding="utf-8")
    targets = CleanupTargets(tmp_path / "pet", gemini_config_dir=config)
    report = run_cleanup(targets, stop_instances=False)
    assert not report.failed and own in report.removed and not own.exists()
    assert (other / "sidecar.json").is_file()
    assert json.loads(path.read_text(encoding="utf-8")) == original
    assert not run_cleanup(targets, stop_instances=False).failed


def test_source_process_match_ignores_other_projects_main_script(tmp_path: Path) -> None:
    project = Path(process.get_project_entry_script()).parent

    def python_process(script: str, cwd: Path) -> SimpleNamespace:
        return SimpleNamespace(name=lambda: "python.exe", cmdline=lambda: ["python", script], cwd=lambda: str(cwd))

    assert process._is_pet_process(python_process(str(project / "main.py"), tmp_path))
    assert process._is_pet_process(python_process("main.py", project))
    assert not process._is_pet_process(python_process("main.py", tmp_path))
    assert not process._is_pet_process(python_process(str(tmp_path / "main.py"), project))


def test_stop_skips_sidecar_roots_pid_markers_and_descendants(tmp_path, monkeypatch):
    directory = Path(process.get_project_entry_script()).parent
    sidecar = Mock()
    sidecar.name.return_value = "pythonw.exe"
    sidecar.cmdline.return_value = ["pythonw", str(directory / "follow_watcher.py"), "--sidecar-bridge"]
    assert not process._is_pet_process(sidecar)
    marker = tmp_path / "test.pid"
    marker.write_text("123", encoding="utf-8")
    monkeypatch.setattr(process, "_get_pid_marker_path", lambda _: str(marker))
    monkeypatch.setattr(process.psutil, "Process", lambda _: sidecar)
    assert process.PetProcessService.try_get_live_main_process() is None

    main = Mock()
    main.name.return_value = "GeminiDesktopPet.exe"
    main.cmdline.return_value = ["GeminiDesktopPet.exe"]
    main.children.return_value = [sidecar]
    process.PetProcessService.kill_process_tree_safe(main)
    main.kill.assert_called_once()
    sidecar.kill.assert_not_called()
    sidecar.children.assert_not_called()


def test_cleanup_malformed_host_config_preserves_registration(tmp_path):
    folder = tmp_path / "config"
    own = folder / "sidecars" / SIDECAR_NAME
    own.mkdir(parents=True)
    path = folder / "config.json"
    path.write_bytes(b'{"incomplete":')
    report = run_cleanup(CleanupTargets(tmp_path / "pet", gemini_config_dir=folder), stop_instances=False)
    assert report.failed and own.is_dir() and path.read_bytes() == b'{"incomplete":'


def test_cleanup_tool_does_not_import_app_modules() -> None:
    """CleanConfig.exe 会打包整条导入链，混入主程序模块会让体积膨胀。"""
    loaded = subprocess.run(
        [sys.executable, "-c", (
            "import sys; "
            "sys.modules.update(dict.fromkeys('bz2 lzma tarfile zipfile inspect unicodedata'.split())); "
            "import clean_config; print(*sys.modules)"
        )],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    own = {name for name in loaded if name.split(".")[0] in {"models", "services", "views", "themes", "app"}}
    assert own == {
        "models",
        "models.app_version",
        "services",
        "services.antigravity_sidecar_config",
        "services.app_logger",
        "services.config_cleanup_service",
        "services.pet_process_service",
        "services.win32_ipc",
    }
    assert not {"PySide6", "requests", "google.genai"} & set(loaded)
