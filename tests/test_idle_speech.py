"""角色台词抽取、档案持久化与桌宠气泡显示测试。"""

from __future__ import annotations

import json
import random
import time
from unittest.mock import Mock, patch

import pytest
from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication

from models.character_lore import (
    BUBBLE_ACTIVITY_OPTIONS,
    BUILTIN_PRESETS,
    DEFAULT_LINES,
    MANUAL_ONLY_BRISTLE_STATES,
    CharacterLore,
)
from models.character_profile import CharacterProfile
from models.pet_settings import DockSide, PetSettings
from models.pet_state import PetState
from services.character_profile_service import CharacterProfileService
from services.gemini_chat_service import ChatReply, GeminiChatService
from services.sprite_manager import SpriteManager
from services.walk_gait import WalkGaitMode
from views.character_editor_window import CharacterEditorWindow
from views.pet_window import PetWindow


def test_speech_filters_presets_editor_legacy_profiles_and_live_edits(tmp_path) -> None:
    for preset in BUILTIN_PRESETS:
        for lines in preset.create_profile().lines.values():
            assert lines and all(CharacterLore.has_speech_text(line) for line in lines)
    for lines in DEFAULT_LINES.values():
        assert lines and CharacterLore.clean_lines(lines) == lines

    invalid = ["", " \t", "\u200b", "\u3164", "✦", "…！", "✨"]
    lines = invalid + ["  ✦ 喵！  ", "42"]
    box = Mock()
    box.toPlainText.return_value = "\n".join(lines)
    assert CharacterEditorWindow._parse_lines_box(box) == ["✦ 喵！", "42"]

    path = tmp_path / "character.json"
    path.write_text(json.dumps({"lines": {"Idle": lines, "pat": invalid}}), encoding="utf-8")
    service = CharacterProfileService(tmp_path)
    profile = service.load()
    assert profile.lines["idle"] == ["✦ 喵！", "42"]
    assert profile.lines["pat"] == DEFAULT_LINES["pat"]
    try:
        profile.lines["idle"] = invalid + ["喵"]
        service.save(profile)
        assert json.loads(path.read_text(encoding="utf-8"))["lines"]["idle"] == ["喵"]
        CharacterLore.get_active_profile().lines = {"idle": invalid + ["喵"], "pat": invalid}
        assert CharacterLore.pick_line_for_state(PetState.IDLE) == "喵"
        assert CharacterLore.pick_line("pat") in DEFAULT_LINES["pat"]
        assert CharacterLore.pick_idle_speech()[0] == "喵"
    finally:
        CharacterLore.set_active_profile(None)


def test_character_lore_match_pose_and_pick_idle_speech() -> None:
    try:
        CharacterLore.set_active_profile(None)
        expected_chatter = [
            PetState.PROUD,
            PetState.LISTENING,
            PetState.READING,
            None,
            PetState.ASKING,
            PetState.FLOAT,
        ]
        for line, expected in zip(DEFAULT_LINES["chatter"], expected_chatter):
            matched = CharacterLore.match_pose_for_line("chatter", line)
            assert matched not in MANUAL_ONLY_BRISTLE_STATES
            if expected is not None:
                assert matched == expected

        # 炸毛系列动作禁止经由台词匹配或随机闲聊自动触发
        for cat in ("annoyed", "puffed", "redhot", "dizzy", "sulk", "coaxed", "forgiven"):
            assert CharacterLore.match_pose_for_line(cat, "哼，要炸毛生气了！") not in MANUAL_ONLY_BRISTLE_STATES
        assert CharacterLore.match_pose_for_line("idle", "哼，本喵的尾巴才没有为你摇呢！") == PetState.IDLE3

        assert "edge" not in DEFAULT_LINES
        rng = random.Random(42)
        docked_pool = (
            set(DEFAULT_LINES["idle"])
            | set(DEFAULT_LINES["chatter"])
            | set(DEFAULT_LINES[CharacterLore.get_time_greeting_state().to_sprite_key()])
        )
        for side, expected_pose in (
            (DockSide.LEFT, PetState.EDGE_LEFT),
            (DockSide.RIGHT, PetState.EDGE_RIGHT),
        ):
            line, pose = CharacterLore.pick_idle_speech(docked_side=side, rng=rng)
            assert line in docked_pool
            assert pose == expected_pose

        edge_states = {
            PetState.EDGE_LEFT,
            PetState.EDGE_LEFT_SLEEP,
            PetState.EDGE_RIGHT,
            PetState.EDGE_RIGHT_SLEEP,
        }
        prev_line = None
        prev_pose = None
        for _ in range(30):
            line, pose = CharacterLore.pick_idle_speech(
                docked_side=DockSide.NONE,
                allow_running=False,
                exclude_line=prev_line,
                exclude_state=prev_pose,
                rng=rng,
            )
            assert pose not in edge_states
            assert pose not in MANUAL_ONLY_BRISTLE_STATES
            assert pose != PetState.RUNNING
            assert line != prev_line
            assert pose != prev_pose
            prev_line = line
            prev_pose = pose

        # 自定义台词在筛选下应被正确抽取并匹配对应姿态
        CharacterLore.set_active_profile(
            CharacterProfile(
                bubble_activity="lively",
                lines={
                    "hum": ["♪ 自定义小曲调 ✦"],
                    "chatter": ["快来画画香蕉吧！"],
                },
            )
        )
        assert CharacterLore.get_bubble_activity_preset().id == "lively"
        assert CharacterLore.match_pose_for_line("chatter", "快来画画香蕉吧！") == PetState.DRAWING

        # 验证预设气泡活跃度配置
        gentle = next(p for p in BUILTIN_PRESETS if p.id == "gentle").create_profile()
        genki = next(p for p in BUILTIN_PRESETS if p.id == "genki").create_profile()
        assert CharacterLore.get_bubble_activity_preset(gentle.bubble_activity).id == "quiet"
        assert CharacterLore.get_bubble_activity_preset(genki.bubble_activity).id == "lively"
    finally:
        CharacterLore.set_active_profile(None)


