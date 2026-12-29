"""网络测速对话框：后台 QThread 测速，主线程仅更新界面。"""

import threading

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QDialog, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QProgressBar, QFrame
)

from core.speedtest import SpeedTestCancelled, SpeedTestError, run_speed_test
from gui.styles import MAIN_STYLE
from gui.widgets import SignalArtwork


class SpeedTestWorker(QThread):
    """在后台运行测速；取消通过线程安全事件传递给核心。"""

    progress = pyqtSignal(object)
    completed = pyqtSignal(object)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cancel_event = threading.Event()

    def cancel(self):
        self._cancel_event.set()

    def run(self):
        try:
            result = run_speed_test(
                on_progress=self.progress.emit, cancel_event=self._cancel_event
            )
        except SpeedTestCancelled:
            self.cancelled.emit()
        except SpeedTestError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            detail = str(exc) or exc.__class__.__name__
            self.failed.emit(f"测速失败：发生未预期的错误（{detail}）。请稍后重试。")
        else:
            self.completed.emit(result)


def format_latency(value):
    return f"{value:.0f}"


def format_mbps(value):
    if value >= 1000:
        return f"{value:,.0f}"
    if value >= 100:
        return f"{value:.1f}"
    return f"{value:.2f}"


class SpeedTestDialog(QDialog):
    """测速面板。每次开始都会重新测量；失败后可直接重试。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("网络测速")
        self.setModal(False)
        self.setFixedWidth(500)
        self.setFont(QFont("Microsoft YaHei UI", 10))
        self.setStyleSheet(MAIN_STYLE)
        self.worker = None
        self._close_when_finished = False
        self._terminal_received = False
        self._last_result = None
        self._build_ui()
        self.adjustSize()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)

        # 与主窗口一致的深蓝主视觉；右侧信号弧随测速状态变色。
        header = QFrame()
        header.setObjectName("speedHero")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(20, 13, 12, 11)
        header_layout.setSpacing(8)
        header_text_layout = QVBoxLayout()
        header_text_layout.setContentsMargins(0, 0, 0, 0)
        header_text_layout.setSpacing(4)
        title = QLabel("网络测速")
        title.setObjectName("speedTitle")
        subtitle = QLabel("测试这台电脑当前的互联网连接，不会关闭或重启热点。")
        subtitle.setObjectName("speedSubtitle")
        subtitle.setWordWrap(True)
        header_text_layout.addWidget(title)
        header_text_layout.addWidget(subtitle)
        header_text_layout.addStretch(1)
        self.signal_artwork = SignalArtwork(tone="idle")
        header_layout.addLayout(header_text_layout, 1)
        header_layout.addWidget(self.signal_artwork, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(header)

        metrics = QHBoxLayout()
        metrics.setContentsMargins(0, 0, 0, 0)
        metrics.setSpacing(10)
        latency_card, self.latency_value = self._create_metric(
            "延迟（毫秒）", "HTTPS 小请求的往返耗时，中位数；不等同于 ICMP ping。", "latency"
        )
        download_card, self.download_value = self._create_metric(
            "下载（Mbps）", "多连接从测速服务器接收数据的吞吐量。", "download"
        )
        upload_card, self.upload_value = self._create_metric(
            "上传（Mbps）", "多连接发送数据且服务器已确认接收的吞吐量。", "upload"
        )
        metrics.addWidget(latency_card)
        metrics.addWidget(download_card)
        metrics.addWidget(upload_card)
        layout.addLayout(metrics)

        progress_area = QWidget()
        progress_layout = QVBoxLayout(progress_area)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(7)
        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("speedProgress")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(8)
        progress_layout.addWidget(self.progress_bar)
        self.phase_label = QLabel("准备就绪：点击“开始测速”。")
        self.phase_label.setObjectName("phaseLabel")
        self.phase_label.setWordWrap(True)
        progress_layout.addWidget(self.phase_label)
        layout.addWidget(progress_area)

        self.error_label = QLabel()
        self.error_label.setObjectName("speedError")
        self.error_label.setWordWrap(True)
        self.error_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.error_label.hide()
        layout.addWidget(self.error_label)

        tip_frame = QFrame()
        tip_frame.setObjectName("speedTip")
        tip_layout = QVBoxLayout(tip_frame)
        tip_layout.setContentsMargins(11, 9, 11, 9)
        tip_layout.setSpacing(0)
        note = QLabel(
            "测速服务：Cloudflare（延迟/上传）+ SJTUG 镜像（下载）· 通常约 10–20 秒\n"
            "最多消耗约 200 MB 流量（网速越快消耗越多）。\n"
            "结果仅反映本机当前互联网速度的大致水平，不代表运营商签约带宽，\n"
            "也不等于手机经热点上网的速度。"
        )
        note.setObjectName("speedNote")
        note.setWordWrap(True)
        tip_layout.addWidget(note)
        layout.addWidget(tip_frame)

        self.test_button = QPushButton("开始测速")
        self.test_button.setObjectName("speedPrimaryButton")
        self.test_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.test_button.setFixedHeight(46)
        self.test_button.clicked.connect(self._toggle_test)
        layout.addWidget(self.test_button)

    def _create_metric(self, name, tooltip, metric_key):
        card = QFrame()
        card.setObjectName("metricCard")
        card.setToolTip(tooltip)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(13, 11, 13, 12)
        card_layout.setSpacing(1)
        heading = QHBoxLayout()
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(6)
        dot = QFrame()
        dot.setObjectName("metricDot")
        dot.setProperty("metric", metric_key)
        dot.setFixedSize(8, 8)
        label = QLabel(name)
        label.setObjectName("metricName")
        heading.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
        heading.addWidget(label)
        heading.addStretch(1)
        card_layout.addLayout(heading)
        value = QLabel("—")
        value.setObjectName("metricValue")
        value.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        card_layout.addWidget(value)
        return card, value

    def _set_button_variant(self, variant):
        if self.test_button.property("variant") == variant:
            return
        self.test_button.setProperty("variant", variant)
        style = self.test_button.style()
        if style is not None:
            style.unpolish(self.test_button)
            style.polish(self.test_button)
        self.test_button.update()

    @property
    def is_testing(self):
        return self.worker is not None

    def _set_metrics(self, latency="—", download="—", upload="—"):
        self.latency_value.setText(latency)
        self.download_value.setText(download)
        self.upload_value.setText(upload)

    def _hide_error(self):
        self.error_label.clear()
        self.error_label.hide()

    def _reset_display(self):
        self._hide_error()
        self._last_result = None
        self._set_metrics()
        self.progress_bar.setValue(0)
        self.phase_label.setText("正在准备测速…")
        self._close_when_finished = False
        self._terminal_received = False
        self.test_button.setEnabled(True)
        self.test_button.setText("停止测速")
        self._set_button_variant("stop")
        self.signal_artwork.set_tone("busy")

    def _toggle_test(self):
        if self.worker is None:
            self._start_test()
            return
        if self._terminal_received:
            # 测速线程已发出结果/失败/取消信号，只等 finished 到达；此时按钮已恢复，
            # 极短窗口内的点击不能反过来触发取消并把按钮留在“正在停止…”。
            return
        self._request_cancel()

    def _start_test(self):
        if self.worker is not None:
            return
        self._reset_display()
        worker = SpeedTestWorker(self)
        worker.progress.connect(self._on_progress)
        worker.completed.connect(self._on_completed)
        worker.failed.connect(self._on_failed)
        worker.cancelled.connect(self._on_cancelled)
        worker.finished.connect(self._on_worker_finished)
        self.worker = worker
        worker.start()

    def _request_cancel(self):
        if self.worker is None:
            return
        self.worker.cancel()
        self.test_button.setEnabled(False)
        self.test_button.setText("正在停止…")
        self.phase_label.setText("正在停止测速，等待当前网络请求结束…")

    def _on_progress(self, progress):
        if self.worker is None or self._close_when_finished:
            return
        self.progress_bar.setValue(max(0, min(100, int(progress.percent))))
        self.phase_label.setText(progress.text)
        if progress.latency_ms is not None:
            self.latency_value.setText(format_latency(progress.latency_ms))
        if progress.download_mbps is not None:
            self.download_value.setText(format_mbps(progress.download_mbps))
        if progress.upload_mbps is not None:
            self.upload_value.setText(format_mbps(progress.upload_mbps))

    def _on_completed(self, result):
        if self.worker is None or self._close_when_finished:
            return
        self._terminal_received = True
        self._last_result = result
        self.progress_bar.setValue(100)
        self._set_metrics(
            format_latency(result.latency_ms),
            format_mbps(result.download_mbps),
            format_mbps(result.upload_mbps),
        )
        self._hide_error()
        self.phase_label.setText("测速完成")
        self.test_button.setEnabled(True)
        self.test_button.setText("重新测速")
        self._set_button_variant("primary")
        self.signal_artwork.set_tone("running")

    def _on_failed(self, message):
        if self.worker is None or self._close_when_finished:
            return
        self._terminal_received = True
        self._last_result = None
        self._set_metrics()
        self.progress_bar.setValue(0)
        self.phase_label.setText("测速失败")
        self.error_label.setText(message)
        self.error_label.show()
        self.test_button.setEnabled(True)
        self.test_button.setText("重新测速")
        self._set_button_variant("primary")
        self.signal_artwork.set_tone("error")

    def _on_cancelled(self):
        if self.worker is None or self._close_when_finished:
            return
        self._terminal_received = True
        self._last_result = None
        self._set_metrics()
        self.progress_bar.setValue(0)
        self._hide_error()
        self.phase_label.setText("测速已停止，未生成结果。")
        self.test_button.setEnabled(True)
        self.test_button.setText("开始测速")
        self._set_button_variant("primary")
        self.signal_artwork.set_tone("idle")

    def _on_worker_finished(self):
        worker = self.worker
        if worker is None:
            return
        self.worker = None
        self._terminal_received = False
        worker.deleteLater()
        if self._close_when_finished:
            self._close_when_finished = False
            # 运行中关闭面板后丢弃未完成结果，并把控件恢复为空闲状态；否则再次打开时
            # 会看到已禁用、仍写着“正在停止…”的旧按钮，无法重新开始。
            self._last_result = None
            self._hide_error()
            self._set_metrics()
            self.progress_bar.setValue(0)
            self.phase_label.setText("测速已停止，未生成结果。")
            self.test_button.setEnabled(True)
            self.test_button.setText("开始测速")
            self._set_button_variant("primary")
            self.signal_artwork.set_tone("idle")
            super().reject()

    def reject(self):
        if self.worker is not None:
            self._close_when_finished = True
            self._request_cancel()
            return
        super().reject()

    def closeEvent(self, event):
        if self.worker is not None:
            event.ignore()
            self._close_when_finished = True
            self._request_cancel()
            return
        super().closeEvent(event)
