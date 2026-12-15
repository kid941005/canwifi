"""测速面板的离屏状态测试：不发真实网络请求，也不启动真实网络线程。"""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication
from core.speedtest import SpeedTestProgress, SpeedTestResult
from gui.speedtest_dialog import SpeedTestDialog, format_latency, format_mbps


class DummyWorker:
    def __init__(self):
        self.cancel_calls = 0
        self.deleted = False
    def cancel(self):
        self.cancel_calls += 1
    def deleteLater(self):
        self.deleted = True


class SpeedTestDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.dialog = SpeedTestDialog()
        self.worker = DummyWorker()
        self.dialog.worker = self.worker

    def tearDown(self):
        self.dialog.worker = None
        self.dialog.close()
        self.dialog.deleteLater()
        self.app.processEvents()

    def test_number_formats_cover_small_and_large_throughput(self):
        self.assertEqual(format_latency(23.6), "24")
        self.assertEqual(format_mbps(45.678), "45.68")
        self.assertEqual(format_mbps(98.765), "98.77")
        self.assertEqual(format_mbps(123.45), "123.5")
        self.assertEqual(format_mbps(1234.5), "1,234")

    def test_progress_and_completion_show_all_three_metrics(self):
        d = self.dialog
        d._reset_display()
        d._on_progress(SpeedTestProgress("latency", 8, "正在测量响应延迟…", latency_ms=20.4))
        self.assertEqual(d.latency_value.text(), "20")
        self.assertEqual(d.download_value.text(), "—")
        d._on_progress(SpeedTestProgress("download", 35, "正在测试下载速度…", latency_ms=20.4, download_mbps=98.765))
        self.assertEqual((d.progress_bar.value(), d.phase_label.text()), (35, "正在测试下载速度…"))
        self.assertEqual((d.download_value.text(), d.upload_value.text()), ("98.77", "—"))
        result = SpeedTestResult(20.4, 123.45, 45.678)
        d._on_completed(result)
        self.assertEqual(d.progress_bar.value(), 100)
        self.assertEqual(d.phase_label.text(), "测速完成")
        self.assertEqual((d.latency_value.text(), d.download_value.text(), d.upload_value.text()), ("20", "123.5", "45.68"))
        self.assertEqual(d.test_button.text(), "重新测速")
        self.assertTrue(d.test_button.isEnabled())
        self.assertEqual(d._last_result, result)
        d._on_worker_finished()
        self.assertIsNone(d.worker)
        self.assertTrue(self.worker.deleted)

    def test_new_run_clears_old_result_and_failure_is_actionable(self):
        d = self.dialog
        d._on_completed(SpeedTestResult(10.0, 20.0, 30.0))
        d._reset_display()
        self.assertEqual(d._last_result, None)
        self.assertEqual((d.latency_value.text(), d.download_value.text(), d.upload_value.text()), ("—", "—", "—"))
        self.assertEqual(d.test_button.text(), "停止测速")
        d._on_failed("测速失败：测速服务器返回 HTTP 503，请稍后重试。")
        self.assertEqual(d.phase_label.text(), "测速失败")
        self.assertEqual(d.error_label.text(), "测速失败：测速服务器返回 HTTP 503，请稍后重试。")
        self.assertFalse(d.error_label.isHidden())
        self.assertEqual((d.progress_bar.value(), d.test_button.text()), (0, "重新测速"))
        self.assertTrue(d.test_button.isEnabled())
        self.assertIsNone(d._last_result)
        self.assertEqual((d.latency_value.text(), d.download_value.text(), d.upload_value.text()), ("—", "—", "—"))

    def test_cancel_discards_partial_metrics_and_can_restart(self):
        d = self.dialog
        d._reset_display()
        d._on_progress(SpeedTestProgress("upload", 75, "正在测试上传速度…", latency_ms=20.0, download_mbps=99.9, upload_mbps=10.1))
        d._request_cancel()
        self.assertEqual(self.worker.cancel_calls, 1)
        self.assertEqual(d.test_button.text(), "正在停止…")
        self.assertFalse(d.test_button.isEnabled())
        d._on_cancelled()
        self.assertEqual(d.phase_label.text(), "测速已停止，未生成结果。")
        self.assertEqual(d.test_button.text(), "开始测速")
        self.assertTrue(d.test_button.isEnabled())
        self.assertEqual((d.latency_value.text(), d.download_value.text(), d.upload_value.text()), ("—", "—", "—"))
        self.assertEqual(d.progress_bar.value(), 0)
        self.assertIsNone(d._last_result)
        self.assertTrue(d.error_label.isHidden())

    def test_close_during_test_cancels_then_resets_before_reopening(self):
        d = self.dialog
        d.show()
        d._reset_display()
        d._on_progress(SpeedTestProgress("download", 35, "正在测试下载速度…", latency_ms=23.0, download_mbps=50.0))
        d.close()
        self.app.processEvents()
        self.assertTrue(d.isVisible())
        self.assertTrue(d._close_when_finished)
        self.assertTrue(d.is_testing)
        self.assertEqual(self.worker.cancel_calls, 1)
        self.assertFalse(d.test_button.isEnabled())
        d._on_worker_finished()
        self.app.processEvents()
        self.assertFalse(d.isVisible())
        self.assertIsNone(d.worker)
        self.assertFalse(d._close_when_finished)
        self.assertIsNone(d._last_result)
        self.assertEqual(d.phase_label.text(), "测速已停止，未生成结果。")
        self.assertEqual((d.latency_value.text(), d.download_value.text(), d.upload_value.text()), ("—", "—", "—"))
        self.assertEqual((d.progress_bar.value(), d.test_button.text()), (0, "开始测速"))
        self.assertTrue(d.test_button.isEnabled())
        d.show()
        self.app.processEvents()
        self.assertTrue(d.test_button.isEnabled())
        self.assertTrue(d.error_label.isHidden())


if __name__ == "__main__":
    unittest.main()