def test_character_profile_service_persists_activity_and_lines(tmp_path) -> None:
    try:
        CharacterLore.set_active_profile(None)
        svc = CharacterProfileService(str(tmp_path))
        profile = CharacterProfile(
            bubble_activity="lively",
            lines={
                "chatter": ["自定义碎碎念台词一", "自定义碎碎念台词二"],
                "hum": ["♪ 自定义哼歌台词"],
            },
        )
        svc.save(profile)

        saved_json = json.loads((tmp_path / "character.json").read_text(encoding="utf-8"))
        assert saved_json["bubbleActivity"] == "lively"

        reloaded = svc.load()
        assert reloaded.bubble_activity == "lively"
        assert reloaded.lines["chatter"] == ["自定义碎碎念台词一", "自定义碎碎念台词二"]
        assert reloaded.lines["hum"] == ["♪ 自定义哼歌台词"]
        assert reloaded.lines["drawing"] == DEFAULT_LINES["drawing"]

        # 清空某类台词后保存，应自动恢复该类内置默认台词
        reloaded.lines["hum"] = []
        svc.save(reloaded)
        assert svc.load().lines["hum"] == DEFAULT_LINES["hum"]
    finally:
        CharacterLore.set_active_profile(None)


@pytest.fixture
def pet(tmp_path):
    app = QApplication.instance() or QApplication([])
    settings = PetSettings(
        auto_walk=False,
        sound_enabled=False,
        chat_sync_enabled=False,
        chat_offline_mode=True,
        last_left=100.0,
        last_top=100.0,
    )
    sprites = SpriteManager()
    window = PetWindow(
        settings,
        Mock(settings_path=tmp_path / "settings.json"),
        sprites,
        Mock(),
        Mock(),
        GeminiChatService(),
    )
    try:
        yield window
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()
        sprites.dispose()


def _drag_to_desktop(pet: PetWindow) -> None:
    area, rect, *_ = pet._visible_sprite_work_bounds()
    pet._win_start_left, pet._win_start_top = pet.x(), pet.y()
    pet._drag_start_global = QPointF(pet.pos()) + rect.center()
    pet._start_drag_at_global_pos(QPointF(area.center()))
    pet._finish_drag_release(time.monotonic())
    assert pet._settings.docked_side == DockSide.NONE


