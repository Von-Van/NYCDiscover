from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import html
import urllib.parse
import urllib.request
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from .areas import find_area
from .cache import ProviderCache
from .config import Settings
from .domain import (
    CATEGORY_DEFAULTS,
    Candidate,
    Coordinates,
    ItineraryInput,
    PlaceDetails,
    WeatherContext,
    WeatherPeriod,
)
from .curated import merge_curated
from .fixtures import fixture_candidates, fixture_weather, fixture_today_events
from .limits import MemoryProviderThrottle, ProviderThrottle
from .time_math import NYC


NYC_BOUNDS = {
    "south": 40.4774,
    "north": 40.9176,
    "west": -74.2591,
    "east": -73.7002,
}

# Nominatim allows roughly one lookup a second, so only a handful of distinct
# addresses per request are worth the latency. Past the budget an event falls back
# to its neighborhood centroid instead of being dropped.
EVENT_GEOCODE_BUDGET = 6
MAX_EVENT_PAGES = 20


class ProviderClient:
    def __init__(
        self,
        settings: Settings,
        cache: ProviderCache,
        throttle: ProviderThrottle | None = None,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self.throttle = throttle or MemoryProviderThrottle()

    async def fetch_json(
        self,
        provider: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        ttl_seconds: int = 900,
        stale_seconds: int = 86400,
        minimum_interval_seconds: float = 0.2,
        request_timeout_seconds: float = 12,
        method: str = "GET",
        body: bytes | None = None,
    ) -> tuple[dict[str, Any] | list[Any], bool]:
        query = urllib.parse.urlencode(params or {})
        full_url = f"{url}?{query}" if query and method == "GET" else url
        # urllib also opens file:// and ftp:// URLs; providers are only ever http(s).
        if urllib.parse.urlsplit(full_url).scheme.lower() not in {"http", "https"}:
            raise ValueError(f"{provider} URL must use http or https")
        cache_material = f"{method}:{full_url}:{body.decode() if body else ''}"
        cache_key = f"{provider}:{hashlib.sha256(cache_material.encode()).hexdigest()}"
        cached = await self.cache.get(cache_key)
        if cached is not None:
            return cached, False
        await self.throttle.wait(provider, minimum_interval_seconds)
        request_headers = {
            "Accept": "application/json",
            "User-Agent": self.settings.user_agent,
            **(headers or {}),
        }
        request = urllib.request.Request(full_url, data=body, headers=request_headers, method=method)

        def execute() -> dict[str, Any] | list[Any]:
            with urllib.request.urlopen(request, timeout=request_timeout_seconds) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            payload = await asyncio.to_thread(execute)
            await self.cache.set(cache_key, payload, ttl_seconds, stale_seconds)
            return payload, False
        except Exception:
            stale = await self.cache.get(cache_key, allow_stale=True)
            if stale is not None:
                return stale, True
            raise


class ProviderHub:
    def __init__(
        self,
        settings: Settings,
        cache: ProviderCache,
        throttle: ProviderThrottle | None = None,
    ) -> None:
        self.settings = settings
        self.client = ProviderClient(settings, cache, throttle)

    async def geocode(self, query: str) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
        if self.settings.fixture_mode:
            area = find_area(query)
            return (
                [
                    {
                        "label": f"{query}, New York, NY",
                        "latitude": area.coordinates.latitude if area else 40.7870,
                        "longitude": area.coordinates.longitude if area else -73.9754,
                    }
                ],
                (),
            )
        payload, stale = await self.client.fetch_json(
            "nominatim",
            self.settings.nominatim_url,
            params={
                "q": f"{query}, New York City, NY",
                "format": "jsonv2",
                "countrycodes": "us",
                "limit": 5,
                "viewbox": "-74.2591,40.9176,-73.7002,40.4774",
                "bounded": 1,
            },
            ttl_seconds=604800,
            stale_seconds=2592000,
            minimum_interval_seconds=1.05,
        )
        results = []
        for item in payload if isinstance(payload, list) else []:
            lat, lon = float(item["lat"]), float(item["lon"])
            if _inside_nyc(lat, lon):
                results.append(
                    {"label": item.get("display_name", query), "latitude": lat, "longitude": lon}
                )
        warnings = ("Geocoder returned cached data.",) if stale else ()
        return results, warnings

    async def weather(self, request: ItineraryInput) -> tuple[WeatherContext, tuple[str, ...]]:
        if self.settings.fixture_mode:
            return fixture_weather(self.settings.fixture_weather), ()
        try:
            latitude = round(request.coordinates.latitude, 3)
            longitude = round(request.coordinates.longitude, 3)
            point, point_stale = await self.client.fetch_json(
                "nws-points",
                f"{self.settings.nws_url}/points/{latitude:.3f},{longitude:.3f}",
                ttl_seconds=86400,
                stale_seconds=604800,
            )
            # The follow-up URL comes from the response body; never follow it off NWS.
            hourly_url = _same_origin(point["properties"]["forecastHourly"], self.settings.nws_url)
            hourly, hourly_stale = await self.client.fetch_json(
                "nws-hourly", hourly_url, ttl_seconds=1800, stale_seconds=21600
            )
            periods = hourly.get("properties", {}).get("periods", [])
            period = min(
                periods,
                key=lambda item: abs(
                    (
                        (_parse_datetime(item.get("startTime")) or request.start_at)
                        - request.start_at
                    ).total_seconds()
                ),
            ) if periods else {}
            probability = period.get("probabilityOfPrecipitation", {}).get("value") or 0
            description = str(period.get("shortForecast", "Weather details unavailable"))
            wet = probability >= 45 or any(
                word in description.lower() for word in ("rain", "shower", "storm", "snow")
            )
            context = WeatherContext(
                summary=description,
                temperature_f=period.get("temperature"),
                precipitation_probability=int(probability),
                is_wet=wet,
                is_severe=any(word in description.lower() for word in ("severe", "thunderstorm")),
                periods=tuple(WeatherPeriod(
                    start_at=_parse_datetime(item['startTime']), end_at=_parse_datetime(item['endTime']),
                    precipitation_probability=int(item.get('probabilityOfPrecipitation', {}).get('value') or 0),
                    is_severe=any(w in str(item.get('shortForecast', '')).lower() for w in ('severe', 'thunderstorm')),
                ) for item in periods if _parse_datetime(item.get('startTime')) and _parse_datetime(item.get('endTime'))),
            )
            warnings = ("Weather provider returned cached data.",) if point_stale or hourly_stale else ()
            return context, warnings
        except Exception:
            return replace(fixture_weather("clear"), assumed=True), (
                "Live weather is unavailable; using a neutral weather assumption.",
            )

    async def candidates(self, request: ItineraryInput) -> tuple[list[Candidate], tuple[str, ...]]:
        if self.settings.fixture_mode:
            return fixture_candidates(request), ()
        tasks = [self._overpass_candidates(request)]
        if self.settings.nyc_event_calendar_key:
            tasks.append(self._event_candidates(request))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        candidates: list[Candidate] = []
        warnings: list[str] = []
        for result in results:
            if isinstance(result, Exception):
                warnings.append("A live provider failed; remaining sources were used.")
                continue
            items, provider_warnings = result
            candidates.extend(items)
            warnings.extend(provider_warnings)
        if not self.settings.nyc_event_calendar_key:
            warnings.append("NYC Event Calendar is disabled until NYC_EVENT_CALENDAR_KEY is set.")
        return merge_curated(candidates, request), tuple(dict.fromkeys(warnings))

    async def _overpass_candidates(
        self, request: ItineraryInput
    ) -> tuple[list[Candidate], tuple[str, ...]]:
        # Coarsen the origin before provider requests so cached responses never fingerprint
        # a user's precise starting point.
        lat = round(request.coordinates.latitude, 3)
        lon = round(request.coordinates.longitude, 3)
        latitude_delta = request.radius_miles / 69
        longitude_delta = request.radius_miles / (69 * math.cos(math.radians(lat)))
        bounds = (
            round(lat - latitude_delta, 4),
            round(lon - longitude_delta, 4),
            round(lat + latitude_delta, 4),
            round(lon + longitude_delta, 4),
        )
        bbox = ",".join(str(value) for value in bounds)
        query = f"""
        [out:json][timeout:15];
        (
          nwr({bbox})["amenity"~"restaurant|bar|cafe|library"];
          nwr({bbox})["tourism"~"museum|gallery|attraction"];
          nwr({bbox})["leisure"="park"];
          nwr({bbox})["shop"="books"];
        );
        out center tags 90;
        """
        payload = None
        stale = False
        fallback_used = False
        last_error: Exception | None = None
        endpoints = tuple(
            dict.fromkeys((self.settings.overpass_url, self.settings.overpass_fallback_url))
        )
        for index, endpoint in enumerate(endpoints):
            try:
                payload, stale = await self.client.fetch_json(
                    "overpass",
                    endpoint,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    body=urllib.parse.urlencode({"data": query}).encode(),
                    method="POST",
                    ttl_seconds=21600,
                    stale_seconds=172800,
                    minimum_interval_seconds=1.0,
                    request_timeout_seconds=8 if index == 0 else 14,
                )
                fallback_used = index > 0
                break
            except Exception as exc:
                last_error = exc
        if payload is None:
            raise last_error or RuntimeError("OpenStreetMap places are unavailable")
        candidates = []
        for element in payload.get("elements", []) if isinstance(payload, dict) else []:
            tags = element.get("tags", {})
            name = tags.get("name")
            center = element.get("center", element)
            if not name or "lat" not in center or "lon" not in center:
                continue
            category = _category_from_tags(tags)
            duration, cost_low, cost_high, indoor, moods = CATEGORY_DEFAULTS[category]
            notes = ["Cost and duration are category-based estimates."]
            if tags.get("opening_hours"):
                notes.append("Opening hours are provider-supplied; verify before leaving.")
            candidates.append(
                Candidate(
                    id=f"osm-{element.get('type')}-{element.get('id')}",
                    name=name,
                    category=category,
                    mood_tags=moods,
                    coordinates=Coordinates(float(center["lat"]), float(center["lon"])),
                    duration_minutes=duration,
                    cost_low=cost_low,
                    cost_high=cost_high,
                    indoor=indoor,
                    source_name="OpenStreetMap",
                    source_url=f"https://www.openstreetmap.org/{element.get('type')}/{element.get('id')}",
                    confidence=0.68 if tags.get("opening_hours") else 0.58,
                    estimate_notes=tuple(notes),
                    opening_hours=tags.get("opening_hours"),
                    brand=_brand_from_tags(tags),
                    schedule_kind="opening_hours",
                    details=PlaceDetails(price_status="free" if category == "library" else "estimated"),
                )
            )
        warnings: list[str] = []
        if stale:
            warnings.append("OpenStreetMap places were served from stale cache.")
        if fallback_used:
            warnings.append("OpenStreetMap places used an alternate public endpoint.")
        return candidates, tuple(warnings)

    async def _calendar_events(self, start_at: datetime) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
        """Read every page of the NYC day, shared by browsing and planning caches."""
        start_at = start_at.astimezone(NYC).replace(hour=0, minute=0, second=0, microsecond=0)
        end_at = start_at + timedelta(days=1)
        event_date_format = "%m/%d/%Y %I:%M %p"
        params = {"startDate": start_at.strftime(event_date_format), "endDate": end_at.strftime(event_date_format), "sort": "DATE"}
        events: dict[tuple[str, str, str], dict[str, Any]] = {}
        warnings: list[str] = []
        for page in range(1, MAX_EVENT_PAGES + 1):
            try:
                payload, stale = await self.client.fetch_json(
                    "nyc-events", self.settings.nyc_event_calendar_url,
                    params={**params, **({"pageNumber": page} if page > 1 else {})},
                    headers={"Ocp-Apim-Subscription-Key": self.settings.nyc_event_calendar_key},
                    ttl_seconds=1800, stale_seconds=43200,
                )
                if not isinstance(payload, (dict, list)) or (isinstance(payload, dict) and not any(isinstance(payload.get(k), list) for k in ("items", "events", "results", "data"))):
                    raise ValueError("Unexpected NYC calendar response")
            except Exception:
                if page == 1:
                    raise
                warnings.append("Some NYC calendar pages could not be loaded; this list may be incomplete.")
                break
            if stale:
                warnings.append("NYC events were served from stale cache. Recheck the organizer's listing.")
            items = _find_event_list(payload)
            before = len(events)
            for item in items:
                key = (str(item.get("id") or item.get("guid") or item.get("name")), str(item.get("sequence", "")), str(item.get("startDate") or item.get("start")))
                events[key] = item
            pagination = payload.get("pagination", {}) if isinstance(payload, dict) else {}
            pages = pagination.get("numPages", 1) if isinstance(pagination, dict) else 1
            if not isinstance(pages, int) or page >= pages or pagination.get("isLastPage") is True:
                break
            if len(events) == before or page == MAX_EVENT_PAGES:
                warnings.append("The NYC calendar returned a partial list; check the city calendar for more events.")
                break
        return list(events.values()), tuple(dict.fromkeys(warnings))

    async def events(self, request: ItineraryInput) -> tuple[list[Candidate], tuple[str, ...]]:
        if self.settings.fixture_mode:
            return fixture_today_events(request.start_at), ()
        if not self.settings.nyc_event_calendar_key:
            raise RuntimeError("NYC calendar is not configured")
        return await self._event_candidates(request)

    async def _event_candidates(
        self, request: ItineraryInput
    ) -> tuple[list[Candidate], tuple[str, ...]]:
        raw_events, calendar_warnings = await self._calendar_events(request.start_at)
        events: list[Candidate] = []
        geocoded: dict[str, Coordinates | None] = {}
        approximated_events = 0
        unmapped_events = 0
        for raw in raw_events:
            start_at = _parse_datetime(raw.get("startDate") or raw.get("start") or raw.get("startDateTime"))
            end_at = _parse_datetime(raw.get("endDate") or raw.get("end") or raw.get("endDateTime"))
            name = raw.get("name") or raw.get("title")
            if not name or not start_at or _event_is_canceled(raw) or _event_is_virtual(_event_address(raw), _event_venue(raw), name):
                continue
            if start_at.date() != request.start_at.astimezone(NYC).date():
                continue
            coordinates = _event_coordinates(raw)
            approximate_area: str | None = None
            if not coordinates:
                coordinates, approximate_area = await self._locate_event(raw, geocoded)
            if not coordinates:
                unmapped_events += 1
                continue
            notes = ["Verify event details before leaving."]
            if approximate_area:
                approximated_events += 1
                notes.insert(
                    0,
                    f"Location is approximate: placed in {approximate_area} because the listing "
                    "has no mappable address. Check the listing before travelling.",
                )
            duration = int((end_at - start_at).total_seconds() / 60) if end_at else 75
            description = ' '.join(html.unescape(re.sub(r'<[^>]*>', ' ', str(raw.get('shortDesc') or raw.get('description') or raw.get('desc') or ''))).split())[:500]
            category = _event_category(raw)
            price_low, price_high, price_status = _event_price(raw, description)
            if price_status == 'unknown':
                notes.append("Admission price is unknown; the budget includes an estimated allowance.")
            drop_in = raw.get('dropIn') is True or str(raw.get('attendanceMode', '')).lower() in {'drop-in', 'drop_in'}
            recurrence = 'recurring' if raw.get('recurring') is True else 'one_off' if raw.get('oneTimeOnly') is True else 'unknown'
            boroughs = raw.get('boroughs') or []
            if isinstance(boroughs, str):
                boroughs = [boroughs]
            if drop_in:
                duration = int(raw.get('visitDurationMinutes') or 45)
            listing_url = next(filter(None, (_http_url(raw.get(key)) for key in ('url', 'link', 'permalink'))), None)
            events.append(
                Candidate(
                    id=f"nyc-event-{raw.get('id', name)}",
                    name=str(name),
                    category=category,
                    mood_tags=CATEGORY_DEFAULTS.get(category, CATEGORY_DEFAULTS['event'])[4],
                    coordinates=coordinates,
                    duration_minutes=max(30, min(duration, 180)),
                    cost_low=price_low,
                    cost_high=price_high,
                    indoor=None,
                    source_name="NYC Event Calendar",
                    source_url=listing_url,
                    confidence=0.5 if approximate_area else 0.72,
                    start_at=start_at,
                    end_at=end_at,
                    estimate_notes=tuple(notes),
                    location_is_approximate=bool(approximate_area),
                    schedule_kind='drop_in' if drop_in else 'fixed_start',
                    recurrence=recurrence,
                    final_day=end_at.date().isoformat() if raw.get('finalDay') is True and end_at else None,
                    details=PlaceDetails(description=description, activity=description[:240] or 'Attend the listed activity; check the organizer for details.', price_status=price_status,
                        registration='Registration required; check the organizer.' if raw.get('registrationRequired') is True else None,
                        neighborhood=approximate_area or _event_venue(raw) or _event_address(raw) or '',
                        borough=', '.join({'Mn':'Manhattan','Bk':'Brooklyn','Qn':'Queens','Bx':'The Bronx','SI':'Staten Island'}.get(b, b) for b in boroughs if isinstance(b, str)),
                        source_urls=(listing_url,) if listing_url else ()),
                )
            )
        warnings: list[str] = list(calendar_warnings)
        if approximated_events:
            warnings.append(
                "Some events are placed at an approximate neighborhood location because the "
                "listing has no mappable address."
            )
        if unmapped_events:
            warnings.append("Some NYC events could not be mapped and were omitted.")
        return events, tuple(warnings)

    async def _locate_event(
        self, raw: dict[str, Any], geocoded: dict[str, Coordinates | None]
    ) -> tuple[Coordinates | None, str | None]:
        """Locate an event without coordinates, ballparking it rather than losing it.

        Returns the coordinates plus the name of the area they were ballparked from,
        or None for that name when the location is exact.
        """
        address = _event_address(raw)
        venue = _event_venue(raw)
        if _event_is_virtual(address, venue, raw.get("name")):
            return None, None
        for query in (address, venue):
            if not _is_geocodable(query):
                continue
            if query not in geocoded:
                if len(geocoded) >= EVENT_GEOCODE_BUDGET:
                    break
                geocoded[query] = await self._geocode_one(query)
            if geocoded[query]:
                return geocoded[query], None
        # Nothing precise: fall back to the neighborhood the listing names. The event
        # name is the last resort, so "Concert in Prospect Park" still lands nearby.
        area = find_area(address) or find_area(venue) or find_area(_event_text(raw.get("name")))
        return (area.coordinates, area.name) if area else (None, None)

    async def _geocode_one(self, query: str) -> Coordinates | None:
        try:
            matches, _ = await self.geocode(query)
        except Exception:
            return None
        if not matches:
            return None
        return Coordinates(float(matches[0]["latitude"]), float(matches[0]["longitude"]))


def _same_origin(url: Any, base: str) -> str:
    target, expected = urllib.parse.urlsplit(str(url)), urllib.parse.urlsplit(base)
    if (target.scheme.lower(), target.netloc.lower()) != (expected.scheme.lower(), expected.netloc.lower()):
        raise ValueError("Provider returned a URL on an unexpected host")
    return str(url)


def _http_url(value: Any) -> str | None:
    """Keep only absolute http(s) links: listing text must never become a script URL."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    parsed = urllib.parse.urlsplit(candidate)
    return candidate if parsed.scheme.lower() in {"http", "https"} and parsed.netloc else None


def _inside_nyc(lat: float, lon: float) -> bool:
    return (
        NYC_BOUNDS["south"] <= lat <= NYC_BOUNDS["north"]
        and NYC_BOUNDS["west"] <= lon <= NYC_BOUNDS["east"]
    )


def _category_from_tags(tags: dict[str, str]) -> str:
    if tags.get("amenity") in {"restaurant", "bar", "cafe", "library"}:
        return tags["amenity"]
    if tags.get("tourism") in {"museum", "gallery"}:
        return tags["tourism"]
    if tags.get("leisure") == "park":
        return "park"
    if tags.get("shop") == "books":
        return "bookstore"
    return "landmark"


def _brand_from_tags(tags: dict[str, str]) -> str | None:
    """Preserve a provider brand label; ranking decides whether it is a major chain."""
    brand = tags.get("brand")
    if brand:
        return brand
    # A `brand:wikidata` id without a `brand` name still marks a branded branch.
    return tags.get("name") if tags.get("brand:wikidata") else None


def _find_event_list(payload: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    for key in ("items", "events", "results", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _event_coordinates(raw: dict[str, Any]) -> Coordinates | None:
    location = raw.get("location") if isinstance(raw.get("location"), dict) else {}
    latitude = raw.get("latitude") or raw.get("lat") or location.get("latitude") or location.get("lat")
    longitude = raw.get("longitude") or raw.get("lon") or raw.get("lng") or location.get(
        "longitude"
    ) or location.get("lon") or location.get("lng")
    if latitude is None or longitude is None:
        return None
    coords = Coordinates(float(latitude), float(longitude))
    return coords if _inside_nyc(coords.latitude, coords.longitude) else None


def _event_address(raw: dict[str, Any]) -> str | None:
    address = raw.get("address")
    if isinstance(address, str):
        return address.strip() or None
    if isinstance(address, list):
        parts = [str(part).strip() for part in address if str(part).strip()]
        return ", ".join(parts) or None
    if isinstance(address, dict):
        parts = [
            str(address[key]).strip()
            for key in ("venue", "address", "street", "city", "state", "zip")
            if address.get(key)
        ]
        return ", ".join(dict.fromkeys(parts)) or None
    return None


def _event_venue(raw: dict[str, Any]) -> str | None:
    for key in ("venue", "locationName", "place"):
        value = _event_text(raw.get(key))
        if value:
            return value
    location = raw.get("location")
    if isinstance(location, str):
        return _event_text(location)
    if isinstance(location, dict):
        for key in ("name", "venue", "label"):
            value = _event_text(location.get(key))
            if value:
                return value
    address = raw.get("address")
    if isinstance(address, dict):
        return _event_text(address.get("venue"))
    return None


def _event_text(value: Any) -> str | None:
    return str(value).strip() or None if isinstance(value, str) else None


VIRTUAL_LOCATION_PHRASES = (
    "online",
    "virtual",
    "webinar",
    "livestream",
    "live stream",
    "zoom",
)

VAGUE_LOCATION_PHRASES = (
    "check website",
    "citywide",
    "locations across",
    "multiple locations",
    "to be announced",
    "tbd",
    "various locations",
)


def _event_is_virtual(*values: Any) -> bool:
    """Online-only listings have nowhere to go, so they are dropped, not placed."""
    return any(
        phrase in " ".join(str(value).lower().split())
        for value in values
        if isinstance(value, str)
        for phrase in VIRTUAL_LOCATION_PHRASES
    )


def _is_geocodable(text: str | None) -> bool:
    """Spend a geocode call only on text that could name a single place."""
    if not text:
        return False
    normalized = " ".join(text.lower().split())
    return not any(phrase in normalized for phrase in VAGUE_LOCATION_PHRASES)


def _event_is_canceled(raw: dict[str, Any]) -> bool:
    value = raw.get("canceled", raw.get("cancelled"))
    return value is True or str(value).strip().lower() in {"1", "true", "yes"} or str(raw.get("status", "")).lower() in {"cancelled", "canceled"}


def _parse_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=NYC)
        return parsed.astimezone(NYC)
    except ValueError:
        return None


def _event_category(raw: dict[str, Any]) -> str:
    value = str(raw.get('category') or raw.get('categories') or raw.get('eventType') or '').lower()
    for category, words in {'music': ('music', 'concert'), 'comedy': ('comedy',), 'trivia': ('trivia',),
                            'market': ('market',), 'gallery': ('exhibition', 'gallery'), 'park': ('nature walk',)}.items():
        if any(word in value for word in words):
            return category
    return 'event'


def _event_price(raw: dict[str, Any], description: str) -> tuple[float, float, str]:
    if raw.get('isFree') is True or str(raw.get('cost', '')).strip().lower() == 'free':
        return 0, 0, 'free'
    # Match explicit admission language, not e.g. "free refreshments".
    if re.search(r'\b(?:admission is free|free admission|a free (?:city-sponsored )?(?:workshop|event|concert))\b', description, re.I) and not re.search(r'\b(?:not free|not a free)\b', description, re.I):
        return 0, 0, 'free'
    cost = raw.get('cost')
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost <= 500:
        return float(cost), float(cost), 'free' if cost == 0 else 'verified'
    return 0, 25, 'unknown'
