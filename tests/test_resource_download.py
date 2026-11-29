import hashlib
import io
import re
import contextlib
import tempfile
import unittest
import zipfile
import urllib.error
from pathlib import Path
from unittest import mock

from scripts import resource_download as rd
from scripts.resource_download import (
    download_file,
    download_from_sources,
    ensure_zip_download,
    ensure_zip_download_from_sources,
    format_megabytes,
    safe_extract_all,
)


class FakeResponse:
    def __init__(self, body: bytes, *, status: int = 200, headers: dict[str, str] | None = None):
        self._body = io.BytesIO(body)
        self.status = status
        self.headers = headers or {"Content-Length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, size: int = -1) -> bytes:
        return self._body.read(size)


class ChunkedResponse:
    """按块返回固定内容，用来模拟"连得上但很慢"的源。"""

    def __init__(self, chunks: list[bytes], *, status: int = 200, headers: dict[str, str] | None = None):
        self._chunks = list(chunks)
        self.status = status
        self.headers = headers or {"Content-Length": str(sum(len(c) for c in chunks))}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, size: int = -1) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""


class TtyStdout:
    """伪 tty：进度行会带 \\r 且不换行，便于断言瞬时速度与 ETA。"""

    def __init__(self) -> None:
        self.parts: list[str] = []

    def isatty(self) -> bool:
        return True

    def write(self, text: str) -> None:
        self.parts.append(text)

    def flush(self) -> None:
        return None

    def value(self) -> str:
        return "".join(self.parts)


