from __future__ import annotations

from pathlib import Path

from scripts.pick_mirror import (
    PYTHON_DOWNLOAD_MIRROR,
    build_plan,
    find_probe_wheel,
    prepare_mirror_project,
    rewrite_lock_text,
)

LOCK_TEXT = """version = 1
requires-python = ">=3.10,<3.11"

[[package]]
name = "numpy"
version = "1.26.4"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://files.pythonhosted.org/packages/aa/bb/numpy-1.26.4-cp310-cp310-win_amd64.whl", hash = "sha256:1", size = 15786129 },
    { url = "https://files.pythonhosted.org/packages/cc/dd/numpy-1.26.4-cp310-cp310-manylinux_2_17_x86_64.whl", hash = "sha256:2", size = 17000000 },
]

[[package]]
name = "torch"
version = "2.7.0+cu128"
source = { registry = "https://download.pytorch.org/whl/cu128" }
wheels = [
    { url = "https://download-r2.pytorch.org/whl/cu128/torch-2.7.0%2Bcu128-cp310-cp310-win_amd64.whl", hash = "sha256:3", size = 3183700000 },
]
"""

CN_PLAN = {
    "schema": 1,
    "mode": "cn",
    "pypi": {
        "name": "ustc",
        "index": "https://mirrors.ustc.edu.cn/pypi/simple",
        "packages": "https://mirrors.ustc.edu.cn/pypi/packages/",
    },
    "torch": {"name": "nju", "base": "https://mirrors.nju.edu.cn/pytorch/whl/"},
}


def test_find_probe_wheel_prefers_windows_wheel() -> None:
    url = find_probe_wheel(LOCK_TEXT)
    assert url is not None
    # 两个候选都在体积区间内，Windows 轮子优先。
    assert url.endswith("numpy-1.26.4-cp310-cp310-win_amd64.whl")


def test_find_probe_wheel_returns_none_without_candidates() -> None:
    assert find_probe_wheel("[[package]]\nname = \"x\"\n") is None


def test_rewrite_replaces_wheel_urls_but_leaves_registry() -> None:
    rewritten, counts = rewrite_lock_text(
        LOCK_TEXT,
        pypi_packages=CN_PLAN["pypi"]["packages"],
        torch_base=CN_PLAN["torch"]["base"],
    )
    assert counts == {"files.pythonhosted": 2, "pytorch:https://download-r2.pytorch.org/whl/": 1}
    assert "https://mirrors.ustc.edu.cn/pypi/packages/aa/bb/" in rewritten
    assert "https://mirrors.nju.edu.cn/pytorch/whl/cu128/torch-2.7.0" in rewritten
    assert 'url = "https://files.pythonhosted.org' not in rewritten
    assert 'url = "https://download-r2.pytorch.org' not in rewritten
    # registry 是来源声明，不参与下载，必须原样保留。
    assert 'registry = "https://pypi.org/simple"' in rewritten
    assert 'registry = "https://download.pytorch.org/whl/cu128"' in rewritten


def test_rewrite_can_leave_torch_on_official_source() -> None:
    rewritten, counts = rewrite_lock_text(
        LOCK_TEXT,
        pypi_packages=CN_PLAN["pypi"]["packages"],
        torch_base=None,
    )
    assert counts == {"files.pythonhosted": 2}
    assert "https://download-r2.pytorch.org/whl/cu128/torch-2.7.0" in rewritten


def test_prepare_builds_mirror_project(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = \"x\"\n", encoding="utf-8")
    lock_path = tmp_path / "uv.lock"
    lock_path.write_bytes(LOCK_TEXT.replace("\n", "\r\n").encode("utf-8"))

    result = prepare_mirror_project(tmp_path, CN_PLAN)

    assert result["prepared"] is True
    mirror_lock = tmp_path / ".runtime" / "uv-mirror" / "uv.lock"
    mirror_pyproject = tmp_path / ".runtime" / "uv-mirror" / "pyproject.toml"
    assert mirror_lock.is_file() and mirror_pyproject.is_file()
    body = mirror_lock.read_bytes()
    assert b"mirrors.ustc.edu.cn" in body
    # 原始换行不能被打乱，否则会产生无意义的 diff。
    assert b"\n" not in body.replace(b"\r\n", b"")


def test_prepare_removes_stale_mirror_project_when_disabled(tmp_path: Path) -> None:
    stale = tmp_path / ".runtime" / "uv-mirror"
    stale.mkdir(parents=True)
    (stale / "uv.lock").write_text("stale", encoding="utf-8")

    result = prepare_mirror_project(tmp_path, {"schema": 1, "mode": "off", "pypi": None, "torch": None})

    assert result["prepared"] is False
    assert not stale.exists()


def test_prepare_skips_when_lock_has_no_wheel_urls(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = \"x\"\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    result = prepare_mirror_project(tmp_path, CN_PLAN)

    assert result["prepared"] is False
    assert "没有可改写" in result["reason"]


def test_build_plan_off_mode_does_not_probe(tmp_path: Path) -> None:
    plan = build_plan(tmp_path, requested="off")
    assert plan["mode"] == "off"
    assert plan["probes"] == {}
    assert plan["pypi"] is None


def test_build_plan_cn_mode_uses_preset(tmp_path: Path) -> None:
    plan = build_plan(tmp_path, requested="cn")
    assert plan["mode"] == "cn"
    assert plan["pypi"]["name"] == "ustc"
    assert plan["torch"]["base"] == "https://mirrors.nju.edu.cn/pytorch/whl/"
    # 强制模式下不做探测，省掉安装前的等待。
    assert plan["probes"] == {}


def test_build_plan_cn_mode_exposes_python_mirror(tmp_path: Path) -> None:
    # 没有系统 CPython 3.10 时 uv 会去 GitHub 拉托管解释器；cn 模式要把镜像一起给出。
    plan = build_plan(tmp_path, requested="cn")
    assert plan["python_mirror"] == PYTHON_DOWNLOAD_MIRROR
    assert plan["python_mirror"].startswith("https://gh-proxy.com/https://github.com/astral-sh/")


def test_build_plan_off_mode_has_no_python_mirror(tmp_path: Path) -> None:
    assert build_plan(tmp_path, requested="off").get("python_mirror") is None


def test_build_plan_without_lock_falls_back_to_official(tmp_path: Path) -> None:
    plan = build_plan(tmp_path, requested="auto")
    assert plan["mode"] == "off"
    assert "uv.lock" in plan["reason"]
