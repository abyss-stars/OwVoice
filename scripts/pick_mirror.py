"""探测 PyPI / PyTorch 镜像链路，并生成 ``uv`` 可直接使用的镜像工程。

安装器在同步依赖之前调用两个子命令：

* ``decide``  探测官方源与国内镜像的吞吐，把结论写入 ``.cache/mirror-plan.json``。
* ``prepare`` 依据该计划把 ``pyproject.toml`` 与**改写后的** ``uv.lock``
  复制到 ``.runtime/uv-mirror/``，供 ``uv sync --project`` 使用。

为什么要改写 lock：``uv sync --frozen`` 严格按 ``uv.lock`` 里记录的绝对
wheel URL 下载，``--default-index`` / ``--index`` 对它**无效**（已在
uv 0.12.12 上实测：改用 ``--default-index`` 后仍然请求
``files.pythonhosted.org``）。因此想让依赖走镜像，只能把 URL 落到 lock 上。

安全性：``--frozen`` 仍然用 lock 里的 SHA256 校验每个 wheel，所以改写只影响
"从哪里取"，不影响"取到什么"。镜像提供的是同一批字节。

只依赖标准库——``decide`` 可能在任何 Python 环境里运行（含刚创建的空 venv）。
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

MEBIBYTE = 1024 * 1024
PROBE_BUDGET_BYTES = 2 * MEBIBYTE
PROBE_TIMEOUT = 5.0
OFFICIAL_FAST_MBPS = 8.0
MIRROR_MIN_MBPS = 0.5
PLAN_SCHEMA = 1
PLAN_RELATIVE_PATH = Path(".cache") / "mirror-plan.json"
MIRROR_PROJECT_RELATIVE_PATH = Path(".runtime") / "uv-mirror"

# 顺序即优先级：越靠前越先被认为"更适合国内链路"。
PYPI_MIRRORS: tuple[dict[str, str], ...] = (
    {
        "name": "ustc",
        "index": "https://mirrors.ustc.edu.cn/pypi/simple",
        "packages": "https://mirrors.ustc.edu.cn/pypi/packages/",
    },
    {
        "name": "tuna",
        "index": "https://pypi.tuna.tsinghua.edu.cn/simple",
        "packages": "https://pypi.tuna.tsinghua.edu.cn/packages/",
    },
    {
        "name": "tencent",
        "index": "https://mirrors.cloud.tencent.com/pypi/simple",
        "packages": "https://mirrors.cloud.tencent.com/pypi/packages/",
    },
)
# 探测必须打在**静态 wheel 文件**上：``/simple/xxx/`` 这类索引页由服务端
# 动态生成，耗时主要来自 TTFB 与页面生成，官方源和镜像差不了几倍；而真正的
# wheel 下载在无代理链路上能差三个数量级（实测 0.05 MB/s vs 25 MB/s）。
# 因此直接拿 uv.lock 里已锁定的某个 wheel 做探针，测的就是真实工作量。
PROBE_MIN_BYTES = 256 * 1024
PROBE_MAX_BYTES = 16 * 1024 * 1024
OFFICIAL_PYPI_PROBE_PREFIX = "https://files.pythonhosted.org/packages/"

TORCH_MIRRORS: tuple[dict[str, str], ...] = (
    {"name": "nju", "base": "https://mirrors.nju.edu.cn/pytorch/whl/"},
    {"name": "sjtu", "base": "https://mirror.sjtu.edu.cn/pytorch-wheels/"},
)
OFFICIAL_TORCH_PREFIXES = (
    "https://download-r2.pytorch.org/whl/",
    "https://download.pytorch.org/whl/",
)
PYPI_OFFICIAL_PREFIX = "https://files.pythonhosted.org/packages/"
# 没有系统 CPython 3.10 时，uv 会从 python-build-standalone 的 GitHub Release
# 下载托管解释器；国内直连约 29 秒 / 0.7 MB/s，走代理可到数秒。
PYTHON_DOWNLOAD_MIRROR = (
    "https://gh-proxy.com/https://github.com/astral-sh/python-build-standalone/releases/download"
)

USER_AGENT = "OwVoice-setup-mirror/1.0"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _proxy_url() -> str:
    """返回当前生效的系统/环境代理（去掉凭据），没有则返回空串。

    ``urllib`` 会同时读取环境变量与 Windows 注册表代理，而这正是
    ``download_pretrained.py`` / ``download_nltk_data.py`` 真实使用的路径，
    所以探测必须走同一条路：有代理的用户本来就快，不该再被导去镜像。
    """

    proxies = urllib.request.getproxies()
    for key in ("https", "http", "all"):
        value = proxies.get(key)
        if value:
            candidate = value if "://" in value else "http://" + value
            parts = urlsplit(candidate)
            return f"{parts.scheme}://{parts.hostname}:{parts.port}" if parts.hostname else ""
    return ""


def _build_opener(ignore_proxy: bool):
    if ignore_proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _header(response, name: str) -> str | None:
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    value = headers.get(name)
    return str(value) if value is not None else None


def _response_total(content_range: str | None, content_length: str | None, status: int) -> int | None:
    """从 ``Content-Range`` / ``Content-Length`` 推断文件总字节数。"""

    if content_range:
        _, _, total = content_range.partition("/")
        if total.isdigit():
            return int(total)
    if status == 200 and content_length and content_length.isdigit():
        return int(content_length)
    return None


def system_proxy() -> str:
    """对外暴露当前生效的代理（去掉凭据），供网络体检展示。"""

    return _proxy_url()


def probe(
    url: str,
    *,
    timeout: float = PROBE_TIMEOUT,
    budget_bytes: int = PROBE_BUDGET_BYTES,
    range_header: bool = True,
    ignore_proxy: bool = False,
) -> dict[str, Any]:
    """读取 ``url`` 的前 ``budget_bytes`` 字节，返回可用性与吞吐。

    任何异常都折算成 ``ok=False``，探测失败绝不阻断安装。
    """

    started = time.monotonic()
    first_byte_at: float | None = None
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if range_header:
        headers["Range"] = f"bytes=0-{max(budget_bytes - 1, 0)}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with _build_opener(ignore_proxy).open(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200))
            if status < 200 or status >= 300:
                return {"ok": False, "status": status, "mbps": 0.0, "bytes": 0, "seconds": 0.0}
            received = 0
            while received < budget_bytes:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                if first_byte_at is None:
                    first_byte_at = time.monotonic()
                received += len(chunk)
                if time.monotonic() - started >= timeout:
                    break
        finished = time.monotonic()
        # 只统计首字节之后的传输时间：小样本下把 TTFB 算进去会把
        # 大带宽镜像压成"只比官方快一点点"，直接导致误判成不用镜像。
        transfer = max(finished - (first_byte_at or started), 0.02)
        return {
            "ok": received > 0,
            "status": status,
            "bytes": received,
            "total_bytes": _response_total(_header(response, "Content-Range"), _header(response, "Content-Length"), status),
            "seconds": round(transfer, 3),
            "ttfb": round((first_byte_at or finished) - started, 3),
            "mbps": round(received / transfer / MEBIBYTE, 2),
        }
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "mbps": 0.0,
            "bytes": 0,
            "seconds": round(time.monotonic() - started, 3),
        }


def _pick_best_pypi(probes: dict[str, dict[str, Any]]) -> tuple[dict[str, str] | None, float]:
    best: dict[str, str] | None = None
    best_mbps = 0.0
    for mirror in PYPI_MIRRORS:
        result = probes.get("pypi:" + mirror["name"], {})
        if not result.get("ok"):
            continue
        mbps = float(result.get("mbps") or 0.0)
        if mbps < MIRROR_MIN_MBPS:
            # 镜像连得上但慢到不可用，宁可继续用官方源。
            continue
        if mbps > best_mbps:
            best_mbps = mbps
            best = mirror
    return best, best_mbps


def _pick_torch(probes: dict[str, dict[str, Any]]) -> dict[str, str] | None:
    """按优先级选出 CUDA 与 CPU 两个索引都可访问的 PyTorch 镜像。

    这里只判可达性、不判速度：``/whl/xxx/torch/`` 索引页由镜像动态生成，
    页速与实际 wheel 速度不相关（实测 nju 索引页 0.5 MB/s，同站点 wheel
    却有 19–32 MB/s），拿它排序只会把更快的源排掉。
    """

    for mirror in TORCH_MIRRORS:
        if probes.get("torch:" + mirror["name"] + ":cu128", {}).get("ok") and probes.get(
            "torch:" + mirror["name"] + ":cpu", {}
        ).get("ok"):
            return mirror
    return None


def find_probe_wheel(lock_text: str) -> str | None:
    """从 ``uv.lock`` 里挑一个体积适中的 win_amd64 wheel 作为吞吐探针。

    用 lock 里的真实产物而不是硬编码文件名，这样升级依赖后探针自动跟着走。
    """

    pattern = re.compile(
        r'url = "(https://files\.pythonhosted\.org/packages/[^"]+\.whl)"[^}]*?size = (\d+)'
    )
    candidates: list[tuple[int, str, bool]] = []
    for match in pattern.finditer(lock_text):
        size = int(match.group(2))
        if size < PROBE_MIN_BYTES or size > PROBE_MAX_BYTES:
            continue
        url = match.group(1)
        candidates.append((size, url, "win_amd64" in url or "none-any" in url))
    if not candidates:
        return None
    # 优先 Windows 轮子，其次挑最大的——体量越大，吞吐测量越稳。
    candidates.sort(key=lambda item: (not item[2], -item[0]))
    return candidates[0][1]


def _mirror_probe_url(official_url: str, packages_base: str) -> str | None:
    if not official_url.startswith(OFFICIAL_PYPI_PROBE_PREFIX):
        return None
    return packages_base + official_url[len(OFFICIAL_PYPI_PROBE_PREFIX):]


def build_plan(project_root: Path, *, requested: str = "auto", ignore_proxy: bool = False) -> dict[str, Any]:
    """探测并返回镜像计划；``requested`` 为 ``auto`` / ``cn`` / ``off``。"""

    mode = requested.strip().lower()
    if mode not in {"auto", "cn", "off"}:
        mode = "auto"
    plan: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "requested": mode,
        "decided_at": _now(),
        "mode": "off",
        "pypi": None,
        "torch": None,
        "probe_url": None,
        "system_proxy": "" if ignore_proxy else _proxy_url(),
        "probes": {},
    }
    if mode == "off":
        return plan

    if mode == "cn":
        chosen = PYPI_MIRRORS[0]
        plan.update(
            mode="cn",
            pypi={"name": chosen["name"], "index": chosen["index"], "packages": chosen["packages"]},
            python_mirror=PYTHON_DOWNLOAD_MIRROR,
        )
        torch = TORCH_MIRRORS[0]
        plan["torch"] = {
            "name": torch["name"],
            "base": torch["base"],
            "cu128": torch["base"] + "cu128",
            "cpu": torch["base"] + "cpu",
        }
        return plan

    lock_path = project_root / "uv.lock"
    try:
        with lock_path.open("r", encoding="utf-8", newline="") as handle:
            lock_text = handle.read()
    except OSError as exc:
        plan["reason"] = f"读取 uv.lock 失败：{exc}"
        return plan

    probe_url = find_probe_wheel(lock_text)
    if probe_url is None:
        plan["reason"] = "uv.lock 中没有可用的 wheel 探针"
        return plan
    plan["probe_url"] = probe_url

    official = probe(probe_url, ignore_proxy=ignore_proxy)
    plan["probes"]["pypi:official"] = official
    if official.get("ok") and float(official.get("mbps") or 0.0) >= OFFICIAL_FAST_MBPS:
        # 官方源本来就够快，没必要把安装量导到镜像上。
        plan["reason"] = "官方 PyPI 静态文件速度已达标"
        return plan

    for mirror in PYPI_MIRRORS:
        candidate = _mirror_probe_url(probe_url, mirror["packages"])
        if candidate is None:
            continue
        plan["probes"]["pypi:" + mirror["name"]] = probe(candidate, ignore_proxy=ignore_proxy)
    best, best_mbps = _pick_best_pypi(plan["probes"])
    if best is None:
        plan["reason"] = "没有可用的 PyPI 镜像（全部不可达或低于阈值）"
        return plan

    plan["mode"] = "cn"
    plan["pypi"] = {"name": best["name"], "index": best["index"], "packages": best["packages"]}
    plan["chosen_mbps"] = best_mbps
    plan["python_mirror"] = PYTHON_DOWNLOAD_MIRROR

    for mirror in TORCH_MIRRORS:
        base = mirror["base"]
        plan["probes"]["torch:" + mirror["name"] + ":cu128"] = probe(
            base + "cu128/torch/", timeout=3.0, budget_bytes=8 * 1024, ignore_proxy=ignore_proxy
        )
        plan["probes"]["torch:" + mirror["name"] + ":cpu"] = probe(
            base + "cpu/torch/", timeout=3.0, budget_bytes=8 * 1024, ignore_proxy=ignore_proxy
        )
    torch = _pick_torch(plan["probes"])
    if torch is not None:
        plan["torch"] = {
            "name": torch["name"],
            "base": torch["base"],
            "cu128": torch["base"] + "cu128",
            "cpu": torch["base"] + "cpu",
        }
    return plan


def write_plan(project_root: Path, plan: dict[str, Any]) -> Path:
    path = project_root / PLAN_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def read_plan(project_root: Path) -> dict[str, Any] | None:
    path = project_root / PLAN_RELATIVE_PATH
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def rewrite_lock_text(
    text: str,
    *,
    pypi_packages: str,
    torch_base: str | None = None,
) -> tuple[str, dict[str, int]]:
    """把 lock 里的绝对 wheel URL 前缀替换为镜像地址。

    只匹配 ``url = "<前缀>"`` 形式，避免动到 ``registry = "https://…"``
    这类来源声明——``uv`` 下载时以 ``wheels[].url`` 为准。
    """

    counts: dict[str, int] = {}
    replacements = [("files.pythonhosted", 'url = "' + PYPI_OFFICIAL_PREFIX, 'url = "' + pypi_packages)]
    if torch_base:
        for prefix in OFFICIAL_TORCH_PREFIXES:
            replacements.append(("pytorch:" + prefix, 'url = "' + prefix, 'url = "' + torch_base))
    for name, old, new in replacements:
        total = text.count(old)
        if total:
            text = text.replace(old, new)
            counts[name] = total
    return text, counts


def prepare_mirror_project(project_root: Path, plan: dict[str, Any] | None) -> dict[str, Any]:
    """按计划生成 ``.runtime/uv-mirror``；不可用时清掉旧目录并返回 prepared=False。"""

    target = project_root / MIRROR_PROJECT_RELATIVE_PATH
    pypi = (plan or {}).get("pypi") or {}
    torch = (plan or {}).get("torch") or {}
    if (plan or {}).get("mode") != "cn" or not pypi.get("packages"):
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        return {"prepared": False, "mode": (plan or {}).get("mode"), "reason": "mirror disabled"}

    lock_path = project_root / "uv.lock"
    pyproject_path = project_root / "pyproject.toml"
    if not lock_path.is_file() or not pyproject_path.is_file():
        return {"prepared": False, "mode": "cn", "reason": "uv.lock 或 pyproject.toml 缺失"}

    # newline="" 保证不改写原有换行符，避免制造无关 diff。
    with lock_path.open("r", encoding="utf-8", newline="") as handle:
        lock_text = handle.read()
    rewritten, counts = rewrite_lock_text(
        lock_text,
        pypi_packages=str(pypi["packages"]),
        torch_base=(str(torch.get("base")) if torch.get("base") else None),
    )
    if not counts:
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        return {"prepared": False, "mode": "cn", "reason": "uv.lock 中没有可改写的 wheel URL"}

    target.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pyproject_path, target / "pyproject.toml")
    with (target / "uv.lock").open("w", encoding="utf-8", newline="") as handle:
        handle.write(rewritten)
    return {"prepared": True, "mode": "cn", "path": str(target), "rewrites": counts}


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["decide", "prepare"])
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--mode", default="auto", choices=["auto", "cn", "off"])
    parser.add_argument(
        "--ignore-proxy",
        action="store_true",
        help="诊断用：无视系统/环境代理直接探测，模拟无代理终端用户",
    )
    args = parser.parse_args(argv)
    project_root = args.project_root.resolve()

    if args.action == "decide":
        plan = build_plan(project_root, requested=args.mode, ignore_proxy=args.ignore_proxy)
        write_plan(project_root, plan)
        _emit(plan)
        return 0

    plan = read_plan(project_root)
    result = prepare_mirror_project(project_root, plan)
    _emit(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
