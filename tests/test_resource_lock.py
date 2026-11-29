from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from scripts.resource_lock import (
    load_resource_lock,
    mirror_preference,
    ordered_sources,
    validate_resource_lock,
)
from scripts.verify_resource_lock import verify


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_resource_lock_schema_two_is_complete() -> None:
    result = verify(PROJECT_ROOT)
    assert result["ok"] is True
    assert result["schema"] == 2
    assert result["resources"] == 7
    assert result["installed_files"] == 22
    assert result["optional_acceleration"] == ["fasttext-lid-176"]


def test_resource_lock_rejects_unpinned_http_source() -> None:
    lock = copy.deepcopy(load_resource_lock(PROJECT_ROOT / "resource-lock.json"))
    lock["resources"][0]["sources"][0]["url"] = "http://example.invalid/resource.zip"
    with pytest.raises(RuntimeError, match="HTTPS"):
        validate_resource_lock(lock)


def test_resource_lock_rejects_missing_installed_hash() -> None:
    lock = copy.deepcopy(load_resource_lock(PROJECT_ROOT / "resource-lock.json"))
    lock["resources"][0]["installed_files"][0]["sha256"] = "bad"
    with pytest.raises(RuntimeError, match="SHA256"):
        validate_resource_lock(lock)


def _ffmpeg_resource() -> dict:
    lock = load_resource_lock(PROJECT_ROOT / "resource-lock.json")
    return next(resource for resource in lock["resources"] if resource["id"] == "ffmpeg-9.0.1-essentials")


def test_ffmpeg_pinned_url_is_not_the_removed_gyan_path() -> None:
    # gyan.dev 只保留最新版，packages/ffmpeg-9.0.1-*.zip 已 404；
    # 归档同字节保留在 GitHub Release 上，必须指向那里。
    urls = ordered_sources(_ffmpeg_resource(), prefer_mirror=False)
    assert urls[0].startswith("https://github.com/GyanD/codexffmpeg/releases/download/9.0.1/")
    assert all("gyan.dev/ffmpeg/builds/packages" not in url for url in urls)


def test_ordered_sources_prefers_mirror_when_requested() -> None:
    resource = _ffmpeg_resource()
    primary_first = ordered_sources(resource, prefer_mirror=False)
    mirror_first = ordered_sources(resource, prefer_mirror=True)
    assert primary_first[0].startswith("https://github.com/")
    assert mirror_first[0].startswith("https://gh-proxy.com/")
    assert set(primary_first) == set(mirror_first)
    assert len(primary_first) == len(set(primary_first))


def test_ordered_sources_falls_back_to_env_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    resource = _ffmpeg_resource()
    monkeypatch.setenv("OWVOICE_MIRROR", "cn")
    assert ordered_sources(resource)[0].startswith("https://gh-proxy.com/")
    monkeypatch.setenv("OWVOICE_MIRROR", "off")
    assert ordered_sources(resource)[0].startswith("https://github.com/")
    assert mirror_preference() is False


def test_nltk_sources_include_a_usable_mirror() -> None:
    # raw.githubusercontent.com 在国内会被重置，必须带一个可达镜像。
    lock = load_resource_lock(PROJECT_ROOT / "resource-lock.json")
    nltk = [resource for resource in lock["resources"] if str(resource["id"]).startswith("nltk-")]
    assert len(nltk) == 3
    for resource in nltk:
        mirrors = [source["url"] for source in resource["sources"] if source["kind"] == "mirror"]
        assert mirrors, resource["id"]
        assert all(url.startswith("https://") for url in mirrors)
