"""Tests for the ETL execution-status reporter."""

from __future__ import annotations

from collections.abc import Callable
from types import ModuleType
from typing import Any

import pytest


def _event(status: str, raw_input: Any) -> dict[str, Any]:
    return {"detail": {"status": status, "input": raw_input}}


def _capture(mod: ModuleType, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    order: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        mod.metrics,
        "add_dimension",
        lambda name, value: order.append(("dim", name, value)),
    )
    monkeypatch.setattr(
        mod.metrics,
        "add_metric",
        lambda **kw: order.append(("metric", kw["name"], kw["value"])),
    )
    return order


class TestEtlExecutionReporter:
    def test_emits_terminal_metric_for_na_success(
        self,
        load_handler: Callable[[str], ModuleType],
        lambda_context: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        mod = load_handler("etl_execution_reporter")
        order = _capture(mod, monkeypatch)
        result = mod.handler(_event("SUCCEEDED", '{"region": "na"}'), lambda_context)
        assert result == {"emitted": True, "region": "na", "status": "SUCCEEDED"}
        assert order == [
            ("dim", "region", "na"),
            ("dim", "status", "SUCCEEDED"),
            ("metric", "EtlExecutionTerminal", 1),
        ]

    @pytest.mark.parametrize("status", ["FAILED", "TIMED_OUT", "ABORTED"])
    def test_emits_non_success_statuses(
        self,
        load_handler: Callable[[str], ModuleType],
        lambda_context: Any,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
    ) -> None:
        mod = load_handler("etl_execution_reporter")
        order = _capture(mod, monkeypatch)
        result = mod.handler(_event(status, {"region": "tw"}), lambda_context)
        assert result["emitted"] is True
        assert result["region"] == "tw"
        assert ("dim", "status", status) in order
        assert ("metric", "EtlExecutionTerminal", 1) in order

    def test_ignores_non_terminal_status(
        self,
        load_handler: Callable[[str], ModuleType],
        lambda_context: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        mod = load_handler("etl_execution_reporter")
        order = _capture(mod, monkeypatch)
        result = mod.handler(_event("RUNNING", '{"region": "na"}'), lambda_context)
        assert result == {"emitted": False}
        assert order == []

    @pytest.mark.parametrize(
        "raw_input",
        ["", "not-json", "{}", '{"region": ""}', '{"region": 1}', None, []],
    )
    def test_skips_input_without_a_region_string(
        self,
        load_handler: Callable[[str], ModuleType],
        lambda_context: Any,
        monkeypatch: pytest.MonkeyPatch,
        raw_input: Any,
    ) -> None:
        mod = load_handler("etl_execution_reporter")
        order = _capture(mod, monkeypatch)
        result = mod.handler(_event("FAILED", raw_input), lambda_context)
        assert result == {"emitted": False}
        assert order == []

    def test_ignores_event_without_detail(
        self,
        load_handler: Callable[[str], ModuleType],
        lambda_context: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        mod = load_handler("etl_execution_reporter")
        order = _capture(mod, monkeypatch)
        assert mod.handler({}, lambda_context) == {"emitted": False}
        assert order == []
