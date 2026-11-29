"""共享的资源下载、校验和 ZIP 安全解压逻辑。"""

from __future__ import annotations

import hashlib
import http.client
import os
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Iterable


try:  # 子进程 stdout 是管道时 Python 默认块缓冲，进度会攒到进程退出才出现。
    sys.stdout.reconfigure(line_buffering=True)
except (AttributeError, ValueError):  # 老版本或已重定向到不可配置的流
    pass

DEFAULT_ATTEMPTS = 4
DEFAULT_TIMEOUT = 120
MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
MEBIBYTE = 1024 * 1024

# 慢源熔断：连得上但只有几 KB/s 的源（gyan.dev 实测 0.01 MB/s）原先会被当成
# "下载成功"一路耗几小时。冷启动抽样窗口结束后如果吞吐低于阈值就换下一个源。
SPEED_SAMPLE_SECONDS = 20.0
SPEED_SAMPLE_MIN_BYTES = 1 * MEBIBYTE
FUSE_MIN_SOURCE_BYTES = 32 * MEBIBYTE
DEFAULT_MIN_BYTES_PER_SECOND = 256 * 1024
MIN_SPEED_ENV = "OWVOICE_MIN_MBPS"
FUSE_ENV = "OWVOICE_SPEED_FUSE"

# 分块并行：仅对已知大小且足够大的文件启用；小文件多连接只会更慢。
PARALLEL_MIN_BYTES = 96 * MEBIBYTE
DEFAULT_PARALLEL_SEGMENTS = 4
PARALLEL_SEGMENTS_ENV = "OWVOICE_PARALLEL_SEGMENTS"
SEGMENT_READ_SIZE = 1024 * 1024


class SlowSourceError(RuntimeError):
    """来源可达但吞吐低于阈值。"""

    def __init__(self, message: str, *, url: str, bytes_per_second: float):
        super().__init__(message)
        self.url = url
        self.bytes_per_second = bytes_per_second


class _RangeUnsupported(Exception):
    """服务器忽略 Range 请求，无法分块下载。"""


def format_megabytes(size: int) -> str:
    """把字节数转换为适合终端展示的 MiB 数值。"""

    return f"{max(0, int(size)) / MEBIBYTE:.1f} MB"


def format_bytes_per_second(speed: float | None) -> str:
    if speed is None or speed <= 0:
        return ""
    if speed < 1024:
        return f"{speed:.0f} B/s"
    if speed < MEBIBYTE:
        return f"{speed / 1024:.0f} KB/s"
    return f"{speed / MEBIBYTE:.1f} MB/s"


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    total = int(seconds)
    if total < 60:
        return f"{total} 秒"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, TypeError, ValueError):
        return default


def speed_fuse_enabled() -> bool:
    return os.environ.get(FUSE_ENV, "1").strip().lower() not in {"0", "off", "false", "no"}


def minimum_bytes_per_second() -> float:
    """低于该吞吐（字节/秒）就判定该源不可用。"""

    override = os.environ.get(MIN_SPEED_ENV)
    if override:
        try:
            return max(0.0, float(override) * MEBIBYTE)
        except ValueError:
            pass
    return float(DEFAULT_MIN_BYTES_PER_SECOND)


def _write_download_progress(
    current: int,
    total: int | None,
    *,
    complete: bool,
    speed: float | None = None,
    elapsed: float | None = None,
) -> None:
    if total is not None and total > 0:
        percent = min(100, int(current * 100 / total))
        message = (
            f"下载进度：{format_megabytes(current)} / "
            f"{format_megabytes(total)} ({percent}%)"
        )
    else:
        message = f"已下载：{format_megabytes(current)}"
    done = total is not None and total > 0 and current >= total
    if not complete and not done and speed is not None and speed > 0 and total:
        message += f"  {format_bytes_per_second(speed)}  剩余约 {format_duration((total - current) / speed)}"
    elif complete and elapsed and elapsed > 0:
        message += f"  平均 {format_bytes_per_second(current / elapsed)}"
    if sys.stdout.isatty():
        print("\r" + message, end="\n" if complete else "", flush=True)
    elif complete:
        # 输出被安装器重定向到日志时只保留最终汇总，避免日志刷满进度里程碑。
        print(message, flush=True)



