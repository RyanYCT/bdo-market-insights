"""Guards for the gated NA ETL schedule, reporter, and NA alarms.

These tests lock the signed-off shape: default ``[tw]`` behaviour stays in
``test_schedule_fanout.py``. This module checks the resources that sit beside
that fan-out: the reporter, the NA alarms, the dashboard series, and the
deploy parameter path.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cfnlint.api import lint_file  # type: ignore[import-untyped]
from cfnlint.decode import cfn_yaml  # type: ignore[import-untyped]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ETL = _REPO_ROOT / "infra" / "etl.yaml"
_INSIGHTS = _REPO_ROOT / "infra" / "insights.yaml"
_OBSERVABILITY = _REPO_ROOT / "infra" / "observability.yaml"
_TEMPLATE = _REPO_ROOT / "template.yaml"

_ITEM_METRICS = {"EtlSuccessfulItems", "EtlFailedItems", "MarketItemsSkipped"}


def _load(path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = cfn_yaml.load(str(path))
    return loaded


def _alarm(template: dict[str, Any], logical_id: str) -> dict[str, Any]:
    resource: dict[str, Any] = template["Resources"][logical_id]
    assert resource["Type"] == "AWS::CloudWatch::Alarm"
    properties: dict[str, Any] = resource["Properties"]
    return properties


def _dimension_map(dimensions: list[dict[str, str]]) -> dict[str, str]:
    return {item["Name"]: item["Value"] for item in dimensions}


def _metric_rows(body: Any) -> list[list[Any]]:
    rows: list[list[Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            metrics = node.get("metrics")
            if isinstance(metrics, list):
                for row in metrics:
                    if isinstance(row, list):
                        rows.append(row)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(body)
    return rows


def _row_dimensions(row: list[Any]) -> dict[str, str]:
    dims: dict[str, str] = {}
    index = 2
    while index + 1 < len(row) and not isinstance(row[index], dict):
        dims[str(row[index])] = str(row[index + 1])
        index += 2
    return dims


def test_observability_template_lints_clean() -> None:
    matches = lint_file(_OBSERVABILITY)
    assert matches == [], [f"{match.rule.id}: {match.message}" for match in matches]


def test_skip_alarm_is_pinned_to_tw_and_rollup_stays_shared() -> None:
    template = _load(_OBSERVABILITY)
    skipped = _alarm(template, "MarketItemsSkippedAlarm")
    assert _dimension_map(skipped["Dimensions"]) == {
        "service": "bdo-market-insights",
        "region": "tw",
    }
    assert skipped["AlarmName"] == {"Fn::Sub": "bdo-${Stage}-market-items-skipped"}

    rollup = _alarm(template, "EtlExecutionFailureAlarm")
    assert rollup["AlarmName"] == {"Fn::Sub": "bdo-${Stage}-etl-execution-failure"}
    namespaces = {
        metric["MetricStat"]["Metric"]["Namespace"]
        for metric in rollup["Metrics"]
        if "MetricStat" in metric
    }
    assert namespaces == {"AWS/States"}
    for metric in rollup["Metrics"]:
        if "MetricStat" not in metric:
            continue
        names = _dimension_map(metric["MetricStat"]["Metric"]["Dimensions"])
        assert set(names) == {"StateMachineArn"}


def test_na_alarms_match_the_signed_off_math() -> None:
    template = _load(_OBSERVABILITY)

    failure = _alarm(template, "EtlNaExecutionFailureAlarm")
    assert failure["AlarmName"] == {"Fn::Sub": "bdo-${Stage}-etl-na-execution-failure"}
    assert failure["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    assert failure["Threshold"] == 1
    assert failure["EvaluationPeriods"] == 1
    assert failure["TreatMissingData"] == "notBreaching"
    expression = next(metric for metric in failure["Metrics"] if metric["Id"] == "e_bad")
    assert (
        expression["Expression"] == "FILL(m_failed, 0) + FILL(m_aborted, 0) + FILL(m_timedout, 0)"
    )
    statuses = {}
    for metric in failure["Metrics"]:
        if "MetricStat" not in metric:
            continue
        stat = metric["MetricStat"]
        assert stat["Metric"]["Namespace"] == "BdoMarket"
        assert stat["Metric"]["MetricName"] == "EtlExecutionTerminal"
        assert stat["Period"] == 86400
        assert stat["Stat"] == "Sum"
        dims = _dimension_map(stat["Metric"]["Dimensions"])
        assert dims["service"] == "bdo-market-insights"
        assert dims["region"] == "na"
        statuses[metric["Id"]] = dims["status"]
    assert statuses == {"m_failed": "FAILED", "m_aborted": "ABORTED", "m_timedout": "TIMED_OUT"}

    skipped = _alarm(template, "EtlNaMarketItemsSkippedAlarm")
    assert skipped["AlarmName"] == {"Fn::Sub": "bdo-${Stage}-etl-na-market-items-skipped"}
    assert skipped["MetricName"] == "MarketItemsSkipped"
    assert _dimension_map(skipped["Dimensions"]) == {
        "service": "bdo-market-insights",
        "region": "na",
    }
    assert skipped["Statistic"] == "Sum"
    assert skipped["Period"] == 3600
    assert skipped["EvaluationPeriods"] == 6
    assert skipped["DatapointsToAlarm"] == 4
    assert skipped["Threshold"] == 0
    assert skipped["ComparisonOperator"] == "GreaterThanThreshold"
    assert skipped["TreatMissingData"] == "notBreaching"

    missing = _alarm(template, "EtlNaMissingSuccessAlarm")
    assert missing["AlarmName"] == {"Fn::Sub": "bdo-${Stage}-etl-na-missing-success"}
    assert missing["MetricName"] == "EtlExecutionTerminal"
    assert _dimension_map(missing["Dimensions"]) == {
        "service": "bdo-market-insights",
        "region": "na",
        "status": "SUCCEEDED",
    }
    assert missing["Statistic"] == "Sum"
    assert missing["Period"] == 3600
    assert missing["EvaluationPeriods"] == 2
    assert missing["DatapointsToAlarm"] == 2
    assert missing["Threshold"] == 1
    assert missing["ComparisonOperator"] == "LessThanThreshold"
    assert missing["TreatMissingData"] == "breaching"


def test_dashboard_item_metrics_carry_region_and_include_na() -> None:
    template = _load(_OBSERVABILITY)
    body = template["Resources"]["Dashboard"]["Properties"]["DashboardBody"]
    assert isinstance(body, dict) and "Fn::Sub" in body
    sub = body["Fn::Sub"]
    assert isinstance(sub, str)
    widgets = json.loads(sub)
    rows = _metric_rows(widgets)
    item_rows = [
        row for row in rows if len(row) >= 2 and row[0] == "BdoMarket" and row[1] in _ITEM_METRICS
    ]
    assert item_rows, "dashboard lost the ETL item metrics"
    regions_by_metric: dict[str, set[str]] = {name: set() for name in _ITEM_METRICS}
    for row in item_rows:
        dims = _row_dimensions(row)
        assert "region" in dims, row
        regions_by_metric[row[1]].add(dims["region"])
    for name, regions in regions_by_metric.items():
        assert regions == {"tw", "na"}, name

    terminal = [
        row
        for row in rows
        if len(row) >= 2 and row[0] == "BdoMarket" and row[1] == "EtlExecutionTerminal"
    ]
    assert {_row_dimensions(row)["status"] for row in terminal} == {
        "SUCCEEDED",
        "FAILED",
        "TIMED_OUT",
        "ABORTED",
    }
    assert {_row_dimensions(row)["region"] for row in terminal} == {"na"}


def test_reporter_watches_etl_terminal_status_only() -> None:
    template = _load(_ETL)
    function = template["Resources"]["EtlExecutionReporterFunction"]
    assert function["Type"] == "AWS::Serverless::Function"
    assert "VpcConfig" not in function["Properties"]
    assert "Role" not in function["Properties"]
    event = function["Properties"]["Events"]["ExecutionStatus"]["Properties"]
    assert event["RuleName"] == {"Fn::Sub": "bdo-${Stage}-etl-execution-status"}
    assert "DeadLetterConfig" not in event
    assert "RetryPolicy" not in event
    pattern = event["Pattern"]
    assert pattern["source"] == ["aws.states"]
    assert pattern["detail-type"] == ["Step Functions Execution Status Change"]
    assert set(pattern["detail"]["status"]) == {"SUCCEEDED", "FAILED", "TIMED_OUT", "ABORTED"}
    assert pattern["detail"]["stateMachineArn"] == [{"Ref": "EtlStateMachine"}]

    log_group = template["Resources"]["EtlExecutionReporterLogGroup"]["Properties"]
    assert log_group["LogGroupName"] == {
        "Fn::Sub": "/aws/lambda/bdo-${Stage}-etl-execution-reporter"
    }

    machine = template["Resources"]["EtlStateMachine"]["Properties"]
    assert "TimeoutSeconds" not in machine
    policies = machine["Policies"]
    assert len(policies) == 5
    assert all("LambdaInvokePolicy" in policy for policy in policies)

    role = template["Resources"]["EtlScheduleRole"]["Properties"]
    statement = role["Policies"][0]["PolicyDocument"]["Statement"]
    actions: list[str] = []
    for item in statement:
        action = item["Action"]
        actions.extend(action if isinstance(action, list) else [action])
    assert actions == ["states:StartExecution"]
    principals = role["AssumeRolePolicyDocument"]["Statement"]
    assert principals[0]["Principal"] == {"Service": "events.amazonaws.com"}


def test_na_rule_input_is_a_hardcoded_enum_value() -> None:
    text = _ETL.read_text(encoding="utf-8")
    assert 'Input: \'{"region": "na"}\'' in text
    assert "EnableNaRegion" not in text


def test_insights_template_has_no_na_schedule() -> None:
    text = _INSIGHTS.read_text(encoding="utf-8")
    assert "EnableNaEtlSchedule" not in text
    assert "cron(22" not in text
    assert "etl-na" not in text
    assert "insights-daily-na" not in text
    assert "insights-weekly-na" not in text


def test_root_default_keeps_regions_tw_and_na_flag_false() -> None:
    template = _load(_TEMPLATE)
    assert template["Parameters"]["BdoRegions"]["Default"] == "tw"
    assert template["Parameters"]["EnableNaEtlSchedule"]["Default"] == "false"
    passed = template["Resources"]["EtlStack"]["Properties"]["Parameters"]["EnableNaEtlSchedule"]
    assert passed == {"Ref": "EnableNaEtlSchedule"}
    insights_params = template["Resources"]["InsightsStack"]["Properties"]["Parameters"]
    assert "EnableNaEtlSchedule" not in insights_params


def test_deploy_paths_thread_the_flag_from_samconfig() -> None:
    makefile = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    ci = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "EnableNaEtlSchedule=$(ENABLE_NA_ETL_SCHEDULE)" in makefile
    assert "samconfig_regions.py $(STAGE) EnableNaEtlSchedule" in makefile
    assert "EnableNaEtlSchedule=$enable_na_etl_schedule" in ci
    assert "samconfig_regions.py prod EnableNaEtlSchedule" in ci
    assert "BdoRegions=tw,na" not in makefile
    assert "BdoRegions=tw,na" not in ci
