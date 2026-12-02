"""Report one ETL execution terminal status as a region metric.

EventBridge invokes this function on a Step Functions execution status
change for the ETL state machine. The function reads ``region`` from the
execution input and emits ``EtlExecutionTerminal``. The dimensions are
``service``, ``region``, and ``status``. AWS/States metrics have no input
region, so this metric is the per-region terminal signal (ADR-0039).

Read region from the execution input. Do not use the ``BDO_REGION``
environment variable. That variable is the primary region and would label
an NA run as TW.
"""

from __future__ import annotations

import json
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit

logger = Logger()
tracer = Tracer()
metrics = Metrics(namespace="BdoMarket")

_TERMINAL_STATUSES = frozenset({"SUCCEEDED", "FAILED", "TIMED_OUT", "ABORTED"})


def _region_from_execution_input(raw_input: Any) -> str | None:
    """Return the region string from a Step Functions execution input."""
    if isinstance(raw_input, str):
        if not raw_input:
            return None
        try:
            parsed: Any = json.loads(raw_input)
        except json.JSONDecodeError:
            return None
    elif isinstance(raw_input, dict):
        parsed = raw_input
    else:
        return None
    if not isinstance(parsed, dict):
        return None
    region = parsed.get("region")
    if not isinstance(region, str):
        return None
    region = region.strip()
    return region or None


@logger.inject_lambda_context
@tracer.capture_lambda_handler
@metrics.log_metrics
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Emit ``EtlExecutionTerminal`` for one terminal ETL execution."""
    detail = event.get("detail")
    if not isinstance(detail, dict):
        logger.warning("execution status event has no detail object")
        return {"emitted": False}

    status = detail.get("status")
    if not isinstance(status, str) or status not in _TERMINAL_STATUSES:
        logger.info("ignore non-terminal execution status", extra={"status": status})
        return {"emitted": False}

    region = _region_from_execution_input(detail.get("input"))
    if region is None:
        logger.warning(
            "execution input has no region; metric not emitted",
            extra={"status": status},
        )
        return {"emitted": False}

    metrics.add_dimension("region", region)
    metrics.add_dimension("status", status)
    metrics.add_metric(name="EtlExecutionTerminal", unit=MetricUnit.Count, value=1)
    logger.info(
        "etl execution terminal reported",
        extra={"region": region, "status": status},
    )
    return {"emitted": True, "region": region, "status": status}
