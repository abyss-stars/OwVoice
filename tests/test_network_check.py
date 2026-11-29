from __future__ import annotations

from pathlib import Path

from scripts import network_check as nc

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _report_with_one_row(**row_kwargs) -> nc.Report:
    report = nc.Report(mode="GPU")
    report.rows.append(nc.Row(key="k", label="测试源", source="example.com", probe_url="https://example.com/x", **row_kwargs))
    return report


def test_display_width_counts_cjk_as_two_columns() -> None:
    assert nc.display_width("abc") == 3
    assert nc.display_width("中文") == 4
    assert nc.display_width("a中") == 3
    # 中文标签必须与等长英文标签占用同样的列宽，否则表格会歪
    assert nc.display_width(nc.pad("中文", 6)) == 6


def test_format_size_and_speed_and_estimate() -> None:
    assert nc.format_size(None) == "—"
    assert nc.format_size(512 * 1024) == "512 KB"
    assert nc.format_size(3 * 1024**3) == "3.0 GB"
    assert nc.format_speed(None) == "—"
    assert nc.format_speed(0.004) == "<0.01 MB/s"
    assert nc.format_speed(0.5) == "512 KB/s"
    assert nc.format_speed(12.5) == "12.5 MB/s"
    assert nc.format_estimate(None) == "—"
    assert nc.format_estimate(0.4) == "约 1 秒"
    assert nc.format_estimate(45) == "45 秒"
    assert nc.format_estimate(300) == "5.0 分"
    assert nc.format_estimate(7200) == "约 2.0 小时"


def test_build_report_uses_lock_sizes_and_expected_rows() -> None:
    report = nc.build_report(PROJECT_ROOT, mode="GPU")
    keys = [row.key for row in report.rows]
    assert keys[0] == "pypi"
    assert keys.count("torch") == 1
    assert len(keys) == len(set(keys)) or keys.count("g2pw") == 1
    by_key = {row.key: row for row in report.rows}

    # 体积必须来自资源锁，而不是猜的
    assert by_key["ffmpeg"].size_bytes == 111253802
    assert by_key["g2pw"].size_bytes == 588857174
    assert by_key["lid"].size_bytes == 131266198
    assert by_key["pretrained"].size_bytes > 1500 * 1024 * 1024
    # PyPI 余量要等其它行体积齐了才能算
    assert by_key["pypi"].size_bytes is None
    assert report.estimated_total_bytes > 0


def test_python_download_row_only_when_system_python_missing() -> None:
    plain = nc.build_report(PROJECT_ROOT, mode="GPU")
    assert not any(row.key == "python" for row in plain.rows)

    with_row = nc.build_report(PROJECT_ROOT, mode="GPU", python_download=True)
    row = next(item for item in with_row.rows if item.key == "python")
    assert row.size_bytes == int(20.9 * nc.MEBIBYTE)
    assert "仅缺失时下载" in row.note
    # 不抽样：抽样会让人误以为每次安装都要多下 21 MB
    assert row.probe_url == ""
    keys = [item.key for item in with_row.rows]
    assert keys.index("python") == keys.index("pypi") + 1


def test_python_download_row_is_not_measured() -> None:
    report = nc.build_report(PROJECT_ROOT, mode="GPU", python_download=True)
    calls: list[str] = []

    def fake_probe(url, *, timeout, budget_bytes):
        calls.append(url)
        return {"ok": True, "mbps": 9.0}

    nc.measure(report, probe_func=fake_probe, budget=100)
    row = next(item for item in report.rows if item.key == "python")
    assert row.mbps is None and row.failed is False
    assert all("python-build-standalone" not in url for url in calls)


def test_finalize_derives_pypi_remainder() -> None:
    report = nc.build_report(PROJECT_ROOT, mode="GPU")
    report.estimated_total_bytes = 6_442_450_944
    for row in report.rows:
        if row.key != "pypi" and row.size_bytes is None:
            row.size_bytes = 3_183_702_192
    nc.finalize(report)
    pypi = next(row for row in report.rows if row.key == "pypi")
    expected = 6_442_450_944 - sum(row.size_bytes or 0 for row in report.rows if row.key != "pypi")
    assert pypi.size_bytes == expected
    assert 0 < expected < 6_442_450_944


