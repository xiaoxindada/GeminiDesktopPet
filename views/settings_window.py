"""设置窗口：左侧功能分类导航 + 右侧卡片内容，并提供全部设置汇总与搜索。"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import (
    Property,
    QEasingCurve,
    QEvent,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QThread,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QCursor,
    QDesktopServices,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QButtonGroup,
    QComboBox,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from models.app_version import AppVersion
from models.character_lore import BUBBLE_ACTIVITY_OPTIONS, COSTUME_OPTIONS, CharacterLore, get_costume_option
from models.pet_settings import (
    AGENT_PLATFORM_API_VERSION_OPTIONS,
    AGENT_PLATFORM_LOCATION_PRESETS,
    API_PROVIDER_AGENT_PLATFORM,
    API_PROVIDER_GEMINI_DEVELOPER,
    DEFAULT_AGENT_PLATFORM_API_VERSION,
    DEFAULT_AGENT_PLATFORM_LOCATION,
    DEFAULT_GEMINI_MODEL,
    THINKING_LEVEL_OPTIONS,
    PetSettings,
    PetStyleMode,
    format_api_provider_label,
    format_model_display_name,
    format_thinking_level_label,
    normalize_agent_platform_api_version,
    normalize_agent_platform_location,
    normalize_api_provider,
    normalize_costume_id,
    normalize_gemini_model,
    normalize_thinking_level,
    parse_agent_platform_json_config,
    validate_agent_platform_location,
    validate_agent_platform_project,
)
from services.app_follow_service import AppFollowService
from services.app_logger import AppLogger
from services.character_profile_service import CharacterProfileService
from services.followed_app_probe import FollowedAppProbe
from services.gemini_chat_service import ApiConnectionConfig, GeminiChatService
from services.settings_service import SettingsService
from services.tray_icon_service import TrayIconService
from services.update_service import UpdateService
from themes.settings_theme import SETTINGS_WINDOW_QSS


class _ModelsRefreshWorker(QThread):
    """后台使用当前官方 API 配置获取可用模型。"""

    completed = Signal(object, str)

    def __init__(
        self,
        config: ApiConnectionConfig,
        extra_models: tuple[str, ...] = (),
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._extra_models = extra_models

    def run(self) -> None:
        try:
            models = GeminiChatService.fetch_models_for_config(
                self._config, extra_models=self._extra_models
            )
            self.completed.emit(models, "")
        except Exception as exc:
            AppLogger.error("Chat", f"获取官方模型失败 (Provider={self._config.provider})", exc)
            self.completed.emit([], str(exc))


def _make_icon(kind: str, size: int = 18, color: str = "#A79FD4") -> QIcon:
    """用路径绘制单色线性图标，避免不同系统的 emoji 字体风格不一致。"""
    scale = 2.0
    pix = QPixmap(int(size * scale), int(size * scale))
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(scale, scale)
        pen = QPen(QColor(color))
        pen.setWidthF(1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        if kind == "all":
            for x, y in ((3.4, 3.4), (10.6, 3.4), (3.4, 10.6), (10.6, 10.6)):
                painter.drawRoundedRect(QRectF(x, y, 4.2, 4.2), 1.2, 1.2)
        elif kind == "general":
            # 三条滑杆，直观表达“可调参数”
            for y, knob_x in ((5.2, 12.2), (9.0, 6.6), (12.8, 10.0)):
                painter.drawLine(QPointF(3.0, y), QPointF(15.0, y))
                painter.setBrush(QColor("#241D47"))
                painter.drawEllipse(QPointF(knob_x, y), 1.7, 1.7)
                painter.setBrush(Qt.BrushStyle.NoBrush)
        elif kind == "appearance":
            painter.drawRoundedRect(QRectF(2.6, 3.4, 12.8, 11.2), 2.0, 2.0)
            painter.drawEllipse(QPointF(6.4, 7.0), 1.3, 1.3)
            painter.drawPolyline(
                [
                    QPointF(4.4, 13.2),
                    QPointF(8.0, 9.6),
                    QPointF(10.6, 12.0),
                    QPointF(12.2, 10.4),
                    QPointF(14.0, 12.2),
                ]
            )
        elif kind == "character":
            painter.drawEllipse(QPointF(9.0, 6.4), 3.0, 3.0)
            shoulders = QPainterPath()
            shoulders.moveTo(3.4, 15.2)
            shoulders.cubicTo(4.2, 11.4, 6.4, 10.2, 9.0, 10.2)
            shoulders.cubicTo(11.6, 10.2, 13.8, 11.4, 14.6, 15.2)
            painter.drawPath(shoulders)
        elif kind == "behavior":
            heart = QPainterPath()
            heart.moveTo(9.0, 15.4)
            heart.cubicTo(3.0, 11.4, 2.0, 7.4, 4.5, 5.4)
            heart.cubicTo(6.3, 3.9, 8.0, 4.9, 9.0, 6.5)
            heart.cubicTo(10.0, 4.9, 11.7, 3.9, 13.5, 5.4)
            heart.cubicTo(16.0, 7.4, 15.0, 11.4, 9.0, 15.4)
            painter.drawPath(heart)
        elif kind == "chat":
            painter.drawRoundedRect(QRectF(2.6, 3.4, 12.8, 9.4), 2.6, 2.6)
            painter.drawPolyline([QPointF(6.0, 12.8), QPointF(5.2, 15.8), QPointF(9.2, 12.8)])
        elif kind == "startup":
            bolt = QPainterPath()
            bolt.moveTo(10.6, 2.6)
            bolt.lineTo(4.8, 10.2)
            bolt.lineTo(8.6, 10.2)
            bolt.lineTo(7.4, 15.4)
            bolt.lineTo(13.2, 7.8)
            bolt.lineTo(9.4, 7.8)
            bolt.closeSubpath()
            painter.drawPath(bolt)
        elif kind == "logs":
            painter.drawRoundedRect(QRectF(4.0, 2.6, 10.0, 12.8), 1.8, 1.8)
            for y in (6.4, 9.0, 11.6):
                painter.drawLine(QPointF(6.4, y), QPointF(11.6, y))
        elif kind == "about":
            painter.drawEllipse(QPointF(9.0, 9.0), 6.6, 6.6)
            painter.setBrush(QColor(color))
            painter.drawEllipse(QPointF(9.0, 6.2), 0.8, 0.8)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawLine(QPointF(9.0, 8.7), QPointF(9.0, 12.4))
        elif kind == "search":
            painter.setPen(QPen(QColor(color), 1.6))
            painter.drawEllipse(QPointF(7.2, 7.2), 4.0, 4.0)
            painter.drawLine(QPointF(10.2, 10.2), QPointF(13.2, 13.2))
    finally:
        painter.end()
    return QIcon(pix)


class ToggleSwitch(QAbstractButton):
    """深色胶囊开关：紫色轨道表示开启，灰紫色表示关闭。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setFixedSize(40, 22)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._offset = 0.0
        self._animating = False
        self._anim = QPropertyAnimation(self, b"offset", self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)

    def _get_offset(self) -> float:
        return self._offset

    def _set_offset(self, value: float) -> None:
        self._offset = max(0.0, min(1.0, float(value)))
        self.update()

    offset = Property(float, _get_offset, _set_offset)

    def setChecked(self, checked: bool) -> None:  # noqa: N802 - Qt 命名
        super().setChecked(checked)
        if not self._animating:
            self._anim.stop()
            self._offset = 1.0 if checked else 0.0
            self.update()

    def nextCheckState(self) -> None:  # noqa: N802 - Qt 命名
        target = not self.isChecked()
        self._animating = True
        try:
            super().setChecked(target)
        finally:
            self._animating = False
        self._anim.stop()
        self._anim.setStartValue(self._offset)
        self._anim.setEndValue(1.0 if target else 0.0)
        self._anim.start()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        track = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        radius = track.height() / 2.0
        off_color = QColor("#332A5B")
        on_color = QColor("#7C5CFF")
        ratio = self._offset
        track_color = QColor(
            int(off_color.red() + (on_color.red() - off_color.red()) * ratio),
            int(off_color.green() + (on_color.green() - off_color.green()) * ratio),
            int(off_color.blue() + (on_color.blue() - off_color.blue()) * ratio),
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track_color)
        painter.drawRoundedRect(track, radius, radius)

        diameter = self.height() - 6.0
        knob_x = 3.0 + (self.width() - 6.0 - diameter) * self._offset
        painter.setBrush(QColor("#F6F3FF"))
        painter.setPen(QPen(QColor(0, 0, 0, 60), 1.0))
        painter.drawEllipse(QRectF(knob_x, 3.0, diameter, diameter))

        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(167, 139, 250, 160), 1.2))
            painter.drawRoundedRect(QRectF(0.6, 0.6, self.width() - 1.2, self.height() - 1.2), radius, radius)
        painter.end()


