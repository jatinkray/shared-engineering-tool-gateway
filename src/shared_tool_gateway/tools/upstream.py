"""HTTP plumbing shared by the real-backend tool adapters.

Upstream failures are mapped once here so every adapter reports them the same way: an upstream
404 becomes ``ResourceNotFoundError`` (gateway 404), and anything else raises, which the gateway
turns into a 502 ``TOOL_EXECUTION_FAILED``. Response bodies are never copied into errors, because
they can echo request data or credentials.
"""

from __future__ import annotations

from typing import Any

import httpx

from ..registry import ResourceNotFoundError


class UpstreamError(RuntimeError):
    """An upstream service answered with an unexpected status or an unreadable body."""


def get_json(
    client: httpx.Client,
    path: str,
    *,
    not_found: str,
    params: dict[str, Any] | None = None,
) -> Any:
    response = client.get(path, params=params)
    return _decode(response, not_found)


def post_json(
    client: httpx.Client, path: str, body: dict[str, Any], *, not_found: str | None
) -> Any:
    """POST and decode JSON. ``not_found=None`` treats a 404 as an upstream fault."""
    response = client.post(path, json=body)
    return _decode(response, not_found)


def _decode(response: httpx.Response, not_found: str | None) -> Any:
    if response.status_code == 404 and not_found is not None:
        raise ResourceNotFoundError(not_found)
    if response.status_code != 200:
        raise UpstreamError(f"upstream returned HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError as exc:
        raise UpstreamError("upstream returned a body that is not JSON") from exc
