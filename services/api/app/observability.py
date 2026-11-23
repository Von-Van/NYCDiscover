from __future__ import annotations

import re
from typing import Any

import sentry_sdk

from .config import Settings

_SHARE_ID = re.compile(r"(/shares?/)[A-Za-z0-9_-]+")
# A "?" glued to a URL or path, plus everything up to the next whitespace or quote.
_QUERY = re.compile(r"(?<=\S)\?[^\s\"'<>]+")
# Span and breadcrumb fields that carry raw query strings or fragments.
_QUERY_KEYS = {"http.query", "http.fragment", "query_string"}


def scrub_text(value: str) -> str:
    """Drop query strings and normalize share IDs inside a URL or log message."""
    return _QUERY.sub("", _SHARE_ID.sub(r"\1:id", value))


def _scrub_data(data: Any) -> None:
    if not isinstance(data, dict):
        return
    for key in _QUERY_KEYS & data.keys():
        data.pop(key, None)
    for key, value in list(data.items()):
        if isinstance(value, str):
            data[key] = scrub_text(value)


def _scrub_request(event: dict[str, Any]) -> None:
    request = event.get("request")
    if isinstance(request, dict):
        request.pop("data", None)
        request.pop("cookies", None)
        request.pop("headers", None)
        request.pop("query_string", None)
        url = request.get("url")
        if isinstance(url, str):
            request["url"] = scrub_text(url)
    event.pop("user", None)


def _scrub_breadcrumb_list(event: dict[str, Any]) -> None:
    breadcrumbs = event.get("breadcrumbs")
    values = breadcrumbs.get("values") if isinstance(breadcrumbs, dict) else breadcrumbs
    if isinstance(values, list):
        for crumb in values:
            if isinstance(crumb, dict):
                _before_breadcrumb(crumb, {})


def _before_send(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any]:
    _scrub_request(event)
    _scrub_breadcrumb_list(event)
    return event


def _before_send_transaction(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any]:
    """Performance events skip before_send, so they need the same scrubbing."""
    _scrub_request(event)
    _scrub_breadcrumb_list(event)
    if isinstance(event.get("transaction"), str):
        event["transaction"] = scrub_text(event["transaction"])
    trace = event.get("contexts", {}).get("trace")
    if isinstance(trace, dict):
        _scrub_data(trace.get("data"))
    for span in event.get("spans") or []:
        if not isinstance(span, dict):
            continue
        if isinstance(span.get("description"), str):
            span["description"] = scrub_text(span["description"])
        _scrub_data(span.get("data"))
    return event


def _before_breadcrumb(crumb: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any]:
    """Outbound geocoder calls and access logs would otherwise record typed locations."""
    if isinstance(crumb.get("message"), str):
        crumb["message"] = scrub_text(crumb["message"])
    _scrub_data(crumb.get("data"))
    return crumb


def configure_sentry(settings: Settings) -> None:
    if not settings.sentry_dsn:
        return
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        send_default_pii=False,
        traces_sample_rate=0.1 if settings.sentry_environment == "production" else 0.0,
        before_send=_before_send,
        before_send_transaction=_before_send_transaction,
        before_breadcrumb=_before_breadcrumb,
    )
