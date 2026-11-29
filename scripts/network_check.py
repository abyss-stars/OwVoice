"""安装前网络体检：抽样各资源来源，给出实测速度与预计耗时。

设计要点：

* 每个来源只取 ``PROBE_BYTES``（2 MB）做抽样，避免体检本身变成下载；
* 体积取自权威来源——资源锁的 ``archive.size_bytes`` / ``installed_files``，
  torch 取自 ``uv.lock`` 里当前平台的那条 wheel，不靠猜；
* PyPI 其余依赖的体积用 ``environment-spec.json`` 的总量减去已知资源，
  并在表格里标注为估算；
* 输出是给人看的，所以按东亚字符宽度对齐，而不是 ``str.ljust``。

只依赖标准库，可在任何 CPython 上运行（安装早期可能就是系统 Python）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:  # 子进程 stdout 是管道时 Python 默认块缓冲，进度会攒到进程退出才出现。
    sys.stdout.reconfigure(line_buffering=True)
except (AttributeError, ValueError):  # 老版本或已重定向到不可配置的流
    pass

from pick_mirror import (  # noqa: E402
    OFFICIAL_TORCH_PREFIXES,
    PLAN_RELATIVE_PATH,
    PYPI_OFFICIAL_PREFIX,
    find_probe_wheel,
    probe,
    system_proxy,
)
from resource_lock import index_resources, load_resource_lock, ordered_sources  # noqa: E402

MEBIBYTE = 1024 * 1024
GIBIBYTE = 1024 * MEBIBYTE
PROBE_BYTES = 1536 * 1024
PROBE_TIMEOUT = 3.0
TOTAL_BUDGET_SECONDS = 40.0
# 单次抽样很容易被瞬时拥塞或本地代理缓存带偏：偏慢的行再采一次、取较优值，
# 避免把"一时抖动"报成"要装三小时"。
RETRY_BELOW_MBPS = 2.0
SLOW_MBPS = 1.0
CJK_EAST_ASIAN = {"W", "F"}


@dataclass
class Row:
    key: str
    label: str
    source: str
    probe_url: str = ""
    size_bytes: int | None = None
    mbps: float | None = None
    note: str = ""
    failed: bool = False

    @property
    def seconds(self) -> float | None:
        if self.size_bytes is None or not self.mbps:
            return None
        return self.size_bytes / (self.mbps * MEBIBYTE)


@dataclass
class Report:
    rows: list[Row] = field(default_factory=list)
    proxy: str = ""
    mode: str = "GPU"
    mirror_mode: str = ""
    skipped: int = 0
    notes: list[str] = field(default_factory=list)
    estimated_total_bytes: int = 0
    pypi_row: Row | None = None

    @property
    def total_bytes(self) -> int:
        return sum(row.size_bytes or 0 for row in self.rows)

    @property
    def total_seconds(self) -> float | None:
        usable = [row.seconds for row in self.rows if row.seconds is not None]
        if not usable:
            return None
        return sum(usable)


def display_width(text: str) -> int:
    """东亚宽字符按 2 列计算，用于表格对齐。"""

    return sum(2 if unicodedata.east_asian_width(char) in CJK_EAST_ASIAN else 1 for char in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def pad_left(text: str, width: int) -> str:
    return " " * max(0, width - display_width(text)) + text


def format_size(size_bytes: int | None) -> str:
    if not size_bytes:
        return "—"
    if size_bytes >= GIBIBYTE:
        return f"{size_bytes / GIBIBYTE:.1f} GB"
    if size_bytes >= MEBIBYTE:
        return f"{size_bytes / MEBIBYTE:.0f} MB"
    return f"{max(1, round(size_bytes / 1024))} KB"


def format_speed(mbps: float | None) -> str:
    if mbps is None:
        return "—"
    if mbps < 0.01:
        return "<0.01 MB/s"
    if mbps < 1:
        return f"{mbps * 1024:.0f} KB/s"
    return f"{mbps:.1f} MB/s"


def format_estimate(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 1:
        return "约 1 秒"
    if seconds < 90:
        return f"{seconds:.0f} 秒"
    if seconds < 3600:
        return f"{seconds / 60:.1f} 分"
    return f"约 {seconds / 3600:.1f} 小时"


def host_label(url: str) -> str:
    if "://" not in url:
        return url
    host = url.split("://", 1)[1].split("/", 1)[0]
    # gh-proxy 这类前缀型镜像，真正干活的是后半段域名，保留前半段更有辨识度。
    return host


def _read_plan(project_root: Path) -> dict:
    try:
        return json.loads((project_root / PLAN_RELATIVE_PATH).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _rewrite_torch_url(url: str, torch_plan: dict) -> str:
    base = str(torch_plan.get("base") or "")
    if not base:
        return url
    for prefix in OFFICIAL_TORCH_PREFIXES:
        if url.startswith(prefix):
            return base + url[len(prefix):]
    return url


def _torch_wheel(lock_text: str, flavor: str) -> str | None:
    """从 lock 里取出当前平台的 torch wheel URL（lock 不记录 size，体积靠探测拿）。"""

    pattern = re.compile(
        r'url = "(https://[^"]*?torch-2\.7\.0%2B'
        + re.escape(flavor)
        + r'-cp310-cp310-win_amd64\.whl)"'
    )
    match = pattern.search(lock_text)
    return match.group(1) if match else None


def _pretrained_size(resource: dict, *, with_training: bool) -> int:
    total = 0
    for item in resource["installed_files"]:
        required_for = item.get("required_for")
        if not with_training and required_for and "training" in required_for:
            continue
        total += int(item["size_bytes"])
    return total


def build_report(
    project_root: Path, *, mode: str = "GPU", with_training: bool = False, python_download: bool = False
) -> Report:
    """按资源锁与镜像计划组装待体检的目标（不做任何网络请求）。"""

    project_root = project_root.resolve()
    lock = load_resource_lock(project_root / "resource-lock.json")
    resources = index_resources(lock)
    plan = _read_plan(project_root)
    prefer_mirror = str(plan.get("mode") or "") == "cn"
    report = Report(proxy=system_proxy(), mode=mode.upper(), mirror_mode=str(plan.get("mode") or ""))

    ffmpeg = resources["ffmpeg-9.0.1-essentials"]
    g2pw = resources["g2pw-1.1"]
    lid = resources["fasttext-lid-176"]
    pretrained = resources["gpt-sovits-pretrained"]
    nltk_resources = [resource for resource in lock["resources"] if str(resource["id"]).startswith("nltk-")]

    # 顺序即安装时的实际顺序：先装依赖，再拉模型资源。
    try:
        from download_pretrained import pretrained_endpoints  # 延迟导入：只为了拿到权威顺序

        endpoints = pretrained_endpoints(prefer_mirror=prefer_mirror)
    except Exception:  # noqa: BLE001 - 体检不能因为拿不到顺序就崩
        endpoints = ordered_sources(pretrained, prefer_mirror=prefer_mirror)
    endpoint = endpoints[0] if endpoints else "https://huggingface.co"
    revision = str(pretrained["revision"])

    flavor = "cpu" if mode.upper() == "CPU" else "cu128"
    try:
        lock_text = (project_root / "uv.lock").read_text(encoding="utf-8")
    except OSError:
        lock_text = ""

    try:
        spec = json.loads((project_root / "environment-spec.json").read_text(encoding="utf-8"))
        estimated = spec.get("estimated_download_bytes", {})
        report.estimated_total_bytes = int(estimated.get("gpu" if mode.upper() == "GPU" else "cpu", 0))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        report.estimated_total_bytes = 0

    # PyPI 其余依赖的体积要在拿齐其它资源体积之后做差，所以先占位。
    pypi_plan = plan.get("pypi") or {}
    probe_wheel = find_probe_wheel(lock_text) if lock_text else None
    if probe_wheel and pypi_plan.get("packages") and probe_wheel.startswith(PYPI_OFFICIAL_PREFIX):
        pypi_url = str(pypi_plan["packages"]) + probe_wheel[len(PYPI_OFFICIAL_PREFIX):]
        pypi_source = host_label(str(pypi_plan.get("index") or pypi_url))
    else:
        pypi_url = probe_wheel or "https://pypi.org/simple/"
        pypi_source = "pypi.org"
    report.pypi_row = Row(
        key="pypi",
        label="PyPI 其余依赖",
        source=pypi_source,
        probe_url=pypi_url,
        size_bytes=None,
        note="估算",
    )
    report.rows.append(report.pypi_row)

    if python_download:
        # 只在系统里没有兼容 CPython 3.10 时才会真的下载，所以不抽样：
        # 抽样反而会让人以为"每次安装都要多下 21 MB"。
        report.rows.append(
            Row(
                key="python",
                label="CPython 3.10",
                source=host_label(str(plan.get("python_mirror") or "https://github.com/astral-sh/python-build-standalone")),
                size_bytes=int(20.9 * MEBIBYTE),
                note="仅缺失时下载",
            )
        )

    torch_url = _torch_wheel(lock_text, flavor) if lock_text else None
    if torch_url:
        report.rows.append(
            Row(
                key="torch",
                label=f"torch ({flavor})",
                source=host_label(_rewrite_torch_url(torch_url, plan.get("torch") or {})),
                probe_url=_rewrite_torch_url(torch_url, plan.get("torch") or {}),
            )
        )

    report.rows.append(
        Row(
            key="pretrained",
            label="GPT-SoVITS 预训练",
            source=host_label(endpoint),
            probe_url=f"{endpoint.rstrip('/')}/{pretrained['repo_id']}/resolve/{revision}/s1v3.ckpt",
            size_bytes=_pretrained_size(pretrained, with_training=with_training),
        )
    )
    report.rows.append(
        Row(
            key="g2pw",
            label="G2PW 模型",
            source=host_label(ordered_sources(g2pw, prefer_mirror=prefer_mirror)[0]),
            probe_url=ordered_sources(g2pw, prefer_mirror=prefer_mirror)[0],
            size_bytes=int(g2pw["archive"]["size_bytes"]),
        )
    )
    report.rows.append(
        Row(
            key="ffmpeg",
            label="ffmpeg",
            source=host_label(ordered_sources(ffmpeg, prefer_mirror=prefer_mirror)[0]),
            probe_url=ordered_sources(ffmpeg, prefer_mirror=prefer_mirror)[0],
            size_bytes=int(ffmpeg["archive"]["size_bytes"]),
        )
    )
    report.rows.append(
        Row(
            key="lid",
            label="fastText 语言模型",
            source=host_label(ordered_sources(lid, prefer_mirror=prefer_mirror)[0]),
            probe_url=ordered_sources(lid, prefer_mirror=prefer_mirror)[0],
            size_bytes=int(lid["archive"]["size_bytes"]),
            note="可选",
        )
    )
    if nltk_resources:
        first = nltk_resources[0]
        report.rows.append(
            Row(
                key="nltk",
                label="NLTK 数据",
                source=host_label(ordered_sources(first, prefer_mirror=prefer_mirror)[0]),
                probe_url=ordered_sources(first, prefer_mirror=prefer_mirror)[0],
                size_bytes=sum(int(resource["archive"]["size_bytes"]) for resource in nltk_resources),
            )
        )
    return report


def finalize(report: Report) -> Report:
    """探测后用已知体积推算 PyPI 余量（环境规范总量 - 其它已知资源）。"""

    if report.pypi_row is None or not report.estimated_total_bytes:
        return report
    others = [row for row in report.rows if row is not report.pypi_row]
    if any(row.size_bytes is None for row in others):
        # 有资源体积未知（例如 torch 探测失败）时，做差会把它的体积错算进 PyPI。
        report.pypi_row.note = "估算（有资源体积未知）"
        return report
    known = sum(row.size_bytes or 0 for row in others)
    remainder = report.estimated_total_bytes - known
    if remainder > 0:
        report.pypi_row.size_bytes = remainder
    return report


def measure(report: Report, *, probe_func=probe, budget: float = TOTAL_BUDGET_SECONDS) -> Report:
    """逐行抽样；偏慢的行补一次采样取较优值；超出总预算的行标记为跳过。"""

    started = time.monotonic()

    def remaining() -> float:
        return budget - (time.monotonic() - started)

    for row in report.rows:
        if not row.probe_url:
            continue
        if remaining() <= 0:
            report.skipped += 1
            row.note = (row.note + " " if row.note else "") + "体检超时，未测"
            continue
        result = probe_func(row.probe_url, timeout=PROBE_TIMEOUT, budget_bytes=PROBE_BYTES)
        if not result.get("ok"):
            row.mbps = None
            row.failed = True
            detail = str(result.get("error") or f"HTTP {result.get('status')}")
            row.note = (row.note + " " if row.note else "") + "不可用，将换源"
            report.notes.append(f"{row.label}：{detail}")
            continue
        row.mbps = float(result.get("mbps") or 0.0)
        if row.size_bytes is None and result.get("total_bytes"):
            # lock 不记录体积的产物（如 torch）以服务端返回的总长度为准。
            row.size_bytes = int(result["total_bytes"])
        if row.mbps < RETRY_BELOW_MBPS and remaining() > PROBE_TIMEOUT:
            retry = probe_func(row.probe_url, timeout=PROBE_TIMEOUT, budget_bytes=PROBE_BYTES)
            if retry.get("ok"):
                row.mbps = max(row.mbps, float(retry.get("mbps") or 0.0))
                if row.size_bytes is None and retry.get("total_bytes"):
                    row.size_bytes = int(retry["total_bytes"])
    return report


def render(report: Report) -> str:
    """渲染成终端表格（体积/速度右对齐，中文标签按双宽计算）。"""

    headers = ("资源", "来源", "体积", "实测", "预计")
    cells = [
        (row.label, row.source, format_size(row.size_bytes), "不可用" if row.failed else format_speed(row.mbps), format_estimate(row.seconds))
        for row in report.rows
    ]
    widths = [display_width(header) for header in headers]
    for line in cells:
        for index, value in enumerate(line):
            widths[index] = max(widths[index], display_width(value))
    rule = "─" * (sum(widths) + 8)

    def compose(parts: tuple[str, ...]) -> str:
        return (
            pad(parts[0], widths[0])
            + "  "
            + pad(parts[1], widths[1])
            + "  "
            + pad_left(parts[2], widths[2])
            + "  "
            + pad_left(parts[3], widths[3])
            + "  "
            + parts[4]
        )

    lines: list[str] = [compose(headers), rule]
    for row, line in zip(report.rows, cells):
        rendered = compose(line)
        if row.note:
            rendered += f"  （{row.note}）"
        lines.append(rendered)
    lines.append(rule)
    lines.append(compose(("合计", "", format_size(report.total_bytes), "", format_estimate(report.total_seconds))))

    slow = [row for row in report.rows if row.mbps is not None and row.mbps < SLOW_MBPS]
    dead = [row for row in report.rows if row.failed]
    if dead:
        lines.append("")
        lines.append("有来源不可用：" + "、".join(row.label for row in dead) + "；安装时会自动切到备用源。")
    if slow and not dead:
        lines.append("")
        detail = "、".join(f"{row.label} {format_speed(row.mbps)}" for row in slow)
        if report.mirror_mode == "cn":
            # 已经在用镜像了，再建议「强制走镜像」只会让人困惑；
            # ffmpeg / NLTK 的 CN 镜像就是 gh-proxy 公共代理，本来就这个速度。
            lines.append(
                f"有来源偏慢（< 1 MB/s）：{detail}；它们已经在用镜像（gh-proxy 公共代理），"
                "国内没有更快的替代，可以继续等待。"
            )
        else:
            lines.append(
                f"有来源偏慢（< 1 MB/s）：{detail}；可设置 OWVOICE_MIRROR=cn 后重跑 setup.bat，"
                "或直接运行 scripts\\setup_v2.ps1 -Mirror cn。"
            )
    if report.skipped:
        lines.append(f"{report.skipped} 项因体检超时未测（不影响安装）。")
    lines.append("")
    lines.append("链路：" + (f"经系统代理 {report.proxy}" if report.proxy else "直连（未检测到代理）"))
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--mode", default="GPU", choices=["CPU", "GPU", "cpu", "gpu"])
    parser.add_argument("--with-training", action="store_true")
    parser.add_argument("--python-download", action="store_true", help="系统缺少 CPython 3.10，会多下载一份托管解释器")
    parser.add_argument("--json", action="store_true", help="输出 JSON 而不是表格")
    args = parser.parse_args(argv)

    report = build_report(
        args.project_root, mode=args.mode, with_training=args.with_training, python_download=args.python_download
    )
    measure(report)
    finalize(report)
    if args.json:
        payload = {
            "mode": report.mode,
            "proxy": report.proxy,
            "total_bytes": report.total_bytes,
            "total_seconds": report.total_seconds,
            "rows": [
                {
                    "key": row.key,
                    "label": row.label,
                    "source": row.source,
                    "size_bytes": row.size_bytes,
                    "mbps": row.mbps,
                    "seconds": row.seconds,
                    "note": row.note,
                }
                for row in report.rows
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
