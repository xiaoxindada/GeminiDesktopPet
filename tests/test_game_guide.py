"""游戏攻略助手服务与提示词构造测试。"""

from pathlib import Path

from services.game_guide_service import (
    build_guide_prompt,
    find_agy_executable,
    get_active_character_name,
)


def test_build_guide_prompt_with_image_and_window() -> None:
    img = Path("C:/Temp/capture_test.jpg")
    prompt = build_guide_prompt(
        "这关怎么过",
        window_title="蓝色星原",
        image_path=img,
        character_name="Gemini 娘",
    )
    assert "Gemini 娘" in prompt
    assert "蓝色星原" in prompt
    assert "C:/Temp/capture_test.jpg" in prompt
    assert "read_file" in prompt
    assert "这关怎么过" in prompt


def test_build_guide_prompt_default_question_when_empty() -> None:
    prompt = build_guide_prompt("   ", window_title="", image_path=None)
    assert get_active_character_name() in prompt
    assert "当前游戏画面" in prompt
    assert "search_web" in prompt


def test_find_agy_executable_returns_str_or_none() -> None:
    exe = find_agy_executable()
    assert exe is None or isinstance(exe, str)