class _FlowLayout(QLayout):
    """按可用宽度自动换行的流式布局，避免状态徽章被单行裁切或整行拉伸。"""

    def __init__(self, parent: Optional[QWidget] = None, h_spacing: int = 6, v_spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing

    def addItem(self, item: QLayoutItem) -> None:  # noqa: N802 - Qt 命名
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> Optional[QLayoutItem]:  # noqa: N802 - Qt 命名
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> Optional[QLayoutItem]:  # noqa: N802 - Qt 命名
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientation:  # noqa: N802 - Qt 命名
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802 - Qt 命名
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt 命名
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def invalidate(self) -> None:
        super().invalidate()
        # 徽章文本更新后需通知父级按新宽度重算换行高度，防止滚动区内的卡片高度滞后
        parent = self.parentWidget()
        if parent is not None:
            parent.updateGeometry()

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802 - Qt 命名
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt 命名
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802 - Qt 命名
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(margins.left() + margins.right(), margins.top() + margins.bottom())
        return size

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        margins = self.contentsMargins()
        effective = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        x = effective.x()
        y = effective.y()
        line_height = 0
        for item in self._items:
            if item.isEmpty():
                continue
            hint = item.sizeHint()
            next_x = x + hint.width() + self._h_spacing
            if next_x - self._h_spacing > effective.right() + 1 and line_height > 0:
                x = effective.x()
                y += line_height + self._v_spacing
                next_x = x + hint.width() + self._h_spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_height = max(line_height, hint.height())
        return y + line_height - rect.y() + margins.bottom()


class _Card:
    """统一设置卡片的行布局：标题/说明在左，控件在右，行间自动加分隔线。"""

    def __init__(self, parent_layout: QVBoxLayout, heading: Optional[str] = None) -> None:
        self.frame = QFrame()
        self.frame.setObjectName("CardPanel")
        self.layout = QVBoxLayout(self.frame)
        self.layout.setContentsMargins(16, 12, 16, 12)
        self.layout.setSpacing(0)
        if heading:
            label = QLabel(heading)
            label.setObjectName("CardHeading")
            self.layout.addWidget(label)
            self.layout.addSpacing(2)
        self._rows = 0
        parent_layout.addWidget(self.frame)

    def add_row(self, control: QWidget, title: str, desc: str = "") -> QWidget:
        container = QWidget()
        container.setObjectName("CardHost")
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        if self._rows:
            divider = QFrame()
            divider.setObjectName("RowDivider")
            divider.setFixedHeight(1)
            vbox.addWidget(divider)

        row = QWidget()
        row.setObjectName("CardHost")
        hbox = QHBoxLayout(row)
        hbox.setContentsMargins(0, 9, 0, 9)
        hbox.setSpacing(18)

        text_col = QVBoxLayout()
        text_col.setSpacing(2)
        title_lbl = QLabel(title)
        title_lbl.setObjectName("RowTitle")
        text_col.addWidget(title_lbl)
        if desc:
            desc_lbl = QLabel(desc)
            desc_lbl.setObjectName("RowDesc")
            desc_lbl.setWordWrap(True)
            text_col.addWidget(desc_lbl)
        hbox.addLayout(text_col, 1)
        hbox.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)

        vbox.addWidget(row)
        self.layout.addWidget(container)
        self._rows += 1
        return container

    def add_widget(self, widget: QWidget, top: int = 8) -> None:
        self.layout.addSpacing(top)
        self.layout.addWidget(widget)

    def add_buttons(self, widgets: list[QWidget], top: int = 10) -> None:
        host = QWidget()
        host.setObjectName("CardHost")
        hbox = QHBoxLayout(host)
        hbox.setContentsMargins(0, 0, 0, 0)
        hbox.setSpacing(8)
        for widget in widgets:
            hbox.addWidget(widget)
        hbox.addStretch(1)
        self.add_widget(host, top)


