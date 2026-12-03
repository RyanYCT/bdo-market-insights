"""Read deploy overrides out of ``samconfig.toml``.

``samconfig.toml`` is the single authoritative home of the active-region toggle
(Req 1.5 / ADR-0036) and of ``EnableNaEtlSchedule`` (ADR-0039). A ``sam deploy
--parameter-overrides`` on the command line replaces the whole parameter set
(unspecified params revert to template defaults), so both ``make deploy`` and
the CI prod deploy re-thread these values from here rather than hardcoding
them inline. The CI region-enum guard (``scripts/validate_regions.py``) reuses
:func:`regions_for_stage` so it checks exactly what will be deployed.

Usage::

    uv run python scripts/samconfig_regions.py prod
    uv run python scripts/samconfig_regions.py prod EnableNaEtlSchedule
"""

from __future__ import annotations

import shlex
import sys
import tomllib
from pathlib import Path

_SAMCONFIG = Path(__file__).resolve().parent.parent / "samconfig.toml"


def override_value(stage: str, key: str, samconfig: Path = _SAMCONFIG) -> str:
    """Return one ``Key=Value`` override for ``stage``.

    SAM accepts ``parameter_overrides`` in two equally valid forms and both are
    handled: a single space-delimited ``Key=Value`` string, or a TOML array of
    ``Key=Value`` strings. Raises ``SystemExit`` when the stage or the key is
    absent, so a misconfigured deploy fails loudly.
    """
    data = tomllib.loads(samconfig.read_text(encoding="utf-8"))
    try:
        overrides = data[stage]["deploy"]["parameters"]["parameter_overrides"]
    except KeyError as exc:
        raise SystemExit(
            f"[{stage}.deploy.parameters].parameter_overrides missing in {samconfig}"
        ) from exc
    # String form -> shlex-split into Key=Value tokens; the TOML-array form is
    # already a list of Key=Value strings.
    tokens = overrides if isinstance(overrides, list) else shlex.split(overrides)
    for token in tokens:
        token_key, sep, value = token.partition("=")
        if sep and token_key == key:
            return value
    raise SystemExit(f"{key} not set in [{stage}.deploy.parameters].parameter_overrides")


def regions_for_stage(stage: str, samconfig: Path = _SAMCONFIG) -> list[str]:
    """Return the ``BdoRegions`` entries configured for ``stage`` in samconfig."""
    value = override_value(stage, "BdoRegions", samconfig)
    return [region.strip() for region in value.split(",") if region.strip()]


def main(argv: list[str]) -> None:
    stage = argv[1] if len(argv) > 1 else "dev"
    key = argv[2] if len(argv) > 2 else "BdoRegions"
    if key == "BdoRegions":
        print(",".join(regions_for_stage(stage)))
        return
    print(override_value(stage, key))


if __name__ == "__main__":
    main(sys.argv)