def test_docked_startup_and_interactions_preserve_bubble_preference(pet) -> None:
    pet._settings.docked_side = DockSide.LEFT
    pet.show()
    QApplication.processEvents()
    assert pet._visual_state == PetState.EDGE_LEFT
    assert pet._override_pose is None
    assert not pet._can_trigger_idle_speech()
    assert not pet._trigger_idle_speech()
    assert pet._last_idle_speech_line is None
    assert not pet._speech_bubble.isVisible()

    pet.show_and_greet("联动唤醒")
    pet.set_speech_bubble_enabled(False)
    pet.set_speech_bubble_enabled(True)
    pet.preview_state(PetState.HAPPY)
    assert pet._settings.show_speech_bubble
    assert not pet._speech_bubble.isVisible()
    assert not pet._bubble_timer.isActive()

    _drag_to_desktop(pet)
    pet.show_bubble("已离开屏边", 3.0)
    assert pet._speech_bubble.isVisible()
    assert pet._bubble_text_lbl.text() == "已离开屏边"


def test_docking_hides_only_default_bubbles(pet) -> None:
    pet.show()
    pet.show_bubble("普通台词", 4.0)
    assert pet._speech_bubble.isVisible()
    area, rect, _, _, _, floor = pet._visible_sprite_work_bounds()
    pet.move(round(area.right() - rect.right() - 8), round(floor))
    pet._finish_drag_release(time.monotonic())
    assert pet._settings.docked_side == DockSide.RIGHT
    assert not pet._speech_bubble.isVisible()
    assert not pet._bubble_timer.isActive()

    pet.set_speech_bubble_enabled(False)
    _drag_to_desktop(pet)
    pet.show_bubble("已关闭默认气泡", 3.0)
    assert not pet._speech_bubble.isVisible()
    assert pet.show_game_detected_bubble()
    area, rect, _, _, _, floor = pet._visible_sprite_work_bounds()
    pet.move(round(area.left() - rect.left() + 8), round(floor))
    pet._finish_drag_release(time.monotonic())
    assert pet._settings.docked_side == DockSide.LEFT
    assert pet._speech_bubble.isVisible() and pet._is_forced_bubble_active
    pet.open_chat_dialog()
    original = pet._bubble_text_lbl.text()
    pet.set_speech_bubble_enabled(True)
    assert pet._is_chat_open and pet._chat_input.isVisible()
    assert pet._bubble_text_lbl.text() == original
    assert not pet._chat_message_rows


def test_empty_text_cannot_reveal_bubble_or_replace_chat_reply(pet) -> None:
    pet._suppress_loaded_default_greeting = True
    pet.show()
    for text in ("", "\n\t", "\u200b", " ✦ … "):
        pet.show_bubble(text, 3.0, force=True)
        pet._show_non_chat_bubble(text, from_sync=True)
        pet._bubble_text_lbl.setText(text)
        pet._relayout_stage_top(reveal_bubble=True)
        assert not pet._speech_bubble.isVisible()
        assert not pet._bubble_timer.isActive()
        assert not pet._is_forced_bubble_active and not pet._sync_bubble_active

    pet.open_chat_dialog()
    pet._render_chat_messages({"messages": [{"role": "assistant", "text": "✦"}]})
    assert not pet._chat_message_rows
    assert CharacterLore.has_speech_text(pet._bubble_text_lbl.text())
    pending = pet._append_chat_turn(role="assistant", sender="桌宠", text="正在思考")
    pet._on_chat_reply_ready(ChatReply("✦"), (pending, "桌宠", "离线"))
    assert "重试" in pending[2].text()
    assert not pet._chat_archive.session_path().exists()
    pet._close_bubble_click()
    pet._on_chat_reply_ready(ChatReply("  "))
    assert not pet._speech_bubble.isVisible()


