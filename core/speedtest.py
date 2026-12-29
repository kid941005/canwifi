"""轻量网络测速：仅使用 Python 标准库。

延迟和上传使用 Cloudflare 的公开测速端点；下载使用上海交大镜像站（SJTUG）
的公开大文件，并用有界 Range 请求限制每个连接的下载量。

测的是运行 canwifi 的这台电脑当前的互联网连接，而不是通过热点连接手机的无线链路。
延迟是 HTTPS 小请求的往返耗时（中位数），不等同于 ICMP ping；结果不能代表运营商签约带宽。
"""

import http.client
import ssl
import statistics
import threading
import time
from dataclasses import dataclass
from typing import Optional

from core.version import APP_VERSION

SPEEDTEST_HOST = "speed.cloudflare.com"
SPEEDTEST_SERVICE = "Cloudflare"
DOWNLOAD_HOST = "ftp.sjtu.edu.cn"
DOWNLOAD_SERVICE = "SJTUG"
SPEEDTEST_SERVICES = f"{SPEEDTEST_SERVICE} / {DOWNLOAD_SERVICE}"
USER_AGENT = f"canwifi/{APP_VERSION} (+https://github.com/kid941005/canwifi)"
LATENCY_PATH = "/__down?bytes=1"
DOWNLOAD_PATH = "/ubuntu/ls-lR.gz"
UPLOAD_PATH = "/__up"

LATENCY_SAMPLES = 5
DOWNLOAD_THREADS = 4
DOWNLOAD_DURATION = 5.0
DOWNLOAD_BYTES_PER_REQUEST = 25_000_000
UPLOAD_THREADS = 4
UPLOAD_DURATION = 5.0
UPLOAD_BLOCK_SIZE = 256_000
UPLOAD_BYTES_PER_THREAD = 25_000_000
SOCKET_TIMEOUT = 5.0
EMIT_INTERVAL = 0.1