def file_matches(
    target: Path,
    expected_size: int | None = None,
    expected_sha256: str | None = None,
) -> bool:
    """按大小和 SHA256 流式校验文件。"""

    if not target.is_file():
        return False
    if expected_size is not None and target.stat().st_size != expected_size:
        return False
    if expected_sha256 is None:
        return True
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower() == expected_sha256.lower()


def _response_status(response) -> int:
    return int(getattr(response, "status", getattr(response, "code", 200)))


def _header(response, name: str) -> str | None:
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    value = headers.get(name)
    return str(value) if value is not None else None


def _resolve_segments(segments: int | None, expected_size: int | None) -> int:
    if expected_size is None or expected_size < PARALLEL_MIN_BYTES:
        return 1
    requested = segments if segments is not None else _env_int(PARALLEL_SEGMENTS_ENV, DEFAULT_PARALLEL_SEGMENTS)
    return max(1, min(int(requested), 8))


def _segment_paths(target: Path, count: int) -> list[Path]:
    return [target.with_name(f"{target.name}.part.{index}") for index in range(count)]


def _remove_partial_files(target: Path) -> None:
    target.with_name(target.name + ".part").unlink(missing_ok=True)
    for leftover in sorted(target.parent.glob(target.name + ".part.*")):
        leftover.unlink(missing_ok=True)


def download_file(
    url: str,
    target: Path,
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    expected_size: int | None = None,
    expected_sha256: str | None = None,
    timeout: int | float = DEFAULT_TIMEOUT,
    opener: Callable | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    segments: int | None = None,
    allow_slow: bool = False,
) -> None:
    """下载文件，支持 ``.part``、HTTP Range 续传、慢源熔断和分块并行。

    已知大小且足够大的文件会分多段并行下载；服务器不支持 Range 时自动回落到
    单连接。网络中断时保留分片；最终目标只有在大小和 SHA256 校验通过后才会
    出现或被替换。``allow_slow=True`` 关闭慢源熔断（所有来源都慢时的兜底）。
    """

    if attempts < 1:
        raise ValueError("attempts 必须大于 0")
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    opener = opener or urllib.request.urlopen
    segment_count = _resolve_segments(segments, expected_size)
    if segment_count > 1:
        try:
            _download_parallel(
                url,
                target,
                segments=segment_count,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
                timeout=timeout,
                opener=opener,
                clock=clock,
                allow_slow=allow_slow,
            )
            return
        except _RangeUnsupported:
            print(f"来源不支持分段下载，改用单连接：{url}", flush=True)
            _remove_partial_files(target)
    _download_single(
        url,
        target,
        attempts=attempts,
        expected_size=expected_size,
        expected_sha256=expected_sha256,
        timeout=timeout,
        opener=opener,
        sleep=sleep,
        clock=clock,
        allow_slow=allow_slow,
    )


