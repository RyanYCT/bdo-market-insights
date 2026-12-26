"""Tests for shared front-door strip_prefixes helper."""

from __future__ import annotations

import pytest

from bdo_common.api_path import shared_api_strip_prefixes


def test_strip_prefixes_from_base_path() -> None:
    assert shared_api_strip_prefixes("bdo") == ["/bdo"]


def test_strip_prefixes_normalizes_slashes() -> None:
    assert shared_api_strip_prefixes("/bdo/") == ["/bdo"]


@pytest.mark.parametrize("value", ["", "  ", "none", "NONE", "/"])
def test_strip_prefixes_disabled(value: str) -> None:
    assert shared_api_strip_prefixes(value) == []


def test_strip_prefixes_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHARED_API_BASE_PATH", "market")
    assert shared_api_strip_prefixes() == ["/market"]


def test_strip_prefixes_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SHARED_API_BASE_PATH", raising=False)
    assert shared_api_strip_prefixes() == []
