"""Minimal JSON transport for the social adapters.

Standard library only.  Adapters receive a transport callable, so a test can
assert on the exact request without opening a socket, and one place (here)
decides how an HTTP failure becomes an exception.

Error text is truncated and never includes the request payload: the payload is
where access tokens live.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping

__all__ = ["HttpError", "get_json", "post_form", "post_json", "request"]

DEFAULT_TIMEOUT = 15.0
_MAX_BODY = 400


class HttpError(RuntimeError):
    """A non-2xx answer, or no answer at all (``status == 0``)."""

    def __init__(self, status: int, body: str, url: str) -> None:
        self.status = int(status)
        self.body = (body or "")[:_MAX_BODY]
        self.url = url
        super().__init__(f"HTTP {self.status} from {_host(url)}: {self.body}")


def _host(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).netloc or url
    except ValueError:
        return url


def _encode(payload: Mapping[str, Any], form: bool) -> bytes:
    if form:
        return urllib.parse.urlencode({k: v for k, v in payload.items() if v is not None}).encode()
    return json.dumps(payload, ensure_ascii=False).encode()


def request(
    method: str,
    url: str,
    *,
    payload: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    form: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """Perform one request and decode a JSON object (``{}`` for an empty body)."""

    data = None
    if payload is not None:
        data = _encode(payload, form)
    req = urllib.request.Request(url, data=data, method=method.upper())
    if data is not None and not form:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    elif data is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")
    req.add_header("Accept", "application/json")
    for key, value in (headers or {}).items():
        if value is not None:
            req.add_header(key, str(value))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:  # noqa: S310 - fixed hosts
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:  # pragma: no cover - network path
        raise HttpError(exc.code, exc.read().decode("utf-8", "replace"), url) from None
    except urllib.error.URLError as exc:  # pragma: no cover - network path
        raise HttpError(0, str(exc.reason), url) from None
    if not raw.strip():
        return {}
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw[:_MAX_BODY]}
    return decoded if isinstance(decoded, dict) else {"data": decoded}


def post_json(url: str, payload: Mapping[str, Any], **kwargs: Any) -> dict:
    return request("POST", url, payload=payload, **kwargs)


def post_form(url: str, payload: Mapping[str, Any], **kwargs: Any) -> dict:
    return request("POST", url, payload=payload, form=True, **kwargs)


def get_json(url: str, **kwargs: Any) -> dict:
    return request("GET", url, **kwargs)
