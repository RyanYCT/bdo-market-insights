"""API Gateway path helpers for the shared front-door mapping."""

from __future__ import annotations

import os
import re
from typing import Any

#: Env var carrying ``SharedApiBasePath`` (no leading slash), e.g. ``bdo``.
_BASE_PATH_ENV = "SHARED_API_BASE_PATH"


def shared_api_strip_prefixes(base_path: str | None = None) -> list[str | re.Pattern[Any]]:
    """Return Powertools ``strip_prefixes`` for a shared-domain base path.

    Custom-domain API mappings inject the mapping key into the Lambda
    ``path`` (``/bdo/v1/...``). Powertools matches registered routes against
    that path, so the prefix must be stripped first. ``strip_prefixes`` only
    removes the prefix when it is actually present, which leaves the
    execute-api URL and a root-mapped exclusive custom domain unchanged.

    ``base_path`` defaults to ``SHARED_API_BASE_PATH``. Empty / ``none``
    disables stripping (returns an empty list).
    """
    raw = base_path if base_path is not None else os.environ.get(_BASE_PATH_ENV, "")
    cleaned = raw.strip().strip("/")
    if not cleaned or cleaned.lower() == "none":
        return []
    return [f"/{cleaned}"]