_UPLOAD_PAYLOAD = bytes(range(256)) * (UPLOAD_BLOCK_SIZE // 256)


class SpeedTestError(RuntimeError):
    """测速失败，message 可直接展示给用户。"""


class SpeedTestCancelled(Exception):
    """用户取消测速；取消不是错误。"""


@dataclass(frozen=True)
class SpeedTestProgress:
    stage: str
    percent: int
    text: str
    latency_ms: Optional[float] = None
    download_mbps: Optional[float] = None
    upload_mbps: Optional[float] = None


@dataclass(frozen=True)
class SpeedTestResult:
    latency_ms: float
    download_mbps: float
    upload_mbps: float
    server: str = SPEEDTEST_SERVICES


def _megabits_per_second(byte_count, elapsed_seconds):
    if byte_count <= 0 or elapsed_seconds <= 0:
        return 0.0
    return byte_count * 8.0 / elapsed_seconds / 1_000_000


def _format_exception(exc):
    return str(exc) or exc.__class__.__name__


def _check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise SpeedTestCancelled()


def _emit(on_progress, progress):
    if on_progress is not None:
        on_progress(progress)


_SSL_CONTEXT = None
_SSL_CONTEXT_LOCK = threading.Lock()


def _get_ssl_context():
    """Reuse one default TLS context; a speed test must not reload CA state per request."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        with _SSL_CONTEXT_LOCK:
            if _SSL_CONTEXT is None:
                _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT


def _new_connection(timeout=SOCKET_TIMEOUT, host=SPEEDTEST_HOST):
    # 不修改系统代理或证书设置；遵循 Python 标准 TLS 校验。
    return http.client.HTTPSConnection(
        host, timeout=timeout, context=_get_ssl_context()
    )


def _request_headers():
    return {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Cache-Control": "no-cache",
    }


def _http_error(action, status):
    return SpeedTestError(
        f"{action}测速失败：测速服务器返回 HTTP {status}，请稍后重试。"
    )


def _network_error(action, exc, host=SPEEDTEST_HOST):
    return SpeedTestError(
        f"{action}测速失败：无法从测速服务器（{host}）取得有效响应。"
        f"请检查电脑是否能访问互联网、代理或防火墙设置后重试。（{_format_exception(exc)}）"
    )


def _measure_latency(cancel_event, on_progress):
    """先预热建立 TCP/TLS，再对 5 个独立 HTTPS 小请求计时并取中位数。"""
    _emit(on_progress, SpeedTestProgress("latency", 0, "正在连接测速服务器…"))
    connection = None
    try:
        connection = _new_connection()
        # 预热不计入样本，避免把 DNS / TCP / TLS 建连时间算成延迟。
        connection.request("GET", LATENCY_PATH, headers=_request_headers())
        warmup = connection.getresponse()
        warmup.read()
        if not 200 <= warmup.status < 300:
            raise _http_error("延迟", warmup.status)
        samples = []
        for index in range(LATENCY_SAMPLES):
            _check_cancel(cancel_event)
            started = time.perf_counter()
            connection.request("GET", LATENCY_PATH, headers=_request_headers())
            response = connection.getresponse()
            response.read()
            elapsed = time.perf_counter() - started
            if not 200 <= response.status < 300:
                raise _http_error("延迟", response.status)
            samples.append(elapsed)
            percent = min(10, 2 + round(8 * (index + 1) / LATENCY_SAMPLES))
            _emit(on_progress, SpeedTestProgress(
                "latency", percent, f"正在测量响应延迟（{index + 1}/{LATENCY_SAMPLES}）…"
            ))
            _check_cancel(cancel_event)
        _check_cancel(cancel_event)
        return statistics.median(samples) * 1000.0
    except (SpeedTestError, SpeedTestCancelled):
        raise
    except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
        raise _network_error("延迟", exc) from exc
    finally:
        if connection is not None:
            connection.close()


def _worker_error(action, exc, host=SPEEDTEST_HOST):
    if isinstance(exc, SpeedTestError):
        return str(exc)
    return str(_network_error(action, exc, host))


def _response_content_length(response):
    """Return a usable Content-Length, or None when it is absent or invalid."""
    raw = response.getheader("Content-Length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _download_payload_error(status, content_length, expected):
    if content_length is None:
        detail = "缺少有效的 Content-Length"
    else:
        detail = f"Content-Length={content_length}，至少需要 {expected} 字节"
    return SpeedTestError(
        f"下载测速失败：下载镜像（{DOWNLOAD_HOST}）返回的数据不符合预期"
        f"（HTTP {status}，{detail}），请稍后重试。"
    )


class _TransferWindow:
    """One phase's start gate, counters and monotonic measurement window.

    Workers wait on ``gate`` before touching the network.  The coordinator calls
    ``start()`` only after every thread has been created; therefore bytes and
    elapsed time cover the same interval.  ``finish()`` records the real worker
    completion time, so a final blocked read and the subsequent join cleanup
    cannot stretch the denominator.  Counters close at the deadline or when
    the worker stops.
    """

    def __init__(self, slots: int, duration: float):
        self._lock = threading.Lock()
        self._duration = duration
        self.gate = threading.Event()
        self.stop_event = threading.Event()
        self._started_at = None
        self._deadline = None
        self._bytes = [0] * slots
        self._finished_at = [None] * slots

    @property
    def started_at(self):
        with self._lock:
            return self._started_at

    def start(self):
        started = time.perf_counter()
        with self._lock:
            self._started_at = started
            self._deadline = started + self._duration
        # Publish both timestamps before any worker is allowed to connect.
        self.gate.set()
        return started

    def stop(self):
        # With no start window, wake waiters into the stopped branch so that
        # partial thread.start() failures can always join already-started workers.
        self.stop_event.set()
        self.gate.set()

    def expired(self):
        now = time.perf_counter()
        with self._lock:
            return self._deadline is None or now >= self._deadline

    def add(self, slot, byte_count):
        now = time.perf_counter()
        with self._lock:
            if self.stop_event.is_set() or self._finished_at[slot] is not None:
                return False
            if self._deadline is None or now >= self._deadline:
                return False
            self._bytes[slot] += byte_count
            return True

    def total_bytes(self):
        with self._lock:
            return sum(self._bytes)

    def bytes_for(self, slot):
        with self._lock:
            return self._bytes[slot]

    def finish(self, slot):
        now = time.perf_counter()
        with self._lock:
            if self._finished_at[slot] is None:
                self._finished_at[slot] = now

    def elapsed(self):
        now = time.perf_counter()
        with self._lock:
            if self._started_at is None:
                return 0.0
            if all(value is not None for value in self._finished_at):
                # Early completion freezes at the last real worker finish, not
                # at the next main-loop poll (which may be up to one interval late).
                end = max(self._finished_at)
            else:
                end = now
            end = min(end, self._deadline)
            return max(end - self._started_at, 0.0)


def _upload_max_total_bytes():
    """Largest whole-block upload the workers can ever confirm."""
    payload = len(_UPLOAD_PAYLOAD)
    return (UPLOAD_BYTES_PER_THREAD // payload) * payload * UPLOAD_THREADS


def _upload_percent(sent):
    budget = _upload_max_total_bytes()
    fraction = min(max(sent, 0) / budget, 1.0) if budget > 0 else 0.0
    return min(99, 55 + round(44 * fraction))


def _download_worker(cancel_event, window, slot, errors):
    connection = None
    try:
        window.gate.wait()
        budget = DOWNLOAD_BYTES_PER_REQUEST
        while not cancel_event.is_set() and not window.stop_event.is_set():
            offset = window.bytes_for(slot)
            if window.expired() or offset >= budget:
                return
            expected = budget - offset
            connection = _new_connection(host=DOWNLOAD_HOST)
            # 只请求本线程尚未取得的区间：服务器按 206 返回精确的剩余字节，
            # 不因关闭连接而继续发送大文件，也避免断线重连后重复计数。
            headers = {
                **_request_headers(),
                "Range": f"bytes={offset}-{budget - 1}",
            }
            connection.request("GET", DOWNLOAD_PATH, headers=headers)
            response = connection.getresponse()
            status = response.status
            if not 200 <= status < 300:
                errors[slot] = str(_http_error("下载", status))
                return
            content_length = _response_content_length(response)
            if status == 206:
                # 206 必须是真实的非空分段；即使服务器返回的分段小于请求范围，
                # 也按实际收到的字节推进偏移并在下一轮请求剩余区间。
                valid = content_length is not None and content_length > 0
            else:
                # 忽略 Range 的 200 响应只允许从偏移 0 开始，且长度必须足以覆盖
                # 本次预算；这样小的 HTML/错误页不会被当作测速数据。
                valid = (
                    offset == 0 and content_length is not None
                    and content_length >= expected
                )
            if not valid:
                errors[slot] = str(_download_payload_error(status, content_length, expected))
                return
            while not cancel_event.is_set() and not window.stop_event.is_set():
                if window.expired():
                    break
                remaining = budget - window.bytes_for(slot)
                if remaining <= 0:
                    return
                chunk = response.read(min(65536, remaining))
                if not chunk:
                    break
                if not window.add(slot, len(chunk)):
                    return
            # 正常自然完成时先保留连接，让 finally 先把完成时刻冻结，再关闭连接。
            if (cancel_event.is_set() or window.stop_event.is_set() or window.expired()
                    or window.bytes_for(slot) >= budget):
                return
            connection.close()
            connection = None
    except Exception as exc:
        if not cancel_event.is_set():
            errors[slot] = _worker_error("下载", exc, DOWNLOAD_HOST)
    finally:
        # Freeze completion before connection cleanup, which is not transfer time.
        window.finish(slot)
        if connection is not None:
            connection.close()


def _download_test(cancel_event, latency_ms, on_progress):
    window = _TransferWindow(DOWNLOAD_THREADS, DOWNLOAD_DURATION)
    errors = [None] * DOWNLOAD_THREADS
    _emit(on_progress, SpeedTestProgress(
        "download", 10, "正在测试下载速度…", latency_ms=latency_ms, download_mbps=0.0
    ))
    threads = [
        threading.Thread(
            target=_download_worker,
            args=(cancel_event, window, slot, errors),
            name=f"canwifi-speed-download-{slot}",
            daemon=True,
        )
        for slot in range(DOWNLOAD_THREADS)
    ]
    started_threads = []
    try:
        for thread in threads:
            thread.start()
            started_threads.append(thread)
        # 全部线程已启动并在门后等待；此刻才设定起点并同时放行，
        # 使线程创建耗时与测量窗口、字节计数彻底分离。
        window.start()
        last_emit = 0.0
        while True:
            _check_cancel(cancel_event)
            elapsed = window.elapsed()
            received = window.total_bytes()
            if elapsed >= DOWNLOAD_DURATION:
                window.stop_event.set()
            elif elapsed - last_emit >= EMIT_INTERVAL:
                mbps = _megabits_per_second(received, elapsed)
                percent = min(55, 10 + round(45 * min(elapsed / DOWNLOAD_DURATION, 1.0)))
                _emit(on_progress, SpeedTestProgress(
                    "download", percent, "正在测试下载速度…",
                    latency_ms=latency_ms, download_mbps=mbps
                ))
                last_emit = elapsed
            if not any(thread.is_alive() for thread in threads):
                break
            if window.stop_event.is_set():
                # 给正在返回的读取一个短暂收尾机会，不阻塞 GUI 太长时间。
                time.sleep(0.05)
            else:
                time.sleep(min(EMIT_INTERVAL, max(0.0, DOWNLOAD_DURATION - elapsed)))
    finally:
        # 无论是到时、取消还是界面回调出错，都要通知并等待工作线程退出。
        # stop() 同时打开启动门，线程创建中途失败也能唤醒并回收已启动线程。
        window.stop()
        for thread in started_threads:
            thread.join()
    elapsed = max(window.elapsed(), 1e-6)
    _check_cancel(cancel_event)
    received = window.total_bytes()
    if received <= 0:
        details = next((error for error in errors if error), None)
        if details:
            raise SpeedTestError(details)
        raise SpeedTestError("下载测速失败：没有收到测速服务器的数据，请检查网络连接后重试。")
    mbps = _megabits_per_second(received, elapsed)
    _emit(on_progress, SpeedTestProgress(
        "download", 55, "下载测速完成，准备测试上传…",
        latency_ms=latency_ms, download_mbps=mbps
    ))
    return mbps


def _upload_worker(cancel_event, window, slot, errors):
    connection = None
    try:
        window.gate.wait()
        payload_size = len(_UPLOAD_PAYLOAD)
        confirmed = 0
        while not cancel_event.is_set() and not window.stop_event.is_set():
            if window.expired():
                return
            # 只发送完整块，且发送前就保证包含本块后仍不超过单线程上限。
            if confirmed + payload_size > UPLOAD_BYTES_PER_THREAD:
                return
            connection = _new_connection()
            connection.request(
                "POST", UPLOAD_PATH, body=_UPLOAD_PAYLOAD,
                headers={**_request_headers(), "Content-Type": "application/octet-stream"},
            )
            response = connection.getresponse()
            response.read()
            if not 200 <= response.status < 300:
                errors[slot] = str(_http_error("上传", response.status))
                return
            # 仅统计服务器已确认收到（完整 2xx 响应）的上传数据，避免高估。
            # 截止后才返回的响应不能进入结果，也不能把收尾等待算作吞吐时间。
            if not window.add(slot, payload_size):
                return
            confirmed += payload_size
            # 已达上限或需要退出时，由 finally 先 finish() 再关闭连接。
            if (confirmed + payload_size > UPLOAD_BYTES_PER_THREAD
                    or cancel_event.is_set() or window.stop_event.is_set() or window.expired()):
                return
            connection.close()
            connection = None
    except Exception as exc:
        if not cancel_event.is_set():
            errors[slot] = _worker_error("上传", exc)
    finally:
        window.finish(slot)
        if connection is not None:
            connection.close()


def _upload_test(cancel_event, latency_ms, download_mbps, on_progress):
    window = _TransferWindow(UPLOAD_THREADS, UPLOAD_DURATION)
    errors = [None] * UPLOAD_THREADS
    _emit(on_progress, SpeedTestProgress(
        "upload", 55, "正在测试上传速度…", latency_ms=latency_ms,
        download_mbps=download_mbps, upload_mbps=0.0
    ))
    threads = [
        threading.Thread(
            target=_upload_worker,
            args=(cancel_event, window, slot, errors),
            name=f"canwifi-speed-upload-{slot}",
            daemon=True,
        )
        for slot in range(UPLOAD_THREADS)
    ]
    started_threads = []
    try:
        for thread in threads:
            thread.start()
            started_threads.append(thread)
        # 与下载相同：全部线程在启动门后等待，再统一设定起点并放行。
        window.start()
        last_emit = 0.0
        while True:
            _check_cancel(cancel_event)
            elapsed = window.elapsed()
            sent = window.total_bytes()
            if elapsed >= UPLOAD_DURATION:
                window.stop_event.set()
            elif elapsed - last_emit >= EMIT_INTERVAL:
                mbps = _megabits_per_second(sent, elapsed)
                # 分母是所有线程按整块上限实际最多能确认的字节数。
                percent = _upload_percent(sent)
                _emit(on_progress, SpeedTestProgress(
                    "upload", percent, "正在测试上传速度…", latency_ms=latency_ms,
                    download_mbps=download_mbps, upload_mbps=mbps
                ))
                last_emit = elapsed
            if not any(thread.is_alive() for thread in threads):
                break
            if window.stop_event.is_set():
                time.sleep(0.05)
            else:
                time.sleep(min(EMIT_INTERVAL, max(0.0, UPLOAD_DURATION - elapsed)))
    finally:
        window.stop()
        for thread in started_threads:
            thread.join()
    elapsed = max(window.elapsed(), 1e-6)
    _check_cancel(cancel_event)
    sent = window.total_bytes()
    if sent <= 0:
        details = next((error for error in errors if error), None)
        if details:
            raise SpeedTestError(details)
        raise SpeedTestError("上传测速失败：测速服务器没有确认收到数据，请检查网络连接后重试。")
    return _megabits_per_second(sent, elapsed)


def run_speed_test(on_progress=None, cancel_event=None):
    """同步执行延迟、下载和上传测速，GUI 应在线程中调用。

    cancel_event 为 threading.Event；取消会等待正在进行的套接字读超时或退出，
    随后抛出 SpeedTestCancelled，不返回未完成的结果。
    """
    cancel_event = cancel_event or threading.Event()
    _check_cancel(cancel_event)
    try:
        _emit(on_progress, SpeedTestProgress("latency", 0, "正在连接测速服务器…"))
        latency_ms = _measure_latency(cancel_event, on_progress)
        _check_cancel(cancel_event)
        _emit(on_progress, SpeedTestProgress(
            "download", 10, "正在准备下载测速…", latency_ms=latency_ms
        ))
        download_mbps = _download_test(cancel_event, latency_ms, on_progress)
        _check_cancel(cancel_event)
        upload_mbps = _upload_test(cancel_event, latency_ms, download_mbps, on_progress)
        _check_cancel(cancel_event)
        result = SpeedTestResult(latency_ms, download_mbps, upload_mbps)
        _emit(on_progress, SpeedTestProgress(
            "done", 100, "测速完成", latency_ms=latency_ms,
            download_mbps=download_mbps, upload_mbps=upload_mbps
        ))
        return result
    except SpeedTestError:
        raise
    except SpeedTestCancelled:
        raise
    except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
        raise SpeedTestError(
            f"测速失败：无法连接测速服务器。请检查电脑是否联网、代理或防火墙设置后重试。（{_format_exception(exc)}）"
        ) from exc