def test_measure_fills_speed_and_size_from_server() -> None:
    report = _report_with_one_row()

    def fake_probe(url, *, timeout, budget_bytes):
        return {"ok": True, "mbps": 12.0, "total_bytes": 3_000_000_000}

    nc.measure(report, probe_func=fake_probe, budget=10)
    row = report.rows[0]
    assert row.mbps == 12.0
    assert row.size_bytes == 3_000_000_000  # lock 没记录体积时用服务端总长度
    assert row.note == ""


def test_measure_does_not_override_lock_size() -> None:
    report = _report_with_one_row(size_bytes=111)

    def fake_probe(url, *, timeout, budget_bytes):
        return {"ok": True, "mbps": 5.0, "total_bytes": 999}

    nc.measure(report, probe_func=fake_probe, budget=10)
    assert report.rows[0].size_bytes == 111


def test_measure_retries_slow_row_and_keeps_the_better_sample() -> None:
    report = _report_with_one_row()
    samples = iter([0.2, 6.0])
    calls = []

    def fake_probe(url, *, timeout, budget_bytes):
        calls.append(1)
        return {"ok": True, "mbps": next(samples)}

    nc.measure(report, probe_func=fake_probe, budget=100)
    assert len(calls) == 2
    assert report.rows[0].mbps == 6.0


def test_measure_marks_dead_source_and_keeps_going() -> None:
    report = nc.Report(mode="GPU")
    report.rows.append(nc.Row(key="a", label="坏源", source="a.example", probe_url="https://a.example/x"))
    report.rows.append(nc.Row(key="b", label="好源", source="b.example", probe_url="https://b.example/x"))

    def fake_probe(url, *, timeout, budget_bytes):
        if "a.example" in url:
            return {"ok": False, "error": "连接被重置"}
        return {"ok": True, "mbps": 9.0}

    nc.measure(report, probe_func=fake_probe, budget=100)
    assert report.rows[0].failed is True
    assert report.rows[0].mbps is None
    assert "换源" in report.rows[0].note
    assert report.rows[1].mbps == 9.0
    assert any("坏源" in note for note in report.notes)


def test_measure_skips_rows_after_budget() -> None:
    report = nc.Report(mode="GPU")
    report.rows.append(nc.Row(key="a", label="A", source="a", probe_url="https://a/x"))
    report.rows.append(nc.Row(key="b", label="B", source="b", probe_url="https://b/x"))

    def fake_probe(url, *, timeout, budget_bytes):
        return {"ok": True, "mbps": 5.0}

    nc.measure(report, probe_func=fake_probe, budget=-1)
    assert report.skipped == 2
    assert all("体检超时" in row.note for row in report.rows)


def test_render_has_no_duplicate_rows_and_reports_total() -> None:
    report = nc.build_report(PROJECT_ROOT, mode="GPU")
    report.proxy = ""
    speeds = {"pypi": 16.0, "torch": 20.0, "pretrained": 3.0, "g2pw": 30.0, "ffmpeg": 3.0, "lid": 5.0, "nltk": 1.0}
    for row in report.rows:
        row.mbps = speeds[row.key]
    rendered = nc.render(report)
    lines = [line for line in rendered.splitlines() if "MB/s" in line or "KB/s" in line]
    # 每个资源只出现一次（曾经出现过往 rows 里重复 append 的回归）
    for key, label in (("torch", "torch"), ("g2pw", "G2PW 模型"), ("nltk", "NLTK 数据")):
        assert sum(1 for line in lines if label in line) == 1, key
    assert "合计" in rendered
    assert "直连" in rendered


def test_render_warns_about_slow_and_dead_sources() -> None:
    report = nc.Report(mode="GPU")
    report.rows.append(nc.Row(key="slow", label="慢源", source="s.example", probe_url="u", size_bytes=1024**3, mbps=0.2))
    rendered = nc.render(report)
    assert "偏慢" in rendered
    assert "-Mirror cn" in rendered

    report.rows[0].failed = True
    report.rows[0].mbps = None
    rendered = nc.render(report)
    assert "不可用" in rendered
    assert "自动切到备用源" in rendered
