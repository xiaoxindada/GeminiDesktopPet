"""节日判定、穿戴分层与菜单联动的回归测试。"""

from dataclasses import fields, replace
from datetime import date, datetime
import json
import math
from pathlib import Path
from shutil import copyfile
from unittest.mock import Mock, patch

import pytest
from PySide6.QtCore import QRectF, QSize
from PySide6.QtGui import QImage, QPainter, QPixmap, QTransform
from PySide6.QtWidgets import QApplication, QMenu

from models.character_lore import COSTUME_OPTIONS, detect_festival_costume, resolve_active_costume_id
from models.pet_settings import DockSide, PetSettings, PetStyleMode, normalize_costume_id
from models.pet_state import PetState
from services.action_clip import analyze_qimage_metrics
from services.pet_physics import TransformSnapshot
from services.settings_service import SettingsService
from services.shared_menu import populate_shared_menu
from services.sprite_manager import CostumeAssets, SpriteManager
from services.stage_renderer import (
    PetStageRenderer,
    VisualRenderSlot,
    _part_transform,
    _wearable_rects,
    stage_content_bounds,
)
from services.walk_gait import STD_ANKLE, compute_chibi_walk_kinematics, compute_std_walk_kinematics
from views.pet_window import PetWindow
from views.settings_window import SettingsWindow


def test_festival_calendar_and_overrides():
    dates = {
        date(2026, 2, 15): None,
        date(2026, 2, 16): "fest_spring",  # 小月除夕
        date(2026, 2, 17): "fest_spring",
        date(2026, 2, 23): "fest_spring",
        date(2026, 2, 24): None,
        date(2026, 3, 3): "fest_lantern",
        date(2026, 6, 19): "fest_dragonboat",
        date(2026, 8, 19): "fest_qixi",
        date(2026, 9, 25): "fest_midautumn",
        date(2026, 12, 25): "fest_christmas",
        date(2028, 6, 27): None,  # 闰五月初五不重复触发端午
        date(2026, 4, 10): None,
        date(2101, 1, 1): None,
    }
    for day, expected in dates.items():
        assert detect_festival_costume(day) == expected
        assert resolve_active_costume_id("auto", day) == (expected or "default")
        assert resolve_active_costume_id("default", day) == "default"
        assert resolve_active_costume_id(" FEST_QIXI ", day) == "fest_qixi"
    assert normalize_costume_id("unknown") == normalize_costume_id(None) == "auto"


def test_costume_persistence_and_migration(tmp_path):
    service = SettingsService(tmp_path)
    for data, expected in (
        ({"auto_festival_costume": False}, "default"),
        ({"costume": {"auto_festival_costume": True}}, "auto"),
        ({"costume": {"costume_override": None}}, "auto"),
        ({"costume_override": ["fest_spring"]}, "auto"),
        ({"auto_festival_costume": False, "costume": {"costume_override": " FEST_SPRING "}}, "fest_spring"),
    ):
        service.settings_path.write_text(json.dumps(data), encoding="utf-8")
        settings = service.load()
        assert settings.costume_override == expected
        service.save(settings)
        assert service.load().costume_override == expected
        assert "auto_festival_costume" not in service.settings_path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def sprites():
    app = QApplication.instance() or QApplication([])
    manager = SpriteManager()
    manager.preload_all()
    yield manager
    manager.dispose()


def test_costume_assets(sprites):
    parts = {"headwear", "upper_outfit", "waist_skirt", "walk_chibi", "walk_std"}
    assert {part.name for part in fields(CostumeAssets)} == parts | {"headwear_back"}
    root = Path(__file__).resolve().parents[1] / "Assets" / "Costumes"
    ids = {option.id for option in COSTUME_OPTIONS} - {"auto", "default"}
    assert len(ids) == 6
    for cid in ids:
        expected = parts | {"headwear_back"} if cid == "fest_christmas" else parts
        assert {p.stem for p in (root / cid).glob("*.png")} == expected
        assets = sprites.get_costume_assets(cid)
        assert sprites.get_costume_assets(cid) is assets
        assert all(getattr(assets, name).hasAlphaChannel() for name in expected)
        if cid == "fest_christmas":
            assert assets.headwear.size() == assets.headwear_back.size() == QSize(1000, 600)
        else:
            assert assets.headwear_back is None
            assert assets.headwear.size() == QSize(720, 432)
        assert assets.upper_outfit.size() == QSize(512, 320)
        assert assets.waist_skirt.size() == QSize(512, 420)
        assert assets.walk_chibi.size() == sprites.walk_rig.chibi_body.size()
        assert assets.walk_std.size() == sprites.walk_rig.std_body.size()
    assert sprites.get_costume_assets("default").is_empty
    assert sprites.get_costume_assets("unknown").is_empty
    assert CostumeAssets(headwear=QPixmap()).is_empty