def make_range_opener(payload: bytes, *, ignore_range: bool = False):
    """按请求头里的 Range 返回对应切片，模拟支持断点/分段的服务器。"""

    def opener(request, timeout):
        if ignore_range:
            return FakeResponse(payload)
        header = request.get_header("Range") or ""
        match = re.match(r"bytes=(\d+)-(\d+)$", header)
        if not match:
            return FakeResponse(payload)
        start, end = int(match.group(1)), int(match.group(2))
        slice_ = payload[start : end + 1]
        return FakeResponse(
            slice_,
            status=206,
            headers={
                "Content-Length": str(len(slice_)),
                "Content-Range": f"bytes {start}-{end}/{len(payload)}",
            },
        )

    return opener


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ResourceDownloadTests(unittest.TestCase):
    def test_slow_source_trips_the_fuse(self):
        # 每读一块"过去 5 秒"，10 秒窗口内只有 3 KB：必须判定为慢源而不是慢慢下完。
        ticks = iter(index * 5.0 for index in range(1000))

        def opener(request, timeout):
            return ChunkedResponse([b"x" * 1024] * 50)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            with mock.patch.object(rd, "SPEED_SAMPLE_SECONDS", 10.0), mock.patch.object(
                rd, "FUSE_MIN_SOURCE_BYTES", 0
            ):
                with self.assertRaises(rd.SlowSourceError) as context:
                    download_file(
                        "https://slow.example/asset.bin",
                        target,
                        attempts=1,
                        expected_size=1024 * 1024,
                        opener=opener,
                        clock=lambda: next(ticks),
                    )
            self.assertLess(context.exception.bytes_per_second, 1024)
            self.assertFalse(target.exists())

    def test_fuse_can_be_disabled_for_whole_file(self):
        ticks = iter(index * 5.0 for index in range(1000))

        def opener(request, timeout):
            return ChunkedResponse([b"x" * 1024] * 4)

        payload = b"x" * 4096
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            with mock.patch.object(rd, "SPEED_SAMPLE_SECONDS", 1.0), mock.patch.object(
                rd, "FUSE_MIN_SOURCE_BYTES", 0
            ):
                download_file(
                    "https://slow.example/asset.bin",
                    target,
                    attempts=1,
                    expected_size=len(payload),
                    expected_sha256=digest(payload),
                    opener=opener,
                    clock=lambda: next(ticks),
                    allow_slow=True,
                )
            self.assertEqual(target.read_bytes(), payload)

    def test_all_sources_slow_falls_back_to_unthrottled_retry(self):
        calls: list[tuple[str, bool]] = []

        def fake_download(url, target, **kwargs):
            calls.append((url, bool(kwargs.get("allow_slow"))))
            if kwargs.get("allow_slow"):
                Path(target).write_bytes(b"ok")
                return
            speed = 100.0 if "a.example" in url else 500.0
            raise rd.SlowSourceError("too slow", url=url, bytes_per_second=speed)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            selected = download_from_sources(
                ["https://a.example/1.bin", "https://b.example/2.bin"],
                target,
                download_func=fake_download,
            )
            self.assertEqual(selected, "https://b.example/2.bin")
            self.assertEqual(calls[-1], ("https://b.example/2.bin", True))
            self.assertEqual(target.read_bytes(), b"ok")

    def test_parallel_download_merges_segments(self):
        payload = bytes(range(256)) * 40  # 10240 字节
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            with mock.patch.object(rd, "PARALLEL_MIN_BYTES", 1):
                download_file(
                    "https://mirror.example/asset.bin",
                    target,
                    attempts=1,
                    expected_size=len(payload),
                    expected_sha256=digest(payload),
                    opener=make_range_opener(payload),
                    segments=4,
                )
            self.assertEqual(target.read_bytes(), payload)
            leftovers = list(Path(directory).glob("asset.bin.part*"))
            self.assertEqual(leftovers, [])

    def test_parallel_falls_back_when_server_ignores_range(self):
        payload = b"x" * 5000
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            with mock.patch.object(rd, "PARALLEL_MIN_BYTES", 1):
                download_file(
                    "https://mirror.example/asset.bin",
                    target,
                    attempts=1,
                    expected_size=len(payload),
                    expected_sha256=digest(payload),
                    opener=make_range_opener(payload, ignore_range=True),
                    segments=3,
                )
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(list(Path(directory).glob("asset.bin.part*")), [])

    def test_progress_reports_speed_and_eta_on_tty(self):
        payload = b"y" * (4 * 1024 * 1024)
        ticks = iter(index * 3.0 for index in range(1000))
        stdout = TtyStdout()

        def opener(request, timeout):
            return ChunkedResponse([payload[index : index + 1024 * 1024] for index in range(0, len(payload), 1024 * 1024)])

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            with mock.patch.object(rd.sys, "stdout", stdout):
                download_file(
                    "https://mirror.example/asset.bin",
                    target,
                    attempts=1,
                    expected_size=len(payload),
                    expected_sha256=digest(payload),
                    opener=opener,
                    clock=lambda: next(ticks),
                )
            rendered = stdout.value()
            self.assertRegex(rendered, r"(KB|MB)/s")
            self.assertIn("剩余约", rendered)

    def test_download_progress_uses_megabytes_instead_of_raw_bytes(self):
        payload = b"x" * (2 * 1024 * 1024)

        def opener(request, timeout):
            return FakeResponse(payload)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                download_file(
                    "https://primary.example/asset.bin",
                    target,
                    attempts=1,
                    expected_size=len(payload),
                    expected_sha256=digest(payload),
                    opener=opener,
                )
            rendered = output.getvalue()
            self.assertIn("2.0 MB / 2.0 MB", rendered)
            self.assertEqual(rendered.count("下载进度："), 1)
            self.assertNotIn("2097152 字节", rendered)
            self.assertEqual(format_megabytes(len(payload)), "2.0 MB")

    def test_resume_uses_range_and_finishes_atomically(self):
        payload = b"OwVoice resource payload"
        requests = []

        def opener(request, timeout):
            requests.append(request.get_header("Range"))
            offset = len(b"OwVoice ")
            return FakeResponse(
                payload[offset:],
                status=206,
                headers={
                    "Content-Length": str(len(payload) - offset),
                    "Content-Range": f"bytes {offset}-{len(payload) - 1}/{len(payload)}",
                },
            )

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            target.with_name("asset.bin.part").write_bytes(b"OwVoice ")
            download_file(
                "https://primary.example/asset.bin",
                target,
                attempts=1,
                expected_size=len(payload),
                expected_sha256=digest(payload),
                opener=opener,
            )
            self.assertEqual(requests, ["bytes=8-"])
            self.assertEqual(target.read_bytes(), payload)
            self.assertFalse(target.with_name("asset.bin.part").exists())

    def test_range_unsupported_restarts_without_duplicate_bytes(self):
        payload = b"complete payload"
        requests = []

        def opener(request, timeout):
            requests.append(request.get_header("Range"))
            return FakeResponse(payload, status=200)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            target.with_name("asset.bin.part").write_bytes(b"stale")
            download_file(
                "https://primary.example/asset.bin",
                target,
                attempts=1,
                expected_size=len(payload),
                expected_sha256=digest(payload),
                opener=opener,
            )
            self.assertEqual(requests, ["bytes=5-"])
            self.assertEqual(target.read_bytes(), payload)

    def test_range_not_satisfiable_discards_partial_and_retries_from_zero(self):
        payload = b"fresh payload"
        calls = []

        def opener(request, timeout):
            calls.append(request.get_header("Range"))
            if len(calls) == 1:
                raise urllib.error.HTTPError(request.full_url, 416, "range", {}, None)
            return FakeResponse(payload)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            target.with_name("asset.bin.part").write_bytes(b"stale")
            download_file(
                "https://primary.example/asset.bin",
                target,
                attempts=2,
                expected_size=len(payload),
                expected_sha256=digest(payload),
                opener=opener,
                sleep=lambda _seconds: None,
            )
            self.assertEqual(calls, ["bytes=5-", None])
            self.assertEqual(target.read_bytes(), payload)

    def test_corrupt_zip_cache_is_removed_and_redownloaded(self):
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("resource.txt", "ok")
        payload = archive_bytes.getvalue()

        def opener(request, timeout):
            return FakeResponse(payload)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "resource.zip"
            target.write_bytes(b"not a zip")
            ensure_zip_download(
                "https://primary.example/resource.zip",
                target,
                expected_size=len(payload),
                expected_sha256=digest(payload),
                opener=opener,
            )
            with zipfile.ZipFile(target) as archive:
                self.assertEqual(archive.read("resource.txt"), b"ok")

    def test_zip_download_falls_back_to_mirror(self):
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("resource.txt", "ok")
        payload = archive_bytes.getvalue()
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            if request.full_url.endswith("primary.zip"):
                raise urllib.error.HTTPError(request.full_url, 404, "gone", {}, None)
            return FakeResponse(payload)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "resource.zip"
            selected = ensure_zip_download_from_sources(
                ["https://primary.example/primary.zip", "https://mirror.example/mirror.zip"],
                target,
                attempts=1,
                expected_size=len(payload),
                expected_sha256=digest(payload),
                opener=opener,
            )
            self.assertEqual(selected, "https://mirror.example/mirror.zip")
            self.assertEqual(calls, ["https://primary.example/primary.zip", "https://mirror.example/mirror.zip"])
            with zipfile.ZipFile(target) as archive:
                self.assertEqual(archive.read("resource.txt"), b"ok")

    def test_zip_download_raises_when_every_source_fails(self):
        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 404, "gone", {}, None)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "resource.zip"
            with self.assertRaises(RuntimeError):
                ensure_zip_download_from_sources(
                    ["https://a.example/a.zip", "https://b.example/b.zip"],
                    target,
                    attempts=1,
                    opener=opener,
                )
            self.assertFalse(target.exists())

    def test_zip_download_rejects_mirror_payload_with_wrong_hash(self):
        good = io.BytesIO()
        with zipfile.ZipFile(good, "w") as archive:
            archive.writestr("resource.txt", "ok")
        good_payload = good.getvalue()
        bad = io.BytesIO()
        with zipfile.ZipFile(bad, "w") as archive:
            archive.writestr("resource.txt", "tampered")
        bad_payload = bad.getvalue()

        def opener(request, timeout):
            if request.full_url.endswith("primary.zip"):
                raise OSError("primary unavailable")
            return FakeResponse(bad_payload)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "resource.zip"
            with self.assertRaises(RuntimeError):
                ensure_zip_download_from_sources(
                    ["https://primary.example/primary.zip", "https://mirror.example/mirror.zip"],
                    target,
                    attempts=1,
                    expected_size=len(good_payload),
                    expected_sha256=digest(good_payload),
                    opener=opener,
                )
            # 镜像投毒不能留下目标文件。
            self.assertFalse(target.exists())

    def test_primary_failure_falls_back_to_mirror(self):
        payload = b"mirror payload"
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            if request.full_url.endswith("primary.bin"):
                raise OSError("primary unavailable")
            return FakeResponse(payload)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            selected = download_from_sources(
                [
                    "https://primary.example/primary.bin",
                    "https://mirror.example/mirror.bin",
                ],
                target,
                attempts=1,
                expected_size=len(payload),
                expected_sha256=digest(payload),
                opener=opener,
            )
            self.assertEqual(selected, "https://mirror.example/mirror.bin")
            self.assertEqual(calls, [
                "https://primary.example/primary.bin",
                "https://mirror.example/mirror.bin",
            ])
            self.assertEqual(target.read_bytes(), payload)

    def test_size_or_hash_mismatch_leaves_no_final_target(self):
        payload = b"wrong payload"

        def opener(request, timeout):
            return FakeResponse(payload)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.bin"
            with self.assertRaises(RuntimeError):
                download_file(
                    "https://primary.example/asset.bin",
                    target,
                    attempts=1,
                    expected_size=len(payload) + 1,
                    expected_sha256=digest(payload),
                    opener=opener,
                )
            self.assertFalse(target.exists())
            self.assertFalse(target.with_name("asset.bin.part").exists())

    def test_safe_extract_rejects_duplicates_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            duplicate = root / "duplicate.zip"
            with zipfile.ZipFile(duplicate, "w") as archive:
                archive.writestr("same.txt", "one")
                archive.writestr("same.txt", "two")
            with zipfile.ZipFile(duplicate) as archive:
                with self.assertRaises(RuntimeError):
                    safe_extract_all(archive, root / "duplicate-out")

            symlink = root / "symlink.zip"
            info = zipfile.ZipInfo("link")
            info.create_system = 3
            info.external_attr = (0o120777 << 16) | 0xA000
            with zipfile.ZipFile(symlink, "w") as archive:
                archive.writestr(info, "outside.txt")
            with zipfile.ZipFile(symlink) as archive:
                with self.assertRaises(RuntimeError):
                    safe_extract_all(archive, root / "symlink-out")


if __name__ == "__main__":
    unittest.main()
