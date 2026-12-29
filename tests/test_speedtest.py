"""测速核心离线测试：使用假的测速连接，不消耗真实流量。"""

import threading
import time
import unittest
from unittest.mock import patch

from core import speedtest
from core.speedtest import (
    SpeedTestCancelled, SpeedTestError, SpeedTestProgress, SpeedTestResult,
    run_speed_test,
)


_AUTO = object()


class FakeResponse:
    def __init__(self, status=200, body=b"", content_length=_AUTO):
        self.status = status
        self._body = body
        self._content_length = len(body) if content_length is _AUTO else content_length

    def getheader(self, name, default=None):
        if name.lower() == "content-length":
            return None if self._content_length is None else str(self._content_length)
        return default

    def read(self, amount=None):
        if not self._body:
            return b""
        if amount is None or amount >= len(self._body):
            data, self._body = self._body, b""
            return data
        data, self._body = self._body[:amount], self._body[amount:]
        return data


class FakeCloudflare:
    """模拟延迟、下载与上传端点，并可只让指定线程失败。"""

    def __init__(self, latency_status=200, download_status=206,
                 upload_status=200, fail_download_slots=(),
                 fail_upload_slots=(), download_body_bytes=131072,
                 download_content_length=_AUTO):
        self.latency_status = latency_status
        self.download_status = download_status
        self.upload_status = upload_status
        self.fail_download_slots = set(fail_download_slots)
        self.fail_upload_slots = set(fail_upload_slots)
        self.download_body = b"d" * download_body_bytes
        self.download_content_length = download_content_length
        self.connections = []
        self.requests = []
        self.hosts = []
        self.successful_uploads = 0
        self.successful_download_responses = 0

    def connect(self, *args, **kwargs):
        if args:
            self.hosts.append(args[0])
        connection = FakeConnection(self)
        self.connections.append(connection)
        return connection


class FakeConnection:
    def __init__(self, network):
        self.network = network
        self.closed = False
        self.method = None
        self.path = None
        self.headers = None

    def request(self, method, path, body=None, headers=None):
        self.method = method
        self.path = path
        self.headers = dict(headers or {})
        self.network.requests.append((method, path, self.headers))
        if method == "POST":
            assert len(body) == speedtest.UPLOAD_BLOCK_SIZE

    @staticmethod
    def _slot():
        name = threading.current_thread().name
        try:
            return int(name.rsplit("-", 1)[-1])
        except (ValueError, IndexError):
            return -1

    def getresponse(self):
        network = self.network
        if self.path == speedtest.LATENCY_PATH:
            ok = 200 <= network.latency_status < 300
            return FakeResponse(network.latency_status, b"x" if ok else b"")
        if self.path == speedtest.DOWNLOAD_PATH:
            slot = self._slot()
            if slot in network.fail_download_slots:
                raise ConnectionResetError("simulated download failure")
            if 200 <= network.download_status < 300:
                network.successful_download_responses += 1
                return FakeResponse(
                    network.download_status, network.download_body,
                    content_length=network.download_content_length,
                )
            return FakeResponse(network.download_status)
        if self.path == speedtest.UPLOAD_PATH:
            slot = self._slot()
            if slot in network.fail_upload_slots:
                raise ConnectionResetError("simulated upload failure")
            if 200 <= network.upload_status < 300:
                network.successful_uploads += 1
            return FakeResponse(network.upload_status)
        raise AssertionError(f"unexpected path: {self.path}")

    def close(self):
        self.closed = True


class FakeClock:
    def __init__(self):
        self.values = iter(())

    def __call__(self):
        return next(self.values)


class SharedRateDownloadNetwork:
    """A fake link whose aggregate download rate is hard-capped in bytes/second."""

    def __init__(self, bytes_per_second=1_000_000, body_size=131072, chunk_size=16384):
        self.bytes_per_second = bytes_per_second
        self.body_size = body_size
        self.chunk_size = chunk_size
        self._lock = threading.Lock()
        self._next_slot = time.perf_counter()
        self.connect_times = []
        self.first_byte_at = None
        self.connections = []

    def connect(self, *args, **kwargs):
        connection = SharedRateConnection(self)
        with self._lock:
            self.connect_times.append(time.perf_counter())
            self.connections.append(connection)
        return connection

    def acquire(self, byte_count):
        with self._lock:
            now = time.perf_counter()
            start = max(now, self._next_slot)
            self._next_slot = start + byte_count / self.bytes_per_second
            finish = self._next_slot
        if finish > now:
            time.sleep(finish - now)

    def note_byte(self):
        with self._lock:
            if self.first_byte_at is None:
                self.first_byte_at = time.perf_counter()


