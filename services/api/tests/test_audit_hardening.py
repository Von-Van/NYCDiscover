"""Regression tests for the security audit fixes."""

import asyncio
import urllib.request

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest
from test_providers import START, event_hub, event_request

from app import main
from app.body_limit import RequestSizeLimitMiddleware
from app.cache import MemoryProviderCache
from app.config import Settings
from app.observability import _before_breadcrumb, _before_send, _before_send_transaction
from app.providers import ProviderClient, ProviderHub, _http_url


def _request(headers: dict[str, str], client_host: str = "10.0.0.1") -> StarletteRequest:
    return StarletteRequest({
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
        "client": (client_host, 1234),
    })


def test_vercel_ip_header_is_ignored_off_vercel(monkeypatch):
    monkeypatch.setattr(main, "settings", Settings(trust_vercel_ip_header=False))
    spoofed = _request({"x-vercel-forwarded-for": "198.51.100.7"})
    assert main.client_ip(spoofed) == "10.0.0.1"


def test_vercel_ip_header_is_used_on_vercel(monkeypatch):
    monkeypatch.setattr(main, "settings", Settings(trust_vercel_ip_header=True))
    assert main.client_ip(_request({"x-vercel-forwarded-for": "198.51.100.7, 10.0.0.9"})) == "198.51.100.7"
    assert main.client_ip(_request({})) == "10.0.0.1"


def _limited_app(max_bytes: int) -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestSizeLimitMiddleware, max_bytes=max_bytes)

    @app.post("/echo")
    async def echo(request: Request) -> dict[str, int]:
        return {"bytes": len(await request.body())}

    return app


def test_body_limit_rejects_declared_oversized_bodies():
    with TestClient(_limited_app(100)) as client:
        assert client.post("/echo", content=b"x" * 100).json() == {"bytes": 100}
        response = client.post("/echo", content=b"x" * 101)
    assert response.status_code == 413
    assert response.json() == {"detail": "This request is too large."}


def test_body_limit_rejects_chunked_bodies_without_content_length():
    def chunks():
        for _ in range(5):
            yield b"x" * 40

    with TestClient(_limited_app(100)) as client:
        response = client.post("/echo", content=chunks())
    assert response.status_code == 413


def test_api_rejects_oversized_requests_before_parsing():
    with TestClient(main.app) as client:
        response = client.post(
            "/api/v1/itineraries/generate",
            content=b"{" + b" " * main.settings.max_request_bytes + b"}",
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 413


def test_http_url_keeps_only_absolute_http_links():
    assert _http_url(" https://www.nyc.gov/events/1 ") == "https://www.nyc.gov/events/1"
    for value in ("javascript:alert(1)", "JAVASCRIPT:alert(1)", "data:text/html,x", "/events/1", "https:no-host", None, 7):
        assert _http_url(value) is None


def test_event_listings_drop_script_urls_but_keep_a_later_valid_link(monkeypatch):
    async def scenario():
        items = [
            {"id": "a", "name": "Concert", "startDate": START, "latitude": 40.75, "longitude": -73.98,
             "url": "javascript:alert(document.domain)", "link": "https://www.nyc.gov/events/a"},
            {"id": "b", "name": "Reading", "startDate": START, "latitude": 40.75, "longitude": -73.98,
             "url": "javascript:alert(document.domain)"},
        ]
        hub, _ = event_hub(monkeypatch, items)
        events, _ = await hub._event_candidates(event_request())
        by_name = {event.name: event for event in events}
        assert by_name["Concert"].source_url == "https://www.nyc.gov/events/a"
        assert by_name["Concert"].details.source_urls == ("https://www.nyc.gov/events/a",)
        assert by_name["Reading"].source_url is None
        assert by_name["Reading"].details.source_urls == ()

    asyncio.run(scenario())


def test_provider_fetches_refuse_non_http_urls(monkeypatch):
    async def scenario():
        opened = []
        monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: opened.append(args))
        client = ProviderClient(Settings(fixture_mode=False), MemoryProviderCache())
        try:
            await client.fetch_json("nws-hourly", "file:///etc/passwd")
        except ValueError:
            pass
        else:
            raise AssertionError("file:// URLs must be refused")
        assert opened == []

    asyncio.run(scenario())


def test_weather_does_not_follow_forecast_urls_off_the_nws_host(monkeypatch):
    async def scenario():
        hub = ProviderHub(Settings(fixture_mode=False), MemoryProviderCache())
        requested = []

        async def fetch_json(provider, url, **kwargs):
            requested.append(url)
            return {"properties": {"forecastHourly": "https://attacker.example/hourly"}}, False

        monkeypatch.setattr(hub.client, "fetch_json", fetch_json)
        weather, warnings = await hub.weather(event_request())
        assert len(requested) == 1
        assert weather.assumed
        assert warnings

    asyncio.run(scenario())


def test_sentry_breadcrumbs_drop_queries_and_share_ids():
    crumb = _before_breadcrumb({
        "category": "httplib",
        "data": {"url": "https://nominatim.openstreetmap.org/search", "http.query": "q=123+Secret+Street", "http.fragment": ""},
    }, {})
    assert crumb["data"] == {"url": "https://nominatim.openstreetmap.org/search"}

    log = _before_breadcrumb({"category": "uvicorn.access", "message": '"GET /api/v1/geocode?q=Secret%20Street HTTP/1.1" 200'}, {})
    assert log["message"] == '"GET /api/v1/geocode HTTP/1.1" 200'

    share = _before_breadcrumb({"message": "GET /api/v1/shares/abcdefghijklmnopqrstuv"}, {})
    assert share["message"] == "GET /api/v1/shares/:id"


def test_sentry_error_events_scrub_attached_breadcrumbs():
    event = _before_send({
        "request": {"url": "https://x.test/api/v1/shares/abcdefghijklmnopqrstuv?ref=1", "query_string": "ref=1", "data": {"a": 1}},
        "breadcrumbs": {"values": [{"category": "httplib", "data": {"url": "https://n.test/search", "http.query": "q=Secret"}}]},
        "user": {"ip_address": "203.0.113.8"},
    }, {})
    assert event["request"] == {"url": "https://x.test/api/v1/shares/:id"}
    assert event["breadcrumbs"]["values"][0]["data"] == {"url": "https://n.test/search"}
    assert "user" not in event


def test_sentry_transactions_are_scrubbed_like_errors():
    event = _before_send_transaction({
        "type": "transaction",
        "transaction": "/v1/shares/{share_id}",
        "request": {"url": "https://x.test/api/v1/geocode?q=Secret", "query_string": "q=Secret", "headers": {"a": "b"}},
        "contexts": {"trace": {"data": {"url": "https://x.test/api/v1/geocode?q=Secret"}}},
        "spans": [{"description": "GET https://n.test/search?q=Secret", "data": {"url": "https://n.test/search", "http.query": "q=Secret"}}],
        "user": {"id": "1"},
    }, {})
    assert event["request"] == {"url": "https://x.test/api/v1/geocode"}
    assert event["contexts"]["trace"]["data"] == {"url": "https://x.test/api/v1/geocode"}
    assert event["spans"][0] == {"description": "GET https://n.test/search", "data": {"url": "https://n.test/search"}}
    assert event["transaction"] == "/v1/shares/{share_id}"
    assert "user" not in event
