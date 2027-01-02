"""气泡与聊天卡片共用的图片区：直接显示本机图片，点击用系统默认程序查看原图。"""

from __future__ import annotations

from functools import lru_cache
import os
from typing import Optional, Sequence

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QImage, QImageReader, QMouseEvent, QPainter, QPainterPath
from PySide6.QtWidgets import QLabel, QSizePolicy, QVBoxLayout, QWidget

_MAX_SIZE = QSize(340, 200)
# 按显示尺寸的两倍解码，兼顾高分屏清晰度与内存占用。
_DECODE_SIZE = _MAX_SIZE * 2
_MAX_FILE_BYTES = 32 * 1024 * 1024
# 扩展名可能与内容不符，以实际格式为准，只放行位图。
_FORMATS = frozenset({b"png", b"jpeg", b"jpg", b"webp", b"gif", b"bmp"})


def _fit(size: QSize, bound: QSize) -> QSize:
    """等比缩小到范围内，不放大小图；极端长图的短边至少保留 1 像素。"""
    if size.width() <= bound.width() and size.height() <= bound.height():
        return size
    return size.scaled(bound, Qt.AspectRatioMode.KeepAspectRatio).expandedTo(QSize(1, 1))


@lru_cache(maxsize=24)
def _decode(path: str, _mtime_ns: int, _size: int) -> QImage:
    reader = QImageReader(path)
    reader.setDecideFormatFromContent(True)
    reader.setAutoTransform(True)
    if bytes(reader.format()).lower() not in _FORMATS:
        return QImage()
    source = reader.size()
    if source.isValid():
        reader.setScaledSize(_fit(source, _DECODE_SIZE))
    return reader.read()


def _load(path: str) -> QImage:
    """读取缩略图；续写和重绘会反复请求同一张图，按修改时间与大小缓存。"""
    try:
        stat = os.stat(path)
    except (OSError, ValueError):
        return QImage()
    if stat.st_size > _MAX_FILE_BYTES:
        return QImage()
    return _decode(path, stat.st_mtime_ns, stat.st_size)


class _ImageThumb(QWidget):
    """随可用宽度等比缩放的单张图片。"""

    def __init__(self, path: str, image: QImage, parent: QWidget) -> None:
        super().__init__(parent)
        self._path = path
        self._image = image
        self._natural = _fit(image.size(), _MAX_SIZE)
        policy = QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(f"图片 {os.path.basename(path)}")
        self.setToolTip(f"{os.path.basename(path)}\n点击查看原图")

    def sizeHint(self) -> QSize:
        return self._natural

    def minimumSizeHint(self) -> QSize:
        width = min(80, self._natural.width())
        return QSize(width, self.heightForWidth(width))

    def heightForWidth(self, width: int) -> int:
        width = max(1, min(width, self._natural.width()))
        return max(1, round(self._natural.height() * width / self._natural.width()))

    def paintEvent(self, _event) -> None:
        scale = min(
            1.0,
            self.width() / self._natural.width(),
            self.height() / self._natural.height(),
        )
        target = QRectF(0, 0, self._natural.width() * scale, self._natural.height() * scale)
        clip = QPainterPath()
        clip.addRoundedRect(target, 6.0, 6.0)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setClipPath(clip)
        painter.drawImage(target, self._image)
        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        # 接收按下事件才能收到松开，同时避免被当成拖动聊天窗口。
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        event.accept()
        if self.rect().contains(event.position().toPoint()):
            try:
                os.startfile(self._path)
            except OSError:
                self.setToolTip("无法打开原图，文件可能已被移动或删除")


class ChatImageStrip(QWidget):
    """纵向排列一条消息里的全部图片；没有图片时自动隐藏。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.paths: tuple[str, ...] = ()
        self.setMouseTracking(True)
        self.setStyleSheet("background: transparent; border: none;")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 2, 0, 2)
        self._layout.setSpacing(6)
        self.hide()

    def set_images(self, paths: Sequence[str]) -> None:
        paths = tuple(paths)
        if paths == self.paths:
            # 文字续写时图片通常不变，不重建控件可避免闪烁。
            return
        self.paths = paths
        while self._layout.count():
            widget = self._layout.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        for path in paths:
            image = _load(path)
            if image.isNull():
                label = QLabel(f"🖼 {os.path.basename(path)}（图片无法显示）", self)
                label.setTextFormat(Qt.TextFormat.PlainText)
                label.setWordWrap(True)
                label.setStyleSheet("color: #A89FD6; font-size: 11px;")
                item: QWidget = label
            else:
                item = _ImageThumb(path, image, self)
            self._layout.addWidget(item)
            # 已经可见的父控件不会立即显示新增子控件，不主动显示会漏算高度。
            item.show()
        self.setVisible(bool(paths))
