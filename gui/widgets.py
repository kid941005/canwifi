"""轻量自绘装饰：不依赖 SVG 插件或额外图片。"""

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPainter, QPen, QRadialGradient
from PyQt6.QtWidgets import QWidget


class SignalArtwork(QWidget):
    """深色状态卡右侧的无线信号插画，颜色随状态变化。"""

    _COLORS = {
        "idle": "#FB923C",
        "running": "#4ADE80",
        "busy": "#FBBF24",
        "warning": "#FBBF24",
        "error": "#F87171",
    }

    def __init__(self, parent=None, tone="idle"):
        super().__init__(parent)
        self._tone = tone if tone in self._COLORS else "idle"
        self.setFixedSize(108, 88)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAccessibleName("")

    def set_tone(self, tone):
        tone = tone if tone in self._COLORS else "idle"
        if tone != self._tone:
            self._tone = tone
            self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = 54.0, 80.0
        color = QColor(self._COLORS[self._tone])

        # 柔和的信号光晕，让右侧插画自然融入深色渐变。
        glow = QRadialGradient(QPointF(cx, cy - 8.0), 58.0)
        center = QColor(color)
        center.setAlpha(76)
        edge = QColor(color)
        edge.setAlpha(0)
        glow.setColorAt(0.0, center)
        glow.setColorAt(1.0, edge)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(QRectF(cx - 58.0, cy - 66.0, 116.0, 116.0))

        # 三道向上的圆弧与底部光点组成 WiFi 信号。
        for radius, alpha, width in ((20.0, 235, 5.6), (36.0, 160, 5.6), (52.0, 95, 5.6)):
            ring = QColor(color)
            ring.setAlpha(alpha)
            pen = QPen(ring)
            pen.setWidthF(width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawArc(QRectF(cx - radius, cy - radius, radius * 2, radius * 2), 38 * 16, 104 * 16)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QPointF(cx, cy), 5.8, 5.8)
        painter.end()