def _download_single(
    url: str,
    target: Path,
    *,
    attempts: int,
    expected_size: int | None,
    expected_sha256: str | None,
    timeout: int | float,
    opener: Callable,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    allow_slow: bool,
) -> None:
    partial = target.with_name(target.name + ".part")
    last_error: Exception | None = None
    minimum_bps = minimum_bytes_per_second()
    fuse_active = (
        speed_fuse_enabled()
        and not allow_slow
        and (expected_size is None or expected_size >= FUSE_MIN_SOURCE_BYTES)
    )

    for attempt in range(1, attempts + 1):
        offset = partial.stat().st_size if partial.is_file() else 0
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        request = urllib.request.Request(url, headers=headers)
        try:
            with opener(request, timeout=timeout) as response:
                status = _response_status(response)
                if offset and status in (200, 206):
                    if status == 200:
                        partial.unlink(missing_ok=True)
                        offset = 0
                    elif status == 206:
                        content_range = _header(response, "Content-Range") or ""
                        if not content_range.startswith(f"bytes {offset}-"):
                            raise RuntimeError("服务器返回了错误的 Range 起点")
                elif offset and status == 416:
                    partial.unlink(missing_ok=True)
                    raise RuntimeError("服务器拒绝当前下载分片，已准备重新下载")
                elif status < 200 or status >= 300:
                    raise RuntimeError(f"下载源返回 HTTP {status}")

                content_length = _header(response, "Content-Length")
                expected_bytes = int(content_length) if content_length and content_length.isdigit() else None
                received = 0
                total_bytes = expected_size
                if total_bytes is None and expected_bytes is not None:
                    total_bytes = offset + expected_bytes
                started = clock()
                first_byte_at: float | None = None
                last_reported = offset
                last_report_bytes = offset
                last_report_time = started
                progress_completed_reported = False
                mode = "ab" if offset else "wb"
                reader = getattr(response, "read1", response.read)
                with partial.open(mode) as handle:
                    while True:
                        chunk = reader(1024 * 1024)
                        now = clock()
                        if not chunk:
                            break
                        if first_byte_at is None:
                            first_byte_at = now
                        handle.write(chunk)
                        received += len(chunk)
                        current = offset + received
                        completed = total_bytes is not None and current >= total_bytes
                        if completed or current - last_reported >= 16 * MEBIBYTE or now - last_report_time >= 2:
                            delta = now - last_report_time
                            speed = (current - last_report_bytes) / delta if delta > 0 else None
                            _write_download_progress(
                                current,
                                total_bytes,
                                complete=completed,
                                speed=speed,
                                elapsed=now - started,
                            )
                            progress_completed_reported = completed
                            last_reported = current
                            last_report_bytes = current
                            last_report_time = now
                        if fuse_active and not completed and first_byte_at is not None:
                            sampled = now - first_byte_at
                            if sampled >= SPEED_SAMPLE_SECONDS:
                                mbps = received / sampled
                                if mbps < minimum_bps:
                                    raise SlowSourceError(
                                        f"{url} 冷启动 {sampled:.0f} 秒仅 {format_bytes_per_second(received / sampled)}，"
                                        f"低于阈值 {format_bytes_per_second(minimum_bps)}",
                                        url=url,
                                        bytes_per_second=mbps,
                                    )
                if not progress_completed_reported:
                    _write_download_progress(
                        offset + received,
                        total_bytes,
                        complete=True,
                        elapsed=clock() - started,
                    )
                if expected_bytes is not None and received != expected_bytes:
                    raise RuntimeError(
                        "下载内容不完整：本次收到 "
                        f"{format_megabytes(received)}，应为 {format_megabytes(expected_bytes)}"
                    )

            if expected_size is not None and partial.stat().st_size > expected_size:
                partial.unlink(missing_ok=True)
                raise RuntimeError("下载文件超过资源锁声明的大小")
            if not file_matches(partial, expected_size=expected_size, expected_sha256=expected_sha256):
                # 完整响应但校验不符时不能继续追加，否则会把坏内容越积越多。
                partial.unlink(missing_ok=True)
                raise RuntimeError("下载文件校验失败：文件大小或 SHA256 不匹配")
            partial.replace(target)
            _remove_partial_files(target)
            return
        except SlowSourceError:
            # 慢源重试没有意义：直接交给上层换来源。
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 416:
                partial.unlink(missing_ok=True)
            last_error = exc
            if attempt >= attempts:
                break
            sleep(min(2 ** (attempt - 1), 8))
        except (OSError, urllib.error.URLError, http.client.IncompleteRead, ValueError, RuntimeError) as exc:
            last_error = exc
            if attempt >= attempts:
                break
            sleep(min(2 ** (attempt - 1), 8))
    raise RuntimeError(f"下载失败：{url}\n{last_error}") from last_error


