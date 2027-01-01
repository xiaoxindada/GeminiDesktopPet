"""配置清理：只删除给定范围，且不依赖主程序模块。"""

from __future__ import annotations

from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace

from services import pet_process_service as process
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


def test_source_process_match_ignores_other_projects_main_script(tmp_path: Path) -> None:
    project = Path(process.get_project_entry_script()).parent

    def python_process(script: str, cwd: Path) -> SimpleNamespace:
        return SimpleNamespace(name=lambda: "python.exe", cmdline=lambda: ["python", script], cwd=lambda: str(cwd))

    assert process._is_pet_process(python_process(str(project / "main.py"), tmp_path))
    assert process._is_pet_process(python_process("main.py", project))
    assert not process._is_pet_process(python_process("main.py", tmp_path))
    assert not process._is_pet_process(python_process(str(tmp_path / "main.py"), project))


def test_cleanup_tool_does_not_import_app_modules() -> None:
    """CleanConfig.exe 会打包整条导入链，混入主程序模块会让体积膨胀。"""
    loaded = subprocess.run(
        [sys.executable, "-c", "import sys, clean_config; print(*sys.modules)"],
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
        "services.app_logger",
        "services.config_cleanup_service",
        "services.pet_process_service",
        "services.win32_ipc",
    }
    assert not {"PySide6", "requests", "google.genai"} & set(loaded)