def test_missing_costume_parts_are_independent(sprites, tmp_path):
    folder = tmp_path / "Costumes" / "fest_spring"
    folder.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / "Assets" / "Costumes" / "fest_spring"
    copyfile(source / "headwear.png", folder / "headwear.png")
    (folder / "upper_outfit.png").write_bytes(b"invalid")
    manager = SpriteManager(str(tmp_path))
    try:
        assets = manager.get_costume_assets("fest_spring")
        assert assets.headwear is not None and not assets.is_empty
        assert assets.upper_outfit is assets.waist_skirt is None
        assert manager.get_costume_assets("fest_lantern").is_empty
    finally:
        manager.dispose()


@pytest.mark.parametrize("style", list(PetStyleMode))
def test_wearable_ratios_and_anchors(style):
    std = style == PetStyleMode.STANDARD
    ratios = {"headwear": 5 / 3, "upper_outfit": 8 / 5, "waist_skirt": 128 / 105}
    rect = QRectF(23.5, 11.2, 320, 500 if std else 400)
    parent = QTransform().translate(7, 14).rotate(-8).scale(-0.63, 1.05).rotate(4)
    for state in PetState:
        parts = list(_wearable_rects(rect, style, state))
        for name, x, y, angle, target in parts:
            assert target.width() / target.height() == pytest.approx(ratios[name])
            # 镜像、转身和弹性缩放叠加后，中心仍随角色移动，两轴仍然正交且等长。
            matrix = _part_transform(parent, x, y, angle)
            assert matrix.map(0.0, 0.0) == pytest.approx(parent.map(x, y))
            assert matrix.determinant() < 0
            a, b = matrix.m11(), matrix.m12()
            c, d = matrix.m21(), matrix.m22()
            assert math.hypot(a, b) == pytest.approx(math.hypot(c, d))
            assert a * c + b * d == pytest.approx(0)
        if state == PetState.IDLE:
            by_name = {name: (y, target) for name, _, y, _, target in parts}
            collar_y, collar = by_name["upper_outfit"]
            waist_y, waist = by_name["waist_skirt"]
            assert 0.55 <= collar.width() / (116 if std else 128) <= 0.65
            assert waist.width() < collar.width()
            assert waist_y > collar_y + collar.height()


