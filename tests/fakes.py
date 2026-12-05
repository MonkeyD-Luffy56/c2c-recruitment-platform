"""Test doubles for HTTP access (no network in unit tests)."""
from __future__ import annotations

import json as _json
from typing import Any

import requests


class FakeResponse:
    def __init__(self, status_code: int = 200, body: Any = "", headers: dict | None = None, url: str = ""):
        self.status_code = status_code
        self.headers = headers or {}
        self.url = url
        if isinstance(body, (dict, list)):
            self.text = _json.dumps(body)
        else:
            self.text = body
        self.content = self.text.encode("utf-8")

    def json(self):
        return _json.loads(self.text)


class FakeSession:
    """Maps URL prefixes to a response or a list of responses (served in order)."""

    def __init__(self, routes: dict[str, Any]):
        self.routes = {k: (list(v) if isinstance(v, list) else v) for k, v in routes.items()}
        self.headers: dict[str, str] = {}
        self.calls: list[tuple[str, dict | None]] = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params))
        for prefix in sorted(self.routes, key=len, reverse=True):
            if url.startswith(prefix):
                value = self.routes[prefix]
                if isinstance(value, list):
                    value = value.pop(0) if len(value) > 1 else value[0]
                if isinstance(value, Exception):
                    raise value
                return value
        raise requests.ConnectionError(f"no fake route for {url}")
