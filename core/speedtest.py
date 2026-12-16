"""轻量网络测速：仅使用 Python 标准库，通过 Cloudflare 的公开测速端点测试当前网络。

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
USER_AGENT = f"canwifi/{APP_VERSION} (+https://github.com/kid941005/canwifi)"
LATENCY_PATH = "/__down?bytes=1"
DOWNLOAD_PATH = "/__down?bytes=25000000"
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
    server: str = SPEEDTEST_SERVICE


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


def _new_connection(timeout=SOCKET_TIMEOUT):
    # 不修改系统代理或证书设置；遵循 Python 标准 TLS 校验。
    return http.client.HTTPSConnection(
        SPEEDTEST_HOST, timeout=timeout, context=ssl.create_default_context()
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


def _network_error(action, exc):
    return SpeedTestError(
        f"{action}测速失败：无法从测速服务器（{SPEEDTEST_HOST}）取得有效响应。"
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


def _worker_error(action, exc):
    if isinstance(exc, SpeedTestError):
        return str(exc)
    return str(_network_error(action, exc))


def _download_worker(cancel_event, stop_event, bytes_counter, slot, errors):
    connection = None
    try:
        while not cancel_event.is_set() and not stop_event.is_set():
            if bytes_counter[slot] >= DOWNLOAD_BYTES_PER_REQUEST:
                return
            connection = _new_connection()
            connection.request("GET", DOWNLOAD_PATH, headers=_request_headers())
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                errors[slot] = str(_http_error("下载", response.status))
                return
            while not cancel_event.is_set() and not stop_event.is_set():
                chunk = response.read(65536)
                if not chunk:
                    break
                bytes_counter[slot] += len(chunk)
            connection.close()
            connection = None
    except Exception as exc:
        if not cancel_event.is_set():
            errors[slot] = _worker_error("下载", exc)
    finally:
        if connection is not None:
            connection.close()


def _download_test(cancel_event, latency_ms, on_progress):
    stop_event = threading.Event()
    bytes_counter = [0] * DOWNLOAD_THREADS
    errors = [None] * DOWNLOAD_THREADS
    _emit(on_progress, SpeedTestProgress(
        "download", 10, "正在测试下载速度…", latency_ms=latency_ms, download_mbps=0.0
    ))
    threads = [
        threading.Thread(
            target=_download_worker,
            args=(cancel_event, stop_event, bytes_counter, slot, errors),
            name=f"canwifi-speed-download-{slot}",
            daemon=True,
        )
        for slot in range(DOWNLOAD_THREADS)
    ]
    # 线程创建本身耗时不定；等全部线程已经启动后再开始计时，保证实际拥有完整测量窗口。
    started = time.perf_counter()
    started_threads = []
    last_emit = started
    deadline = started + DOWNLOAD_DURATION
    try:
        for thread in threads:
            thread.start()
            started_threads.append(thread)
        started = time.perf_counter()
        last_emit = started
        deadline = started + DOWNLOAD_DURATION
        while True:
            _check_cancel(cancel_event)
            elapsed = time.perf_counter() - started
            received = sum(bytes_counter)
            if time.perf_counter() >= deadline:
                stop_event.set()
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
            if stop_event.is_set():
                # 给正在返回的读取一个短暂收尾机会，不阻塞 GUI 太长时间。
                time.sleep(0.05)
            else:
                time.sleep(min(EMIT_INTERVAL, max(0.0, deadline - time.perf_counter())))
    finally:
        # 无论是到时、取消还是界面回调出错，都要通知并等待工作线程退出。
        stop_event.set()
        for thread in started_threads:
            thread.join()
    elapsed = max(time.perf_counter() - started, 1e-6)
    _check_cancel(cancel_event)
    received = sum(bytes_counter)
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


def _upload_worker(cancel_event, stop_event, bytes_counter, slot, errors):
    connection = None
    try:
        while not cancel_event.is_set() and not stop_event.is_set():
            if bytes_counter[slot] >= UPLOAD_BYTES_PER_THREAD:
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
            bytes_counter[slot] += len(_UPLOAD_PAYLOAD)
            connection.close()
            connection = None
    except Exception as exc:
        if not cancel_event.is_set():
            errors[slot] = _worker_error("上传", exc)
    finally:
        if connection is not None:
            connection.close()


def _upload_test(cancel_event, latency_ms, download_mbps, on_progress):
    stop_event = threading.Event()
    bytes_counter = [0] * UPLOAD_THREADS
    errors = [None] * UPLOAD_THREADS
    _emit(on_progress, SpeedTestProgress(
        "upload", 55, "正在测试上传速度…", latency_ms=latency_ms,
        download_mbps=download_mbps, upload_mbps=0.0
    ))
    threads = [
        threading.Thread(
            target=_upload_worker,
            args=(cancel_event, stop_event, bytes_counter, slot, errors),
            name=f"canwifi-speed-upload-{slot}",
            daemon=True,
        )
        for slot in range(UPLOAD_THREADS)
    ]
    # 与下载相同：先启动全部工作线程，再开启本次上传的测量窗口。
    started = time.perf_counter()
    started_threads = []
    last_emit = started
    deadline = started + UPLOAD_DURATION
    try:
        for thread in threads:
            thread.start()
            started_threads.append(thread)
        started = time.perf_counter()
        last_emit = started
        deadline = started + UPLOAD_DURATION
        while True:
            _check_cancel(cancel_event)
            elapsed = time.perf_counter() - started
            sent = sum(bytes_counter)
            if time.perf_counter() >= deadline:
                stop_event.set()
            elif elapsed - last_emit >= EMIT_INTERVAL:
                mbps = _megabits_per_second(sent, elapsed)
                percent = min(99, 55 + round(44 * min(sent / 20_000_000, 1.0)))
                _emit(on_progress, SpeedTestProgress(
                    "upload", percent, "正在测试上传速度…", latency_ms=latency_ms,
                    download_mbps=download_mbps, upload_mbps=mbps
                ))
                last_emit = elapsed
            if not any(thread.is_alive() for thread in threads):
                break
            if stop_event.is_set():
                time.sleep(0.05)
            else:
                time.sleep(min(EMIT_INTERVAL, max(0.0, deadline - time.perf_counter())))
    finally:
        stop_event.set()
        for thread in started_threads:
            thread.join()
    elapsed = max(time.perf_counter() - started, 1e-6)
    _check_cancel(cancel_event)
    sent = sum(bytes_counter)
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
