# ADR-0039: Gated NA ETL schedule beside the shared state machine

## Status

Accepted

## Context

ADR-0036 uses `BdoRegions` as the single active-region toggle. A deploy with
`BdoRegions=tw,na` creates three NA rules: the hourly ETL rule, the daily
insights rule, and the weekly insights rule. Those insights rules are out of
scope for an ETL-only NA rollout. The generated ETL rules also share minute
`:07`. A second region at that minute adds fetch load while TW is unhealthy.

The shipped ETL alarms cannot separate TW from NA. `ExecutionsFailed` is a
property of the shared state machine. `MarketItemsSkipped` has no `region`
dimension. A new dimension without a matching alarm pin would leave the TW
skip alarm on an empty series.

## Decision

Add parameter `EnableNaEtlSchedule` (string, default `false`). When it is
`true`, `infra/etl.yaml` creates one explicit rule `bdo-${Stage}-etl-na`.

- The cron is `cron(22 * * * ? *)` UTC. The input is the literal
  `{"region": "na"}`. The region is not a parameter.
- The target is the existing state machine `bdo-${Stage}-etl`. The rule
  reuses `EtlScheduleRole`. Do not add a role, a `PassRole` grant, or an
  ETL DLQ.
- `BdoRegions` stays `tw`. The ForEach rules, the TW cron, and the insights
  schedules stay unchanged.
- `samconfig.toml` is the source of the flag, on the same path as
  `BdoRegions`. Prod sets `true`. Other stages set `false`.

Add a `region` dimension to `MarketItemsSkipped`, `EtlSuccessfulItems`, and
`EtlFailedItems`. Pin alarm `bdo-${Stage}-market-items-skipped` to
`region=tw`. Keep `bdo-${Stage}-etl-execution-failure` as a machine rollup.

Add a reporter Lambda beside the state machine. EventBridge invokes it on
terminal execution status. It emits `BdoMarket/EtlExecutionTerminal` with
dimensions `service`, `region`, and `status`. Add three NA alarms on that
metric and on NA skips: execution failure, skipped items, and missing
success. The missing-success alarm uses `TreatMissingData: breaching`.

## Consequences

- (+) NA snapshots can run without NA insights or a Discord post.
- (+) TW and NA item metrics and terminal status are separate series.
- (−) A later `BdoRegions=tw,na` deploy must set `EnableNaEtlSchedule=false`
  in the same change. ForEach logical id `EtlSchedulena` uses the same
  physical name. Keep minute `:22` only with the deferred minute map from
  ADR-0036. Do not fall back to the ForEach cron `:07`.
- (−) The missing-success alarm can show ALARM until the first successful
  NA terminal metric exists. That wait is expected. Do not add a second gate.
- (−) The state machine still has no `TimeoutSeconds`. A later change can
  add one. This decision does not.

## Notes

Rollback: set `EnableNaEtlSchedule=false` and deploy. CloudFormation deletes
`bdo-${Stage}-etl-na` only. NA rows remain until the 90-day purge.
`/v1/meta` keeps a data-bearing `active: false` entry while those rows exist.
