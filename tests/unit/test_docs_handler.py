"""Unit tests for the docs API handler routing, including shared base path."""

from __future__ import annotations

import json
from collections.abc import Callable
from types import ModuleType
from typing import Any

import pytest


def _event(path: str, *, request_path: str | None = None) -> dict[str, Any]:
    """Build a minimal API Gateway REST proxy GET event."""
    return {
        "resource": "/v1/openapi.json" if path.endswith("/v1/openapi.json") else path,
        "path": path,
        "httpMethod": "GET",
        "headers": {"Host": "api.example.com", "Accept": "application/json"},
        "queryStringParameters": None,
        "pathParameters": None,
        "requestContext": {
            "requestId": "req-1",
            "stage": "dev",
            "httpMethod": "GET",
            "path": request_path or path,
            "domainName": "api.example.com",
        },
        "body": None,
        "isBase64Encoded": False,
    }


@pytest.fixture
def docs(load_handler: Callable[[str], ModuleType], monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("SHARED_API_BASE_PATH", "bdo")
    module = load_handler("docs")
    monkeypatch.setattr(module, "_load_spec", lambda: {"openapi": "3.0.0", "paths": {}})
    return module


def test_openapi_matches_unprefixed_path(docs: ModuleType, lambda_context: Any) -> None:
    resp = docs.handler(_event("/v1/openapi.json"), lambda_context)
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["openapi"] == "3.0.0"
    assert body["servers"] == [{"url": "https://api.example.com"}]


def test_openapi_strips_shared_base_path(docs: ModuleType, lambda_context: Any) -> None:
    resp = docs.handler(
        _event("/bdo/v1/openapi.json", request_path="/bdo/v1/openapi.json"),
        lambda_context,
    )
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["servers"] == [{"url": "https://api.example.com/bdo"}]


def test_docs_strips_shared_base_path(docs: ModuleType, lambda_context: Any) -> None:
    resp = docs.handler(_event("/bdo/v1/docs"), lambda_context)
    assert resp["statusCode"] == 200
    assert "swagger-ui" in resp["body"]


def test_unprefixed_path_still_404s_unknown_route(docs: ModuleType, lambda_context: Any) -> None:
    resp = docs.handler(_event("/v1/missing"), lambda_context)
    assert resp["statusCode"] == 404