class _SummaryRow(QFrame):
    """全部设置汇总行，点击可跳到对应分类页。"""

    activated = Signal(int)

    def __init__(
        self,
        title: str,
        desc: str,
        category: str,
        target_index: int,
        on_activate: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SummaryRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._target = target_index
        self._on_activate = on_activate

        hbox = QHBoxLayout(self)
        hbox.setContentsMargins(10, 8, 10, 8)
        hbox.setSpacing(10)

        text_col = QVBoxLayout()
        text_col.setSpacing(1)
        title_lbl = QLabel(title)
        title_lbl.setObjectName("RowTitle")
        desc_lbl = QLabel(desc)
        desc_lbl.setObjectName("RowDesc")
        text_col.addWidget(title_lbl)
        text_col.addWidget(desc_lbl)
        hbox.addLayout(text_col, 1)

        category_lbl = QLabel(category)
        category_lbl.setObjectName("CategoryTag")
        hbox.addWidget(category_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.value_label = QLabel("")
        self.value_label.setObjectName("ValueLabel")
        self.value_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.value_label.setMinimumWidth(96)
        hbox.addWidget(self.value_label, 0, Qt.AlignmentFlag.AlignVCenter)

        arrow_lbl = QLabel("›")
        arrow_lbl.setStyleSheet("color: #6B5FA0; font-size: 15px; background: transparent;")
        hbox.addWidget(arrow_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        for label in (title_lbl, desc_lbl, category_lbl, self.value_label, arrow_lbl):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            label.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.button() == Qt.MouseButton.LeftButton:
            if self._on_activate is not None:
                self._on_activate()
            else:
                self.activated.emit(self._target)
        super().mouseReleaseEvent(event)


class SettingsWindow(QWidget):
    """集中管理全部偏好的设置面板。"""

    _PAGE_ALL = 0
    _PAGE_GENERAL = 1
    _PAGE_APPEARANCE = 2
    _PAGE_CHARACTER = 3
    _PAGE_BEHAVIOR = 4
    _PAGE_CHAT = 5
    _PAGE_STARTUP = 6
    _PAGE_LOGS = 7
    _PAGE_ABOUT = 8

    _NAV_ITEMS = (
        ("all", "全部设置"),
        ("general", "通用设置"),
        ("appearance", "外观形象"),
        ("character", "角色设定"),
        ("behavior", "行为互动"),
        ("chat", "对话与模型"),
        ("startup", "启动与联动"),
        ("logs", "日志与排查"),
        ("about", "关于与更新"),
    )

    def __init__(
        self,
        settings: PetSettings,
        settings_service: SettingsService,
        app_follow_service: AppFollowService,
        on_settings_applied: Callable[[], None],
        on_open_update_center: Optional[Callable[[], None]] = None,
        on_open_character_editor: Optional[Callable[[], None]] = None,
        on_open_profile: Optional[Callable[[], None]] = None,
        on_preview_appearance: Optional[Callable[[Optional[float], Optional[float]], None]] = None,
        on_antigravity_sync_changed: Optional[Callable[[bool], None]] = None,
        on_auto_start_changed: Optional[Callable[[bool], None]] = None,
        on_bubble_activity_changed: Optional[Callable[[str], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._settings_service = settings_service
        self._follow_service = app_follow_service
        self._on_applied = on_settings_applied
        self._on_open_update = on_open_update_center
        self._on_open_editor = on_open_character_editor
        self._on_open_profile = on_open_profile
        self._on_preview_appearance = on_preview_appearance
        self._preview_active = False
        self._on_antigravity_sync_changed = on_antigravity_sync_changed
        self._on_auto_start_changed = on_auto_start_changed
        self._on_bubble_activity_changed = on_bubble_activity_changed
        self._models_refresh_worker: Optional[_ModelsRefreshWorker] = None
        self._draft_gemini_model: str = DEFAULT_GEMINI_MODEL
        self._loading = True
        self._self_updating = False
        self._dirty = False
        self._saved_menu_values: dict[str, int | bool | str] = {}
        self._drag_offset = None
        self._positioned = False
        self._summary_rows: list[tuple[_SummaryRow, str, Callable[[], str]]] = []

        self.setWindowTitle("Gemini 娘 · 设置")
        self.setWindowIcon(TrayIconService.load_app_icon())
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet(SETTINGS_WINDOW_QSS)

        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        width = min(980, max(840, available.width() - 60))
        height = min(700, max(560, available.height() - 60))
        self.setFixedSize(width, height)

        self._build_ui()
        self.sync_from_settings(force=True)
        self._loading = False

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(2500)
        self._status_timer.timeout.connect(self._refresh_follow_badges)
        self._status_timer.start()
        self._refresh_follow_badges()

    # ==================== UI Construction ====================

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)

        shell = QFrame()
        shell.setObjectName("SettingsShell")
        outer.addWidget(shell)
        shadow = QGraphicsDropShadowEffect(shell)
        shadow.setBlurRadius(32)
        shadow.setOffset(0, 8)
        shadow.setColor(QColor(0, 0, 0, 60))
        shell.setGraphicsEffect(shadow)

        shell_layout = QVBoxLayout(shell)
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.setSpacing(0)

        # ---- 顶栏：标题 + 打开配置文件 + 关闭 ----
        self._header = QWidget()
        self._header.setObjectName("SettingsHeader")
        self._header.setFixedHeight(58)
        header_layout = QHBoxLayout(self._header)
        header_layout.setContentsMargins(22, 10, 14, 4)
        header_layout.setSpacing(8)

        self._title_lbl = QLabel("设置")
        self._title_lbl.setObjectName("WindowTitle")
        header_layout.addWidget(self._title_lbl)
        header_layout.addStretch(1)

        open_config_btn = QPushButton("打开配置文件")
        open_config_btn.setObjectName("GhostBtn")
        open_config_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        open_config_btn.setFixedHeight(30)
        open_config_btn.clicked.connect(self._open_settings_file)
        header_layout.addWidget(open_config_btn)

        close_btn = QPushButton("✕")
        close_btn.setObjectName("CloseBtn")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setFixedSize(30, 30)
        close_btn.setToolTip("关闭设置")
        close_btn.clicked.connect(self.close)
        header_layout.addWidget(close_btn)

        self._header.installEventFilter(self)
        self._title_lbl.installEventFilter(self)
        shell_layout.addWidget(self._header)

        # ---- 主体：左侧分类 + 右侧内容 ----
        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        sidebar = QFrame()
        sidebar.setObjectName("SettingsSidebar")
        sidebar.setFixedWidth(196)
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(10, 4, 10, 14)
        sidebar_layout.setSpacing(2)

        content = QWidget()
        content.setObjectName("SettingsContent")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(6, 2, 20, 14)
        content_layout.setSpacing(0)

        self._stack = QStackedWidget()
        self._stack.addWidget(self._build_all_page())
        self._stack.addWidget(self._build_general_page())
        self._stack.addWidget(self._build_appearance_page())
        self._stack.addWidget(self._build_character_page())
        self._stack.addWidget(self._build_behavior_page())
        self._stack.addWidget(self._build_chat_page())
        self._stack.addWidget(self._build_startup_page())
        self._stack.addWidget(self._build_logs_page())
        self._stack.addWidget(self._build_about_page())

        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        self._nav_buttons: list[QPushButton] = []
        for index, (icon_kind, text) in enumerate(self._NAV_ITEMS):
            btn = QPushButton(text)
            btn.setObjectName("NavBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setIcon(_make_icon(icon_kind))
            btn.setIconSize(QSize(18, 18))
            btn.setMinimumHeight(38)
            btn.clicked.connect(lambda _checked=False, i=index: self._select_page(i))
            self._nav_group.addButton(btn, index)
            self._nav_buttons.append(btn)
            sidebar_layout.addWidget(btn)
        sidebar_layout.addStretch(1)
        self._nav_buttons[self._PAGE_ALL].setChecked(True)

        content_layout.addWidget(self._stack, 1)

        # ---- 底部：状态 + 还原/确认 ----
        footer = QFrame()
        footer.setObjectName("SettingsFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(2, 10, 0, 0)
        footer_layout.setSpacing(8)

        self._save_feedback_lbl = QLabel("✓ 当前配置已生效")
        self._save_feedback_lbl.setWordWrap(True)
        self._save_feedback_lbl.setStyleSheet(
            "color: #A59EC9; font-size: 12px; background: transparent;"
        )
        footer_layout.addWidget(self._save_feedback_lbl, 1)

        self._discard_btn = QPushButton("还原修改")
        self._discard_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._discard_btn.setEnabled(False)
        self._discard_btn.clicked.connect(self._on_discard_clicked)
        footer_layout.addWidget(self._discard_btn)

        self._confirm_btn = QPushButton("确认修改")
        self._confirm_btn.setObjectName("PrimaryBtn")
        self._confirm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._confirm_btn.clicked.connect(self.confirm_and_save)
        footer_layout.addWidget(self._confirm_btn)

        content_layout.addWidget(footer)

        body_layout.addWidget(sidebar)
        body_layout.addWidget(content, 1)
        shell_layout.addWidget(body, 1)

    def _new_page(self, title: str, desc: str) -> tuple[QScrollArea, QVBoxLayout]:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        inner = QWidget()
        inner.setObjectName("PageInner")
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(0, 4, 8, 12)
        layout.setSpacing(12)

        title_lbl = QLabel(title)
        title_lbl.setObjectName("PageTitle")
        layout.addWidget(title_lbl)

        desc_lbl = QLabel(desc)
        desc_lbl.setObjectName("PageDesc")
        desc_lbl.setWordWrap(True)
        layout.addWidget(desc_lbl)
        layout.addSpacing(2)

        scroll.setWidget(inner)
        return scroll, layout

    # ---- 全部设置：搜索 + 汇总 ----

    def _build_all_page(self) -> QWidget:
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 4, 0, 0)
        page_layout.setSpacing(10)

        title_lbl = QLabel("全部设置")
        title_lbl.setObjectName("PageTitle")
        page_layout.addWidget(title_lbl)
        desc_lbl = QLabel("所有开关与选项都在这里，搜索后点击即可跳到对应分类。")
        desc_lbl.setObjectName("PageDesc")
        desc_lbl.setWordWrap(True)
        page_layout.addWidget(desc_lbl)

        search_box = QFrame()
        search_box.setObjectName("SearchBox")
        search_box.setFixedHeight(38)
        search_layout = QHBoxLayout(search_box)
        search_layout.setContentsMargins(12, 0, 12, 0)
        search_layout.setSpacing(8)
        search_icon = QLabel()
        search_icon.setFixedSize(16, 16)
        search_icon.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        icon_pixmap = _make_icon("search", size=16, color="#A59EC9").pixmap(QSize(16, 16), 1.0)
        search_icon.setPixmap(icon_pixmap)
        search_layout.addWidget(search_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        self._search_edit = QLineEdit()
        self._search_edit.setObjectName("SearchEdit")
        self._search_edit.setPlaceholderText("搜索设置项，例如：气泡、缩放、API Key")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._filter_summary)
        search_layout.addWidget(self._search_edit, 1)
        page_layout.addWidget(search_box)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        inner.setObjectName("PageInner")
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(0, 2, 8, 12)
        layout.setSpacing(12)
        scroll.setWidget(inner)
        page_layout.addWidget(scroll, 1)

        card = _Card(layout)
        specs = [
            (self._PAGE_BEHAVIOR, "弹出默认气泡", "按需主动说话", "行为互动",
             lambda: self._on_off(self._settings.show_speech_bubble)),
            (
                self._PAGE_BEHAVIOR,
                "互动活跃度",
                "控制待机动作切换与随机气泡频率",
                "行为互动",
                self._activity_summary_label,
            ),
            (self._PAGE_GENERAL, "互动音效", "摸摸头与提示音", "通用设置",
             lambda: self._on_off(self._settings.sound_enabled)),
            (self._PAGE_GENERAL, "电脑状态感知", "低电量打盹与高负载提醒", "通用设置",
             lambda: self._on_off(self._settings.system_monitor_enabled)),
            (self._PAGE_APPEARANCE, "形象版本", "Q 版或标准立绘", "外观形象",
             lambda: "Q 版猫娘" if self._settings.style_mode == PetStyleMode.CHIBI else "标准立绘"),
            (self._PAGE_APPEARANCE, "节日装扮", "自动换装或手动选择春节、元宵、端午、七夕、中秋、圣诞", "外观形象",
             lambda: get_costume_option(self._settings.costume_override).label),
            (self._PAGE_APPEARANCE, "人物缩放", "桌宠显示大小", "外观形象",
             lambda: f"{self._settings.scale:.2f}x"),
            (self._PAGE_APPEARANCE, "透明度", "整体不透明度", "外观形象",
             lambda: f"{int(round(self._settings.opacity * 100))}%"),
            (self._PAGE_BEHAVIOR, "固定位置", "固定待机或自由漫步", "行为互动",
             lambda: "自由漫步" if self._settings.auto_walk else "已固定"),
            (self._PAGE_BEHAVIOR, "打盹模式", "原地睡觉待机", "行为互动",
             lambda: self._on_off(self._settings.doze_mode)),
            (self._PAGE_BEHAVIOR, "游戏检测自动退出置顶", "游戏启动时退出置顶", "行为互动",
             lambda: self._on_off(self._settings.game_detect_enabled)),
            (self._PAGE_BEHAVIOR, "反重力悬浮模式", "常驻漂浮", "行为互动",
             lambda: self._on_off(self._settings.anti_gravity_mode)),
            (self._PAGE_BEHAVIOR, "重力下落与 Q 弹着陆", "松手后自然落地", "行为互动",
             lambda: self._on_off(self._settings.gravity_enabled)),
            (self._PAGE_BEHAVIOR, "四芒星与爱心粒子", "互动粒子特效", "行为互动",
             lambda: self._on_off(self._settings.particles_enabled)),
            (self._PAGE_CHAT, "API 渠道", "切换 Gemini API 或 Agent Platform API", "对话与模型",
             lambda: format_api_provider_label(self._settings.api_provider, short=True)),
            (self._PAGE_CHAT, "Gemini API Key", "AI Studio 官方在线对话凭据", "对话与模型",
             lambda: "已配置" if (self._settings.gemini_api_key or "").strip() else "未配置"),
            (self._PAGE_CHAT, "Agent Platform API Key", "Google Cloud（原 Vertex AI）API Key / Project / Location", "对话与模型",
             self._agent_key_summary_label),
            (self._PAGE_CHAT, "对话模型", "当前使用的 Gemini 模型", "对话与模型",
             lambda: format_model_display_name(self._settings.gemini_model)),
            (self._PAGE_CHAT, "思考强度", "模型推理深度", "对话与模型",
             lambda: format_thinking_level_label(self._settings.thinking_level)),
            (self._PAGE_CHAT, "实时同步 Antigravity 对话", "新消息实时播报到气泡", "对话与模型",
             lambda: self._on_off(self._settings.chat_sync_enabled)),
            (self._PAGE_STARTUP, "Windows 开机自动启动", "登录后静默启动", "启动与联动",
             lambda: self._on_off(self._startup_enabled())),
            (self._PAGE_STARTUP, "跟随 Antigravity 启动", "检测到启动时自动唤醒", "启动与联动",
             lambda: self._on_off(self._settings.follow_antigravity)),
            (self._PAGE_STARTUP, "跟随 Antigravity CLI 启动", "检测到启动时自动唤醒", "启动与联动",
             lambda: self._on_off(self._settings.follow_antigravity_cli)),
            (self._PAGE_STARTUP, "跟随 Gemini 桌面 App 启动", "检测到启动时自动唤醒", "启动与联动",
             lambda: self._on_off(self._settings.follow_gemini_app)),
            (self._PAGE_LOGS, "运行日志", "按日期写入排错日志", "日志与排查",
             lambda: self._on_off(self._settings.enable_runtime_log)),
            (self._PAGE_ABOUT, "启动时自动检查更新", "静默检查上游 Release", "关于与更新",
             lambda: self._on_off(self._settings.auto_check_updates)),
        ]

        for target, title, desc, category, getter in specs:
            row = _SummaryRow(title, desc, category, target)
            row.activated.connect(self._select_page)
            card.layout.addWidget(row)
            haystack = f"{title} {desc} {category}".lower()
            self._summary_rows.append((row, haystack, getter))

        # 右键菜单里的快捷操作也汇入「全部设置」，按所属分类标注
        action_specs = [
            ("自定义角色设定", "修改人设、台词与形象素材", "角色设定", self._handle_open_editor),
            ("角色档案", "查看角色设定与三视图", "角色设定", self._handle_open_profile),
            ("检查更新", "查看更新日志并升级", "关于与更新", self._handle_open_update),
        ]
        for title, desc, category, callback in action_specs:
            row = _SummaryRow(title, desc, category, -1, on_activate=callback)
            row.activated.connect(self._select_page)
            card.layout.addWidget(row)
            self._summary_rows.append((row, f"{title} {desc} {category}".lower(), lambda: "打开"))

        self._summary_empty = QLabel("没有找到匹配的设置项，换个关键词试试。")
        self._summary_empty.setObjectName("EmptyHint")
        self._summary_empty.setContentsMargins(10, 10, 10, 10)
        self._summary_empty.setVisible(False)
        card.layout.addWidget(self._summary_empty)

        layout.addStretch(1)
        return page

    @staticmethod
    def _on_off(flag: bool) -> str:
        return "已开启" if flag else "已关闭"

    def _startup_enabled(self) -> bool:
        try:
            return SettingsService.is_startup_enabled()
        except Exception:
            return False

    def _filter_summary(self, text: str) -> None:
        keyword = (text or "").strip().lower()
        visible = 0
        for row, haystack, _getter in self._summary_rows:
            matched = not keyword or keyword in haystack
            row.setVisible(matched)
            visible += 1 if matched else 0
        self._summary_empty.setVisible(visible == 0)

    def _refresh_summary_values(self) -> None:
        for row, _haystack, getter in self._summary_rows:
            try:
                value = getter()
            except Exception:
                value = "--"
            row.value_label.setText(value)

    def select_page_by_key(self, page_key: str) -> None:
        """按导航键直接定位到指定设置分类页（例如 'chat'）。"""
        key = (page_key or "").strip().lower()
        for index, (nav_key, _label) in enumerate(self._NAV_ITEMS):
            if nav_key == key:
                self._select_page(index)
                return

    def _select_page(self, index: int) -> None:
        if 0 <= index < self._stack.count():
            self._stack.setCurrentIndex(index)
            self._nav_buttons[index].setChecked(True)

    # ---- 通用设置 ----

    def _build_general_page(self) -> QWidget:
        scroll, layout = self._new_page("通用设置", "桌宠互动与状态提醒开关。")

        card = _Card(layout, "互动反馈")
        self._chk_sound = self._make_switch()
        card.add_row(self._chk_sound, "互动音效", "摸摸头、弹跳与提示音的开关")
        self._chk_sysmon = self._make_switch()
        card.add_row(self._chk_sysmon, "电脑状态感知", "低电量时打盹、CPU 占用过高时提醒")

        layout.addStretch(1)
        return scroll

    # ---- 外观形象 ----

    def _build_appearance_page(self) -> QWidget:
        scroll, layout = self._new_page("外观形象", "角色版本、节日装扮、显示尺寸与整体透明度。")

        card = _Card(layout, "角色形象")
        self._style_combo = QComboBox()
        self._style_combo.setFixedWidth(250)
        self._style_combo.addItem("Q 版猫娘形象 (Chibi · 可爱)", PetStyleMode.CHIBI)
        self._style_combo.addItem("标准立绘形象 (Standard · 比例还原)", PetStyleMode.STANDARD)
        self._style_combo.currentIndexChanged.connect(self._on_any_changed)
        card.add_row(self._style_combo, "形象版本", "Q 版更软萌，标准立绘更接近原画比例")

        self._costume_combo = QComboBox()
        self._costume_combo.setFixedWidth(250)
        for option in COSTUME_OPTIONS:
            self._costume_combo.addItem(option.label, option.id)
        self._costume_combo.currentIndexChanged.connect(self._on_any_changed)
        card.add_row(self._costume_combo, "节日装扮", "自动随节日换装，或一直佩戴喜欢的装扮")

        self._scale_slider = QSlider(Qt.Orientation.Horizontal)
        self._scale_slider.setRange(60, 180)
        self._scale_slider.setSingleStep(5)
        self._scale_slider.setFixedWidth(250)
        self._scale_val_lbl = QLabel("1.00x")
        self._scale_val_lbl.setObjectName("ValueLabel")
        self._scale_val_lbl.setFixedWidth(46)
        self._scale_val_lbl.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self._scale_slider.valueChanged.connect(self._on_any_changed)
        self._scale_slider.valueChanged.connect(self._on_appearance_preview)
        card.add_row(self._wrap_slider(self._scale_slider, self._scale_val_lbl), "人物缩放", "调整桌宠在桌面上的显示大小")

        self._opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self._opacity_slider.setRange(40, 100)
        self._opacity_slider.setSingleStep(5)
        self._opacity_slider.setFixedWidth(250)
        self._opacity_val_lbl = QLabel("100%")
        self._opacity_val_lbl.setObjectName("ValueLabel")
        self._opacity_val_lbl.setFixedWidth(46)
        self._opacity_val_lbl.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self._opacity_slider.valueChanged.connect(self._on_any_changed)
        self._opacity_slider.valueChanged.connect(self._on_appearance_preview)
        card.add_row(self._wrap_slider(self._opacity_slider, self._opacity_val_lbl), "透明度", "数值越低越透明")

        layout.addStretch(1)
        return scroll

    # ---- 角色设定 ----

    def _build_character_page(self) -> QWidget:
        """角色设定与角色档案的入口，与桌面右键菜单保持同一套内容。"""
        scroll, layout = self._new_page("角色设定", "自定义人设、台词与形象素材，或查看当前角色档案。")

        card = _Card(layout, "角色内容")
        card.add_row(
            self._make_open_button(self._handle_open_editor),
            "自定义角色设定",
            "修改人设、台词与形象素材",
        )
        card.add_row(
            self._make_open_button(self._handle_open_profile),
            "角色档案",
            "查看角色设定与三视图",
        )

        layout.addStretch(1)
        return scroll

    # ---- 行为互动 ----

    def _build_behavior_page(self) -> QWidget:
        scroll, layout = self._new_page("行为互动", "漫步、悬浮、打盹、气泡与物理特效。")

        card = _Card(layout, "桌面行为")
        self._chk_pin = self._make_switch()
        card.add_row(
            self._chk_pin,
            "固定位置",
            "开启后原地待机，关闭后自由漫步",
        )
        self._chk_doze = self._make_switch()
        card.add_row(self._chk_doze, "打盹模式", "停止漫步与闲聊，原地睡觉待机")
        self._chk_game_detect = self._make_switch()
        card.add_row(
            self._chk_game_detect,
            "游戏检测自动退出置顶",
            "游戏启动时退出置顶，关闭后恢复",
        )
        self._chk_antigrav = self._make_switch()
        card.add_row(self._chk_antigrav, "反重力悬浮模式", "脱离地面常驻漂浮")
        self._chk_bubble = self._make_switch()
        card.add_row(
            self._chk_bubble,
            "弹出默认气泡",
            "开启后待机无操作时会随机说台词并配合动作；关闭后仍按活跃度切换动作，仅在聊天或重要提示时显示气泡",
        )
        self._activity_combo = QComboBox()
        self._activity_combo.setFixedWidth(260)
        for opt in BUBBLE_ACTIVITY_OPTIONS:
            self._activity_combo.addItem(opt.label, opt.id)
        self._activity_combo.currentIndexChanged.connect(self._on_any_changed)
        card.add_row(
            self._activity_combo,
            "互动活跃度",
            "控制待机动作切换与随机气泡的频率（关闭气泡时同样生效）",
        )

        card = _Card(layout, "物理与特效")
        self._chk_gravity = self._make_switch()
        card.add_row(self._chk_gravity, "重力下落与 Q 弹着陆", "拖动松手后自然下落并回弹")
        self._chk_particles = self._make_switch()
        card.add_row(self._chk_particles, "四芒星与爱心粒子", "互动时出现的星芒与爱心特效")

        layout.addStretch(1)
        return scroll

    # ---- 对话与模型 ----

    def _build_chat_page(self) -> QWidget:
        scroll, layout = self._new_page("对话与模型", "切换官方 API 渠道、填写凭据与模型配置。")

        card = _Card(layout, "Gemini 官方 API")
        hint = QLabel(
            "支持 Gemini API Key 与 Agent Platform API Key，两种 Key 独立保存在本地 user_config.json；当前所选渠道未填 Key 时使用离线模式。"
        )
        hint.setObjectName("RowDesc")
        hint.setWordWrap(True)
        card.add_widget(hint, top=2)

        self._api_provider_combo = QComboBox()
        self._api_provider_combo.setFixedWidth(320)
        self._api_provider_combo.addItem(
            "Gemini API（AI Studio Key）", API_PROVIDER_GEMINI_DEVELOPER
        )
        self._api_provider_combo.addItem(
            "Agent Platform API（Google Cloud Key）", API_PROVIDER_AGENT_PLATFORM
        )
        self._api_provider_combo.currentIndexChanged.connect(self._on_api_provider_changed)
        card.add_row(
            self._api_provider_combo,
            "API 渠道",
            "明确切换使用的官方 API Key 类型，两种 Key 独立保存互不覆盖",
        )

        self._api_key_edit = QLineEdit()
        self._api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key_edit.setPlaceholderText("AIza...（Gemini API Key）")
        self._api_key_edit.textChanged.connect(self._on_api_changed)
        self._api_key_row = card.add_row(
            self._wrap_secret_input(self._api_key_edit),
            "Gemini API Key",
            "Google AI Studio 官方 API Key",
        )

        self._agent_api_key_edit = QLineEdit()
        self._agent_api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._agent_api_key_edit.setPlaceholderText("AQ.Ab... / AIza...（Agent Platform API Key）")
        self._agent_api_key_edit.textChanged.connect(self._on_api_changed)
        self._agent_api_key_row = card.add_row(
            self._wrap_secret_input(self._agent_api_key_edit),
            "Agent Platform API Key",
            "Google Cloud Agent Platform（原 Vertex AI）官方 API Key",
        )

        project_host = QWidget()
        project_host.setObjectName("ControlHost")
        project_host.setFixedWidth(320)
        project_row = QHBoxLayout(project_host)
        project_row.setContentsMargins(0, 0, 0, 0)
        project_row.setSpacing(6)
        self._agent_project_edit = QLineEdit()
        self._agent_project_edit.setPlaceholderText("截取 @ 与 .iam 间部分")
        self._agent_project_edit.setToolTip(
            "Express 模式请留空；项目/授权 Key 请填写服务账号邮箱（名称@<项目ID>.iam.gserviceaccount.com）中 @ 与 .iam.gserviceaccount.com 之间的部分，或点击右侧「从JSON导入」"
        )
        self._agent_project_edit.textChanged.connect(self._on_api_changed)
        project_row.addWidget(self._agent_project_edit, 1)
        self._agent_import_json_btn = QPushButton("从JSON导入")
        self._agent_import_json_btn.setFixedWidth(96)
        self._agent_import_json_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._agent_import_json_btn.setToolTip(
            "从 Google Cloud 官方 client_secret_*.json 一键导入 Project ID（仅读取项目 ID，不使用 OAuth 凭据，API Key 仍需单独填写）"
        )
        self._agent_import_json_btn.clicked.connect(self._on_import_agent_json_clicked)
        project_row.addWidget(self._agent_import_json_btn)
        self._agent_project_row = card.add_row(
            project_host,
            "Project ID（可选）",
            "Express 模式留空；项目/授权 Key 请填写服务账号邮箱（名称@<项目ID>.iam.gserviceaccount.com）中 @ 与 .iam.gserviceaccount.com 之间的部分，或从 JSON 导入",
        )

        self._agent_location_combo = QComboBox()
        self._agent_location_combo.setEditable(True)
        self._agent_location_combo.setFixedWidth(320)
        self._agent_location_combo.addItems(AGENT_PLATFORM_LOCATION_PRESETS)
        self._agent_location_combo.lineEdit().setPlaceholderText(DEFAULT_AGENT_PLATFORM_LOCATION)
        self._agent_location_combo.currentTextChanged.connect(self._on_api_changed)
        self._agent_location_row = card.add_row(
            self._agent_location_combo,
            "区域 Location（可选）",
            "填写 Project ID 时生效（默认 global），也可手动输入其他官方区域",
        )

        self._agent_api_version_combo = QComboBox()
        self._agent_api_version_combo.setFixedWidth(320)
        for ver_id, ver_label in AGENT_PLATFORM_API_VERSION_OPTIONS:
            self._agent_api_version_combo.addItem(ver_label, ver_id)
        self._agent_api_version_combo.currentIndexChanged.connect(self._on_api_changed)
        self._agent_api_version_row = card.add_row(
            self._agent_api_version_combo,
            "API 版本",
            "Agent Platform 官方接口版本，常规保持 v1beta1 即可",
        )

        self._api_endpoint_hint_lbl = QLabel("")
        self._api_endpoint_hint_lbl.setWordWrap(True)
        self._api_endpoint_hint_lbl.setStyleSheet(
            "color: #A59EC9; font-size: 11px; background: transparent;"
        )
        card.add_widget(self._api_endpoint_hint_lbl, top=6)

        model_host = QWidget()
        model_host.setObjectName("ControlHost")
        model_row = QHBoxLayout(model_host)
        model_row.setContentsMargins(0, 0, 0, 0)
        model_row.setSpacing(6)
        self._model_combo = QComboBox()
        self._model_combo.setEditable(True)
        self._model_combo.setFixedWidth(220)
        self._model_combo.lineEdit().setPlaceholderText(DEFAULT_GEMINI_MODEL)
        self._model_combo.currentTextChanged.connect(self._on_model_text_changed)
        model_row.addWidget(self._model_combo)
        self._api_refresh_models_btn = QPushButton("获取官方模型")
        self._api_refresh_models_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._api_refresh_models_btn.setToolTip("使用当前所选渠道的配置从 Google 官方接口获取模型列表")
        self._api_refresh_models_btn.clicked.connect(self._on_refresh_models_clicked)
        model_row.addWidget(self._api_refresh_models_btn)
        card.add_row(model_host, "对话模型", "获取后可选择官方可用模型，也可手动输入模型 ID")

        self._api_models_hint_lbl = QLabel("")
        self._api_models_hint_lbl.setWordWrap(True)
        self._api_models_hint_lbl.setStyleSheet("color: #A59EC9; font-size: 11px; background: transparent;")
        self._api_models_hint_lbl.setVisible(False)
        card.add_widget(self._api_models_hint_lbl, top=6)

        self._thinking_combo = QComboBox()
        self._thinking_combo.setFixedWidth(250)
        for val, short_label in THINKING_LEVEL_OPTIONS:
            desc_map = {
                "auto": "自动（模型默认动态思考）",
                "off": "Off · 关闭思考（2.5 系列直接关闭，其余使用极简）",
                "minimal": "Minimal · 极简思考（最快响应）",
                "low": "Low · 轻度思考（低延迟与低开销）",
                "medium": "Medium · 均衡思考（推荐日常与编码）",
                "high": "High · 深度思考（复杂推理与数理）",
                "xhigh": "Extra · 极限思考（最大推理深度）",
            }
            self._thinking_combo.addItem(desc_map.get(val, short_label), val)
        self._thinking_combo.currentIndexChanged.connect(self._on_api_changed)
        card.add_row(self._thinking_combo, "思考强度", "越高越适合复杂推理，响应也更慢")

        self._clear_api_config_btn = QPushButton("清空API KEY设置")
        self._clear_api_config_btn.setObjectName("DangerBtn")
        self._clear_api_config_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_api_config_btn.setToolTip(
            "清空当前选中的 API 渠道设置（仅清理当前渠道，保留另一渠道已保存的 Key）"
        )
        self._clear_api_config_btn.clicked.connect(self._on_clear_api_config_clicked)
        card.add_buttons([self._clear_api_config_btn], top=10)

        card = _Card(layout, "对话播报")
        self._chk_ag_sync = self._make_switch()
        card.add_row(
            self._chk_ag_sync,
            "实时同步 Antigravity 对话",
            "跟随 Antigravity 当前对话，把新消息实时播报到气泡",
        )

        layout.addStretch(1)
        return scroll

    # ---- 启动与联动 ----

    def _build_startup_page(self) -> QWidget:
        scroll, layout = self._new_page("启动与联动", "开机自启，以及跟随 Antigravity、Antigravity CLI / Gemini 桌面端唤醒。")

        card = _Card(layout, "联动状态")
        badge_host = QWidget()
        badge_host.setObjectName("CardHost")
        badge_row = _FlowLayout(badge_host, h_spacing=6, v_spacing=6)
        badge_row.setContentsMargins(0, 0, 0, 0)
        self._ag_badge = self._make_status_badge("检测中...")
        self._cli_badge = self._make_status_badge("检测中...")
        self._gem_badge = self._make_status_badge("检测中...")
        self._watch_badge = self._make_status_badge("联动状态检测中...")
        badge_row.addWidget(self._ag_badge)
        badge_row.addWidget(self._cli_badge)
        badge_row.addWidget(self._gem_badge)
        badge_row.addWidget(self._watch_badge)
        card.add_widget(badge_host, top=2)

        card = _Card(layout, "启动行为")
        self._chk_autostart = self._make_switch()
        card.add_row(self._chk_autostart, "Windows 开机自动启动", "登录系统后静默启动桌宠")
        self._chk_follow_ag = self._make_switch()
        card.add_row(self._chk_follow_ag, "跟随 Antigravity 启动", "检测到 Antigravity 启动时自动唤醒")
        self._chk_follow_cli = self._make_switch()
        card.add_row(self._chk_follow_cli, "跟随 Antigravity CLI 启动", "检测到 Antigravity CLI 启动时自动唤醒")
        self._chk_follow_gem = self._make_switch()
        card.add_row(self._chk_follow_gem, "跟随 Gemini 桌面 App 启动", "检测到 Gemini 启动时自动唤醒")

        sync_btn = QPushButton("启用并同步联动")
        sync_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sync_btn.clicked.connect(self._on_sync_follow_btn)
        stop_btn = QPushButton("停用应用联动")
        stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        stop_btn.clicked.connect(self._on_stop_follow_btn)
        cfg_dir_btn = QPushButton("打开配置目录")
        cfg_dir_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cfg_dir_btn.clicked.connect(self._open_settings_folder)
        card.add_buttons([sync_btn, stop_btn, cfg_dir_btn])

        layout.addStretch(1)
        return scroll

    # ---- 日志与排查 ----

    def _build_logs_page(self) -> QWidget:
        scroll, layout = self._new_page("日志与排查", "运行日志开关、日志位置与配置文件入口。")

        card = _Card(layout, "运行日志")
        self._chk_log = self._make_switch()
        card.add_row(
            self._chk_log,
            "开启运行日志",
            "按当天日期写入 YYYY-MM-DD.log，遇到异常时可开启后复现问题",
        )
        self._log_path_lbl = QLabel(f"当天日志：{os.path.join(AppLogger.log_directory(), 'YYYY-MM-DD.log')}")
        self._log_path_lbl.setObjectName("RowDesc")
        self._log_path_lbl.setWordWrap(True)
        card.add_widget(self._log_path_lbl, top=2)

        open_log_btn = QPushButton("打开日志目录")
        open_log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        open_log_btn.clicked.connect(self._open_log_folder)
        card.add_buttons([open_log_btn])

        layout.addStretch(1)
        return scroll

    # ---- 关于与更新 ----

    def _build_about_page(self) -> QWidget:
        scroll, layout = self._new_page("关于与更新", "版本信息、上游追踪源与更新检查。")

        card = _Card(layout, "版本")
        version_host = QWidget()
        version_host.setObjectName("CardHost")
        version_row = QHBoxLayout(version_host)
        version_row.setContentsMargins(0, 0, 0, 0)
        version_row.setSpacing(10)
        ver_badge = QLabel(AppVersion.current_display())
        ver_badge.setStyleSheet(
            "background-color: #2D2357; color: #D8CCFF; border-radius: 6px; padding: 3px 8px; font-size: 11.5px;"
        )
        version_row.addWidget(ver_badge)
        self._upstream_btn = QPushButton()
        self._upstream_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._upstream_btn.setStyleSheet(
            "text-align: left; background: transparent; border: none; color: #9D95C8; "
            "font-size: 11.5px; text-decoration: underline; padding: 0;"
        )
        self._upstream_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(
                QUrl(UpdateService.get_latest_tracking_url(self._settings.update_releases_url))
            )
        )
        version_row.addWidget(self._upstream_btn, 1)
        card.add_widget(version_host, top=2)

        self._chk_autocheck = self._make_switch()
        card.add_row(self._chk_autocheck, "启动时自动检查更新", "静默检查上游最新 Release")

        chk_upd_btn = QPushButton("检查更新与更新日志")
        chk_upd_btn.setObjectName("PrimaryBtn")
        chk_upd_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        chk_upd_btn.clicked.connect(lambda: self._on_open_update() if self._on_open_update else None)
        self._upd_status_lbl = QLabel("始终追踪上游最新版")
        self._upd_status_lbl.setObjectName("RowDesc")

        upd_host = QWidget()
        upd_host.setObjectName("CardHost")
        upd_row = QHBoxLayout(upd_host)
        upd_row.setContentsMargins(0, 0, 0, 0)
        upd_row.setSpacing(10)
        upd_row.addWidget(chk_upd_btn)
        upd_row.addWidget(self._upd_status_lbl, 1)
        card.add_widget(upd_host, top=10)

        layout.addStretch(1)
        return scroll

    # ---- 小组件 ----

    def _make_switch(self) -> ToggleSwitch:
        switch = ToggleSwitch()
        switch.toggled.connect(self._on_any_changed)
        return switch

    @staticmethod
    def _make_open_button(callback: Callable[[], None]) -> QPushButton:
        button = QPushButton("打开")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFixedWidth(64)
        button.clicked.connect(callback)
        return button

    @staticmethod
    def _wrap_secret_input(edit: QLineEdit) -> QWidget:
        host = QWidget()
        host.setObjectName("ControlHost")
        host.setFixedWidth(320)
        row = QHBoxLayout(host)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(edit, 1)
        toggle_btn = QPushButton("显示")
        toggle_btn.setCheckable(True)
        toggle_btn.setFixedWidth(54)
        toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)

        def _on_toggled(checked: bool) -> None:
            edit.setEchoMode(
                QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
            )
            toggle_btn.setText("隐藏" if checked else "显示")

        toggle_btn.toggled.connect(_on_toggled)
        row.addWidget(toggle_btn)
        return host

    @staticmethod
    def _wrap_slider(slider: QSlider, value_label: QLabel) -> QWidget:
        host = QWidget()
        host.setObjectName("ControlHost")
        row = QHBoxLayout(host)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(slider)
        row.addWidget(value_label)
        return host

    @staticmethod
    def _make_status_badge(text: str) -> QLabel:
        label = QLabel(text)
        label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        label.setStyleSheet(
            "background-color: #252048; color: #C4B5FD; border-radius: 6px; padding: 3px 8px; font-size: 11px;"
        )
        return label

    # ==================== 状态同步 ====================

    def _set_feedback(self, text: str, *, kind: str = "neutral") -> None:
        color_map = {
            "neutral": "#A59EC9",
            "dirty": "#FBBF24",
            "success": "#34D399",
            "error": "#F87171",
        }
        color = color_map.get(kind, "#A59EC9")
        weight = "600" if kind != "neutral" else "normal"
        self._save_feedback_lbl.setStyleSheet(
            f"color: {color}; font-size: 12px; font-weight: {weight}; background: transparent;"
        )
        self._save_feedback_lbl.setText(text)

    def _mark_dirty(self) -> None:
        if self._loading:
            return
        self._dirty = True
        self._discard_btn.setEnabled(True)
        self._set_feedback("● 有未保存的修改，请点击「确认修改」生效", kind="dirty")

    def _current_api_provider(self) -> str:
        return normalize_api_provider(self._api_provider_combo.currentData())

    def _set_api_provider_combo(self, provider: str) -> None:
        norm = normalize_api_provider(provider)
        idx = self._api_provider_combo.findData(norm)
        if idx >= 0:
            self._api_provider_combo.setCurrentIndex(idx)

    def _build_draft_connection_config(self) -> ApiConnectionConfig:
        provider = self._current_api_provider()
        if provider == API_PROVIDER_AGENT_PLATFORM:
            return ApiConnectionConfig(
                provider=provider,
                api_key=self._agent_api_key_edit.text().strip(),
                project=self._agent_project_edit.text().strip(),
                location=self._agent_location_combo.currentText().strip()
                or DEFAULT_AGENT_PLATFORM_LOCATION,
                api_version=normalize_agent_platform_api_version(
                    self._agent_api_version_combo.currentData()
                ),
            )
        return ApiConnectionConfig(
            provider=API_PROVIDER_GEMINI_DEVELOPER,
            api_key=self._api_key_edit.text().strip(),
        )

    def _validate_agent_platform_draft(self) -> Optional[str]:
        return validate_agent_platform_project(
            self._agent_project_edit.text()
        ) or validate_agent_platform_location(self._agent_location_combo.currentText())

    def _update_api_provider_ui(self) -> None:
        provider = self._current_api_provider()
        is_agent = provider == API_PROVIDER_AGENT_PLATFORM
        self._api_key_row.setVisible(not is_agent)
        self._agent_api_key_row.setVisible(is_agent)
        self._agent_project_row.setVisible(is_agent)
        self._agent_location_row.setVisible(is_agent)
        self._agent_api_version_row.setVisible(is_agent)

        cfg = self._build_draft_connection_config()
        if is_agent:
            err = self._validate_agent_platform_draft()
            if err:
                self._api_endpoint_hint_lbl.setStyleSheet(
                    "color: #F87171; font-size: 11px; background: transparent;"
                )
                self._api_endpoint_hint_lbl.setText(f"⚠️ {err}")
            else:
                text = GeminiChatService.describe_connection_endpoint(cfg)
                loc_raw = self._agent_location_combo.currentText().strip().lower()
                if not cfg.project and loc_raw not in ("", "global"):
                    self._api_endpoint_hint_lbl.setStyleSheet(
                        "color: #FBBF24; font-size: 11px; background: transparent;"
                    )
                    text += "；未填 Project ID 时固定走 Express 全局地址，填写 Project ID 后将按所选区域路由"
                else:
                    self._api_endpoint_hint_lbl.setStyleSheet(
                        "color: #A59EC9; font-size: 11px; background: transparent;"
                    )
                if self._api_key_edit.text().strip():
                    text += " · 已同时保存 Gemini API Key"
                self._api_endpoint_hint_lbl.setText(text)
            self._api_refresh_models_btn.setToolTip(
                "尝试使用 Agent Platform API Key 获取可用模型（若当前 Key 仅用于对话，可直接手动输入模型 ID）"
            )
            self._clear_api_config_btn.setToolTip(
                "仅清空当前 Agent Platform API Key、Project ID、区域和 API 版本（保留已保存的 Gemini API Key）"
            )
        else:
            text = GeminiChatService.describe_connection_endpoint(cfg)
            if self._agent_api_key_edit.text().strip():
                text += " · 已同时保存 Agent Platform Key"
            self._api_endpoint_hint_lbl.setStyleSheet(
                "color: #A59EC9; font-size: 11px; background: transparent;"
            )
            self._api_endpoint_hint_lbl.setText(text)
            self._api_refresh_models_btn.setToolTip(
                "使用填写的 Gemini API Key 从 Google 官方接口获取模型列表"
            )
            self._clear_api_config_btn.setToolTip(
                "仅清空当前 Gemini API Key（保留已保存的 Agent Platform API 设置）"
            )

    def _sync_model_combo(self, selected_model: Optional[str] = None) -> None:
        current = normalize_gemini_model(
            selected_model if selected_model is not None else self._draft_gemini_model
        )
        cached = GeminiChatService.get_cached_models_for_config(self._build_draft_connection_config())
        candidates = list(dict.fromkeys([*cached, current]))
        self._model_combo.blockSignals(True)
        try:
            self._model_combo.clear()
            self._model_combo.addItems(candidates)
            self._model_combo.setCurrentText(current)
        finally:
            self._model_combo.blockSignals(False)

    def _agent_key_summary_label(self) -> str:
        if not (self._settings.agent_platform_api_key or "").strip():
            return "未配置"
        if (self._settings.agent_platform_project or "").strip():
            return "已配置 · 项目模式"
        return "已配置 · Express"

    @staticmethod
    def _current_bubble_activity() -> str:
        return CharacterLore.normalize_bubble_activity(
            CharacterLore.get_active_profile().bubble_activity
        )

    def _activity_summary_label(self) -> str:
        return CharacterLore.get_bubble_activity_preset(
            self._current_bubble_activity()
        ).short_label

    def _set_activity_combo(self, activity: str) -> None:
        norm = CharacterLore.normalize_bubble_activity(activity)
        idx = self._activity_combo.findData(norm)
        if idx >= 0:
            self._activity_combo.setCurrentIndex(idx)

    def _sync_menu_controls(self, preserve_drafts: bool) -> None:
        s = self._settings
        provider_val = normalize_api_provider(s.api_provider)
        provider_updated = False
        controls = (
            (
                "style_mode",
                self._style_combo.setCurrentIndex,
                0 if s.style_mode == PetStyleMode.CHIBI else 1,
            ),
            (
                "costume_override",
                self._costume_combo.setCurrentIndex,
                self._costume_combo.findData(normalize_costume_id(s.costume_override)),
            ),
            ("scale", self._scale_slider.setValue, int(round(s.scale * 100))),
            ("show_speech_bubble", self._chk_bubble.setChecked, s.show_speech_bubble),
            ("bubble_activity", self._set_activity_combo, self._current_bubble_activity()),
            ("auto_walk", self._chk_pin.setChecked, not s.auto_walk),
            ("doze_mode", self._chk_doze.setChecked, s.doze_mode),
            ("api_provider", self._set_api_provider_combo, provider_val),
            ("chat_sync_enabled", self._chk_ag_sync.setChecked, s.chat_sync_enabled),
            ("enable_runtime_log", self._chk_log.setChecked, s.enable_runtime_log),
        )
        # 菜单变更已经落盘，刷新对应控件，避免确认其他草稿时把旧值写回去。
        for field, set_value, value in controls:
            if not preserve_drafts or value != self._saved_menu_values.get(field):
                set_value(value)
                self._saved_menu_values[field] = value
                if field == "api_provider":
                    provider_updated = True
        if provider_updated and preserve_drafts:
            self._update_api_provider_ui()
            self._sync_model_combo(self._model_combo.currentText())
        self._scale_val_lbl.setText(f"{self._scale_slider.value() / 100:.2f}x")

    def sync_from_settings(self, force: bool = True, clear_feedback: bool = True) -> None:
        if self._self_updating:
            return
        preserve_drafts = not force and self._dirty
        if force:
            self._cancel_appearance_preview()
        self._loading = True
        try:
            self._sync_menu_controls(preserve_drafts)
            if preserve_drafts:
                self._refresh_summary_values()
                self._filter_summary(self._search_edit.text())
                return

            s = self._settings
            self._opacity_slider.setValue(int(round(s.opacity * 100)))
            self._opacity_val_lbl.setText(f"{int(round(s.opacity * 100))}%")

            self._chk_sound.setChecked(s.sound_enabled)
            self._chk_sysmon.setChecked(s.system_monitor_enabled)
            self._chk_game_detect.setChecked(s.game_detect_enabled)

            self._chk_antigrav.setChecked(s.anti_gravity_mode)
            self._chk_gravity.setChecked(s.gravity_enabled)
            self._chk_particles.setChecked(s.particles_enabled)

            self._set_api_provider_combo(s.api_provider)
            self._api_key_edit.setText(s.gemini_api_key or "")
            self._agent_api_key_edit.setText(s.agent_platform_api_key or "")
            self._agent_project_edit.setText(s.agent_platform_project or "")
            norm_loc = normalize_agent_platform_location(s.agent_platform_location)
            loc_idx = self._agent_location_combo.findText(norm_loc)
            if loc_idx >= 0:
                self._agent_location_combo.setCurrentIndex(loc_idx)
            else:
                self._agent_location_combo.setCurrentText(norm_loc)
            norm_ver = normalize_agent_platform_api_version(s.agent_platform_api_version)
            ver_idx = self._agent_api_version_combo.findData(norm_ver)
            self._agent_api_version_combo.setCurrentIndex(ver_idx if ver_idx >= 0 else 0)
            self._update_api_provider_ui()

            self._draft_gemini_model = normalize_gemini_model(s.gemini_model or DEFAULT_GEMINI_MODEL)
            self._sync_model_combo()
            cur_thinking = normalize_thinking_level(getattr(s, "thinking_level", "auto"))
            t_idx = next(
                (
                    i
                    for i in range(self._thinking_combo.count())
                    if self._thinking_combo.itemData(i) == cur_thinking
                ),
                0,
            )
            self._thinking_combo.setCurrentIndex(t_idx)

            self._chk_autostart.setChecked(self._startup_enabled())
            self._chk_follow_ag.setChecked(s.follow_antigravity)
            self._chk_follow_cli.setChecked(s.follow_antigravity_cli)
            self._chk_follow_gem.setChecked(s.follow_gemini_app)

            self._chk_autocheck.setChecked(s.auto_check_updates)
            self._upstream_btn.setText(
                f"上游追踪源：{UpdateService.normalize_releases_url(s.update_releases_url)}"
            )

            self._refresh_summary_values()
            self._filter_summary(self._search_edit.text())
            self._dirty = False
            self._discard_btn.setEnabled(False)
            if clear_feedback:
                self._set_feedback("✓ 当前配置已生效", kind="neutral")
        finally:
            self._loading = False

    def _on_any_changed(self) -> None:
        if self._loading:
            return
        scale = max(0.6, min(1.8, self._scale_slider.value() / 100.0))
        opacity = max(0.4, min(1.0, self._opacity_slider.value() / 100.0))
        self._scale_val_lbl.setText(f"{scale:.2f}x")
        self._opacity_val_lbl.setText(f"{int(round(opacity * 100))}%")
        self._mark_dirty()

    def _on_appearance_preview(self, _value: int = 0) -> None:
        """拖动缩放/透明度滑杆时实时预览，真正的落盘仍由确认修改完成。"""
        if self._loading or self._on_preview_appearance is None:
            return
        scale = max(0.6, min(1.8, self._scale_slider.value() / 100.0))
        opacity = max(0.4, min(1.0, self._opacity_slider.value() / 100.0))
        self._preview_active = True
        self._on_preview_appearance(scale, opacity)

    def _cancel_appearance_preview(self) -> None:
        """撤销临时预览，让桌宠回到已保存的缩放与透明度。"""
        if not self._preview_active:
            return
        self._preview_active = False
        if self._on_preview_appearance is not None:
            self._on_preview_appearance(None, None)

    def _on_model_text_changed(self, text: str) -> None:
        if self._loading:
            return
        self._draft_gemini_model = text
        self._mark_dirty()

    def _on_api_provider_changed(self) -> None:
        if self._loading:
            return
        self._api_models_hint_lbl.setVisible(False)
        self._on_api_changed()

    def _on_api_changed(self) -> None:
        if self._loading:
            return
        self._update_api_provider_ui()
        self._sync_model_combo(self._model_combo.currentText())
        self._mark_dirty()

    def _commit_ui_to_settings(self) -> None:
        s = self._settings
        # QComboBox 会把 str 枚举数据转成普通 str，需解析回 PetStyleMode 才能正常序列化保存
        s.style_mode = PetStyleMode.parse(self._style_combo.currentData())
        s.costume_override = normalize_costume_id(self._costume_combo.currentData())
        s.scale = max(0.6, min(1.8, self._scale_slider.value() / 100.0))
        s.opacity = max(0.4, min(1.0, self._opacity_slider.value() / 100.0))

        s.show_speech_bubble = self._chk_bubble.isChecked()
        s.sound_enabled = self._chk_sound.isChecked()
        s.system_monitor_enabled = self._chk_sysmon.isChecked()
        s.game_detect_enabled = self._chk_game_detect.isChecked()

        s.auto_walk = not self._chk_pin.isChecked()
        s.doze_mode = self._chk_doze.isChecked()
        s.anti_gravity_mode = self._chk_antigrav.isChecked()
        s.gravity_enabled = self._chk_gravity.isChecked()
        s.particles_enabled = self._chk_particles.isChecked()

        self._draft_gemini_model = self._model_combo.currentText()
        s.api_provider = self._current_api_provider()
        s.gemini_api_key = self._api_key_edit.text().strip()
        s.agent_platform_api_key = self._agent_api_key_edit.text().strip()
        s.agent_platform_project = self._agent_project_edit.text().strip()
        s.agent_platform_location = normalize_agent_platform_location(
            self._agent_location_combo.currentText()
        )
        s.agent_platform_api_version = normalize_agent_platform_api_version(
            self._agent_api_version_combo.currentData()
        )
        s.gemini_model = normalize_gemini_model(self._draft_gemini_model)
        s.thinking_level = normalize_thinking_level(self._thinking_combo.currentData())
        s.chat_sync_enabled = self._chk_ag_sync.isChecked()

        s.follow_antigravity = self._chk_follow_ag.isChecked()
        s.follow_antigravity_cli = self._chk_follow_cli.isChecked()
        s.follow_gemini_app = self._chk_follow_gem.isChecked()

        s.auto_check_updates = self._chk_autocheck.isChecked()
        s.enable_runtime_log = self._chk_log.isChecked()

    def confirm_and_save(self) -> bool:
        """校验并提交界面草稿到运行态与 user_config.json，成功/失败均展示明确状态提示。"""
        validation_err = self._validate_agent_platform_draft()
        if validation_err:
            self._set_feedback(f"❌ {validation_err}", kind="error")
            return False

        snapshot = dict(vars(self._settings))
        follow_changed = (
            self._settings.follow_antigravity != self._chk_follow_ag.isChecked()
            or self._settings.follow_antigravity_cli != self._chk_follow_cli.isChecked()
            or self._settings.follow_gemini_app != self._chk_follow_gem.isChecked()
        )
        sync_before = bool(self._settings.chat_sync_enabled)
        want_autostart = self._chk_autostart.isChecked()
        autostart_before = self._startup_enabled()
        want_activity = CharacterLore.normalize_bubble_activity(self._activity_combo.currentData())
        activity_before = self._current_bubble_activity()

        self._commit_ui_to_settings()
        try:
            self._settings_service.save(self._settings)
            if follow_changed:
                self._follow_service.sync_and_apply(self._settings)
            AppLogger.set_enabled(self._settings.enable_runtime_log)
            if want_activity != activity_before:
                if self._on_bubble_activity_changed is not None:
                    self._on_bubble_activity_changed(want_activity)
                else:
                    profile_svc = CharacterProfileService(self._settings_service.settings_folder)
                    profile = copy.deepcopy(CharacterLore.get_active_profile())
                    profile.bubble_activity = want_activity
                    profile_svc.save(profile)
        except Exception as exc:
            vars(self._settings).update(snapshot)
            self._cancel_appearance_preview()
            self._dirty = True
            self._discard_btn.setEnabled(True)
            AppLogger.error("[Settings] save failed", exc)
            err_msg = str(exc).strip() or type(exc).__name__
            self._set_feedback(f"❌ 保存失败：{err_msg}", kind="error")
            return False

        # 实时同步保存的是用户意图；暂无可同步会话时回调保留启用状态并等待重试。
        if (
            self._on_antigravity_sync_changed is not None
            and bool(self._settings.chat_sync_enabled) != sync_before
        ):
            self._on_antigravity_sync_changed(bool(self._settings.chat_sync_enabled))

        self.sync_from_settings(force=True, clear_feedback=False)

        # 开机自启属于系统级设置，不写入 user_config.json，按需交给主程序处理后再回读实际状态。
        if want_autostart != autostart_before and self._on_auto_start_changed is not None:
            self._on_auto_start_changed(want_autostart)
            self.sync_from_settings(force=True, clear_feedback=False)

        self._set_feedback("✅ 设置保存成功，已生效", kind="success")
        self._emit_applied()
        self._refresh_follow_badges()
        return True

    def _on_discard_clicked(self) -> None:
        self.sync_from_settings(force=True, clear_feedback=False)
        self._set_feedback("已还原未保存的修改", kind="neutral")

    def _emit_applied(self) -> None:
        self._self_updating = True
        try:
            self._on_applied()
        finally:
            self._self_updating = False

    # ==================== 模型获取 ====================

    def _on_refresh_models_clicked(self) -> None:
        if self._models_refresh_worker is not None and self._models_refresh_worker.isRunning():
            return
        cfg = self._build_draft_connection_config()
        if not cfg.api_key:
            self._api_models_hint_lbl.setStyleSheet(
                "color: #FBBF24; font-size: 11px; background: transparent;"
            )
            self._api_models_hint_lbl.setText(
                f"⚠️ 请先填写 {format_api_provider_label(cfg.provider)} Key 后获取官方模型"
            )
            self._api_models_hint_lbl.setVisible(True)
            return

        if cfg.provider == API_PROVIDER_AGENT_PLATFORM:
            err = self._validate_agent_platform_draft()
            if err:
                self._api_models_hint_lbl.setStyleSheet(
                    "color: #F87171; font-size: 11px; background: transparent;"
                )
                self._api_models_hint_lbl.setText(f"⚠️ {err}")
                self._api_models_hint_lbl.setVisible(True)
                return

        self._api_refresh_models_btn.setEnabled(False)
        self._api_refresh_models_btn.setText("获取中...")
        self._api_models_hint_lbl.setStyleSheet("color: #A59EC9; font-size: 11px; background: transparent;")
        self._api_models_hint_lbl.setText(
            f"正在从 {format_api_provider_label(cfg.provider)} 官方接口获取可用对话模型..."
        )
        self._api_models_hint_lbl.setVisible(True)
        cur_model = self._model_combo.currentText().strip()
        extra_models = (cur_model,) if cur_model else ()
        worker = _ModelsRefreshWorker(cfg, extra_models=extra_models, parent=self)
        worker.completed.connect(self._on_models_refreshed)
        self._models_refresh_worker = worker
        worker.start()

    def _on_models_refreshed(self, models: list[str], err_msg: str) -> None:
        worker = self._models_refresh_worker
        if worker is not None:
            worker.finished.connect(worker.deleteLater)
            if worker.isFinished():
                worker.deleteLater()
            self._models_refresh_worker = None
        self._api_refresh_models_btn.setEnabled(True)
        self._api_refresh_models_btn.setText("获取官方模型")
        # 请求期间若更换了渠道/Key/项目参数，不把旧配置的结果显示在新配置中。
        if worker is not None and GeminiChatService.connection_signature(
            worker._config
        ) != GeminiChatService.connection_signature(self._build_draft_connection_config()):
            self._api_models_hint_lbl.setText("API 配置已修改，请重新获取模型")
            return
        if err_msg:
            self._api_models_hint_lbl.setStyleSheet("color: #F87171; font-size: 11px; background: transparent;")
            self._api_models_hint_lbl.setText(f"❌ 获取官方模型失败：{err_msg}")
        elif not models:
            self._api_models_hint_lbl.setStyleSheet("color: #FBBF24; font-size: 11px; background: transparent;")
            self._api_models_hint_lbl.setText("⚠️ 未返回可用对话模型，可保留当前或手动填写模型名")
        else:
            self._sync_model_combo(self._model_combo.currentText())
            self._api_models_hint_lbl.setStyleSheet("color: #34D399; font-size: 11px; background: transparent;")
            self._api_models_hint_lbl.setText(f"✅ 已获取 {len(models)} 个官方可用模型，选择后请点击「确认修改」生效")
        self._api_models_hint_lbl.setVisible(True)

    def _on_import_agent_json_clicked(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "选择 Google Cloud 官方配置 JSON",
            "",
            "JSON 文件 (*.json);;所有文件 (*.*)",
        )
        if file_path:
            self.import_agent_platform_json_file(file_path)

    def import_agent_platform_json_file(self, file_path: str) -> bool:
        """从用户选择的官方 client_secret_*.json 中提取 Project ID（与可选 Location），不保存 OAuth 字段。"""
        path = Path(file_path)
        try:
            if not path.is_file():
                raise ValueError("所选文件不存在或不可读取")
            if path.stat().st_size > 1_048_576:
                raise ValueError("JSON 文件过大（超过 1 MB）")
            raw_text = path.read_text(encoding="utf-8-sig")
            project_id, location = parse_agent_platform_json_config(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            err_msg = str(exc).strip() or type(exc).__name__
            self._set_feedback(f"❌ 从 JSON 导入失败：{err_msg}", kind="error")
            return False

        if self._current_api_provider() != API_PROVIDER_AGENT_PLATFORM:
            self._set_api_provider_combo(API_PROVIDER_AGENT_PLATFORM)
        self._agent_project_edit.setText(project_id)
        if location:
            self._agent_location_combo.setCurrentText(location)

        next_step = (
            "请继续填写 Agent Platform API Key 后点击「确认修改」"
            if not self._agent_api_key_edit.text().strip()
            else "请点击「确认修改」生效"
        )
        self._set_feedback(f"● 已从 JSON 导入 Project ID（{project_id}），{next_step}", kind="dirty")
        return True

    def _on_clear_api_config_clicked(self) -> None:
        provider = self._current_api_provider()
        provider_label = format_api_provider_label(provider)
        if provider == API_PROVIDER_AGENT_PLATFORM:
            detail = (
                "将清除 Agent Platform API Key、Project ID、区域和 API 版本并立即保存；"
                "已保存的 Gemini API Key 保持不变。"
            )
        else:
            detail = (
                "将清除 Gemini API Key 并立即保存；"
                "已保存的 Agent Platform API 设置保持不变。"
            )
        answer = QMessageBox.question(
            self,
            "清空 API KEY 设置",
            f"确定要清空当前选中的「{provider_label}」配置吗？\n\n{detail}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.clear_current_api_config()

    def clear_current_api_config(self) -> bool:
        """仅清空当前选中的 API 渠道凭据与参数并立即落盘，保留另一渠道配置。"""
        provider = self._current_api_provider()
        provider_label = format_api_provider_label(provider)
        snapshot = dict(vars(self._settings))
        draft_cfg = self._build_draft_connection_config()
        saved_cfg = GeminiChatService.build_connection_config(self._settings, provider=provider)
        stale_signatures = {
            GeminiChatService.connection_signature(saved_cfg),
            GeminiChatService.connection_signature(draft_cfg),
        }

        s = self._settings
        # 将当前选中渠道写入配置，使清空后的界面停留在用户当前操作的渠道下。
        s.api_provider = provider
        s.chat_offline_mode = False
        if provider == API_PROVIDER_AGENT_PLATFORM:
            s.agent_platform_api_key = ""
            s.agent_platform_project = ""
            s.agent_platform_location = DEFAULT_AGENT_PLATFORM_LOCATION
            s.agent_platform_api_version = DEFAULT_AGENT_PLATFORM_API_VERSION
        else:
            s.gemini_api_key = ""

        try:
            self._settings_service.save(s)
        except Exception as exc:
            vars(self._settings).update(snapshot)
            AppLogger.error("[Settings] clear api config failed", exc)
            err_msg = str(exc).strip() or type(exc).__name__
            self._set_feedback(f"❌ 清空 {provider_label} 设置失败：{err_msg}", kind="error")
            return False

        # 仅失效当前渠道对应的模型缓存（涵盖已保存与未保存草稿签名），避免影响另一渠道。
        for sig in stale_signatures:
            GeminiChatService._api_models_cache.pop(sig, None)
        self._api_models_hint_lbl.setVisible(False)
        self.sync_from_settings(force=True, clear_feedback=False)
        self._set_feedback(f"✅ 已清空 {provider_label} 设置", kind="success")
        self._emit_applied()
        return True

    # ==================== 应用联动 ====================

    def _on_sync_follow_btn(self) -> None:
        self._settings.follow_antigravity = self._chk_follow_ag.isChecked()
        self._settings.follow_antigravity_cli = self._chk_follow_cli.isChecked()
        self._settings.follow_gemini_app = self._chk_follow_gem.isChecked()
        if not AppFollowService.any_follow_enabled(self._settings):
            self._settings.follow_antigravity = True
            self._settings.follow_antigravity_cli = True
            self._settings.follow_gemini_app = True
            self._loading = True
            self._chk_follow_ag.setChecked(True)
            self._chk_follow_cli.setChecked(True)
            self._chk_follow_gem.setChecked(True)
            self._loading = False
        try:
            self._settings_service.save(self._settings)
            self._follow_service.sync_and_apply(self._settings)
        except Exception as exc:
            self._set_feedback(f"❌ 保存失败：{exc}", kind="error")
            return
        self._set_feedback("✅ 已启用应用联动并保存设置", kind="success")
        self._emit_applied()
        self._refresh_follow_badges()
        QMessageBox.information(
            self,
            "已启用应用联动",
            "已通过原生后台守护与用户启动目录快捷方式启用开机静默待机联动（不新建注册表项，也不生成外部 VBS 文件）。当所选的 Antigravity、Antigravity CLI 或 Gemini 桌面端启动时，Gemini 娘会自动出现。",
        )

    def _on_stop_follow_btn(self) -> None:
        self._loading = True
        self._chk_follow_ag.setChecked(False)
        self._chk_follow_cli.setChecked(False)
        self._chk_follow_gem.setChecked(False)
        self._loading = False
        self._settings.follow_antigravity = False
        self._settings.follow_antigravity_cli = False
        self._settings.follow_gemini_app = False
        try:
            self._settings_service.save(self._settings)
            self._follow_service.disable_follow()
        except Exception as exc:
            self._set_feedback(f"❌ 保存失败：{exc}", kind="error")
            return
        self._set_feedback("✅ 已停用应用联动并保存设置", kind="success")
        self._emit_applied()
        self._refresh_follow_badges()

    def _refresh_follow_badges(self) -> None:
        try:
            ag_on = FollowedAppProbe.sample_antigravity_activity().is_running
            cli_on = FollowedAppProbe.sample_antigravity_cli_activity().is_running
            gem_on = FollowedAppProbe.sample_gemini_activity().is_running
            watch_on = AppFollowService.is_follow_watcher_running()
            run_on = AppFollowService.is_follow_watcher_run_enabled()
        except Exception as exc:
            AppLogger.warn(f"[Settings] refresh follow badges failed: {exc}")
            return

        self._ag_badge.setText(f"Antigravity: {'运行中 ✦' if ag_on else '未运行'}")
        self._cli_badge.setText(f"Antigravity CLI: {'运行中 ✦' if cli_on else '未运行'}")
        self._gem_badge.setText(f"Gemini App: {'运行中 ✦' if gem_on else '未运行'}")
        self._watch_badge.setText(
            f"原生守护: {'运行中' if watch_on else ('开机待机已就绪' if run_on else '未启用')}"
        )

    # ==================== 目录与窗口行为 ====================

    def _handle_open_editor(self) -> None:
        if self._on_open_editor:
            self._on_open_editor()

    def _handle_open_profile(self) -> None:
        if self._on_open_profile:
            self._on_open_profile()

    def _handle_open_update(self) -> None:
        if self._on_open_update:
            self._on_open_update()

    def _open_settings_folder(self) -> None:
        os.makedirs(self._settings_service.settings_folder, exist_ok=True)
        os.startfile(self._settings_service.settings_folder)

    def _open_log_folder(self) -> None:
        os.makedirs(AppLogger.log_directory(), exist_ok=True)
        os.startfile(AppLogger.log_directory())

    def _open_settings_file(self) -> None:
        if not os.path.exists(self._settings_service.settings_path):
            self._settings_service.save(self._settings)
        os.startfile(self._settings_service.settings_path)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt 命名
        # 无边框窗口：拖动顶栏空白处移动窗口
        if watched in (self._header, self._title_lbl):
            etype = event.type()
            if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                return True
            if (
                etype == QEvent.Type.MouseMove
                and self._drag_offset is not None
                and event.buttons() & Qt.MouseButton.LeftButton
            ):
                self.move(event.globalPosition().toPoint() - self._drag_offset)
                return True
            if etype == QEvent.Type.MouseButtonRelease:
                self._drag_offset = None
                return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        super().keyPressEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        if not self._positioned:
            self._positioned = True
            screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
            if screen is not None:
                area = screen.availableGeometry()
                self.move(area.center() - self.rect().center())
        if not self._status_timer.isActive():
            self._status_timer.start()
        self._refresh_follow_badges()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        # 关闭未保存的窗口时撤销预览，并把界面草稿还原成已保存配置
        if self._dirty:
            self.sync_from_settings(force=True)
        self._status_timer.stop()
        if self._models_refresh_worker is not None and self._models_refresh_worker.isRunning():
            self._models_refresh_worker.requestInterruption()
            self._models_refresh_worker.wait(1000)
        super().closeEvent(event)
