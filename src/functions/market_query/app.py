"""marketQuery API Lambda: read-only market data over RDS (``/v1/market``).

Powertools REST resolver implementing FR-13..15: raw hourly snapshots, daily
rollups, and a combined analysis (per-tier expected enhancement cost via the
base-rate ``accessory_v1`` model, plus rolling-window volatility, liquidity and
anomaly flag). Runs in the VPC and reads RDS via IAM auth; read-only, so each
request rolls back to release its transaction on the warm-reused connection.

Query parameters are declared as typed Powertools ``Query`` params so they are
part of the generated OpenAPI contract (``scripts/export_openapi.py`` ->
``infra/openapi.yaml``) and render in Swagger UI. Validation failures are mapped
to HTTP 400 (see ``handle_validation_error``) to keep the client contract stable
rather than Powertools' default 422.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal, get_args

import psycopg
from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.event_handler import APIGatewayRestResolver, Response, content_types
from aws_lambda_powertools.event_handler.middlewares import NextMiddleware
from aws_lambda_powertools.event_handler.openapi.exceptions import RequestValidationError
from aws_lambda_powertools.event_handler.openapi.params import Query
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.typing import LambdaContext
from pydantic import BaseModel

from bdo_common import analytics, db, pricing
from bdo_common.api_path import shared_api_strip_prefixes
from bdo_common.insights.models import Period
from bdo_common.insights.repositories import SummaryRepo
from bdo_common.models import DailyRow, SnapshotRow
from bdo_common.repositories import DailyRepo, RegionRepo, SnapshotRepo

logger = Logger()
tracer = Tracer()
metrics = Metrics(namespace="BdoMarket")
# SHARED_API_BASE_PATH is SharedApiBasePath. strip_prefixes removes /bdo only
# when the mapping injects it; execute-api and root-mapped domains stay on /v1.
app = APIGatewayRestResolver(
    enable_validation=True,
    strip_prefixes=shared_api_strip_prefixes(),
)

#: FR-13 hard cap on snapshots returned per request. Sized to fit one item's
#: full enhancement ladder over the default 168h window: the max-sid item
#: (11 sids, 0-10) x 168 hourly points = 1848 rows.
MAX_SNAPSHOT_LIMIT = 1848

#: One hour, for hourly-bucket coverage math (snapshots are top-of-hour UTC).
_ONE_HOUR = timedelta(hours=1)

#: Default trailing window: a bare call returns the last 7 days. This is a
#: *time* window, not a row count, so it means the same 168 hours regardless of
#: how many sids an item has (a per-sid query is 168 rows; an all-sids query is
#: 168 x sids). ``limit`` stays only the hard safety cap.
_DEFAULT_WINDOW = timedelta(hours=168)

#: FR-14 hard cap on daily rows per request. Sized like the snapshots cap: the
#: max-sid item (11 sids) over the default 90-day window = 990 rows.
MAX_DAILY_LIMIT = 990

#: Default trailing window for daily rollups: a bare call returns the last 90
#: days (a time window, so the same span regardless of sid count).
_DEFAULT_DAILY_WINDOW = timedelta(days=90)

#: Valid BDO server regions -- the canonical region enum and single source of
#: truth (ADR-0036). ``template.yaml``'s ``BdoRegions`` toggle carries no
#: AllowedValues (a CommaDelimitedList cannot); CI instead validates every
#: configured region against this Literal before deploy. Unknown region -> 400.
Region = Literal[
    "na",
    "eu",
    "sea",
    "mena",
    "kr",
    "ru",
    "jp",
    "th",
    "tw",
    "sa",
    "console_eu",
    "console_na",
    "console_asia",
]

#: Default region when the caller omits ``region``.
DEFAULT_REGION: Region = "tw"

#: Supported insights cadences, surfaced by ``GET /v1/meta`` (single source: the
#: ``Period`` literal).
PERIODS: list[str] = list(get_args(Period))

#: ``Cache-Control`` max-age for ``/v1/meta`` (~1h), aligned to the hourly ETL
#: cadence: the region freshness only advances once per ETL run. This is a
#: rolling window from each response, so it does not align to the :07 wall-clock
#: boundary -- a cached response can be up to ~2h stale, accepted for a
#: bootstrap/discovery endpoint whose freshness fields are advisory (ADR-0037).
_META_CACHE_SECONDS = 3600


def _active_regions() -> set[str]:
    """Return the configured-active regions from the ``ACTIVE_REGIONS`` env.

    Injected as the comma-joined ``BdoRegions`` toggle (ADR-0036). Absent/blank
    (e.g. a local invocation) yields an empty set, so every region reports
    ``active: false`` rather than guessing.
    """
    raw = os.environ.get("ACTIVE_REGIONS", "")
    return {region.strip() for region in raw.split(",") if region.strip()}


class Coverage(BaseModel):
    """Hourly coverage of the returned window, so clients can render gaps.

    Computed over the requested window when ``from``/``to`` are supplied, else
    over the span of the returned rows. ``present_hours`` counts *distinct*
    hourly ``snapshot_at`` values (snapshots are top-of-hour UTC), so it is
    correct even for ``sid=null`` responses that carry several rows per hour.
    Both endpoints are inclusive. ``truncated`` is true when the row ``limit``
    bounded the result -- i.e. older data exists beyond ``window_start`` -- so a
    high ``missing_hours`` there reflects the cap, not gaps.
    """

    window_start: datetime
    window_end: datetime
    expected_hours: int
    present_hours: int
    missing_hours: int
    truncated: bool


class SnapshotsResponse(BaseModel):
    """Response body for ``GET /v1/market/items/{item_id}/snapshots`` (FR-13)."""

    item_id: int
    region: str
    sid: int | None
    count: int
    coverage: Coverage | None
    snapshots: list[SnapshotRow]


class DailyCoverage(BaseModel):
    """Daily coverage of the returned window, so clients can render gaps.

    The daily analogue of :class:`Coverage`: ``present_days`` counts *distinct*
    ``trade_date`` values in the window (correct even for ``sid=null`` responses
    that carry several rows per day). Both endpoints are inclusive. ``truncated``
    is true when the row ``limit`` bounded the result.
    """

    window_start: date
    window_end: date
    expected_days: int
    present_days: int
    missing_days: int
    truncated: bool


class DailyResponse(BaseModel):
    """Response body for ``GET /v1/market/items/{item_id}/daily`` (FR-14)."""

    item_id: int
    region: str
    sid: int | None
    count: int
    coverage: DailyCoverage | None
    daily: list[DailyRow]


class RegionAvailability(BaseModel):
    """One region's availability in ``GET /v1/meta`` (ADR-0037).

    Combines two truths: ``active`` (the region is in the deployed ``BdoRegions``
    toggle, via ``ACTIVE_REGIONS``) and data presence (does RDS hold rows, and
    how fresh). A region can be active with no data yet (``active: true`` +
    null freshness) or have history but no longer be active (``active: false``).
    """

    region: str
    active: bool
    item_count: int
    latest_snapshot_at: datetime | None
    latest_daily_date: date | None
    has_insights: bool


class MetaResponse(BaseModel):
    """Service-metadata envelope for ``GET /v1/meta`` (ADR-0037).

    A single bootstrap document -- API version, per-region availability, and the
    supported insights periods -- designed to be additively extensible so future
    fields (limits, models, feature flags) never require a new preflight call.
    """

    api_version: str
    regions: list[RegionAvailability]
    periods: list[str]


def handle_validation_error(exc: RequestValidationError) -> Response[str]:
    """Map query-param validation failures to 400 (not Powertools' default 422).

    Keeps the existing client contract (bad ``sid``/``from``/``to`` already
    returned 400) while now also covering the ``region`` enum and the
    ``window_days`` bounds.
    """
    detail = [{"loc": err.get("loc"), "type": err.get("type")} for err in exc.errors()]
    logger.warning("request validation failed", extra={"errors": detail})
    return Response(
        status_code=400,
        content_type=content_types.APPLICATION_JSON,
        body=json.dumps(
            {"statusCode": 400, "message": "Invalid request parameters", "detail": detail}
        ),
    )


# Registered via a call (not decorator syntax): Powertools' ``exception_handler``
# is unannotated upstream, which would trip mypy's ``disallow_untyped_decorators``.
app.exception_handler(RequestValidationError)(handle_validation_error)


@contextmanager
def _reading() -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    """Yield the shared connection and roll back after (read-only)."""
    conn = db.get_connection()
    try:
        yield conn
    finally:
        conn.rollback()


def _floor_to_hour(dt: datetime) -> datetime:
    """Floor a datetime to the top of its UTC hour (tz-aware).

    Naive inputs are treated as UTC so comparisons against the tz-aware
    ``snapshot_at`` values never mix naive/aware datetimes.
    """
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return aware.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def _snapshot_coverage(
    rows: list[SnapshotRow],
    from_: datetime | None,
    to: datetime | None,
    limit: int,
) -> Coverage | None:
    """Hourly coverage of the returned snapshots, or None if no window is defined.

    The window is the requested ``[from, to]`` when given, else the span of the
    returned rows. Returns None only when there is neither data nor an explicit
    window (nothing to describe).
    """
    present = {_floor_to_hour(row.snapshot_at) for row in rows}
    start = _floor_to_hour(from_) if from_ is not None else (min(present) if present else None)
    end = _floor_to_hour(to) if to is not None else (max(present) if present else None)
    if start is None or end is None or end < start:
        return None
    expected = int((end - start) / _ONE_HOUR) + 1
    present_in_window = sum(1 for hour in present if start <= hour <= end)
    return Coverage(
        window_start=start,
        window_end=end,
        expected_hours=expected,
        present_hours=present_in_window,
        missing_hours=max(0, expected - present_in_window),
        truncated=len(rows) == limit,
    )


def _daily_coverage(
    rows: list[DailyRow],
    from_date: date | None,
    to_date: date | None,
    limit: int,
) -> DailyCoverage | None:
    """Daily coverage of the returned rows, or None if no window is defined.

    Mirrors :func:`_snapshot_coverage` at day granularity: the window is the
    requested ``[from, to]`` when given, else the span of the returned rows.
    """
    present = {row.trade_date for row in rows}
    start = from_date if from_date is not None else (min(present) if present else None)
    end = to_date if to_date is not None else (max(present) if present else None)
    if start is None or end is None or end < start:
        return None
    expected = (end - start).days + 1
    present_in_window = sum(1 for day in present if start <= day <= end)
    return DailyCoverage(
        window_start=start,
        window_end=end,
        expected_days=expected,
        present_days=present_in_window,
        missing_days=max(0, expected - present_in_window),
        truncated=len(rows) == limit,
    )


def _latest_price_by_sid(rows: list[SnapshotRow]) -> dict[int, float]:
    """Build a ``{sid: base_price}`` ladder from snapshots (newest-first input)."""
    prices: dict[int, float] = {}
    for row in rows:
        if row.sid not in prices:
            prices[row.sid] = float(row.base_price)
    return prices


@app.get("/v1/market/items/<item_id>/snapshots")
def get_snapshots(
    item_id: int,
    region: Annotated[
        Region,
        Query(
            description=(
                "BDO server region. Accepted: na, eu, sea, mena, kr, ru, jp, th, tw, sa, "
                "console_eu, console_na, console_asia. Default: tw."
            )
        ),
    ] = DEFAULT_REGION,
    sid: Annotated[int | None, Query(description="Enhancement sub-id. Default: all sids.")] = None,
    from_: Annotated[
        datetime | None,
        Query(
            alias="from",
            description=(
                "Lower bound, inclusive, ISO-8601 datetime. Default: 168 hours before now "
                "when neither from nor to is given."
            ),
        ),
    ] = None,
    to: Annotated[
        datetime | None,
        Query(description="Upper bound, inclusive, ISO-8601 datetime. Default: unbounded."),
    ] = None,
    limit: Annotated[
        int,
        Query(
            description=(
                "Max snapshots returned (hard cap). Range: 1-1848, clamped. The returned "
                "span is normally bounded by the default 168-hour window rather than by "
                "limit; set it only to cap rows explicitly."
            )
        ),
    ] = MAX_SNAPSHOT_LIMIT,
) -> SnapshotsResponse:
    """FR-13: raw hourly snapshots, newest first.

    A bare call returns the last 168 hours (7 days) as a *time* window -- the
    same span no matter how many sids an item has -- capped at
    ``MAX_SNAPSHOT_LIMIT`` rows. Pass ``sid`` for one enhancement variant (a week
    is 168 rows), or ``from``/``to`` for an explicit window.
    """
    limit = max(1, min(limit, MAX_SNAPSHOT_LIMIT))
    # Bare call (neither bound given) -> default to a trailing 168h window, so the
    # response covers a fixed time span rather than a fixed row count.
    if from_ is None and to is None:
        from_ = datetime.now(tz=UTC) - _DEFAULT_WINDOW
    with _reading() as conn:
        rows = SnapshotRepo.get_snapshots(
            conn,
            region=region,
            item_id=item_id,
            sid=sid,
            from_dt=from_,
            to_dt=to,
            limit=limit,
        )
    return SnapshotsResponse(
        item_id=item_id,
        region=region,
        sid=sid,
        count=len(rows),
        coverage=_snapshot_coverage(rows, from_, to, limit),
        snapshots=rows,
    )


@app.get("/v1/market/items/<item_id>/daily")
def get_daily(
    item_id: int,
    region: Annotated[
        Region,
        Query(
            description=(
                "BDO server region. Accepted: na, eu, sea, mena, kr, ru, jp, th, tw, sa, "
                "console_eu, console_na, console_asia. Default: tw."
            )
        ),
    ] = DEFAULT_REGION,
    sid: Annotated[int | None, Query(description="Enhancement sub-id. Default: all sids.")] = None,
    from_: Annotated[
        date | None,
        Query(
            alias="from",
            description=(
                "Lower bound, inclusive, ISO-8601 date (YYYY-MM-DD). Default: 90 days before "
                "today when neither from nor to is given."
            ),
        ),
    ] = None,
    to: Annotated[
        date | None,
        Query(
            description="Upper bound, inclusive, ISO-8601 date (YYYY-MM-DD). Default: unbounded."
        ),
    ] = None,
    limit: Annotated[
        int,
        Query(
            description=(
                "Max daily rows returned (hard cap). Range: 1-990, clamped. The returned "
                "span is normally bounded by the default 90-day window rather than by limit."
            )
        ),
    ] = MAX_DAILY_LIMIT,
) -> DailyResponse:
    """FR-14: daily rollups, newest first.

    A bare call returns the last 90 days as a *time* window -- the same span
    regardless of sid count -- capped at ``MAX_DAILY_LIMIT`` rows. Pass ``sid``
    for one enhancement variant, or ``from``/``to`` for an explicit window.
    """
    limit = max(1, min(limit, MAX_DAILY_LIMIT))
    # Bare call (neither bound given) -> default to a trailing 90-day window.
    if from_ is None and to is None:
        from_ = datetime.now(tz=UTC).date() - _DEFAULT_DAILY_WINDOW
    with _reading() as conn:
        rows = DailyRepo.get_daily(
            conn,
            region=region,
            item_id=item_id,
            sid=sid,
            from_date=from_,
            to_date=to,
            limit=limit,
        )
    return DailyResponse(
        item_id=item_id,
        region=region,
        sid=sid,
        count=len(rows),
        coverage=_daily_coverage(rows, from_, to, limit),
        daily=rows,
    )


@app.get("/v1/market/items/<item_id>/analysis")
def get_analysis(
    item_id: int,
    region: Annotated[
        Region,
        Query(
            description=(
                "BDO server region. Accepted: na, eu, sea, mena, kr, ru, jp, th, tw, sa, "
                "console_eu, console_na, console_asia. Default: tw."
            )
        ),
    ] = DEFAULT_REGION,
    sid: Annotated[
        int | None, Query(description="Enhancement sub-id. Default: 0 (the base item).")
    ] = None,
    window_days: Annotated[
        int,
        Query(
            ge=1,
            le=90,
            description=(
                "Trailing analytics window in days. Range: 1-90. Default: 30. "
                "Needs at least 7 daily points."
            ),
        ),
    ] = analytics.WINDOW_DAYS,
) -> dict[str, Any]:
    """FR-15: per-tier expected enhance cost + volatility/liquidity/anomaly."""
    sid_val = sid if sid is not None else 0

    with _reading() as conn:
        ladder_rows = SnapshotRepo.get_snapshots(
            conn, region=region, item_id=item_id, limit=MAX_SNAPSHOT_LIMIT
        )
        window = DailyRepo.get_daily_window(
            conn, region=region, item_id=item_id, sid=sid_val, window_days=window_days
        )

    prices = _latest_price_by_sid(ladder_rows)
    enhancement = (
        pricing.enhancement_analysis(prices, model_id="accessory_v1", intent="personal")
        if prices
        else None
    )

    # get_daily_window returns newest-first; analytics expects chronological so
    # that the latest close is the last element for the z-score.
    closes = [float(row.close_price) for row in reversed(window)]
    volumes = [float(row.total_trades_delta) for row in reversed(window)]
    market = analytics.market_analytics(closes, volumes, window_days=window_days)

    if not market.get("insufficient_data") and market["anomaly"]["is_anomalous"]:
        metrics.add_metric(name="AnomaliesDetected", unit=MetricUnit.Count, value=1)

    return {
        "item_id": item_id,
        "region": region,
        "sid": sid_val,
        "window_days": window_days,
        "enhancement": enhancement,
        "analytics": market,
    }


@app.get("/v1/insights")
def get_insights(
    region: Annotated[
        Region,
        Query(
            description=(
                "BDO server region. Accepted: na, eu, sea, mena, kr, ru, jp, th, tw, sa, "
                "console_eu, console_na, console_asia. Default: tw."
            )
        ),
    ] = DEFAULT_REGION,
    period: Annotated[
        Period, Query(description="Summary cadence. Accepted: daily, weekly. Default: daily.")
    ] = "daily",
    date_: Annotated[
        date | None,
        Query(
            alias="date",
            description="Summary date, ISO-8601 (YYYY-MM-DD). Default: latest available.",
        ),
    ] = None,
    lang: Annotated[str, Query(description="Narrative language code. Default: en.")] = "en",
) -> Response[str]:
    """Market insights summary (digest + narrative)."""
    with _reading() as conn:
        summary = SummaryRepo.get(
            conn, region=region, period=period, summary_date=date_, lang=lang
        )
    if summary is None:
        return Response(
            status_code=404,
            content_type=content_types.APPLICATION_JSON,
            body=json.dumps({"statusCode": 404, "message": "No summary found"}),
        )
    return Response(
        status_code=200,
        content_type=content_types.APPLICATION_JSON,
        body=json.dumps(
            {
                "region": summary.region,
                "period": summary.period,
                "summary_date": summary.summary_date.isoformat(),
                "lang": summary.lang,
                "model_id": summary.model_id,
                "digest": summary.digest.model_dump(mode="json"),
                "narrative": summary.narrative.model_dump(mode="json"),
            }
        ),
    )


def _meta_cache_control(
    app: APIGatewayRestResolver, next_middleware: NextMiddleware
) -> Response[Any]:
    """Attach a rolling ~1h ``Cache-Control`` to the ``/v1/meta`` response.

    Route-scoped so the model return still drives the OpenAPI schema; the header
    is injected on the built response (aligned to the hourly ETL cadence).
    """
    response = next_middleware(app)
    headers = dict(response.headers or {})
    headers["Cache-Control"] = f"max-age={_META_CACHE_SECONDS}"
    response.headers = headers
    return response


@app.get("/v1/meta", middlewares=[_meta_cache_control])
def get_meta() -> MetaResponse:
    """Service metadata: API version, per-region availability, supported periods.

    One bootstrap call, no query parameters. ``regions`` is the union of the
    configured-active regions (``ACTIVE_REGIONS``) and the data-bearing regions
    (RDS presence): ``active`` is true iff the region is configured-active, and
    the freshness fields are non-null iff RDS holds the corresponding rows.
    """
    active = _active_regions()
    with _reading() as conn:
        presence = RegionRepo.region_availability(conn)

    availability: list[RegionAvailability] = []
    for region in sorted(active | set(presence)):
        found = presence.get(region)
        availability.append(
            RegionAvailability(
                region=region,
                active=region in active,
                item_count=found.item_count if found else 0,
                latest_snapshot_at=found.latest_snapshot_at if found else None,
                latest_daily_date=found.latest_daily_date if found else None,
                has_insights=found.has_insights if found else False,
            )
        )

    return MetaResponse(
        api_version=os.environ.get("API_VERSION", "unknown"),
        regions=availability,
        periods=list(PERIODS),
    )


@logger.inject_lambda_context
@tracer.capture_lambda_handler
@metrics.log_metrics
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """API Gateway entrypoint; dispatches to the routes above."""
    metrics.add_metric(name="ApiKeyHits", unit=MetricUnit.Count, value=1)
    return app.resolve(event, context)