def _download_parallel(
    url: str,
    target: Path,
    *,
    segments: int,
    expected_size: int | None,
    expected_sha256: str | None,
    timeout: int | float,
    opener: Callable,
    clock: Callable[[], float],
    allow_slow: bool,
) -> None:
    """分块并行下载；任一失败都会保留分片以便下次续传。"""

    assert expected_size is not None
    total = int(expected_size)
    segments = max(1, min(segments, total))  # 极端小文件时避免切出空分片
    partial = target.with_name(target.name + ".part")
    partial.unlink(missing_ok=True)
    paths = _segment_paths(target, segments)
    chunk = total // segments
    ranges: list[tuple[int, int]] = []
    for index in range(segments):
        start = index * chunk
        end = total - 1 if index == segments - 1 else start + chunk - 1
        ranges.append((start, end))

    print(f"分 {segments} 段并行下载（{format_megabytes(total)}）：{url}", flush=True)
    lock = threading.Lock()
    stop = threading.Event()
    progress = {"bytes": sum(min(p.stat().st_size, ranges[i][1] - ranges[i][0] + 1) for i, p in enumerate(paths) if p.is_file())}
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        start, end = ranges[index]
        path = paths[index]
        want = end - start + 1
        have = min(path.stat().st_size, want) if path.is_file() else 0
        if have >= want:
            return
        request = urllib.request.Request(url, headers={"Range": f"bytes={start + have}-{end}"})
        try:
            with opener(request, timeout=timeout) as response:
                status = _response_status(response)
                content_range = _header(response, "Content-Range") or ""
                if status != 206 or not content_range.startswith(f"bytes {start + have}-"):
                    raise _RangeUnsupported(f"服务器未按 Range 返回（HTTP {status}）")
                reader = getattr(response, "read1", response.read)
                with path.open("ab") as handle:
                    while not stop.is_set():
                        block = reader(SEGMENT_READ_SIZE)
                        if not block:
                            break
                        limit = want - have
                        if len(block) > limit:
                            block = block[:limit]
                        if not block:
                            break
                        handle.write(block)
                        have += len(block)
                        with lock:
                            progress["bytes"] += len(block)
                        if have >= want:
                            break
        except _RangeUnsupported:
            stop.set()
            errors.append(_RangeUnsupported(f"{url} 不支持 Range"))
        except BaseException as exc:  # noqa: BLE001 - 单段失败要终止整组
            stop.set()
            errors.append(exc)

    minimum_bps = minimum_bytes_per_second()
    fuse_active = speed_fuse_enabled() and not allow_slow
    started = clock()
    baseline = progress["bytes"]
    last_report_time = started
    pool = ThreadPoolExecutor(max_workers=segments)
    try:
        futures = [pool.submit(worker, index) for index in range(segments)]
        while not all(future.done() for future in futures):
            now = clock()
            if now - last_report_time >= 2:
                _write_download_progress(
                    progress["bytes"],
                    total,
                    complete=False,
                    speed=(progress["bytes"] - baseline) / max(now - started, 0.001),
                    elapsed=now - started,
                )
                last_report_time = now
            if fuse_active and now - started >= SPEED_SAMPLE_SECONDS:
                mbps = (progress["bytes"] - baseline) / max(now - started, 0.001)
                if mbps < minimum_bps:
                    stop.set()
                    raise SlowSourceError(
                        f"{url} 并行冷启动 {now - started:.0f} 秒仅 {format_bytes_per_second(mbps)}，"
                        f"低于阈值 {format_bytes_per_second(minimum_bps)}",
                        url=url,
                        bytes_per_second=mbps,
                    )
            time.sleep(0.2)
        for future in futures:
            future.result()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)

    if errors:
        raise errors[0] if isinstance(errors[0], _RangeUnsupported) else RuntimeError(f"分块下载失败：{errors[0]}")

    with partial.open("wb") as merged:
        for path in paths:
            with path.open("rb") as source:
                while True:
                    block = source.read(SEGMENT_READ_SIZE)
                    if not block:
                        break
                    merged.write(block)
    if expected_size is not None and partial.stat().st_size != expected_size:
        _remove_partial_files(target)
        raise RuntimeError(
            f"分块下载大小不符：{format_megabytes(partial.stat().st_size)} / {format_megabytes(expected_size)}"
        )
    if not file_matches(partial, expected_size=expected_size, expected_sha256=expected_sha256):
        _remove_partial_files(target)
        raise RuntimeError("下载文件校验失败：文件大小或 SHA256 不匹配")
    partial.replace(target)
    _remove_partial_files(target)
    _write_download_progress(total, total, complete=True, elapsed=clock() - started)


