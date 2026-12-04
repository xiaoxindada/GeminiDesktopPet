"""打游戏时的半透明置顶攻略浮窗：支持一键截屏预览、打字快搜与直连反重力回答。"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QKeyEvent, QMouseEvent, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from services.game_guide_service import (
    CaptureContext,
    GameGuideWorker,
    capture_primary_screen,
    get_active_character_name,
    get_foreground_window_title,
)

_GUIDE_WINDOW_QSS = """
QFrame#GuideCard {
    background-color: rgba(22, 19, 38, 238);
    border: 1.5px solid rgba(155, 130, 255, 190);
    border-radius: 14px;
}
QLabel#TitleLabel {
    color: #F4EEFF;
    font-size: 14px;
    font-weight: 600;
}
QLabel#ContextBadge {
    color: #C7B8FF;
    font-size: 11.5px;
    background-color: rgba(139, 108, 255, 42);
    border: 1px solid rgba(155, 130, 255, 90);
    border-radius: 6px;
    padding: 2px 8px;
}
QLabel#StatusLabel {
    color: #B9AEE0;
    font-size: 12px;
}
QLineEdit#QuestionInput {
    background-color: rgba(36, 31, 62, 230);
    color: #FFFFFF;
    border: 1px solid rgba(155, 130, 255, 130);
    border-radius: 8px;
    padding: 7px 10px;
    font-size: 13px;
}
QLineEdit#QuestionInput:focus {
    border: 1.5px solid #B69CFF;
}
QPushButton {
    background-color: rgba(139, 108, 255, 195);
    color: #FFFFFF;
    border: none;
    border-radius: 8px;
    padding: 6px 12px;
    font-size: 12.5px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: rgba(158, 131, 255, 230);
}
QPushButton:disabled {
    background-color: rgba(95, 86, 135, 120);
    color: rgba(255, 255, 255, 120);
}
QPushButton#SubtleBtn {
    background-color: rgba(255, 255, 255, 22);
    color: #E5DCFF;
    font-weight: 500;
    padding: 4px 9px;
}
QPushButton#SubtleBtn:hover {
    background-color: rgba(255, 255, 255, 42);
}
QTextBrowser#AnswerView {
    background-color: rgba(14, 12, 26, 185);
    color: #F4F1FF;
    border: 1px solid rgba(155, 130, 255, 70);
    border-radius: 10px;
    padding: 8px 10px;
    font-size: 13px;
}
"""


class GameGuideWindow(QWidget):
    """半透明置顶的游戏攻略助手浮窗（Esc 一键隐藏，不打断游戏）。"""

    query_started = Signal()
    query_finished = Signal(bool)
    cleanup_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._char_name = get_active_character_name()
        self.setObjectName("GameGuideWindow")
        self.setWindowTitle(f"{self._char_name} · 游戏攻略助手")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMinimumWidth(460)
        self.resize(520, 440)

        self._drag_offset: Optional[QPoint] = None
        self._window_title = ""
        self._image_path: Optional[Path] = None
        self._worker: Optional[GameGuideWorker] = None
        self._last_answer = ""

        self._build_ui()
        self.setStyleSheet(_GUIDE_WINDOW_QSS)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)

        card = QFrame(self)
        card.setObjectName("GuideCard")
        outer.addWidget(card)

        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        # 顶栏：标题 + 游戏窗口标识 + 快捷操作
        header = QHBoxLayout()
        header.setSpacing(8)
        self._title_label = QLabel(f"🎮 {self._char_name} · 游戏攻略助手", card)
        self._title_label.setObjectName("TitleLabel")
        header.addWidget(self._title_label)

        self._context_badge = QLabel("", card)
        self._context_badge.setObjectName("ContextBadge")
        self._context_badge.hide()
        header.addWidget(self._context_badge)
        header.addStretch(1)

        self._btn_recapture = QPushButton("📸 截屏", card)
        self._btn_recapture.setObjectName("SubtleBtn")
        self._btn_recapture.setToolTip("重新截取当前画面 (Alt+Q)")
        self._btn_recapture.clicked.connect(self._on_recapture_clicked)
        header.addWidget(self._btn_recapture)

        self._btn_cleanup = QPushButton("🧹 清理", card)
        self._btn_cleanup.setObjectName("SubtleBtn")
        self._btn_cleanup.setToolTip("清理闲置内存并释放 Ollama/ComfyUI 显存")
        self._btn_cleanup.clicked.connect(self.cleanup_requested.emit)
        header.addWidget(self._btn_cleanup)

        self._btn_copy = QPushButton("📋 复制", card)
        self._btn_copy.setObjectName("SubtleBtn")
        self._btn_copy.clicked.connect(self._on_copy_clicked)
        header.addWidget(self._btn_copy)

        btn_close = QPushButton("✕", card)
        btn_close.setObjectName("SubtleBtn")
        btn_close.setToolTip("隐藏 (Esc)")
        btn_close.clicked.connect(self.hide)
        header.addWidget(btn_close)
        layout.addLayout(header)

        # 截图预览条
        self._preview_row = QFrame(card)
        preview_layout = QHBoxLayout(self._preview_row)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.setSpacing(8)

        self._thumb_label = QLabel(self._preview_row)
        self._thumb_label.setFixedSize(128, 72)
        self._thumb_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._thumb_label.setStyleSheet(
            "border: 1px solid rgba(155,130,255,110); border-radius: 6px; background: #0E0C1A;"
        )
        preview_layout.addWidget(self._thumb_label)

        self._preview_info = QLabel("已附带当前游戏截图，直接问问题或回车即可看图查攻略~", self._preview_row)
        self._preview_info.setWordWrap(True)
        self._preview_info.setStyleSheet("color: #D7CCFF; font-size: 12px;")
        preview_layout.addWidget(self._preview_info, 1)

        btn_clear_img = QPushButton("移除截图", self._preview_row)
        btn_clear_img.setObjectName("SubtleBtn")
        btn_clear_img.clicked.connect(self.clear_screenshot)
        preview_layout.addWidget(btn_clear_img)
        self._preview_row.hide()
        layout.addWidget(self._preview_row)

        # 输入框 + 发送按钮
        input_row = QHBoxLayout()
        input_row.setSpacing(8)
        self._input = QLineEdit(card)
        self._input.setObjectName("QuestionInput")
        self._input.setPlaceholderText("输入问题（如：这关怎么过 / 配队推荐），回车直连反重力搜攻略...")
        self._input.returnPressed.connect(self._on_submit)
        input_row.addWidget(self._input, 1)

        self._btn_send = QPushButton("搜攻略", card)
        self._btn_send.clicked.connect(self._on_submit)
        input_row.addWidget(self._btn_send)
        layout.addLayout(input_row)

        # 状态提示
        self._status = QLabel("快捷键：Alt+Q 截屏问攻略  |  Alt+W 打字快搜  |  Esc 隐藏", card)
        self._status.setObjectName("StatusLabel")
        layout.addWidget(self._status)

        # 攻略结果展示区
        self._answer_view = QTextBrowser(card)
        self._answer_view.setObjectName("AnswerView")
        self._answer_view.setOpenExternalLinks(True)
        self._answer_view.setMarkdown(
            "喵~ 按 **`Alt+Q`** 可以边打游戏边一键截屏问攻略，按 **`Alt+W`** 可以直接打字快搜，看完按 **`Esc`** 一秒收起不挡视野！"
        )
        layout.addWidget(self._answer_view, 1)

    def open_with_context(self, ctx: CaptureContext) -> None:
        """携带采集到的窗口标题与截图弹出并聚焦输入框。"""
        self._char_name = get_active_character_name()
        self.setWindowTitle(f"{self._char_name} · 游戏攻略助手")
        self._title_label.setText(f"🎮 {self._char_name} · 游戏攻略助手")
        self._window_title = ctx.window_title
        if self._window_title:
            short = (
                self._window_title[:18] + "…"
                if len(self._window_title) > 19
                else self._window_title
            )
            self._context_badge.setText(f"窗口：{short}")
            self._context_badge.show()
        else:
            self._context_badge.hide()

        if ctx.image_path is not None:
            self.set_screenshot(ctx.image_path)
        else:
            self.clear_screenshot()

        self._position_near_right_edge()
        self.show()
        self.raise_()
        self.activateWindow()
        self._input.setFocus()
        self._input.selectAll()

    def _position_near_right_edge(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = geo.right() - self.width() - 28
        y = geo.top() + max(40, (geo.height() - self.height()) // 3)
        self.move(x, y)

    def set_screenshot(self, path: Path) -> None:
        self._image_path = path
        pix = QPixmap(str(path))
        if not pix.isNull():
            self._thumb_label.setPixmap(
                pix.scaled(
                    self._thumb_label.size(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        self._preview_row.show()

    def clear_screenshot(self) -> None:
        self._image_path = None
        self._thumb_label.clear()
        self._preview_row.hide()

    def _on_recapture_clicked(self) -> None:
        """短暂隐藏浮窗后重新截屏，避免把浮窗自己截进去。"""
        self.hide()
        QTimer.singleShot(180, self._do_delayed_recapture)

    def _do_delayed_recapture(self) -> None:
        title = get_foreground_window_title()
        img = capture_primary_screen()
        self.open_with_context(CaptureContext(window_title=title, image_path=img))

    def show_status_message(self, text: str) -> None:
        self._status.setText(text)

    def _on_copy_clicked(self) -> None:
        if not self._last_answer:
            return
        QApplication.clipboard().setText(self._last_answer)
        self._status.setText("✅ 已复制攻略内容到剪贴板喵~")

    def _on_submit(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        question = self._input.text().strip()
        if not question and self._image_path is None:
            self._status.setText("先输入问题，或者点右上角「📸 截屏」让本喵看画面呀~")
            return

        self._btn_send.setEnabled(False)
        self._btn_recapture.setEnabled(False)
        self._status.setText(f"🐱 {self._char_name} 正在连反重力看图并联网查攻略，请稍等几秒...")
        self._answer_view.setMarkdown("*正在思考并检索最新攻略中...*")
        self.query_started.emit()

        self._worker = GameGuideWorker(
            question=question,
            window_title=self._window_title,
            image_path=self._image_path,
            parent=self,
        )
        self._worker.finished_ok.connect(self._on_worker_ok)
        self._worker.finished_err.connect(self._on_worker_err)
        self._worker.finished.connect(self._on_worker_cleanup)
        self._worker.start()

    def _on_worker_ok(self, text: str) -> None:
        self._last_answer = text
        self._answer_view.setMarkdown(text)
        self._status.setText("✨ 攻略查好啦！看完按 Esc 收起窗口继续打游戏~")
        self.query_finished.emit(True)

    def _on_worker_err(self, err: str) -> None:
        self._answer_view.setPlainText(f"查询失败：\n{err}")
        self._status.setText("⚠️ 查询出错了，可以重试一下喵")
        self.query_finished.emit(False)

    def _on_worker_cleanup(self) -> None:
        self._btn_send.setEnabled(True)
        self._btn_recapture.setEnabled(True)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
        super().closeEvent(event)