def test_unfinished_actions_and_walking_are_not_interrupted_by_idle_timers(pet) -> None:
    pet._suppress_loaded_default_greeting = True
    pet._settings.auto_walk = True
    pet.show()
    QApplication.processEvents()

    # 1. 行走/跑步期间，闲聊定时器、未满步长的 AI 节拍、系统监控与悬停经过均不得中断当前步态
    pet._start_walking(1)
    assert pet._is_walking
    assert not pet._can_trigger_idle_speech()
    assert pet._effective_ai_interval_ms() >= 4500

    # 步长尚未结束时，提前触发 _ai_timer_tick 不应提前进入收步
    pet._ai_timer_tick()
    assert pet._is_walking
    assert pet._motion_engine.walk.state.value == "walking"

    # 步长结束后，_ai_timer_tick 触发平滑收步；收步途中再次触发也不会硬切
    pet._walk_until_mono = time.monotonic() - 0.1
    pet._ai_timer_tick()
    assert pet._is_walking
    assert pet._motion_engine.walk.state.value == "stopping"
    assert not pet._can_trigger_idle_speech()

    # 2. 自主动作在未播完最低停留时长前，闲聊定时器与 AI 节拍均不得抢切下一个动作
    pet._stop_walking(immediate=True)
    pet._set_autonomous_pose(PetState.STRETCH, duration_sec=4.5)
    assert pet._override_pose == PetState.STRETCH
    assert not pet._can_trigger_idle_speech()
    pet._ai_timer_tick()
    assert pet._override_pose == PetState.STRETCH

    # 播完最低停留时长后，才允许进入下一个自主动作或闲聊
    pet._autonomous_pose_until_mono = time.monotonic() - 0.1
    pet._post_action_cooldown_until_mono = 0.0
    assert pet._can_trigger_idle_speech()

    # 3. 触发「冲呀！」台词时必须固定进入跑步步态，不受随机步态抽取影响
    with (
        patch.object(CharacterLore, "pick_idle_speech", return_value=("冲呀！", PetState.RUNNING)),
        patch("views.pet_window.choose_gait_mode", return_value=WalkGaitMode.WALK),
    ):
        assert pet._trigger_idle_speech()
    assert pet._is_walking
    assert pet._motion_engine.walk.gait_mode == WalkGaitMode.RUN


def test_autonomous_actions_play_once_then_rest_before_next(pet) -> None:
    pet._suppress_loaded_default_greeting = True
    pet._settings.auto_walk = False
    pet.show()
    QApplication.processEvents()
    pet._ai_timer.stop()
    pet._idle_speech_timer.stop()
    prof = CharacterLore.get_bubble_activity_preset()
    quirk_roll = prof.ai_walk_prob + prof.ai_quirk_prob * 0.5

    with patch("views.pet_window.random.random", return_value=quirk_roll):
        # 动作播完后由帧循环自行收回待机，不再保持到下一次决策直接衔接
        pet._set_autonomous_pose(PetState.STRETCH)
        pet._frame_timer_tick()
        assert pet._override_pose == PetState.STRETCH
        pet._autonomous_pose_until_mono = time.monotonic() - 0.1
        finished_mono = time.monotonic()
        pet._frame_timer_tick()
        assert pet._override_pose is None
        rest_sec = pet._post_action_cooldown_until_mono - finished_mono
        assert prof.action_rest_min_sec <= rest_sec <= prof.action_rest_max_sec + 0.5

        # 停顿期间 AI 节拍与已到期的闲聊都不得触发下一个动作，且下一拍对齐到停顿结束
        pet._last_pet_activity_monotonic = pet._last_idle_speech_monotonic = time.monotonic() - 999.0
        pet._ai_timer_tick()
        pet._idle_speech_timer_tick()
        assert pet._override_pose is None and not pet._is_walking
        assert 0 < pet._ai_timer.interval() <= prof.action_rest_max_sec * 1000 + 1

        # 停顿结束且闲聊已到期时优先闲聊
        pet._post_action_cooldown_until_mono = 0.0
        with patch.object(CharacterLore, "pick_idle_speech", return_value=("哼歌喵", PetState.HUM)):
            pet._ai_timer_tick()
        assert pet._override_pose == PetState.HUM
        assert pet._last_idle_speech_line == "哼歌喵"

        # 配套气泡仍在显示时保持姿势，收起后才回待机并重新停顿
        pet._autonomous_pose_until_mono = time.monotonic() - 0.1
        if pet._speech_bubble.isVisible():
            pet._frame_timer_tick()
            assert pet._override_pose == PetState.HUM
            pet._hide_speech_bubble()
        pet._frame_timer_tick()
        assert pet._override_pose is None
        assert pet._post_action_cooldown_until_mono > time.monotonic()

        # 闲聊未到期时才随机下一个动作，且不与上一个重复
        pet._post_action_cooldown_until_mono = 0.0
        pet._ai_timer_tick()
        assert pet._override_is_autonomous
        assert pet._override_pose not in (None, PetState.HUM)


def test_action_rest_is_configured_for_every_activity_preset() -> None:
    for preset in BUBBLE_ACTIVITY_OPTIONS:
        # 停顿不得短于决策间隔，否则实际停顿会被节拍间隔取代
        assert preset.ai_interval_ms / 1000.0 <= preset.action_rest_min_sec < preset.action_rest_max_sec