def _log_source_failure(index: int, total: int, source: str, error: Exception | None) -> None:
    reason = " ".join(str(error).split()) if error is not None else "未知错误"
    if len(reason) > 120:
        reason = reason[:117] + "…"
    print(f"来源 {index}/{total} 不可用（{reason}），正在切换到备用源……", flush=True)


def _retry_allow_slow(
    picked: SlowSourceError,
    target: Path,
    download_func: Callable,
    kwargs: dict,
) -> None:
    print(
        f"所有来源都低于 {format_bytes_per_second(minimum_bytes_per_second())}，"
        f"改为不限速下载 {picked.url}（会比较慢，请耐心等待）。",
        flush=True,
    )
    download_func(picked.url, target, allow_slow=True, **kwargs)


def _source_host(url: str) -> str:
    """只留主机名：日志里不必打整条 URL（太长且会换行）。"""

    if "://" not in url:
        return url
    return url.split("://", 1)[1].split("/", 1)[0]


def download_from_sources(
    sources: Iterable[str],
    target: Path,
    *,
    download_func: Callable = download_file,
    **kwargs,
) -> str:
    """按主源到备用源尝试下载，返回成功的源地址。

    所有来源都被慢源熔断拦下时，会挑实测最快的一个做"不限速兜底"，
    避免把"网慢"变成"装不上"。
    """

    ordered = [str(source) for source in sources if str(source)]
    if not ordered:
        raise ValueError("sources 不能为空")
    last_error: Exception | None = None
    slow: list[SlowSourceError] = []
    for index, source in enumerate(ordered, start=1):
        # 首字节可能要等几十秒（TTFB），没有这行用户会以为卡死了。
        if len(ordered) > 1:
            print(f"正在连接来源 {index}/{len(ordered)}：{_source_host(source)}……", flush=True)
        try:
            download_func(source, target, **kwargs)
            return source
        except SlowSourceError as exc:
            last_error = exc
            slow.append(exc)
        except Exception as exc:  # noqa: BLE001 - 每个来源失败后继续尝试备用源
            last_error = exc
        if index < len(ordered):
            _log_source_failure(index, len(ordered), source, last_error)
    if slow:
        picked = max(slow, key=lambda item: item.bytes_per_second)
        try:
            _retry_allow_slow(picked, Path(target), download_func, kwargs)
            return picked.url
        except Exception as exc:  # noqa: BLE001 - 兜底也失败才真正报错
            last_error = exc
    raise RuntimeError(f"所有资源来源均下载失败：{last_error}") from last_error



def _zip_cache_ok(
    target: Path,
    expected_size: int | None,
    expected_sha256: str | None,
) -> bool:
    """判断已有 ZIP 缓存是否同时满足大小、哈希和内部完整性。"""

    try:
        if not file_matches(target, expected_size=expected_size, expected_sha256=expected_sha256):
            return False
        with zipfile.ZipFile(target) as package:
            return package.testzip() is None
    except (OSError, zipfile.BadZipFile):
        return False


