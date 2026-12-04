"""内存与显存清理服务报告格式化测试。"""

from services.memory_cleaner_service import CleanupReport


def test_cleanup_report_summary_with_vram_and_ollama() -> None:
    report = CleanupReport(
        ram_before_mb=16000.0,
        ram_after_mb=14500.0,
        ram_freed_mb=1500.0,
        trimmed_processes=42,
        unloaded_ollama_models=("qwen2.5vl:3b",),
        comfyui_freed=True,
        vram_before_mb=6200.0,
        vram_after_mb=1800.0,
    )
    assert report.vram_freed_mb == 4400.0
    summary = report.format_summary()
    assert "1500 MB" in summary
    assert "42" in summary
    assert "Ollama" in summary
    assert "ComfyUI" in summary
    assert "4400 MB" in summary


def test_cleanup_report_summary_without_vram() -> None:
    report = CleanupReport(
        ram_before_mb=8000.0,
        ram_after_mb=7600.0,
        ram_freed_mb=400.0,
        trimmed_processes=15,
    )
    assert report.vram_freed_mb is None
    summary = report.format_summary()
    assert "400 MB" in summary
    assert "显存释放" not in summary