@pytest.mark.parametrize("style", list(PetStyleMode))
def test_costumed_stage_and_dirty_bounds(sprites, style):
    std = style == PetStyleMode.STANDARD
    height = 300 if std else 240
    cid = "fest_lantern"
    assets = sprites.get_costume_assets(cid)
    for state in (
        PetState.IDLE, PetState.HAPPY, PetState.PAT, PetState.THINKING, PetState.SLEEPING,
        PetState.SULK, PetState.COMPACT, PetState.FLOAT, PetState.DIZZY, PetState.RUNNING,
        PetState.EDGE_LEFT, PetState.EDGE_RIGHT, PetState.EDGE_LEFT_SLEEP, PetState.EDGE_RIGHT_SLEEP,
    ):
        rig = state == PetState.RUNNING
        dock = DockSide.NONE
        if state in (PetState.EDGE_LEFT, PetState.EDGE_LEFT_SLEEP):
            dock = DockSide.LEFT
        if state in (PetState.EDGE_RIGHT, PetState.EDGE_RIGHT_SLEEP):
            dock = DockSide.RIGHT
        clip = None if rig else sprites.get_clip(state, style)
        pm = clip.preview_pixmap() if clip else None
        size = (assets.walk_std if std else assets.walk_chibi).size() if rig else clip.content_rect(pm).size()
        rect = QRectF(200, 160, height * size.width() / size.height(), height)
        pivot = PetStageRenderer.pivot_for_rect(rect, dock)
        tf = TransformSnapshot() if dock != DockSide.NONE else TransformSnapshot(
            facing_sign=-1, angle=6, scale_x=0.87, scale_y=1.04,
        )
        slot = VisualRenderSlot(
            state.value, clip, pm, rig and not std, rig and std, rect, tf,
            compute_chibi_walk_kinematics(0.7, 1, torso_width=0.8),
            compute_std_walk_kinematics(0.7, 1, torso_width=0.8),
            dock, style, costume_id=cid, visual_state=state,
        )

        def render(parts):
            image = QImage(680, 560, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(0)
            with QPainter(image) as painter:
                for front in (False, True):
                    if front:
                        PetStageRenderer.paint_slot(painter, replace(slot, costume_assets=parts), sprites.walk_rig)
                    if state == PetState.DIZZY:
                        PetStageRenderer.paint_dizzy_halo(
                            painter, sprite_rect=rect, pivot_x=pivot[0], pivot_y=pivot[1], transform=tf,
                            anim_time=0.4, scale=1, style_mode=style, visual_state=state,
                            anchor_x_norm=0.5, front_layer=front, costumed=True,
                        )
            return image

        image = render(assets)
        assert image != render(replace(assets, headwear=None))
        assert image != render(CostumeAssets(headwear=assets.headwear))
        hidden = rig or dock != DockSide.NONE or state in (PetState.SULK, PetState.COMPACT)
        assert (image == render(replace(assets, waist_skirt=None))) == hidden, state
        bounds = stage_content_bounds(
            rect, pivot, tf, uses_rig=rig, costume_id=cid, style_mode=style,
            docked_side=dock, visual_state=state,
        )
        # 透明包围盒额外含两像素抗锯齿余量。
        content = analyze_qimage_metrics(image).content_rect.adjusted(2, 2, -2, -2)
        assert bounds.toAlignedRect().contains(content), state
        if dock == DockSide.LEFT:
            assert content.left() >= rect.left()
        if dock == DockSide.RIGHT:
            assert content.right() < rect.right()


@pytest.mark.parametrize("style", list(PetStyleMode))
def test_walk_turn_and_dpi(sprites, style):
    std = style == PetStyleMode.STANDARD
    assets = sprites.get_costume_assets("fest_midautumn")
    body = sprites.walk_rig.std_body if std else sprites.walk_rig.chibi_body
    height = 300 if std else 240
    width = height * body.width() / body.height()
    rect = QRectF(200 - width / 2, 45, width, height)
    pivot = PetStageRenderer.pivot_for_rect(rect, DockSide.NONE)

    def render(slot, dpr):
        image = QImage(int(400 * dpr), int(400 * dpr), QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(dpr)
        image.fill(0)
        with QPainter(image) as painter:
            PetStageRenderer.paint_slot(painter, slot, sprites.walk_rig)
        return image

    for sign, phase, torso in ((1, 0, 1), (1, 1.6, 0.5), (-1, 3.2, 0.5), (-1, 4.7, 1)):
        tf = TransformSnapshot(facing_sign=sign)
        slot = VisualRenderSlot(
            "rig", None, None, not std, std, rect, tf,
            compute_chibi_walk_kinematics(phase, 1, torso_width=torso),
            compute_std_walk_kinematics(phase, 1, torso_width=torso),
            DockSide.NONE, style, costume_id="fest_midautumn", costume_assets=assets,
        )
        bounds = stage_content_bounds(rect, pivot, tf, uses_rig=True, costume_id=slot.costume_id, style_mode=style)
        original = render(slot, 1)
        for dpr in (1.25, 2):
            image = render(slot, dpr)
            content = analyze_qimage_metrics(image).content_rect.adjusted(2, 2, -2, -2)
            assert QTransform().scale(dpr, dpr).mapRect(bounds).toAlignedRect().contains(content)
        assert original == render(slot, 1)
        assert original != render(replace(slot, costume_assets=CostumeAssets(headwear=assets.headwear)), 1)

    if std:
        # 原始画布的前肩与两件步行配饰不相交，换装前后该区必须逐像素相同。
        still = replace(slot, transform=TransformSnapshot(), std_kinematics=compute_std_walk_kinematics(0, 1, 0))
        unit = height / body.height()
        shoulder = QRectF(
            rect.center().x() + (88 - STD_ANKLE[0]) * unit, rect.top() + 200 * unit, 60 * unit, 65 * unit,
        ).toAlignedRect()
        plain = render(replace(still, costume_assets=None), 1)
        assert render(still, 1).copy(shoulder) == plain.copy(shoulder)


def test_costume_menu_settings_and_still_frame(sprites, tmp_path):
    settings = PetSettings(costume_override="default", particles_enabled=False, auto_walk=False,
                           sound_enabled=False, show_speech_bubble=False, chat_sync_enabled=False)
    service = SettingsService(tmp_path)
    pet = PetWindow(settings, service, sprites, Mock(), Mock(), Mock())
    try:
        pet.apply_settings_to_window()
        pet._frame_timer.stop()
        pet._ai_timer.stop()
        with patch.object(SettingsWindow, "_refresh_follow_badges"), patch.object(
            SettingsWindow, "_startup_enabled", return_value=False
        ):
            panel = SettingsWindow(settings, service, Mock(), pet.apply_settings_to_window)
            pet.settings_synced.connect(lambda: panel.sync_from_settings(force=False))
            tray = QMenu(pet)
            populate_shared_menu(tray, pet.shared_menu_spec())
            action = pet._costume_actions["fest_spring"]
            for menu in (pet._context_menu, tray):
                assert any(a.menu() and action in a.menu().actions() for a in menu.actions())
            panel._opacity_slider.setValue(85)
            action.trigger()
            assert panel._costume_combo.currentData() == pet._costume_id == "fest_spring"
            assert panel._opacity_slider.value() == 85
            panel._costume_combo.setCurrentIndex(panel._costume_combo.findData("fest_qixi"))
            pet.settings_synced.emit()
            assert panel.confirm_and_save()
            assert pet._costume_id == service.load().costume_override == "fest_qixi"
            assert pet._costume_actions["fest_qixi"].isChecked() and not action.isChecked()
            with patch.object(service, "save", side_effect=OSError), patch("views.pet_window.AppLogger.error"):
                action.trigger()
            assert pet._costume_actions["fest_qixi"].isChecked() and not action.isChecked()
            assert settings.costume_override == pet._costume_id == panel._costume_combo.currentData() == "fest_qixi"
            panel.close()

        frame, rect = pet._resolve_active_frame(), pet._get_local_sprite_rect()
        before = pet._describe_stage(frame, rect)
        pet._anim_time += 1.0
        assert pet._stage_looks_same(before, pet._describe_stage(frame, rect))
        pet._particle_system.spawn("✦", "#FFFFFF", 30, 30, 0, 0, 1)
        particle_frame = pet._describe_stage(frame, rect)
        assert particle_frame.bounds.contains(30, 30)
        assert not pet._stage_looks_same(before, particle_frame)
        pet._particle_system.step(2)
        assert not pet._stage_looks_same(particle_frame, pet._describe_stage(frame, rect))
    finally:
        pet.close()


def test_auto_costume_rollover_while_dozing(sprites, tmp_path):
    settings = PetSettings(auto_walk=False, doze_mode=True, show_speech_bubble=False, chat_sync_enabled=False)
    service = SettingsService(tmp_path)
    sound = Mock()
    pet = PetWindow(settings, service, sprites, sound, Mock(), Mock())
    try:
        pet.apply_settings_to_window()
        auto = pet._costume_actions["auto"]
        old_pose = pet._visual_state
        sound.reset_mock()
        with patch("views.pet_window.datetime") as clock, patch.object(pet, "isVisible", return_value=True):
            for day, expected in ((23, "default"), (24, "fest_christmas"), (26, "fest_christmas"), (27, "default")):
                clock.now.return_value = datetime(2026, 12, day)
                pet._idle_speech_timer_tick()
                assert pet._costume_id == expected
                assert auto.isChecked() and ("圣诞" in auto.text()) == (expected != "default")
                assert pet._visual_state == old_pose
            sound.play.assert_not_called()
            # 系统日期回拨，菜单也应立即刷新。手动选择则不受后续跨日影响。
            clock.now.return_value = datetime(2026, 12, 25)
            pet.sync_shared_menu()
            assert pet._costume_id == "fest_christmas"
            pet._costume_actions["fest_qixi"].trigger()
            clock.now.return_value = datetime(2027, 1, 1)
            pet._idle_speech_timer_tick()
            assert pet._costume_id == service.load().costume_override == "fest_qixi"
    finally:
        pet.close()