def ensure_zip_download_from_sources(
    sources: Iterable[str],
    target: Path,
    *,
    expected_size: int | None = None,
    expected_sha256: str | None = None,
    download_func: Callable = download_file,
    **kwargs,
) -> str:
    """按顺序尝试多个来源下载并验证 ZIP，返回实际成功的来源地址。

    与 :func:`ensure_zip_download` 的区别是上游全部失败时会继续尝试备用镜像，
    而不是立刻放弃——国内直连主源经常 404 或连接重置。
    """

    ordered_sources = [str(source) for source in sources if str(source)]
    if not ordered_sources:
        raise ValueError("sources 不能为空")
    target = Path(target)
    if target.is_file():
        if _zip_cache_ok(target, expected_size, expected_sha256):
            return ordered_sources[0]
        target.unlink(missing_ok=True)
    last_error: Exception | None = None
    slow: list[SlowSourceError] = []
    for index, source in enumerate(ordered_sources, start=1):
        # 首字节可能要等几十秒（TTFB），没有这行用户会以为卡死了。
        if len(ordered_sources) > 1:
            print(f"正在连接来源 {index}/{len(ordered_sources)}：{_source_host(source)}……", flush=True)
        try:
            download_func(
                source,
                target,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
                **kwargs,
            )
            if not _zip_cache_ok(target, expected_size, expected_sha256):
                raise RuntimeError(f"下载的压缩包无效：{target}")
            return source
        except SlowSourceError as exc:
            last_error = exc
            slow.append(exc)
            _remove_partial_files(target)
        except Exception as exc:  # noqa: BLE001 - 每个来源失败后继续尝试备用源
            last_error = exc
            target.unlink(missing_ok=True)
            _remove_partial_files(target)
        if index < len(ordered_sources):
            _log_source_failure(index, len(ordered_sources), source, last_error)
    if slow:
        picked = max(slow, key=lambda item: item.bytes_per_second)
        try:
            _retry_allow_slow(picked, target, download_func, {"expected_size": expected_size, "expected_sha256": expected_sha256, **kwargs})
            if not _zip_cache_ok(target, expected_size, expected_sha256):
                raise RuntimeError(f"下载的压缩包无效：{target}")
            return picked.url
        except Exception as exc:  # noqa: BLE001 - 兜底也失败才真正报错
            last_error = exc
            target.unlink(missing_ok=True)
            _remove_partial_files(target)
    raise RuntimeError(f"所有资源来源均下载失败：{last_error}") from last_error


def ensure_zip_download(
    url: str,
    target: Path,
    *,
    expected_size: int | None = None,
    expected_sha256: str | None = None,
    **kwargs,
) -> str:
    """下载并验证 ZIP；已有损坏缓存会自动删除并重新下载。"""

    return ensure_zip_download_from_sources(
        [url],
        target,
        expected_size=expected_size,
        expected_sha256=expected_sha256,
        **kwargs,
    )


def _safe_member_path(filename: str) -> str:
    normalized = filename.replace("\\", "/")
    if not normalized or "\x00" in normalized:
        raise RuntimeError(f"压缩包包含不安全路径：{filename}")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise RuntimeError(f"压缩包包含绝对路径：{filename}")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise RuntimeError(f"压缩包包含目录穿越路径：{filename}")
    return "/".join(part.lower() for part in parts)


def safe_extract_all(package: zipfile.ZipFile, destination: Path) -> None:
    """拒绝绝对路径、目录穿越、链接、重复成员和超大解压体积。"""

    destination = Path(destination)
    root = destination.resolve()
    seen: set[str] = set()
    total_size = 0
    for info in package.infolist():
        mode = (info.external_attr >> 16) & 0xFFFF
        if mode and stat.S_ISLNK(mode):
            raise RuntimeError(f"压缩包包含不安全链接：{info.filename}")
        normalized = _safe_member_path(info.filename)
        if normalized in seen:
            raise RuntimeError(f"压缩包包含重复路径：{info.filename}")
        seen.add(normalized)
        total_size += int(info.file_size)
        if total_size > MAX_UNCOMPRESSED_BYTES:
            raise RuntimeError("压缩包解压体积超过安全上限")
        output = (destination / info.filename.replace("\\", "/")).resolve()
        try:
            output.relative_to(root)
        except ValueError as exc:
            raise RuntimeError(f"压缩包包含不安全路径：{info.filename}") from exc
    destination.mkdir(parents=True, exist_ok=True)
    package.extractall(destination)