class SharedRateConnection:
    def __init__(self, network):
        self.network = network
        self.closed = False

    def request(self, method, path, headers=None):
        assert method == "GET" and path == speedtest.DOWNLOAD_PATH

    def getresponse(self):
        return SharedRateResponse(self.network)

    def close(self):
        self.closed = True


class SharedRateResponse:
    def __init__(self, network):
        self.network = network
        self.status = 206
        self.remaining = network.body_size

    def getheader(self, name, default=None):
        if name.lower() == "content-length":
            return str(self.network.body_size)
        return default

    def read(self, amount):
        take = min(amount, self.remaining, self.network.chunk_size)
        if take <= 0:
            return b""
        self.network.acquire(take)
        self.remaining -= take
        self.network.note_byte()
        return b"x" * take


class LatencyConnection:
    def __init__(self):
        self.requests = []
        self.closed = False

    def request(self, method, path, **kwargs):
        assert method == "GET"
        assert path == "/__down?bytes=1"
        self.requests.append((path, kwargs["headers"]))

    def getresponse(self):
        return FakeResponse()

    def close(self):
        self.closed = True


class SpeedTestCoreTests(unittest.TestCase):
    def test_mbps_conversion_uses_bits_and_decimal_megabits(self):
        self.assertAlmostEqual(speedtest._megabits_per_second(25_000_000, 2.0), 100.0)
        self.assertEqual(speedtest._megabits_per_second(0, 0), 0.0)
        self.assertEqual(speedtest._megabits_per_second(1000, 0), 0.0)

    def test_latency_is_median_of_five_https_requests_after_warmup(self):
        connection = LatencyConnection()
        clock = FakeClock()
        # 每次样本由 perf_counter 前后各取一次：0.10、0.15、0.30、0.12、0.02 秒。
        clock.values = iter([0.10, 0.20, 0.30, 0.45, 0.50, 0.80, 1.00, 1.12, 1.20, 1.22])
        events = []
        with patch.object(speedtest.http.client, "HTTPSConnection", return_value=connection) as ctor, \
             patch.object(speedtest.time, "perf_counter", clock):
            latency = speedtest._measure_latency(threading.Event(), events.append)
        self.assertAlmostEqual(latency, 120.0)
        # 一次预热不计入中位数，之后恰好五次样本；整个延迟阶段共用一个连接。
        self.assertEqual(len(connection.requests), 6)
        self.assertEqual(ctor.call_count, 1)
        self.assertTrue(connection.closed)
        self.assertIn(speedtest.USER_AGENT, connection.requests[0][1]["User-Agent"])
        self.assertEqual(events[0].stage, "latency")
        self.assertEqual(events[-1].percent, 10)
        self.assertTrue(all(isinstance(event, SpeedTestProgress) for event in events))

    def test_latency_http_error_is_reported_with_status(self):
        connection = LatencyConnection()
        original = connection.getresponse
        connection.getresponse = lambda: FakeResponse(503, b"busy")
        with patch.object(speedtest.http.client, "HTTPSConnection", return_value=connection):
            with self.assertRaises(SpeedTestError) as caught:
                speedtest._measure_latency(threading.Event(), None)
        self.assertIn("HTTP 503", str(caught.exception))
        self.assertIn("延迟测速失败", str(caught.exception))
        self.assertTrue(connection.closed)

    def _run_short(self, network):
        events = []
        # _run_short 使用真实线程，给低配或繁忙的 CI runner 留出调度余量。
        # 各线程达到自己的数据上限后会提前结束，因此正常测试不会白等整个窗口。
        with patch.object(speedtest.http.client, "HTTPSConnection", side_effect=network.connect), \
             patch.object(speedtest, "DOWNLOAD_THREADS", 2), \
             patch.object(speedtest, "UPLOAD_THREADS", 2), \
             patch.object(speedtest, "DOWNLOAD_DURATION", 1.0), \
             patch.object(speedtest, "UPLOAD_DURATION", 0.5), \
             patch.object(speedtest, "EMIT_INTERVAL", 0.02), \
             patch.object(speedtest, "UPLOAD_BYTES_PER_THREAD", 1_000_000):
            result = run_speed_test(on_progress=events.append)
        return result, events

    def test_full_test_reports_all_stages_and_monotonic_progress(self):
        network = FakeCloudflare()
        result, events = self._run_short(network)
        self.assertIsInstance(result, SpeedTestResult)
        self.assertGreater(result.latency_ms, 0.0)
        self.assertGreater(result.download_mbps, 0.0)
        self.assertGreater(result.upload_mbps, 0.0)
        self.assertEqual(result.server, "Cloudflare / SJTUG")
        self.assertEqual(events[-1].stage, "done")
        self.assertEqual(events[-1].percent, 100)
        self.assertEqual(events[-1].latency_ms, result.latency_ms)
        self.assertEqual(events[-1].download_mbps, result.download_mbps)
        self.assertEqual(events[-1].upload_mbps, result.upload_mbps)
        percentages = [event.percent for event in events]
        self.assertEqual(percentages, sorted(percentages))
        self.assertTrue(all(0 <= value <= 100 for value in percentages))
        self.assertTrue(all(event.stage in {"latency", "download", "upload", "done"} for event in events))
        self.assertEqual(sum(event.stage == "done" for event in events), 1)
        self.assertGreater(network.successful_download_responses, 0)
        self.assertGreater(network.successful_uploads, 0)
        self.assertTrue(all(conn.closed for conn in network.connections))
        self.assertTrue(all(headers.get("User-Agent", "").startswith(f"canwifi/{speedtest.APP_VERSION}")
                            for _, _, headers in network.requests))
        # 延迟/上传仍走 Cloudflare；下载走 SJTUG 镜像，且每个请求都带精确 Range。
        self.assertIn(speedtest.SPEEDTEST_HOST, network.hosts)
        self.assertIn(speedtest.DOWNLOAD_HOST, network.hosts)
        download_requests = [
            (path, headers) for method, path, headers in network.requests
            if method == "GET" and path == speedtest.DOWNLOAD_PATH
        ]
        self.assertTrue(download_requests)
        self.assertTrue(all(
            headers.get("Range", "").startswith("bytes=")
            and headers["Range"].endswith(f"-{speedtest.DOWNLOAD_BYTES_PER_REQUEST - 1}")
            for _, headers in download_requests
        ))
        self.assertEqual(speedtest.DOWNLOAD_PATH, "/ubuntu/ls-lR.gz")

    def test_slow_thread_start_does_not_consume_measurement_window(self):
        """线程创建很慢时，仍要给每个工作线程同样的测量机会。"""
        network = FakeCloudflare()
        real_thread = threading.Thread

        class SlowStartThread:
            """start() 先延迟，再启动真实线程，模拟调度拥堵的 CI runner。"""

            def __init__(self, *args, **kwargs):
                self._inner = real_thread(*args, **kwargs)

            def start(self):
                time.sleep(0.25)
                self._inner.start()

            def is_alive(self):
                return self._inner.is_alive()

            def join(self, *args, **kwargs):
                return self._inner.join(*args, **kwargs)

        with patch.object(speedtest.http.client, "HTTPSConnection", side_effect=network.connect), \
             patch.object(speedtest.threading, "Thread", SlowStartThread), \
             patch.object(speedtest, "DOWNLOAD_THREADS", 2), \
             patch.object(speedtest, "UPLOAD_THREADS", 2), \
             patch.object(speedtest, "DOWNLOAD_BYTES_PER_REQUEST", 131072), \
             patch.object(speedtest, "UPLOAD_BYTES_PER_THREAD", 256000), \
             patch.object(speedtest, "DOWNLOAD_DURATION", 0.2), \
             patch.object(speedtest, "UPLOAD_DURATION", 0.2), \
             patch.object(speedtest, "EMIT_INTERVAL", 0.02):
            result = run_speed_test()
        self.assertGreater(result.download_mbps, 0.0)
        self.assertGreater(result.upload_mbps, 0.0)
        self.assertEqual(network.successful_download_responses, 2)
        self.assertEqual(network.successful_uploads, 2)
        leaked = [item.name for item in threading.enumerate() if item.name.startswith("canwifi-speed-")]
        self.assertEqual(leaked, [])

    def test_download_partial_worker_failure_aggregates_successful_worker(self):
        network = FakeCloudflare(fail_download_slots={0})
        result, _ = self._run_short(network)
        self.assertGreater(result.download_mbps, 0.0)
        self.assertGreater(network.successful_download_responses, 0)

    def test_upload_partial_worker_failure_aggregates_successful_workers(self):
        network = FakeCloudflare(fail_upload_slots={0})
        result, _ = self._run_short(network)
        self.assertGreater(result.upload_mbps, 0.0)
        self.assertGreater(network.successful_uploads, 0)
        # 失败线程没有拖累其他线程，成功线程也不能越过整块单线程上限。
        self.assertLessEqual(network.successful_uploads, 3)

    def test_all_download_workers_failing_is_an_error_not_zero_result(self):
        network = FakeCloudflare(fail_download_slots={0, 1}, fail_upload_slots={0, 1})
        with self.assertRaises(SpeedTestError) as caught:
            self._run_short(network)
        self.assertIn("下载测速失败", str(caught.exception))
        self.assertEqual(network.successful_uploads, 0)

    def test_all_upload_workers_failing_is_an_error(self):
        network = FakeCloudflare(fail_download_slots=(), fail_upload_slots={0, 1})
        with self.assertRaises(SpeedTestError) as caught:
            self._run_short(network)
        self.assertIn("上传测速失败", str(caught.exception))

    def test_http_429_download_is_reported_with_status(self):
        network = FakeCloudflare(download_status=429)
        with self.assertRaises(SpeedTestError) as caught:
            self._run_short(network)
        self.assertIn("HTTP 429", str(caught.exception))
        self.assertIn("下载", str(caught.exception))

    def test_http_503_upload_is_reported_with_status(self):
        network = FakeCloudflare(upload_status=503)
        with self.assertRaises(SpeedTestError) as caught:
            self._run_short(network)
        self.assertIn("HTTP 503", str(caught.exception))
        self.assertIn("上传", str(caught.exception))

    def test_cancel_before_start_makes_no_network_connection(self):
        network = FakeCloudflare()
        cancel = threading.Event()
        cancel.set()
        with patch.object(speedtest.http.client, "HTTPSConnection", side_effect=network.connect):
            with self.assertRaises(SpeedTestCancelled):
                run_speed_test(cancel_event=cancel)
        self.assertEqual(network.connections, [])

    def test_cancel_during_latency_stops_without_download_or_upload(self):
        network = FakeCloudflare()
        cancel = threading.Event()

        def on_progress(progress):
            if progress.stage == "latency" and "1/5" in progress.text:
                cancel.set()

        with patch.object(speedtest.http.client, "HTTPSConnection", side_effect=network.connect):
            with self.assertRaises(SpeedTestCancelled):
                run_speed_test(on_progress=on_progress, cancel_event=cancel)
        self.assertFalse(any(path == speedtest.DOWNLOAD_PATH for _, path, _ in network.requests))
        self.assertFalse(any(path == speedtest.UPLOAD_PATH for _, path, _ in network.requests))
        self.assertTrue(all(conn.closed for conn in network.connections))

    def test_cancel_during_download_joins_workers_and_never_returns_partial_result(self):
        network = FakeCloudflare()
        cancel = threading.Event()
        seen_done = []

        def on_progress(progress):
            if progress.stage == "done":
                seen_done.append(progress)
            if progress.stage == "download" and progress.percent >= 10:
                cancel.set()

        with patch.object(speedtest.http.client, "HTTPSConnection", side_effect=network.connect), \
             patch.object(speedtest, "DOWNLOAD_THREADS", 2), \
             patch.object(speedtest, "UPLOAD_THREADS", 2), \
             patch.object(speedtest, "DOWNLOAD_DURATION", 0.5), \
             patch.object(speedtest, "UPLOAD_DURATION", 0.3), \
             patch.object(speedtest, "EMIT_INTERVAL", 0.005):
            with self.assertRaises(SpeedTestCancelled):
                run_speed_test(on_progress=on_progress, cancel_event=cancel)
        self.assertEqual(seen_done, [])
        leaked = [item.name for item in threading.enumerate() if item.name.startswith("canwifi-speed-")]
        self.assertEqual(leaked, [])
        self.assertFalse(any(path == speedtest.UPLOAD_PATH for _, path, _ in network.requests))
        self.assertTrue(all(conn.closed for conn in network.connections))

    def test_slow_thread_start_stays_within_shared_link_capacity_and_after_started(self):
        network = SharedRateDownloadNetwork(bytes_per_second=1_000_000)
        real_thread = threading.Thread
        real_window = speedtest._TransferWindow
        windows = []

        class SlowStartThread:
            def __init__(self, *args, **kwargs):
                self._inner = real_thread(*args, **kwargs)

            def start(self):
                time.sleep(0.25)
                self._inner.start()

            def is_alive(self):
                return self._inner.is_alive()

            def join(self, *args, **kwargs):
                return self._inner.join(*args, **kwargs)

        def capture_window(*args, **kwargs):
            window = real_window(*args, **kwargs)
            windows.append(window)
            return window

        with patch.object(speedtest, "_new_connection", side_effect=network.connect), \
             patch.object(speedtest, "_TransferWindow", side_effect=capture_window), \
             patch.object(speedtest.threading, "Thread", SlowStartThread), \
             patch.object(speedtest, "DOWNLOAD_THREADS", 2), \
             patch.object(speedtest, "DOWNLOAD_BYTES_PER_REQUEST", 131072), \
             patch.object(speedtest, "DOWNLOAD_DURATION", 1.0), \
             patch.object(speedtest, "EMIT_INTERVAL", 0.01):
            mbps = speedtest._download_test(threading.Event(), 1.0, None)

        self.assertEqual(len(windows), 1)
        started_at = windows[0].started_at
        self.assertIsNotNone(started_at)
        self.assertEqual(len(network.connect_times), 2)
        self.assertTrue(all(at >= started_at for at in network.connect_times))
        self.assertIsNotNone(network.first_byte_at)
        self.assertGreaterEqual(network.first_byte_at, started_at)
        # 1,000,000 B/s = 8.0 Mbps；容差只留给计时精度，旧实现会在慢启动下测得约 14.7 Mbps。
        self.assertGreater(mbps, 0.0)
        self.assertLessEqual(mbps, 8.0 * 1.15)
        self.assertTrue(all(conn.closed for conn in network.connections))

    def test_blocked_download_read_after_deadline_stays_out_of_elapsed_time(self):
        duration = 0.2
        connections = []

        class StallingResponse:
            def __init__(self):
                self.status = 200
                self.calls = 0

            def getheader(self, name, default=None):
                if name.lower() == "content-length":
                    return "25000000"
                return default

            def read(self, amount):
                self.calls += 1
                if self.calls <= 5:
                    return b"x" * 65536
                # 到点后的收尾读：join 会等待它，但这段时间不属于测量窗口。
                time.sleep(0.5)
                return b""

        class StallingConnection:
            closed = False

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return StallingResponse()

            def close(self):
                self.closed = True

        def connect(*args, **kwargs):
            connection = StallingConnection()
            connections.append(connection)
            return connection

        wall_started = time.perf_counter()
        with patch.object(speedtest, "_new_connection", side_effect=connect), \
             patch.object(speedtest, "DOWNLOAD_THREADS", 1), \
             patch.object(speedtest, "DOWNLOAD_DURATION", duration), \
             patch.object(speedtest, "EMIT_INTERVAL", 0.01):
            mbps = speedtest._download_test(threading.Event(), 1.0, None)
        wall_time = time.perf_counter() - wall_started
        expected = 5 * 65536 * 8 / duration / 1_000_000
        self.assertGreater(wall_time, 0.4)
        self.assertAlmostEqual(mbps, expected, places=5)
        self.assertTrue(connections and all(conn.closed for conn in connections))

    def test_blocked_upload_response_after_deadline_is_not_counted_or_in_elapsed_time(self):
        duration = 0.3
        network = FakeCloudflare()
        original_getresponse = FakeConnection.getresponse
        state = {"responses": 0}

        def slow_third_response(connection):
            network = connection.network
            if connection.path != speedtest.UPLOAD_PATH:
                return original_getresponse(connection)
            state["responses"] += 1
            if state["responses"] >= 3:
                # 第三个块已经发送，但响应越过测量截止时刻才返回。
                time.sleep(0.6)
            return FakeResponse(200)

        wall_started = time.perf_counter()
        with patch.object(speedtest, "_new_connection", side_effect=network.connect), \
             patch.object(FakeConnection, "getresponse", slow_third_response), \
             patch.object(speedtest, "UPLOAD_THREADS", 1), \
             patch.object(speedtest, "UPLOAD_BYTES_PER_THREAD", 1_000_000), \
             patch.object(speedtest, "UPLOAD_DURATION", duration), \
             patch.object(speedtest, "EMIT_INTERVAL", 0.01):
            mbps = speedtest._upload_test(threading.Event(), 1.0, 1.0, None)
        wall_time = time.perf_counter() - wall_started
        self.assertEqual(state["responses"], 3)
        self.assertGreater(wall_time, 0.55)
        self.assertAlmostEqual(mbps, 2 * 256_000 * 8 / duration / 1_000_000, places=5)
        self.assertTrue(all(conn.closed for conn in network.connections))

    def test_upload_cap_and_progress_budget_use_whole_blocks_only(self):
        network = FakeCloudflare()
        events = []
        with patch.object(speedtest, "_new_connection", side_effect=network.connect), \
             patch.object(speedtest, "UPLOAD_THREADS", 2), \
             patch.object(speedtest, "UPLOAD_BYTES_PER_THREAD", 1_000_000), \
             patch.object(speedtest, "UPLOAD_DURATION", 2.0), \
             patch.object(speedtest, "EMIT_INTERVAL", 0.01):
            mbps = speedtest._upload_test(threading.Event(), 1.0, 1.0, events.append)
            blocks_per_thread = speedtest.UPLOAD_BYTES_PER_THREAD // speedtest.UPLOAD_BLOCK_SIZE
            budget = blocks_per_thread * speedtest.UPLOAD_BLOCK_SIZE * speedtest.UPLOAD_THREADS
            self.assertEqual(speedtest._upload_max_total_bytes(), budget)
            self.assertLess(speedtest._upload_percent(1_000_000), 99)
            self.assertEqual(speedtest._upload_percent(budget), 99)
        self.assertGreater(mbps, 0.0)
        self.assertEqual(network.successful_uploads, 2 * 3)
        self.assertLessEqual(network.successful_uploads * speedtest.UPLOAD_BLOCK_SIZE, 2_000_000)
        self.assertLessEqual(network.successful_uploads * speedtest.UPLOAD_BLOCK_SIZE, budget)
        self.assertTrue(all(55 <= event.percent <= 99 for event in events))
        self.assertTrue(all(conn.closed for conn in network.connections))

    def test_upload_progress_percent_tracks_actual_default_budget(self):
        budget = speedtest._upload_max_total_bytes()
        self.assertEqual(budget, 99_328_000)
        self.assertEqual(speedtest._upload_percent(0), 55)
        self.assertLess(speedtest._upload_percent(20_000_000), 99)
        self.assertEqual(speedtest._upload_percent(budget - 1), 99)
        self.assertEqual(speedtest._upload_percent(budget), 99)

    def test_thread_start_failure_releases_gate_and_joins_started_worker(self):
        real_thread = threading.Thread
        created = []
        connections = []

        class FailSecondStartThread:
            def __init__(self, *args, **kwargs):
                self._inner = real_thread(*args, **kwargs)
                self.index = len(created)
                created.append(self)

            def start(self):
                if self.index == 1:
                    raise RuntimeError("simulated thread start failure")
                self._inner.start()

            def is_alive(self):
                return self._inner.is_alive()

            def join(self, *args, **kwargs):
                return self._inner.join(*args, **kwargs)

        def connect(*args, **kwargs):
            connections.append(1)
            raise AssertionError("worker must not connect before the gate opens")

        with patch.object(speedtest, "_new_connection", side_effect=connect), \
             patch.object(speedtest.threading, "Thread", FailSecondStartThread), \
             patch.object(speedtest, "DOWNLOAD_THREADS", 2), \
             patch.object(speedtest, "DOWNLOAD_DURATION", 1.0):
            with self.assertRaises(RuntimeError) as caught:
                speedtest._download_test(threading.Event(), 1.0, None)
        self.assertIn("simulated thread start failure", str(caught.exception))
        self.assertEqual(len(created), 2)
        self.assertFalse(created[0].is_alive(), "the already-started waiter must be woken and joined")
        self.assertEqual(connections, [])
        leaked = [item.name for item in threading.enumerate() if item.name.startswith("canwifi-speed-")]
        self.assertEqual(leaked, [])


    def test_download_never_reads_past_per_thread_budget_when_server_sends_more(self):
        network = FakeCloudflare(download_body_bytes=300_000)
        real_window = speedtest._TransferWindow
        windows = []

        def capture_window(*args, **kwargs):
            window = real_window(*args, **kwargs)
            windows.append(window)
            return window

        with patch.object(speedtest, "_new_connection", side_effect=network.connect), \
             patch.object(speedtest, "_TransferWindow", side_effect=capture_window), \
             patch.object(speedtest, "DOWNLOAD_THREADS", 1), \
             patch.object(speedtest, "DOWNLOAD_BYTES_PER_REQUEST", 131072), \
             patch.object(speedtest, "DOWNLOAD_DURATION", 1.0), \
             patch.object(speedtest, "EMIT_INTERVAL", 0.01):
            mbps = speedtest._download_test(threading.Event(), 1.0, None)
        self.assertGreater(mbps, 0.0)
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0].total_bytes(), 131072)
        self.assertEqual(len(network.requests), 1)
        self.assertEqual(network.requests[0][2].get("Range"), "bytes=0-131071")
        self.assertTrue(all(conn.closed for conn in network.connections))

    def test_download_accepts_full_200_response_with_enough_bytes(self):
        network = FakeCloudflare(download_status=200, download_body_bytes=131072)
        with patch.object(speedtest, "_new_connection", side_effect=network.connect), \
             patch.object(speedtest, "DOWNLOAD_THREADS", 1), \
             patch.object(speedtest, "DOWNLOAD_BYTES_PER_REQUEST", 131072), \
             patch.object(speedtest, "DOWNLOAD_DURATION", 1.0), \
             patch.object(speedtest, "EMIT_INTERVAL", 0.01):
            mbps = speedtest._download_test(threading.Event(), 1.0, None)
        self.assertGreater(mbps, 0.0)
        self.assertEqual(network.successful_download_responses, 1)
        self.assertTrue(all(conn.closed for conn in network.connections))

    def test_download_rejects_short_200_payload_instead_of_counting_html(self):
        network = FakeCloudflare(download_status=200, download_body_bytes=1024)
        with self.assertRaises(SpeedTestError) as caught:
            self._run_short(network)
        message = str(caught.exception)
        self.assertIn("下载测速失败", message)
        self.assertIn("数据不符合预期", message)
        self.assertIn("至少需要", message)
        self.assertEqual(network.successful_uploads, 0)

    def test_download_rejects_success_response_without_content_length(self):
        network = FakeCloudflare(download_body_bytes=131072,
                                 download_content_length=None)
        with self.assertRaises(SpeedTestError) as caught:
            self._run_short(network)
        message = str(caught.exception)
        self.assertIn("下载测速失败", message)
        self.assertIn("Content-Length", message)
        self.assertEqual(network.successful_uploads, 0)

    def test_download_resumes_from_received_offset_after_short_partial(self):
        network = FakeCloudflare(download_body_bytes=65536)
        with patch.object(speedtest, "_new_connection", side_effect=network.connect), \
             patch.object(speedtest, "DOWNLOAD_THREADS", 1), \
             patch.object(speedtest, "DOWNLOAD_BYTES_PER_REQUEST", 131072), \
             patch.object(speedtest, "DOWNLOAD_DURATION", 1.0), \
             patch.object(speedtest, "EMIT_INTERVAL", 0.01):
            mbps = speedtest._download_test(threading.Event(), 1.0, None)
        self.assertGreater(mbps, 0.0)
        ranges = [headers.get("Range") for _, path, headers in network.requests
                  if path == speedtest.DOWNLOAD_PATH]
        self.assertEqual(ranges, ["bytes=0-131071", "bytes=65536-131071"])
        self.assertTrue(all(conn.closed for conn in network.connections))


if __name__ == "__main__":
    unittest.main()
