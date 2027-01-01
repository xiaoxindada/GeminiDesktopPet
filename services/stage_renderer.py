"""桌宠舞台渲染器与 A/B 双槽交叉淡化控制器。

将贴图归一化矩形计算、A/B 槽快退低残影交叉淡化（90ms）、骨骼步行渲染
及晕眩星光环绘制从 PetWindow 中独立解耦，统一消费 ActionClip 与 TransformSnapshot。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import lru_cache
import math
from typing import Any, Callable, Iterator, Optional, Sequence

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QPixmap, QTransform

from models.pet_settings import DockSide, PetStyleMode
from models.pet_state import PetState
from services.action_clip import ActionClip, analyze_pixmap_metrics
from services.pet_physics import StageParticle, TransformSnapshot, clamp
from services.sprite_manager import CostumeAssets, WalkRigAssets, draw_pixmap_smooth, resolve_smooth_source
from services.walk_gait import (
    CHIBI_ANKLE_L,
    CHIBI_ANKLE_R,
    CHIBI_ART_SIZE,
    CHIBI_HIP_L,
    CHIBI_HIP_R,
    CHIBI_PELVIS_X,
    CHIBI_STANCE_X,
    STD_ANKLE,
    STD_ART_SIZE,
    STD_HIP,
    STD_KNEE,
    wave_offset,
)


CROSSFADE_DURATION_SEC = 0.09
_UI_FONT_CACHE: dict[int, QFont] = {}


def _cached_ui_font(size: int) -> QFont:
    """缓存文字粒子使用的粗体 UI 字体。"""
    key = max(8, int(size))
    font = _UI_FONT_CACHE.get(key)
    if font is None:
        font = QFont("Microsoft YaHei UI")
        font.setBold(True)
        font.setPointSize(key)
        _UI_FONT_CACHE[key] = font
    return font


def _star_path(points: int) -> QPainterPath:
    """单位半径的星芒不依赖系统字体，旋转时仍以轨道采样点为中心。"""
    star = QPainterPath()
    star.moveTo(0, -1)
    for i in range(1, points * 2):
        angle = math.pi * i / points
        radius = 1.0 if i % 2 == 0 else (0.38 if points == 5 else 0.28)
        star.lineTo(radius * math.sin(angle), -radius * math.cos(angle))
    star.closeSubpath()
    return star


_ORBIT_STARS = (
    (_star_path(5), "#FDE047", False),
    (_star_path(4), "#C4B5FD", False),
    (_star_path(4), "#38BDF8", True),
    (_star_path(5), "#F9A8D4", False),
    (_star_path(4), "#FDE047", False),
)


# 骨架图层的贴图、目标与源矩形在缩放不变时逐帧相同，缓存后每帧只需更新关节变换
_LAYER_CACHE_MAX = 96
_layer_cache: dict[tuple, Any] = {}


def _cached_layer(key: tuple, build: Callable[[], Any]) -> Any:
    layer = _layer_cache.get(key)
    if layer is None:
        layer = build()
        if len(_layer_cache) >= _LAYER_CACHE_MAX:
            _layer_cache.clear()
        _layer_cache[key] = layer
    return layer


def _device_ratio(painter: QPainter) -> float:
    device = painter.device()
    return float(device.devicePixelRatioF()) if device is not None else 1.0


def draw_pixmap_uniform(painter: QPainter, pixmap: Optional[QPixmap], target: QRectF) -> None:
    """按原始宽高比将 QPixmap 等比缩放并居中绘制，并自动裁去大面积空透明边以降低 CPU 旋转混合开销。"""
    if pixmap is None or pixmap.isNull() or target.width() <= 0 or target.height() <= 0:
        return

    def build() -> tuple[QRectF, QPixmap, QRectF]:
        pw, ph = float(pixmap.width()), float(pixmap.height())
        ratio = min(target.width() / pw, target.height() / ph)
        dx = target.x() + (target.width() - pw * ratio) * 0.5
        dy = target.y() + (target.height() - ph * ratio) * 0.5
        content = analyze_pixmap_metrics(pixmap).content_rect
        sub_target = QRectF(
            dx + content.x() * ratio,
            dy + content.y() * ratio,
            content.width() * ratio,
            content.height() * ratio,
        )
        image, source = resolve_smooth_source(painter, pixmap, sub_target, content) or (
            pixmap,
            QRectF(content),
        )
        return (sub_target, image, source)

    key = (pixmap.cacheKey(), _device_ratio(painter), *target.getRect())
    painter.drawPixmap(*_cached_layer(key, build))


def draw_pixmap_bent(
    painter: QPainter,
    pixmap: Optional[QPixmap],
    art_size: tuple[float, float],
    unit: float,
    root: float,
    offset_at: Callable[[float], float],
    *,
    horizontal: bool = False,
) -> None:
    """绘制可弯曲图层：root 之前保持刚性，之后切成若干条带逐段剪切，拼成连续弯曲的曲线。

    root 为贴图像素坐标；offset_at(t) 给出 t∈[0,1]（根部→末端）处的横向偏移，
    horizontal=True 时沿 x 轴延伸、纵向偏移（用于横向尾巴）。
    """
    if pixmap is None or pixmap.isNull():
        return

    def build() -> tuple:
        # 贴图可能不是标准尺寸，先折算到部件坐标系，再只处理非透明区域
        kx = art_size[0] / pixmap.width()
        ky = art_size[1] / pixmap.height()
        content = analyze_pixmap_metrics(pixmap).content_rect
        target = QRectF(
            content.x() * kx * unit, content.y() * ky * unit,
            content.width() * kx * unit, content.height() * ky * unit,
        )
        image, src = resolve_smooth_source(painter, pixmap, target, content) or (pixmap, QRectF(content))
        begin, end = (target.left(), target.right()) if horizontal else (target.top(), target.bottom())
        bend_from = clamp(root * unit, begin, end)
        length = end - bend_from
        count = int(clamp(math.ceil(length / 20.0), 3, 7))
        sx, sy = src.width() / target.width(), src.height() / target.height()

        def band(a: float, b: float) -> tuple[QRectF, QRectF]:
            rect = (
                QRectF(a, target.top(), b - a, target.height())
                if horizontal
                else QRectF(target.left(), a, target.width(), b - a)
            )
            return rect, QRectF(
                src.x() + (rect.x() - target.x()) * sx, src.y() + (rect.y() - target.y()) * sy,
                rect.width() * sx, rect.height() * sy,
            )

        # 相邻条带重叠约 1 像素，避免旋转后接缝处透出底色
        overlap = 1.2
        rigid = band(begin, min(end, bend_from + overlap)) if bend_from > begin else None
        edges = [bend_from + length * i / count for i in range(count + 1)]
        bands = [
            (a, b - a, *band(a, min(end, b + overlap))) for a, b in zip(edges, edges[1:])
        ] if length >= 1.0 else []
        return (image, target, src, rigid, bands, count)

    key = (pixmap.cacheKey(), _device_ratio(painter), art_size, unit, root, horizontal)
    image, target, src, rigid, bands, count = _cached_layer(key, build)
    offsets = [offset_at(i / count) for i in range(count + 1)]
    if not bands or max(map(abs, offsets)) < 0.05:
        painter.drawPixmap(target, image, src)
        return

    base = painter.worldTransform()
    if rigid is not None:
        painter.drawPixmap(rigid[0], image, rigid[1])
    for i, (start, span, band_target, band_src) in enumerate(bands):
        slope = (offsets[i + 1] - offsets[i]) / span
        shift = offsets[i] - slope * start
        shear = (
            QTransform(1.0, slope, 0.0, 1.0, 0.0, shift)
            if horizontal
            else QTransform(1.0, 0.0, slope, 1.0, shift, 0.0)
        )
        painter.setWorldTransform(shear * base)
        painter.drawPixmap(band_target, image, band_src)
    painter.setWorldTransform(base)


# 以内置立绘的 Alpha 内容框顶部中点为原点，Q 版按 400 高、标准版按 500 高标定。
# 每个锚点只标定 x、y、画布宽度和旋转角。头饰绕中心转，领饰、腰坠绕上边中点转。
_Anchor = tuple[int, int, int, int]


@dataclass(frozen=True)
class _CostumeFit:
    head: _Anchor
    upper: Optional[_Anchor]
    waist: Optional[_Anchor] = None


_CHIBI_FITS = {
    PetState.IDLE: _CostumeFit((-18, 66, 148, -3), (-18, 225, 74, 0), (-20, 291, 45, 0)),
    PetState.IDLE2: _CostumeFit((-12, 62, 136, -5), (1, 194, 71, 2), (0, 263, 40, 0)),
    PetState.IDLE3: _CostumeFit((-24, 63, 138, -12), (-2, 199, 68, 0), (-2, 265, 40, 0)),
    PetState.HAPPY: _CostumeFit((-11, 61, 130, -4), (-3, 195, 68, 0), (-5, 257, 40, 0)),
    PetState.HUM: _CostumeFit((-24, 65, 134, -8), (-8, 200, 71, 0), (-13, 270, 41, 0)),
    PetState.LISTENING: _CostumeFit((-3, 65, 133, 3), (-5, 204, 66, 1), (-5, 270, 41, 0)),
    PetState.THINKING: _CostumeFit((-25, 64, 136, -9), (-7, 198, 69, 1), (-9, 265, 41, 0)),
    PetState.PAT: _CostumeFit((-34, 63, 138, -12), (-3, 204, 70, -1), (-6, 271, 41, 0)),
    PetState.SLEEPING: _CostumeFit((-49, 62, 140, -19), (-4, 205, 68, -5), (-5, 269, 42, 0)),
    PetState.SULK: _CostumeFit((-12, 61, 140, -12), (-13, 198, 67, 3)),
    PetState.COMPACT: _CostumeFit((-27, 66, 134, -9), (-4, 191, 69, 0)),
    PetState.FLOAT: _CostumeFit((16, 82, 107, 19), (-13, 179, 65, 16), (-35, 233, 39, 5)),
    PetState.DIZZY: _CostumeFit((2, 65, 135, 13), (-9, 190, 70, 0), (-8, 257, 41, 0)),
    PetState.EDGE_LEFT: _CostumeFit((-22, 61, 121, 11), (-61, 175, 60, 10)),
    PetState.EDGE_RIGHT: _CostumeFit((14, 59, 120, -16), (59, 174, 61, -13)),
    PetState.EDGE_LEFT_SLEEP: _CostumeFit((-25, 61, 120, 16), (-57, 174, 60, 12)),
    PetState.EDGE_RIGHT_SLEEP: _CostumeFit((20, 58, 119, -21), (56, 171, 60, -15)),
    PetState.READING: _CostumeFit((-10, 65, 134, -2), (-8, 199, 71, 0), (-11, 271, 41, 0)),
    PetState.WRITING: _CostumeFit((-10, 65, 137, 1), (-5, 202, 70, 0), (-10, 277, 41, 0)),
    PetState.RUNNING: _CostumeFit((-21, 61, 133, -6), (-4, 194, 66, 1), (-6, 256, 40, 0)),
    PetState.SEARCHING: _CostumeFit((-18, 67, 136, -6), (-7, 201, 68, 0), (-8, 271, 41, 0)),
    PetState.DELEGATING: _CostumeFit((-23, 58, 119, -15), (22, 171, 63, -29), (52, 215, 37, -8)),
    PetState.DRAWING: _CostumeFit((29, 60, 124, 7), (16, 174, 63, 12), (6, 239, 38, 4)),
    PetState.OOPS: _CostumeFit((-19, 58, 141, -4), (-11, 198, 68, 0), (-13, 264, 40, 0)),
    PetState.PROUD: _CostumeFit((-16, 57, 135, -9), (1, 187, 65, 2), (-4, 257, 39, 1)),
    PetState.STRETCH: _CostumeFit((-11, 62, 126, -3), (-2, 185, 60, 0), (-3, 249, 40, 0)),
    PetState.SURPRISED: _CostumeFit((-10, 65, 133, -3), (-4, 203, 71, 0), (-5, 270, 40, 0)),
    PetState.TIRED: _CostumeFit((-31, 64, 141, -11), (-8, 205, 68, -1), (-10, 267, 40, 0)),
    PetState.YAWN: _CostumeFit((-23, 65, 135, -5), (-9, 204, 69, 0), (-12, 270, 41, 0)),
    PetState.ASKING: _CostumeFit((-3, 59, 122, 10), (-32, 172, 65, 1), (-23, 243, 38, 0)),
    PetState.GREET_DAWN: _CostumeFit((-12, 65, 139, -8), (0, 188, 68, 0), (-1, 251, 40, 0)),
    PetState.GREET_MORNING: _CostumeFit((-20, 64, 131, -6), (-1, 187, 69, 0), (-2, 253, 40, 0)),
    PetState.GREET_NOON: _CostumeFit((-10, 65, 130, 1), (-6, 191, 70, 0), (-6, 254, 40, 0)),
    PetState.GREET_AFTERNOON: _CostumeFit((-2, 63, 124, 6), (-7, 186, 68, 0), (-12, 256, 39, 0)),
    PetState.GREET_EVENING: _CostumeFit((-28, 60, 123, -12), (-5, 181, 64, -7), (1, 250, 39, 0)),
    PetState.GREET_NIGHT: _CostumeFit((-15, 62, 125, -7), (4, 178, 66, 5), (0, 247, 40, 2)),
    PetState.BYE: _CostumeFit((-7, 59, 118, 7), (-21, 165, 57, -8), (-16, 231, 34, -5)),
    PetState.BUSY_LEFT: _CostumeFit((-34, 56, 114, -2), (-32, 177, 60, -1), (-29, 250, 37, 3)),
    PetState.BUSY_RIGHT: _CostumeFit((34, 56, 114, 2), (42, 174, 60, 1), (34, 246, 37, -3)),
    PetState.SWAMPED_LEFT: _CostumeFit((-49, 57, 124, -10), (-18, 176, 63, -8), (-10, 248, 36, -4)),
    PetState.SWAMPED_RIGHT: _CostumeFit((48, 56, 119, 8), (30, 172, 63, 8), (25, 242, 36, 3)),
    PetState.ANNOYED: _CostumeFit((-17, 65, 136, -2), (-5, 188, 70, 0), (-5, 256, 41, 0)),
    PetState.PUFFED: _CostumeFit((-12, 63, 132, -4), (0, 189, 71, 0), (1, 260, 40, 0)),
    PetState.REDHOT: _CostumeFit((-16, 67, 138, -3), (-2, 192, 70, 0), (-3, 254, 40, 0)),
    PetState.COAXED: _CostumeFit((-18, 61, 123, -8), (9, 179, 64, 0), (2, 248, 39, 0)),
    PetState.FORGIVEN: _CostumeFit((-35, 62, 131, -12), (-7, 192, 69, 0), (2, 260, 40, 0)),
    PetState.UPDATE: _CostumeFit((-9, 64, 116, -4), (2, 189, 62, 0), (1, 253, 40, 0)),
}

_STD_FITS = {
    PetState.IDLE: _CostumeFit((-7, 31, 68, -13), (2, 98, 65, 4), (-22, 187, 45, 2)),
    PetState.IDLE2: _CostumeFit((-12, 30, 68, -20), (13, 96, 61, 2), (6, 188, 42, 2)),
    PetState.IDLE3: _CostumeFit((-16, 29, 70, -11), (-6, 96, 63, 1), (-12, 184, 43, 0)),
    PetState.HAPPY: _CostumeFit((-12, 31, 67, -17), (11, 100, 60, 0), (8, 187, 40, -4)),
    PetState.HUM: _CostumeFit((-7, 31, 68, -17), (19, 98, 60, 4), (22, 193, 41, 1)),
    PetState.LISTENING: _CostumeFit((-36, 33, 69, -17), (-15, 111, 62, -9), (-5, 185, 42, -3)),
    PetState.THINKING: _CostumeFit((-12, 30, 66, -16), (16, 94, 56, 4), (-5, 190, 42, 4)),
    PetState.PAT: _CostumeFit((-21, 30, 69, -16), (5, 113, 63, -2), (5, 200, 44, 0)),
    PetState.SLEEPING: _CostumeFit((1, 33, 70, -5), (7, 100, 63, 0), (7, 195, 43, 0)),
    PetState.SULK: _CostumeFit((-18, 56, 102, -15), (5, 163, 80, -5)),
    PetState.COMPACT: _CostumeFit((-18, 48, 91, -17), (15, 139, 75, -4)),
    PetState.FLOAT: _CostumeFit((5, 67, 66, -18), (22, 131, 62, 19), (-29, 207, 46, 6)),
    PetState.DIZZY: _CostumeFit((-64, 39, 68, -26), (-31, 114, 63, -22), (-9, 197, 43, -7)),
    PetState.EDGE_LEFT: _CostumeFit((-31, 44, 65, 21), (-61, 104, 58, 14)),
    PetState.EDGE_RIGHT: _CostumeFit((36, 43, 65, -21), (71, 105, 57, -17)),
    PetState.EDGE_LEFT_SLEEP: _CostumeFit((-53, 35, 66, -19), (-46, 103, 53, 16)),
    PetState.EDGE_RIGHT_SLEEP: _CostumeFit((42, 41, 67, -22), (49, 104, 57, -14)),
    PetState.READING: _CostumeFit((-2, 32, 69, 1), (5, 101, 63, 0), (0, 194, 42, 0)),
    PetState.WRITING: _CostumeFit((-10, 33, 69, -12), (6, 103, 59, 8), (-18, 193, 41, 2)),
    PetState.RUNNING: _CostumeFit((88, 34, 68, -4), (90, 110, 58, 20), (56, 207, 40, 10)),
    PetState.SEARCHING: _CostumeFit((-3, 33, 68, -12), (3, 102, 59, 5), (-14, 189, 42, 2)),
    PetState.DELEGATING: _CostumeFit((-5, 35, 69, -15), (10, 99, 59, -6), (11, 189, 42, 1)),
    PetState.DRAWING: _CostumeFit((10, 60, 59, -8), (12, 126, 57, -10), (11, 204, 41, -1)),
    PetState.OOPS: _CostumeFit((-3, 28, 65, -8), (1, 95, 58, 0), (-2, 190, 40, 0)),
    PetState.PROUD: _CostumeFit((-7, 27, 66, -14), (3, 96, 63, 14), (-23, 186, 42, 1)),
    PetState.STRETCH: _CostumeFit((-3, 46, 61, -9), (2, 111, 54, 6), (-10, 198, 41, 2)),
    PetState.SURPRISED: _CostumeFit((24, 39, 71, 9), (3, 99, 61, 15), (-29, 182, 43, 3)),
    PetState.TIRED: _CostumeFit((-10, 50, 72, -10), (5, 117, 62, 0), (4, 196, 43, 0)),
    PetState.YAWN: _CostumeFit((-29, 34, 67, -16), (0, 103, 57, 2), (-3, 195, 42, 1)),
    PetState.ASKING: _CostumeFit((-26, 38, 68, -20), (10, 101, 60, -3), (1, 190, 43, 1)),
    PetState.GREET_DAWN: _CostumeFit((-2, 37, 62, -12), (9, 101, 60, 6), (-10, 188, 42, 2)),
    PetState.GREET_MORNING: _CostumeFit((-11, 30, 68, -15), (14, 98, 60, 3), (1, 187, 43, 2)),
    PetState.GREET_NOON: _CostumeFit((-12, 35, 69, -12), (5, 97, 60, 7), (-24, 187, 42, 2)),
    PetState.GREET_AFTERNOON: _CostumeFit((-5, 34, 68, -16), (9, 97, 62, 6), (-9, 186, 43, 2)),
    PetState.GREET_EVENING: _CostumeFit((-13, 34, 68, -16), (19, 97, 63, -2), (6, 185, 43, 3)),
    PetState.GREET_NIGHT: _CostumeFit((-31, 38, 71, -20), (9, 100, 63, 9), (-21, 191, 42, 2)),
    PetState.BYE: _CostumeFit((3, 32, 65, -16), None, (25, 173, 41, -2)),
    PetState.BUSY_LEFT: _CostumeFit((-12, 31, 70, -10), (0, 98, 60, 5), (-17, 189, 42, 2)),
    PetState.BUSY_RIGHT: _CostumeFit((13, 33, 69, 7), (1, 104, 59, -10), (22, 189, 42, -4)),
    PetState.SWAMPED_LEFT: _CostumeFit((-44, 35, 74, -9), (-43, 108, 61, -9), (-19, 195, 41, -2)),
    PetState.SWAMPED_RIGHT: _CostumeFit((46, 46, 74, -4), (52, 114, 62, 10), (31, 209, 41, 7)),
    PetState.ANNOYED: _CostumeFit((-11, 36, 70, -13), (4, 100, 60, 9), (-19, 189, 42, 2)),
    PetState.PUFFED: _CostumeFit((-4, 30, 68, -8), (-8, 97, 58, 6), (-18, 190, 42, 2)),
    PetState.REDHOT: _CostumeFit((-6, 38, 72, -7), (9, 104, 59, 1), (4, 194, 43, 1)),
    PetState.COAXED: _CostumeFit((-15, 33, 67, -14), (6, 101, 59, 5), (-7, 197, 42, 2)),
    PetState.FORGIVEN: _CostumeFit((-10, 32, 68, -15), (9, 97, 60, 8), (-7, 188, 41, 2)),
    PetState.UPDATE: _CostumeFit((11, 54, 64, -14), (17, 116, 58, 11), (-19, 202, 40, 2)),
}

# 手、书本等在配饰前方，只从配饰层扣除这些轮廓。
def _paired_sleeves(cx: int, y: int, gap: int = 10) -> tuple[tuple[int, ...], ...]:
    """双手举在胸前的动作共用袖口轮廓，按两拳间距定位。"""
    outline = ((0, 9), (4, 1), (13, 0), (22, 6), (24, 14), (34, 23), (40, 39),
               (33, 57), (19, 64), (5, 51), (-1, 33))
    return tuple(
        tuple(value for x, dy in outline for value in (cx + sign * (gap + x), y + dy))
        for sign in (-1, 1)
    )


_CHIBI_FOREGROUND = {
    PetState.HUM: _paired_sleeves(-10, 211),
    PetState.OOPS: _paired_sleeves(-13, 186, 13),
    PetState.SURPRISED: _paired_sleeves(-5, 209, 14),
    PetState.DIZZY: ((-48, 226, -33, 209, -24, 206, -18, 208, -14, 213, -15, 221, -12, 225,
                      -13, 236, -26, 240, -47, 234),
                     (-6, 225, 0, 215, 7, 212, 16, 215, 37, 230, 19, 247, -6, 238),),
    PetState.COMPACT: ((-43, 204, -24, 205, -14, 209, -5, 220, -2, 226, 4, 215,
                        14, 206, 33, 201, 36, 251, -45, 251),),
    PetState.FORGIVEN: _paired_sleeves(-4, 205, 2),
    PetState.COAXED: _paired_sleeves(5, 190, 2),
    PetState.REDHOT: _paired_sleeves(-8, 183, 21),
    PetState.IDLE2: _paired_sleeves(-1, 219, 0),
    PetState.IDLE3: ((-42, 238, -30, 234, -15, 245, -1, 267, 18, 239, 32, 237, 40, 259, 40, 283,
                      23, 286, 9, 296, -11, 296, -25, 286, -48, 288),),
    PetState.TIRED: ((-48, 236, -25, 242, -18, 278, -15, 299, -22, 307, -40, 305, -58, 295),
                     (4, 283, 13, 241, 34, 239, 42, 298, 24, 307, 8, 303)),
    PetState.YAWN: ((-78, 234, -52, 209, -43, 196, -21, 177, -14, 190, -35, 239, -54, 261, -74, 263),),
    PetState.LISTENING: ((-83, 249, -76, 212, -59, 193, -47, 206, -40, 235, -57, 261, -79, 262),),
    PetState.SEARCHING: ((-55, 233, -39, 210, -31, 198, -15, 195, -15, 217, -33, 253, -55, 263),
                         (19, 205, 35, 186, 52, 190, 79, 231, 62, 254, 28, 244)),
    PetState.GREET_MORNING: ((-99, 182, -66, 152, -39, 160, -36, 184, -47, 215, -76, 221, -96, 203),
                             (9, 229, 16, 195, 41, 201, 60, 225, 50, 251, 24, 254)),
    PetState.GREET_DAWN: ((-62, 208, -39, 186, -19, 182, -12, 196, -28, 230, -52, 249, -67, 229),
                          (6, 214, 17, 201, 32, 207, 47, 227, 41, 249, 16, 237)),
    PetState.GREET_EVENING: ((-65, 236, -42, 190, -31, 184, -17, 199, -23, 227, -52, 248),),
    PetState.GREET_AFTERNOON: ((-4, 221, 10, 203, 25, 213, 49, 225, 47, 250, 23, 259),),
    PetState.EDGE_LEFT: ((-96, 164, -81, 179, -79, 191, -71, 191, -65, 198, -65, 207, -47, 228, -96, 234),),
    PetState.EDGE_RIGHT: ((89, 165, 78, 180, 76, 188, 68, 190, 66, 199, 55, 218, 88, 220),),
    PetState.EDGE_LEFT_SLEEP: ((-96, 144, -74, 164, -66, 173, -60, 193, -57, 222, -96, 226),),
    PetState.EDGE_RIGHT_SLEEP: ((91, 144, 64, 168, 56, 184, 53, 198, 47, 225, 95, 223),),
    PetState.IDLE: ((-83, 249, -66, 253, -57, 268, -61, 291, -83, 318, -104, 321, -101, 273),
                    (48, 248, 27, 253, 18, 269, 24, 293, 51, 320, 71, 319, 68, 267)),
    PetState.PAT: ((-62, 232, -45, 222, -40, 207, -32, 202, -20, 204, -14, 211, -15, 221,
                    -18, 225, -19, 235, -25, 247, -55, 278),
                   (9, 218, 13, 207, 23, 204, 32, 209, 40, 224, 56, 240, 50, 278, 16, 245, 13, 225)),
    PetState.SLEEPING: ((-48, 265, -40, 256, -30, 257, -16, 263, -5, 272, 11, 259, 29, 256, 37, 262, 41, 291, 35, 305,
                          15, 311, -5, 304, -25, 313, -43, 309, -51, 301, -51, 282),),
    PetState.THINKING: ((-68, 224, -59, 209, -28, 183, -32, 201, -50, 237, -26, 218, -41, 253, -63, 268),),
    PetState.READING: ((-66, 226, -58, 202, -53, 199, -11, 209, 33, 197, 39, 220, 57, 235, 53, 259,
                        26, 257, 15, 250, -10, 254, -39, 249, -64, 266),),
    PetState.WRITING: ((-79, 169, -46, 174, -33, 217, -20, 232, 26, 223, 55, 252, 45, 283,
                        5, 277, -24, 271, -45, 263, -71, 268),),
    PetState.BUSY_LEFT: ((-164, 152, -102, 166, -91, 207, -73, 194, -54, 199, -11, 223, -8, 240,
                          -22, 249, -54, 241, -71, 231, -102, 255, -164, 232),),
    PetState.BUSY_RIGHT: ((152, 150, 99, 166, 85, 202, 70, 191, 50, 198, 14, 218, 8, 235,
                           25, 245, 53, 239, 72, 228, 107, 250, 152, 229),),
    PetState.SWAMPED_LEFT: ((-128, 185, -69, 185, -55, 214, -34, 204, 25, 211, 36, 231, 27, 244,
                             -16, 245, -98, 241),),
    PetState.SWAMPED_RIGHT: ((123, 179, 70, 179, 54, 209, 36, 201, -6, 205, -15, 223, -7, 237,
                              28, 241, 102, 234),),
    PetState.GREET_NOON: ((-48, 188, 12, 171, 28, 203, 47, 228, 32, 250, 5, 237, -9, 211,
                           -21, 241, -44, 251, -56, 244),),
    PetState.UPDATE: ((-49, 44, -12, 20, 28, 44, 55, 82, 43, 112, 20, 88, -36, 89, -62, 112, -72, 90),),
}

_STD_FOREGROUND = {
    PetState.DIZZY: ((-97, 100, -87, 78, -80, 63, -67, 53, -60, 53, -61, 60, -57, 65,
                      -71, 76, -77, 97),),
    PetState.LISTENING: ((-12, 224, 21, 199, 32, 163, 49, 182, 55, 228, 34, 276, 12, 267),),
    PetState.SWAMPED_LEFT: ((-139, 86, -83, 98, -70, 127, -35, 147, -103, 161, -143, 137),
                            (-15, 144, 10, 117, 41, 101, 74, 189, 37, 218, 15, 181, -12, 168)),
    PetState.SWAMPED_RIGHT: ((-37, 145, 4, 114, 12, 140, 43, 149, 79, 137, 94, 147, 104, 98,
                              162, 94, 137, 166, 57, 173, -9, 214),),
    PetState.HUM: ((-46, 176, 17, 130, 15, 112, 19, 106, 26, 103, 33, 105, 35, 112, 35, 128,
                    68, 161, 65, 202, 24, 167, 20, 149, -4, 180, -37, 203),),
    PetState.PAT: ((-47, 164, -9, 143, -10, 127, -1, 120, 10, 120, 19, 126, 16, 140,
                    20, 143, 55, 175, 43, 215, 11, 166, 3, 147, -8, 167, -39, 209),),
    PetState.IDLE3: ((-68, 205, -34, 154, -20, 177, -8, 185, 17, 153, 47, 199, 22, 208, -16, 212),),
    PetState.ANNOYED: ((-63, 193, -34, 127, -9, 132, 18, 130, 39, 194, -13, 161),),
    PetState.GREET_NOON: ((-59, 161, -34, 101, -16, 90, 8, 92, 24, 117, 38, 190, 13, 171,
                           -4, 119, -19, 120, -33, 168),),
    PetState.GREET_AFTERNOON: ((-49, 164, -45, 106, -19, 99, 7, 99, 3, 120, -23, 122, -30, 146,
                                -20, 141, 19, 141, 53, 176, 42, 207, 22, 164, -25, 151, -60, 206),),
    PetState.GREET_NIGHT: ((-57, 171, -34, 94, -13, 104, 8, 153, 9, 198, -15, 170, -23, 129, -27, 168),),
    PetState.OOPS: ((-60, 170, -18, 115, -14, 87, 15, 82, 19, 116, 53, 173, 36, 188,
                     3, 132, -33, 183),),
    PetState.YAWN: ((-56, 180, -34, 115, -18, 88, -6, 95, -19, 120, -15, 143, -30, 184, -44, 206),
                    (22, 146, 48, 146, 73, 237, 28, 267, 25, 228)),
    PetState.TIRED: ((-76, 231, -40, 146, -27, 150, -20, 249, -38, 273),
                     (25, 244, 34, 145, 50, 145, 79, 242, 53, 276)),
    PetState.COAXED: ((-61, 191, -31, 130, -29, 87, -20, 86, -7, 109, -17, 144),
                      (-1, 118, 6, 113, 28, 130, 60, 198, 28, 174, 18, 143)),
    PetState.EDGE_LEFT_SLEEP: ((-90, 76, -62, 91, -53, 108, -48, 119, -43, 151, -86, 190),),
    PetState.EDGE_RIGHT_SLEEP: ((91, 73, 72, 89, 56, 110, 52, 110, 50, 117, 39, 118, 35, 148, 95, 153),),
    PetState.EDGE_LEFT: ((-94, 112, -86, 115, -80, 122, -81, 137, -73, 147, -95, 211),),
    PetState.EDGE_RIGHT: ((95, 94, 85, 91, 85, 105, 92, 117, 84, 124, 83, 139, 65, 155, 94, 166),),
    PetState.IDLE: ((-82, 157, -68, 114, -44, 99, -9, 89, -18, 99, -14, 101, -15, 106,
                     -11, 106, -12, 108, -24, 114, -35, 113, -42, 128, -56, 172),),
    PetState.HAPPY: ((-73, 166, -45, 130, -34, 108, -37, 93, -31, 87, -21, 90, -15, 111,
                      -18, 137, -55, 181),
                     (64, 156, 46, 115, 46, 92, 36, 86, 26, 97, 29, 109, 23, 110, 30, 124, 64, 185)),
    PetState.SLEEPING: ((-56, 140, -27, 151, -12, 197, 4, 212, 22, 195, 36, 151, 63, 152, 60, 225,
                          29, 229, 6, 241, -20, 224, -56, 229),),
    PetState.SULK: ((-107, 202, -60, 198, -52, 184, -30, 190, 2, 206, 13, 198, 10, 191,
                     22, 185, 27, 170, 39, 154, 60, 143, 53, 201, 36, 261, -105, 274),),
    PetState.COMPACT: ((-79, 261, -54, 181, -35, 147, -23, 134, 4, 136, 0, 153, -11, 154, -16, 196,
                        37, 201, 68, 193, 79, 244),),
    PetState.READING: ((-60, 130, -44, 108, 2, 118, 48, 108, 55, 147, 68, 192, 38, 200,
                        16, 160, -17, 160, -40, 203, -64, 188),),
    PetState.WRITING: ((-65, 166, -46, 112, -37, 103, -22, 121, -9, 133, 9, 127, 17, 149, 51, 172,
                        51, 205, 24, 191, 9, 175, -25, 162, -53, 194),),
    PetState.THINKING: ((-34, 154, -8, 142, 6, 94, 20, 84, 22, 86, 16, 94, 21, 93, 22, 105,
                         17, 108, 11, 121, 3, 132, 1, 163,
                         55, 163, 35, 205, 4, 214, -8, 184, -32, 178),),
    PetState.BUSY_LEFT: ((-123, 88, -56, 95, -45, 136, -26, 124, -4, 129, 37, 161, 31, 200, -5, 158,
                          -114, 153),),
    PetState.BUSY_RIGHT: ((127, 83, 75, 89, 58, 144, 41, 132, 22, 141, -9, 148, -58, 193, -46, 219,
                           2, 185, 20, 161, 106, 153),),
}


def _wearable_rects(
    rect: QRectF, style: PetStyleMode, state: Optional[PetState], *, full_hat: bool = False,
) -> Iterator[tuple[str, float, float, float, QRectF]]:
    """绘制与脏区计算共用同一组目标矩形和旋转中心。"""
    standard = style == PetStyleMode.STANDARD
    fits = _STD_FITS if standard else _CHIBI_FITS
    fit = fits.get(state, fits[PetState.IDLE])
    unit = rect.height() / (500 if standard else 400)
    for name, part, ratio in (
        ("waist_skirt", fit.waist, 420 / 512),
        ("upper_outfit", fit.upper, 320 / 512),
    ):
        if part:
            x, y, w, angle = part
            width = w * unit
            yield name, rect.center().x() + x * unit, rect.top() + y * unit, angle, QRectF(
                -width / 2, 0, width, width * ratio
            )
    x, y, w, angle = fit.head
    # 完整圣诞帽在两耳间收窄贴合，标准版头冠相对更窄，单独微调缩放避免压耳。
    hat_scale = (1.58 if standard else 1.74) if full_hat else 1.0
    width = w * unit * hat_scale
    yield "headwear", rect.center().x() + x * unit, rect.top() + y * unit, angle, _hat_rect(width, full_hat)


def _hat_rect(width: float, full_hat: bool) -> QRectF:
    height = width * 0.6
    if full_hat:
        # 两层共用整张画布的头冠锚点，右侧和下方留给帽尾与绒球。
        return QRectF(-width * 0.471, -height * 0.646, width, height)
    return QRectF(-width / 2, -height / 2, width, height)


def _walk_hat(unit: float, *, standard: bool, full_hat: bool) -> tuple[float, float, float, QRectF]:
    # 步行原画坐标，标准版为纯侧面，帽檐随额头前倾并避开侧耳。
    if standard:
        x, y, w, angle = (82, 49, 146, -5) if full_hat else (65, 46, 94, -9)
    else:
        x, y, w, angle = (231, 85, 296, -3) if full_hat else (206, 98, 170, -4)
    return x * unit, y * unit, angle, _hat_rect(w * unit, full_hat)


def _part_transform(parent: QTransform, x: float, y: float, angle: float) -> QTransform:
    """锚点随躯干投影，配饰保留朝向与面积，消除呼吸、挤压和转身造成的非等比缩放。"""
    dx, dy = parent.map(float(x), float(y))
    a, b = parent.m11(), parent.m12()
    det = parent.determinant()
    # 用等长的正交轴重建局部坐标系。行列式的符号决定是否镜像。
    factor = math.sqrt(abs(det)) / max(math.hypot(a, b), 1e-9)
    a, b = a * factor, b * factor
    sign = -1 if det < 0 else 1
    return QTransform(a, b, -sign * b, sign * a, dx, dy).rotate(angle)


def _paint_part(
    painter: QPainter, image: Optional[QPixmap], x: float, y: float, angle: float, target: QRectF,
    source: Optional[QRect] = None,
) -> None:
    if image is None or image.isNull():
        return
    painter.save()
    painter.setWorldTransform(_part_transform(painter.worldTransform(), x, y, angle))
    if source is None:
        draw_pixmap_uniform(painter, image, target)
    else:
        draw_pixmap_smooth(painter, image, target, source)
    painter.restore()


def _paint_walk_accessories(
    painter: QPainter, overlay: Optional[QPixmap], unit: float, k: dict[str, float], *, standard: bool,
) -> None:
    """两种步行图都与躯干同画布，按透明间隔分别取领饰和腰坠，保持挂点固定。"""
    art = STD_ART_SIZE if standard else CHIBI_ART_SIZE
    if overlay is None or (overlay.width(), overlay.height()) != art:
        return
    # 裁框包含六套配饰的透明余量。腰坠借用裙摆相位绕绳头轻摆，不沿裙摆分段剪切。
    if standard:
        collar, pendant = QRect(22, 231, 42, 48), QRect(22, 380, 46, 76)
    else:
        collar, pendant = QRect(195, 301, 58, 50), QRect(195, 398, 60, 56)
    swing = _wave_from(k, "hem")(0.65)
    tilt = -math.degrees(math.atan2(swing, pendant.height() * unit))
    for source, angle in ((collar, 0.0), (pendant, tilt)):
        x = (source.x() + source.width() / 2) * unit
        width = source.width() * unit
        target = QRectF(-width / 2, 0, width, source.height() * unit)
        _paint_part(painter, overlay, x, source.y() * unit, angle, target, source)


@lru_cache(maxsize=128)
def _foreground_path(style: PetStyleMode, state: Optional[PetState]) -> Optional[QPainterPath]:
    """按姿态缓存原画坐标中的遮挡轮廓，呼吸、缩放时只需变换路径。"""
    standard = style == PetStyleMode.STANDARD
    masks = (_STD_FOREGROUND if standard else _CHIBI_FOREGROUND).get(state, ())
    if not masks:
        return None
    foreground = QPainterPath()
    for points in masks:
        path = QPainterPath()
        path.moveTo(points[0], points[1])
        for i in range(2, len(points), 2):
            path.lineTo(points[i], points[i + 1])
        path.closeSubpath()
        # 先取并集，避免两只手交叠时奇偶填充把交集重新挖空。
        foreground = foreground.united(path)
    return foreground


def _paint_costume(
    painter: QPainter, costume: CostumeAssets, rect: QRectF, style: PetStyleMode,
    state: Optional[PetState], dock: DockSide, *, full_hat: bool, back: bool = False,
) -> None:
    painter.save()
    foreground = None if back else _foreground_path(style, state)
    if foreground is not None:
        unit = rect.height() / (500 if style == PetStyleMode.STANDARD else 400)
        local = QTransform().translate(rect.center().x(), rect.top()).scale(unit, unit)
        # 奇偶填充将手和道具从服装绘制区扣除。
        clip = QPainterPath()
        clip.addRect(rect.adjusted(-rect.width(), -rect.height(), rect.width(), rect.height()))
        clip.addPath(local.map(foreground))
        painter.setClipPath(clip, Qt.ClipOperation.IntersectClip)

    # 贴边原画在靠屏幕的一侧截断，滑入和镜像时也要在局部坐标裁切。
    docked = dock != DockSide.NONE or state in (
        PetState.EDGE_LEFT, PetState.EDGE_RIGHT, PetState.EDGE_LEFT_SLEEP, PetState.EDGE_RIGHT_SLEEP,
    )
    if docked:
        painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
    for name, x, y, angle, target in _wearable_rects(rect, style, state, full_hat=full_hat):
        if back:
            if name != "headwear":
                continue
            name = "headwear_back"
        elif docked and name == "waist_skirt":
            continue
        _paint_part(painter, getattr(costume, name), x, y, angle, target)
    painter.restore()


def stage_content_bounds(
    sprite_rect: QRectF,
    pivot: tuple[float, float],
    transform: TransformSnapshot,
    *,
    uses_rig: bool,
    costume_id: str = "default",
    style_mode: PetStyleMode = PetStyleMode.CHIBI,
    docked_side: DockSide = DockSide.NONE,
    visual_state: Optional[PetState] = None,
    walk_kinematics: Optional[dict[str, float]] = None,
    full_hat: bool = False,
) -> QRectF:
    """角色在舞台上实际可能着色的范围，用于只重绘该区域。"""
    rect = QRectF(sprite_rect)
    standard = style_mode == PetStyleMode.STANDARD
    if uses_rig:
        # 先在朝左的原画坐标中包住前摆袖口和后扬尾尖，随后连同留白一起镜像。
        # 无骨架快照的淡出槽也要覆盖腾空、头部前倾和帽檐。
        h = rect.height()
        front, back = (0.29, 0.42) if standard else (0.15, 0.18)
        rect.adjust(-front * h, -0.14 * h, back * h, 0.05 * h)
    matrix = QTransform()
    matrix.translate(pivot[0] + transform.trans_x, pivot[1] + transform.trans_y)
    matrix.rotate(transform.angle)
    matrix.scale(transform.facing_sign * transform.scale_x, transform.scale_y)
    matrix.translate(-pivot[0], -pivot[1])
    bounds = matrix.mapRect(rect)
    full_hat = full_hat or costume_id == "fest_christmas"
    if uses_rig and (full_hat or costume_id != "default"):
        unit = sprite_rect.height() / (STD_ART_SIZE if standard else CHIBI_ART_SIZE)[1]
        torso = QTransform(matrix)
        torso.translate(*_walk_origin(sprite_rect, unit, standard=standard))
        if walk_kinematics:
            _transform_torso(torso, unit, walk_kinematics, standard=standard)
        x, y, angle, target = _walk_hat(unit, standard=standard, full_hat=full_hat)
        bounds = bounds.united(_part_transform(torso, x, y, angle).mapRect(target))
    elif costume_id != "default" and not uses_rig and docked_side == DockSide.NONE:
        for _, x, y, angle, target in _wearable_rects(sprite_rect, style_mode, visual_state, full_hat=full_hat):
            bounds = bounds.united(_part_transform(matrix, x, y, angle).mapRect(target))
    if visual_state == PetState.DIZZY and docked_side == DockSide.NONE:
        # 星环在舞台坐标绘制，半径不随角色挤压缩放。包住旋转轨道、星芒及顶部限位。
        scale = sprite_rect.height() / (300 if style_mode == PetStyleMode.STANDARD else 240)
        anchor = (pivot[0] - sprite_rect.left()) / max(1.0, sprite_rect.width())
        x, y, rx = PetStageRenderer.head_crown_anchor(
            sprite_rect, style_mode, visual_state, anchor, costumed=costume_id != "default", full_hat=full_hat
        )
        cx, cy = matrix.map(x, y)
        cy = max(24.0 * scale, cy)
        radius = max(rx, 8.0) + max(8.0, 13.0 * scale)
        bounds = bounds.united(QRectF(cx - radius, cy - radius, 2 * radius, 2 * radius))
    return bounds


def _rotate_about(
    painter: QPainter | QTransform,
    pivot: tuple[float, float],
    unit: float,
    angle: float,
    dx: float = 0.0,
    dy: float = 0.0,
) -> None:
    """以贴图坐标 pivot 为关节旋转，并附加像素位移。"""
    px, py = pivot[0] * unit, pivot[1] * unit
    painter.translate(px + dx, py + dy)
    painter.rotate(angle)
    painter.translate(-px, -py)


def _wave_from(k: dict[str, float], part: str) -> Callable[[float], float]:
    base, amp, phase = k[f"{part}_base"], k[f"{part}_wave"], k[f"{part}_phase"]
    return lambda t: wave_offset(t, base, amp, phase)


def _walk_origin(rect: QRectF, unit: float, *, standard: bool) -> tuple[float, float]:
    # 尾巴使原画留白不对称，镜像轴取双脚站姿中点。
    return rect.center().x() - (STD_ANKLE[0] if standard else CHIBI_STANCE_X) * unit, rect.y()


def _transform_torso(
    painter: QPainter | QTransform, unit: float, k: dict[str, float], *, standard: bool,
) -> None:
    """绘制和脏区共用髋部投影与躯干旋转，不影响锁定在地面上的脚。"""
    dx = k["hip_tx" if standard else "body_tx"]
    width = k["torso_width"]
    if width != 1.0:
        pelvis_x = (STD_HIP[0] if standard else CHIBI_PELVIS_X) * unit + dx
        painter.translate(pelvis_x * (1.0 - width), 0.0)
        painter.scale(width, 1.0)
    pivot = STD_HIP if standard else (CHIBI_PELVIS_X, CHIBI_HIP_L[1])
    _rotate_about(painter, pivot, unit, k["body_rot"], dx, k["body_ty"])


def compute_local_sprite_rect(
    *,
    stage_w: float,
    stage_h: float,
    sprite_h: float,
    docked_side: DockSide,
    style_mode: PetStyleMode,
    use_std_walk_rig: bool,
    use_chibi_walk_rig: bool,
    std_rig_size: tuple[float, float],
    chibi_rig_size: tuple[float, float],
    active_clip: Optional[ActionClip],
    active_pixmap: Optional[QPixmap],
    dock_progress: float = 1.0,
) -> QRectF:
    """按统一脚底基线与躯干重心计算局部渲染矩形，避免切换动作时忽大忽小或横跳。"""
    offset_x_frac = 0.0
    offset_y_frac = 0.0
    anchor_x = 0.5

    if use_std_walk_rig:
        rw, rh = std_rig_size
    elif use_chibi_walk_rig:
        rw, rh = chibi_rig_size
    elif active_pixmap is not None and not active_pixmap.isNull():
        if active_clip is not None:
            content = active_clip.content_rect(active_pixmap)
            anchor_x = active_clip.anchor_x_ratio(active_pixmap)
            meta = active_clip.metadata
            render_scale = meta.render_scale
            offset_x_frac = meta.offset_x
            offset_y_frac = meta.offset_y
        else:
            metrics = analyze_pixmap_metrics(active_pixmap)
            content = metrics.content_rect
            anchor_x = metrics.anchor_x_norm
            render_scale = 1.0

        cw = float(content.width())
        ch = float(content.height())
        # 仅在静态宽幅低重心动作（或显式自定义缩放）生效缩放，兼容外部自定义图替换
        rh = sprite_h * render_scale if (ch > 0 and (render_scale == 1.0 or style_mode == PetStyleMode.STANDARD or (cw / ch) > 0.68)) else sprite_h
        rw = rh * (cw / ch) if ch > 0 else rh * 0.85
    else:
        rh = sprite_h
        rw = min(stage_w, rh * 0.85)

    if docked_side == DockSide.LEFT:
        # 贴边时按三次缓动进度从屏幕外侧滑入，消除硬切突兀感
        slide_out = (1.0 - max(0.0, min(1.0, dock_progress))) * rw * 0.55
        sx = -slide_out
    elif docked_side == DockSide.RIGHT:
        slide_out = (1.0 - max(0.0, min(1.0, dock_progress))) * rw * 0.55
        sx = stage_w - rw + slide_out
    else:
        # 非贴边：以躯干/脚底视觉重心对齐舞台中线，并温和夹在画布内防裁切
        desired_sx = stage_w * 0.5 - anchor_x * rw + rw * offset_x_frac
        if rw <= stage_w:
            sx = max(0.0, min(stage_w - rw, desired_sx))
        else:
            sx = (stage_w - rw) * 0.5

    sy = stage_h - rh + rh * offset_y_frac
    return QRectF(sx, sy, rw, rh)


@dataclass
class VisualRenderSlot:
    """单槽渲染快照（用于 A/B 交叉淡化保存离场画面）。"""

    slot_key: str
    clip: Optional[ActionClip]
    pixmap: Optional[QPixmap]
    use_chibi_rig: bool
    use_std_rig: bool
    sprite_rect: QRectF
    transform: TransformSnapshot
    chibi_kinematics: dict[str, float]
    std_kinematics: dict[str, float]
    docked_side: DockSide
    style_mode: PetStyleMode
    stage_size: tuple[int, int] = (0, 0)
    anchor_x_norm: float = 0.5
    is_dragging: bool = False
    elapsed_sec: float = 0.0
    costume_id: str = "default"
    costume_assets: Optional[CostumeAssets] = None
    visual_state: Optional[PetState] = None


class StageCrossfader:
    """管理 A/B 双槽短时交叉淡化（默认 90ms），新图快入、旧图快退以避免双重曝光残影。"""

    def __init__(self, duration_sec: float = CROSSFADE_DURATION_SEC) -> None:
        self._duration = max(0.02, float(duration_sec))
        self._outgoing: Optional[VisualRenderSlot] = None
        self._elapsed = self._duration
        self._active_key: Optional[str] = None
        self._active_style: Optional[PetStyleMode] = None
        self._active_dock: Optional[DockSide] = None

    @property
    def is_active(self) -> bool:
        return self._outgoing is not None and self._elapsed < self._duration

    @property
    def outgoing(self) -> Optional[VisualRenderSlot]:
        return self._outgoing if self.is_active else None

    def clear(self) -> None:
        self._outgoing = None
        self._elapsed = self._duration

    def translate_outgoing(self, dx: float, dy: float) -> None:
        """拖拽补偿移动窗口时反向平移离场槽矩形，保证淡出残影留在原屏幕位置不跳移。"""
        if self._outgoing is not None:
            self._outgoing.sprite_rect.translate(dx, dy)

    @staticmethod
    def _is_geometry_compatible(prev_rect: QRectF, next_rect: Optional[QRectF]) -> bool:
        """新旧立绘轮廓尺寸差异过大（如站姿↔蹲姿）时禁止叠画，避免悬空头顶/肢体残影。"""
        if next_rect is None or prev_rect.isEmpty() or next_rect.isEmpty():
            return True
        prev_h = max(1.0, prev_rect.height())
        prev_w = max(1.0, prev_rect.width())
        h_ratio = abs(next_rect.height() - prev_h) / prev_h
        w_ratio = abs(next_rect.width() - prev_w) / prev_w
        return h_ratio <= 0.12 and w_ratio <= 0.24

    def notify_transition(
        self,
        *,
        new_key: str,
        new_style: PetStyleMode,
        new_dock: DockSide,
        previous_slot: Optional[VisualRenderSlot],
        stage_size: tuple[int, int] = (0, 0),
        is_dragging: bool = False,
        new_use_rig: bool = False,
        new_sprite_rect: Optional[QRectF] = None,
        new_facing_sign: Optional[float] = None,
        allow_blend: bool = True,
    ) -> None:
        """检测到视觉内容变化时按兼容性决定是否短时淡化；跨骨架/大幅变尺寸/翻转/抛掷时直接清槽防重影。"""
        if self._active_key is None:
            self._active_key = new_key
            self._active_style = new_style
            self._active_dock = new_dock
            return

        if new_key == self._active_key and new_style == self._active_style and new_dock == self._active_dock:
            return

        same_stage = (
            stage_size == (0, 0)
            or previous_slot is None
            or previous_slot.stage_size == (0, 0)
            or previous_slot.stage_size == stage_size
        )
        prev_use_rig = bool(
            previous_slot is not None
            and (previous_slot.use_chibi_rig or previous_slot.use_std_rig)
        )
        same_facing = (
            new_facing_sign is None
            or previous_slot is None
            or (previous_slot.transform.facing_sign * new_facing_sign) > 0.0
        )
        geom_compatible = (
            previous_slot is not None
            and self._is_geometry_compatible(previous_slot.sprite_rect, new_sprite_rect)
        )
        can_blend = (
            allow_blend
            and previous_slot is not None
            and same_stage
            and self._active_style == new_style
            and self._active_dock == new_dock
            and previous_slot.is_dragging == is_dragging
            and prev_use_rig == new_use_rig
            and not new_use_rig
            and same_facing
            and geom_compatible
        )
        self._active_key = new_key
        self._active_style = new_style
        self._active_dock = new_dock

        if can_blend:
            self._outgoing = replace(
                previous_slot,
                transform=replace(previous_slot.transform),
                chibi_kinematics=dict(previous_slot.chibi_kinematics),
                std_kinematics=dict(previous_slot.std_kinematics),
                sprite_rect=QRectF(previous_slot.sprite_rect),
            )
            self._elapsed = 0.0
        else:
            self.clear()

    def advance(self, dt: float) -> None:
        if self._outgoing is None:
            return
        self._elapsed += max(0.0, dt)
        if self._elapsed >= self._duration:
            self.clear()

    def opacities(self) -> tuple[float, float]:
        """返回 (outgoing_alpha, incoming_alpha)：旧图二次方快退、新图极速拉满，兼顾不发虚与零拖影。"""
        if not self.is_active:
            return (0.0, 1.0)
        p = clamp(self._elapsed / self._duration, 0.0, 1.0)
        rem = 1.0 - p
        out_alpha = rem * rem
        in_alpha = 1.0 - (rem ** 4)
        return (out_alpha, in_alpha)


class PetStageRenderer:
    """无状态舞台绘制器：负责绘出单槽（静态/动态 WebP/骨骼）、晕眩光环与粒子。"""

    @staticmethod
    def pivot_for_rect(
        sprite_rect: QRectF,
        docked_side: DockSide,
        anchor_x_norm: float = 0.5,
    ) -> tuple[float, float]:
        if docked_side == DockSide.LEFT:
            pivot_x = sprite_rect.left()
        elif docked_side == DockSide.RIGHT:
            pivot_x = sprite_rect.right()
        else:
            # 锚定在视觉躯干重心，保证镜像翻转与倾斜旋转不产生横向跳移
            pivot_x = sprite_rect.left() + sprite_rect.width() * anchor_x_norm
        return (pivot_x, sprite_rect.bottom())

    @staticmethod
    def head_crown_anchor(
        sprite_rect: QRectF,
        style_mode: PetStyleMode,
        visual_state: Optional[PetState],
        anchor_x_norm: float = 0.5,
        *,
        costumed: bool = False,
        full_hat: bool = False,
    ) -> tuple[float, float, float]:
        """返回角色头顶中心与横向半轴，结合归一化重心适配 Q 版与标准立绘。"""
        is_std = style_mode == PetStyleMode.STANDARD
        cx = sprite_rect.left() + sprite_rect.width() * anchor_x_norm
        if is_std and visual_state == PetState.DIZZY and abs(anchor_x_norm - 0.5) < 0.02:
            cx -= sprite_rect.width() * 0.07
        cy = sprite_rect.top() + sprite_rect.height() * (0.03 if is_std else 0.055)
        if costumed:
            # 偏身晕眩时按实际帽心对齐，不能用脚底重心定位星环。
            if visual_state == PetState.DIZZY:
                fit = (_STD_FITS if is_std else _CHIBI_FITS)[visual_state]
                cx = sprite_rect.center().x() + fit.head[0] * sprite_rect.height() / (500 if is_std else 400)
            lift = (0.13 if is_std else 0.19) if full_hat else (0.10 if is_std else 0.14)
            cy -= sprite_rect.height() * lift
        rx = sprite_rect.width() * (0.24 if is_std else 0.34)
        return cx, cy, rx

    @classmethod
    def paint_slot(
        cls,
        painter: QPainter,
        slot: VisualRenderSlot,
        walk_rig: WalkRigAssets,
        *,
        opacity: float = 1.0,
        live_transform: Optional[TransformSnapshot] = None,
    ) -> None:
        if opacity <= 0.005:
            return
        sprite_rect = slot.sprite_rect
        pivot_x, pivot_y = cls.pivot_for_rect(sprite_rect, slot.docked_side, slot.anchor_x_norm)
        tf = slot.transform
        if live_transform is not None:
            # 离场淡出槽同步实时位移、倾角与缩放，只保留自身水平朝向，避免淡化时身影分裂错位
            tf = TransformSnapshot(
                facing_sign=slot.transform.facing_sign,
                scale_x=live_transform.scale_x,
                scale_y=live_transform.scale_y,
                angle=live_transform.angle,
                trans_x=live_transform.trans_x,
                trans_y=live_transform.trans_y,
            )
        effective_sx = tf.facing_sign * tf.scale_x

        painter.save()
        if opacity < 0.999:
            painter.setOpacity(painter.opacity() * opacity)
        painter.translate(pivot_x + tf.trans_x, pivot_y + tf.trans_y)
        painter.rotate(tf.angle)
        painter.scale(effective_sx, tf.scale_y)
        painter.translate(-pivot_x, -pivot_y)

        costume = slot.costume_assets if slot.costume_id != "default" else None
        full_hat = bool(costume and (costume.headwear_back is not None or slot.costume_id == "fest_christmas"))
        if slot.use_std_rig or slot.use_chibi_rig:
            # 部件轮廓自带半透明边缘，关闭几何抗锯齿可走 Qt 快速变换路径，显著降低多图层绘制开销
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        if slot.use_std_rig:
            cls._paint_std_walk_rig(painter, sprite_rect, walk_rig, slot.std_kinematics, costume, full_hat=full_hat)
        elif slot.use_chibi_rig:
            cls._paint_chibi_walk_rig(painter, sprite_rect, walk_rig, slot.chibi_kinematics, costume, full_hat=full_hat)
        else:
            pm = slot.pixmap
            if pm is not None and not pm.isNull():
                state = slot.visual_state or PetState.from_sprite_key(slot.slot_key.rsplit(":", 1)[-1])
                if costume and costume.headwear_back is not None:
                    _paint_costume(
                        painter, costume, sprite_rect, slot.style_mode, state, slot.docked_side,
                        full_hat=full_hat, back=True,
                    )
                content = (
                    slot.clip.content_rect(pm)
                    if slot.clip is not None
                    else analyze_pixmap_metrics(pm).content_rect
                )
                draw_pixmap_smooth(painter, pm, sprite_rect, content)
                if costume:
                    _paint_costume(
                        painter, costume, sprite_rect, slot.style_mode, state, slot.docked_side,
                        full_hat=full_hat,
                    )

        painter.restore()

    @staticmethod
    def _paint_chibi_walk_rig(
        painter: QPainter,
        rect: QRectF,
        rig: WalkRigAssets,
        k: dict[str, float],
        costume: Optional[CostumeAssets] = None,
        *,
        full_hat: bool = False,
    ) -> None:
        art = CHIBI_ART_SIZE
        unit = rect.height() / art[1]
        local_rect = QRectF(0.0, 0.0, rect.width(), rect.height())
        painter.save()
        # 尾巴使原画留白不对称，镜像轴取双脚站姿中点，配合步态换向时交换左右落点。
        painter.translate(*_walk_origin(rect, unit, standard=False))

        def draw_leg(
            side: str,
            leg: Optional[QPixmap],
            foot: Optional[QPixmap],
            hip: tuple[float, float],
            ankle: tuple[float, float],
        ) -> None:
            painter.save()
            painter.translate(k[f"ankle_{side}_x"] * unit, k[f"ankle_{side}_y"] * unit)
            painter.rotate(k[f"foot_{side}_rot"])
            painter.translate(-ankle[0] * unit, -ankle[1] * unit)
            draw_pixmap_uniform(painter, foot, local_rect)
            painter.restore()
            # 沿腿轴向轻微伸缩，使单段短腿也能准确够到脚踝
            axis = math.degrees(math.atan2(hip[0] - ankle[0], ankle[1] - hip[1]))
            painter.save()
            sign = 1 if side == "l" else -1
            painter.translate(
                (hip[0] + sign * k["hip_inset"]) * unit + k["body_tx"],
                (hip[1] + sign * k.get("hip_drop", 0.0)) * unit + k["body_ty"],
            )
            painter.rotate(k[f"leg_{side}_rot"] + axis)
            painter.scale(1.0, k[f"leg_{side}_len"])
            painter.rotate(-axis)
            painter.translate(-hip[0] * unit, -hip[1] * unit)
            draw_pixmap_uniform(painter, leg, local_rect)
            painter.restore()

        def enter_torso() -> None:
            painter.save()
            _transform_torso(painter, unit, k, standard=False)

        def draw_arm(arm: Optional[QPixmap], shoulder: tuple[float, float], angle: float) -> None:
            painter.save()
            _rotate_about(painter, shoulder, unit, angle)
            draw_pixmap_uniform(painter, arm, local_rect)
            painter.restore()

        enter_torso()
        painter.save()
        _rotate_about(painter, (360.0, 480.0), unit, k["tail_rot"])
        draw_pixmap_bent(painter, rig.chibi_tail, art, unit, 365.0, _wave_from(k, "tail"), horizontal=True)
        painter.restore()
        # 远侧小臂的斜切口在大幅后摆时也需藏在躯干后面。
        inset = k.get("arm_l_inset", 0.0)
        painter.translate((inset + max(0.0, -k["arm_l_rot"]) * 0.24) * unit, inset * 0.15 * unit)
        draw_arm(rig.chibi_arm_l, (180.4, 325.3), k["arm_l_rot"])
        painter.restore()

        draw_leg("r", rig.chibi_leg_r, rig.chibi_foot_r, CHIBI_HIP_R, CHIBI_ANKLE_R)
        draw_leg("l", rig.chibi_leg_l, rig.chibi_foot_l, CHIBI_HIP_L, CHIBI_ANKLE_L)

        enter_torso()
        hat = _walk_hat(unit, standard=False, full_hat=full_hat) if costume else None
        draw_pixmap_bent(painter, rig.chibi_hair, art, unit, 215.0, _wave_from(k, "hair"))
        if costume and costume.headwear_back is not None and hat is not None:
            _paint_part(painter, costume.headwear_back, *hat)
        draw_pixmap_bent(painter, rig.chibi_body, art, unit, 430.0, _wave_from(k, "hem"))
        if costume:
            _paint_walk_accessories(painter, costume.walk_chibi, unit, k, standard=False)
        draw_arm(rig.chibi_arm_r, (313.2, 350.9), k["arm_r_rot"])
        if costume and hat is not None:
            _paint_part(painter, costume.headwear, *hat)
        painter.restore()
        painter.restore()

    @staticmethod
    def _paint_std_walk_rig(
        painter: QPainter,
        rect: QRectF,
        rig: WalkRigAssets,
        k: dict[str, float],
        costume: Optional[CostumeAssets] = None,
        *,
        full_hat: bool = False,
    ) -> None:
        art = STD_ART_SIZE
        unit = rect.height() / art[1]
        local_rect = QRectF(0.0, 0.0, rect.width(), rect.height())
        painter.save()
        painter.translate(*_walk_origin(rect, unit, standard=True))

        def draw_leg(
            thigh: Optional[QPixmap],
            shin: Optional[QPixmap],
            foot: Optional[QPixmap],
            side: str,
        ) -> None:
            """按髋 → 膝 → 踝逐级嵌套旋转，由远端向近端叠放，关节接缝被上级部件遮住。"""
            painter.save()
            _rotate_about(painter, STD_HIP, unit, k[f"{side}_hip"], k["hip_tx"], k["hip_ty"])
            painter.save()
            _rotate_about(painter, STD_KNEE, unit, k[f"{side}_knee"])
            painter.save()
            _rotate_about(painter, STD_ANKLE, unit, k[f"{side}_ankle"])
            draw_pixmap_uniform(painter, foot, local_rect)
            painter.restore()
            draw_pixmap_uniform(painter, shin, local_rect)
            painter.restore()
            draw_pixmap_uniform(painter, thigh, local_rect)
            painter.restore()

        def enter_torso() -> None:
            # 躯干绕腰部转动，前倾与刹车后仰时骨盆不脱节
            painter.save()
            _transform_torso(painter, unit, k, standard=True)

        def draw_arm(arm: Optional[QPixmap], side: str, shoulder_dx: float) -> None:
            flow = k[f"{side}_arm_flow"]
            angle = k[f"{side}_arm_rot"]
            # 前摆时把袖顶切边收进原画肩窝，静止时保留原挂点。
            tuck = 5.0 * max(0.0, math.sin(math.radians(angle))) ** 2
            painter.save()
            painter.translate((shoulder_dx - tuck) * unit, 0.0)
            _rotate_about(painter, (117.0, 236.0), unit, angle)
            draw_pixmap_bent(painter, arm, art, unit, 300.0, lambda t: flow * t**1.6)
            painter.restore()

        # 后侧手臂绘制在最底层，肩点略靠后以体现纵深
        enter_torso()
        draw_arm(rig.std_back_arm, "back", -17.0)
        painter.restore()

        draw_leg(rig.std_back_thigh, rig.std_back_shin, rig.std_back_foot, "back")
        draw_leg(rig.std_front_thigh, rig.std_front_shin, rig.std_front_foot, "front")

        enter_torso()
        hat = _walk_hat(unit, standard=True, full_hat=full_hat) if costume else None
        # 尾巴与后发绘于躯干之后，根部藏在衣摆与背部下方
        painter.save()
        _rotate_about(painter, (177.0, 526.0), unit, k["tail_rot"])
        draw_pixmap_bent(painter, rig.std_tail, art, unit, 540.0, _wave_from(k, "tail"))
        painter.restore()
        draw_pixmap_bent(painter, rig.std_hair, art, unit, 150.0, _wave_from(k, "hair"))
        if costume and costume.headwear_back is not None and hat is not None:
            _paint_part(painter, costume.headwear_back, *hat)
        draw_pixmap_bent(painter, rig.std_body, art, unit, 400.0, _wave_from(k, "hem"))
        if costume:
            _paint_walk_accessories(painter, costume.walk_std, unit, k, standard=True)
        draw_arm(rig.std_front_arm, "front", 0.0)
        if costume and hat is not None:
            _paint_part(painter, costume.headwear, *hat)
        painter.restore()
        painter.restore()

    @classmethod
    def paint_dizzy_halo(
        cls,
        painter: QPainter,
        *,
        sprite_rect: QRectF,
        pivot_x: float,
        pivot_y: float,
        transform: TransformSnapshot,
        anim_time: float,
        scale: float,
        style_mode: PetStyleMode,
        visual_state: Optional[PetState],
        anchor_x_norm: float,
        front_layer: bool,
        costumed: bool = False,
        full_hat: bool = False,
    ) -> None:
        """在角色头顶绘制前后分层的绕圈旋转星光与晕眩轨迹环（随头部摇摆联动）。"""
        local_hx, local_hy, rx = cls.head_crown_anchor(
            sprite_rect, style_mode, visual_state, anchor_x_norm, costumed=costumed, full_hat=full_hat
        )
        effective_sx = transform.facing_sign * transform.scale_x
        dx = (local_hx - pivot_x) * effective_sx
        dy = (local_hy - pivot_y) * transform.scale_y
        rad = math.radians(transform.angle)
        cos_a = math.cos(rad)
        sin_a = math.sin(rad)
        cx = pivot_x + transform.trans_x + dx * cos_a - dy * sin_a
        cy = max(24.0 * scale, pivot_y + transform.trans_y + dx * sin_a + dy * cos_a)
        ry = max(8.0, rx * 0.34)
        ring_tilt = transform.angle * 0.75 + 6.0 * math.sin(anim_time * 3.8)

        painter.save()
        painter.translate(cx, cy)
        painter.rotate(ring_tilt)

        start_deg = 180 if front_layer else 0
        outer_rect = QRectF(-rx, -ry, rx * 2.0, ry * 2.0)
        inner_rect = QRectF(-rx * 0.78, -ry * 0.78, rx * 1.56, ry * 1.56)

        outer_color = QColor("#C4B5FD")
        outer_color.setAlpha(185 if front_layer else 105)
        outer_pen = QPen(outer_color, max(1.4, 2.0 * scale))
        outer_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(outer_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawArc(outer_rect, start_deg * 16, 180 * 16)

        painter.save()
        painter.rotate(-6.0 + 4.0 * math.sin(anim_time * 5.2))
        inner_color = QColor("#FDE047")
        inner_color.setAlpha(155 if front_layer else 85)
        inner_pen = QPen(inner_color, max(1.1, 1.45 * scale))
        inner_pen.setStyle(Qt.PenStyle.DashLine)
        inner_pen.setDashOffset(-anim_time * 8.0)
        painter.setPen(inner_pen)
        painter.drawArc(inner_rect, start_deg * 16, 180 * 16)
        painter.restore()

        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        base_phase = anim_time * 4.4
        for idx, (star, color_hex, hollow) in enumerate(_ORBIT_STARS):
            theta = base_phase + (2.0 * math.pi * idx) / len(_ORBIT_STARS)
            sin_t = math.sin(theta)
            is_front = sin_t > 0.0
            if is_front != front_layer:
                continue
            px = rx * math.cos(theta)
            py = ry * sin_t
            depth = 0.5 + 0.5 * sin_t
            size = max(12.0, (13.0 + 9.0 * depth) * scale)
            alpha = 0.48 + 0.50 * depth

            color = QColor(color_hex)
            color.setAlphaF(min(1.0, alpha))

            painter.save()
            painter.translate(px, py)
            painter.rotate(math.degrees(theta) * 0.45)

            if front_layer:
                glow = QColor(color_hex)
                glow.setAlphaF(0.16 * depth)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(glow)
                r = size * 0.52
                painter.drawEllipse(QRectF(-r, -r, r * 2.0, r * 2.0))

            painter.scale(size * 0.44, size * 0.44)
            painter.setPen(QPen(color, 0.14) if hollow else Qt.PenStyle.NoPen)
            painter.setBrush(Qt.BrushStyle.NoBrush if hollow else color)
            painter.drawPath(star)
            painter.restore()

        painter.restore()

    @staticmethod
    def paint_particles(painter: QPainter, particles: Sequence[StageParticle]) -> None:
        """统一绘制舞台漂浮粒子叠加层，复用字体缓存降低每帧分配开销。"""
        if not particles:
            return
        for pt in particles:
            alpha = max(0.0, min(1.0, 1.0 - (pt.life / pt.max_life)))
            if alpha <= 0.01:
                continue
            color = QColor(pt.color_hex)
            color.setAlphaF(alpha)
            painter.save()
            painter.translate(pt.x + 8.0, pt.y + 8.0)
            painter.rotate(pt.angle)
            painter.translate(-8.0, -8.0)
            painter.setPen(color)
            painter.setFont(_cached_ui_font(pt.font_size))
            painter.drawText(
                QRectF(0.0, 0.0, 48.0, 32.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
                pt.glyph,
            )
            painter.restore()
