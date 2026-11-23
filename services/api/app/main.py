from __future__ import annotations

import hmac
import secrets
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta

from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .body_limit import RequestSizeLimitMiddleware
from .cache import MemoryProviderCache, PostgresProviderCache
from .config import settings
from .database import Database
from .engine import generate_itineraries
from .events import event_browsing_input, today_events_response
from .domain import Coordinates, ItineraryInput
from .fieldguide import discovery_response, remix_inputs, remixed_response
from .options import apply_generation_option, itinerary_input
from .limits import (
    MemoryProviderThrottle,
    MemoryRateLimiter,
    PostgresProviderThrottle,
    PostgresRateLimiter,
    ProviderBusyError,
    anonymized_client_key,
)
from .observability import configure_sentry
from .prefix import ServicePrefixMiddleware
from .providers import ProviderHub
from .schemas import (
    ApplyOptionRequest,
    CreateShareRequest,
    CreateShareResponse,
    GenerateRequest,
    GenerationResponse,
    GeocodeResponse,
    HealthResponse,
    SharedItineraryResponse,
    DiscoveryResponse,
    RemixRequest,
    RemixResponse,
    TodayEventsRequest,
    TodayEventsResponse,
)
from .sharing import PostgresShareStore, sign_snapshot, verify_generation, verify_snapshot
from .time_math import NYC

REMIX_SIGNATURE_MAX_AGE_SECONDS = 24 * 60 * 60


configure_sentry(settings)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate_live()
    database = None
    if settings.database_url:
        try:
            database = await Database.connect(settings.database_url)
            if not await database.schema_ready():
                raise RuntimeError("Database migrations have not been applied.")
        except Exception:
            if not settings.fixture_mode:
                raise
            if database:
                await database.close()
            database = None

    if not settings.fixture_mode and database is None:
        raise RuntimeError("Live mode requires a migrated PostgreSQL database.")

    cache = (
        MemoryProviderCache()
        if settings.fixture_mode
        else PostgresProviderCache(database.pool)
    )
    throttle = (
        MemoryProviderThrottle()
        if settings.fixture_mode
        else PostgresProviderThrottle(database.pool)
    )
    app.state.cache = cache
    app.state.database = database
    app.state.providers = ProviderHub(settings, cache, throttle)
    app.state.rate_limiter = (
        PostgresRateLimiter(database.pool)
        if database and not settings.fixture_mode
        else MemoryRateLimiter()
    )
    app.state.share_store = PostgresShareStore(database.pool) if database else None
    # Live instances share a stable key; local fixtures can edit without a database.
    app.state.swap_signing_secret = (settings.share_signing_secret or secrets.token_urlsafe(32)) + ":options"
    yield
    await cache.close()
    if database:
        await database.close()


app = FastAPI(
    title="NYC Discover API",
    version="0.1.0",
    description="Same-day, constraint-aware NYC itinerary generation.",
    lifespan=lifespan,
    docs_url="/docs" if settings.api_docs_enabled else None,
    redoc_url="/redoc" if settings.api_docs_enabled else None,
    openapi_url="/openapi.json" if settings.api_docs_enabled else None,
)
# Added first so CORS (added last, outermost) still decorates 413 responses.
app.add_middleware(RequestSizeLimitMiddleware, max_bytes=settings.max_request_bytes)
app.add_middleware(ServicePrefixMiddleware, prefix="/api")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/healthz", response_model=HealthResponse)
async def health(request: Request) -> HealthResponse | JSONResponse:
    database = request.app.state.database
    database_status = database.status if database else "memory"
    status = "ok"
    if database:
        try:
            await database.ping()
        except Exception:
            database_status = "unavailable"
            status = "degraded"
    response = HealthResponse(
        status=status,
        database=database_status,
        fixture_mode=settings.fixture_mode,
        sharing_enabled=(
            request.app.state.share_store is not None
            and bool(settings.share_signing_secret)
        ),
    )
    if status == "degraded" and not settings.fixture_mode:
        return JSONResponse(status_code=503, content=response.model_dump(mode="json"))
    return response


def client_ip(request: Request) -> str:
    """The address rate limits key on, trusting a forwarding header only on Vercel.

    Off Vercel, run uvicorn with --proxy-headers and --forwarded-allow-ips set to the
    reverse proxy so that request.client reflects the real client.
    """
    if settings.trust_vercel_ip_header:
        forwarded = request.headers.get("x-vercel-forwarded-for", "").split(",", 1)[0].strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


async def enforce_limit(
    request: Request,
    scope: str,
    limit: int,
    window_seconds: int,
) -> None:
    if settings.fixture_mode:
        return
    automation_secret = request.headers.get("x-vercel-protection-bypass", "")
    if (
        settings.vercel_automation_bypass_secret
        and automation_secret
        and hmac.compare_digest(
            automation_secret, settings.vercel_automation_bypass_secret
        )
    ):
        return
    ip_address = client_ip(request)
    secret = settings.request_hash_secret or "fixture-local-rate-limit"
    key = anonymized_client_key(ip_address, secret, scope)
    try:
        retry_after = await request.app.state.rate_limiter.check(key, limit, window_seconds)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Shared request controls are temporarily unavailable.",
        ) from exc
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please try again shortly.",
            headers={"Retry-After": str(retry_after)},
        )


def require_today(start_at: datetime) -> None:
    now = datetime.now(NYC)
    if start_at.date() != now.date():
        raise HTTPException(status_code=422, detail="The MVP only supports plans for today.")
    if start_at < now - timedelta(minutes=5):
        raise HTTPException(status_code=422, detail="The start time must be now or later today.")


async def fetch_planning_context(request: Request, brief: ItineraryInput):
    try:
        weather, weather_warnings = await request.app.state.providers.weather(brief)
        candidates, candidate_warnings = await request.app.state.providers.candidates(brief)
    except ProviderBusyError as exc:
        raise HTTPException(status_code=503, detail="Live data providers are busy. Try again shortly.") from exc
    return weather, candidates, (*weather_warnings, *candidate_warnings)


def sign_generation(
    request: Request, brief: GenerateRequest, generation: GenerationResponse, issued_at: int | None = None
) -> None:
    generation.swap_token = sign_snapshot(brief, generation, request.app.state.swap_signing_secret, issued_at)
    if request.app.state.share_store and settings.share_signing_secret:
        generation.snapshot_token = sign_snapshot(brief, generation, settings.share_signing_secret, issued_at)


@app.get("/v1/geocode", response_model=GeocodeResponse)
async def geocode(
    request: Request, q: str = Query(min_length=3, max_length=120)
) -> GeocodeResponse:
    await enforce_limit(request, "geocode", 30, 600)
    try:
        results, warnings = await request.app.state.providers.geocode(q.strip())
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Geocoding is temporarily unavailable.") from exc
    return GeocodeResponse(results=results, warnings=list(warnings))


@app.post("/v1/itineraries/generate", response_model=GenerationResponse)
async def generate(payload: GenerateRequest, request: Request) -> GenerationResponse:
    await enforce_limit(request, "generate", 6, 600)
    planner_input = itinerary_input(payload)
    require_today(planner_input.start_at)
    weather, candidates, warnings = await fetch_planning_context(request, planner_input)
    try:
        result = await run_in_threadpool(generate_itineraries, planner_input, candidates, weather, warnings)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response = GenerationResponse.model_validate({
        "weather": asdict(result.weather),
        "plans": [asdict(plan) for plan in result.plans],
        "warnings": list(result.warnings),
        "generated_at": result.generated_at,
        "data_mode": "fixture" if settings.fixture_mode else "live",
        "snapshot_token": None,
        "candidate_context": [asdict(candidate) for candidate in result.candidate_context],
    })
    sign_generation(request, payload, response)
    return response


@app.post("/v1/discovery/today", response_model=DiscoveryResponse)
async def discover_today(payload: GenerateRequest, request: Request) -> DiscoveryResponse:
    await enforce_limit(request, "discovery", 20, 600)
    brief = itinerary_input(payload)
    require_today(brief.start_at)
    weather, candidates, warnings = await fetch_planning_context(request, brief)
    return await run_in_threadpool(discovery_response, brief, candidates, weather, warnings, settings.fixture_mode)


@app.post("/v1/events/today", response_model=TodayEventsResponse)
async def events_today(payload: TodayEventsRequest, request: Request) -> TodayEventsResponse:
    await enforce_limit(request, "events-today", 20, 600)
    now = datetime.now(NYC)
    origin = Coordinates(payload.coordinates.latitude, payload.coordinates.longitude)
    try:
        candidates, warnings = await request.app.state.providers.events(event_browsing_input(origin, now))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="The NYC events calendar is unavailable right now. Try again shortly.") from exc
    return today_events_response(origin, now, candidates, warnings, settings.fixture_mode)


@app.post("/v1/itineraries/remix", response_model=RemixResponse)
async def remix(payload: RemixRequest, request: Request) -> RemixResponse:
    await enforce_limit(request, "remix", 12, 600)
    # Remix always re-fetches availability and enforces the original deadline, so it
    # accepts a signature for the rest of the outing day; snapshot-only swaps keep the
    # one-hour default.
    if not verify_generation(
        payload.brief, payload.generation, payload.swap_token,
        request.app.state.swap_signing_secret, REMIX_SIGNATURE_MAX_AGE_SECONDS,
    ):
        raise HTTPException(status_code=400, detail="This editing session expired or changed. Make a fresh plan.")
    try:
        effective, brief, prefix = remix_inputs(payload, datetime.now(NYC))
        weather, candidates, warnings = await fetch_planning_context(request, brief)
        result = await run_in_threadpool(remixed_response, payload, effective, brief, prefix, candidates, weather, warnings)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # New signatures cover the effective brief, whose original deadline remix_inputs retains.
    sign_generation(request, result.brief, result.generation)
    return result


@app.post("/v1/itineraries/apply-option", response_model=GenerationResponse)
async def swap_option(payload: ApplyOptionRequest, request: Request) -> GenerationResponse:
    await enforce_limit(request, "apply-option", 60, 600)
    if not verify_generation(
        payload.brief, payload.generation, payload.swap_token, request.app.state.swap_signing_secret
    ):
        raise HTTPException(status_code=400, detail="These options have expired or changed. Regenerate to continue editing.")
    if itinerary_input(payload.brief).start_at.date() != datetime.now(NYC).date():
        raise HTTPException(status_code=409, detail="These plans were for another day. Regenerate for today.")
    try:
        response = await run_in_threadpool(apply_generation_option, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # Changes issue a new signature without extending the original one-hour editing window.
    sign_generation(request, payload.brief, response, issued_at=int(payload.swap_token.split(".", 1)[0]))
    return response


@app.post("/v1/shares", response_model=CreateShareResponse, status_code=201)
async def create_share(payload: CreateShareRequest, request: Request) -> CreateShareResponse:
    await enforce_limit(request, "share-create", 10, 86400)
    store = request.app.state.share_store
    if store is None or not settings.share_signing_secret:
        raise HTTPException(status_code=503, detail="Sharing is unavailable in this environment.")
    if not verify_snapshot(payload, settings.share_signing_secret):
        raise HTTPException(status_code=400, detail="The itinerary snapshot is invalid or expired.")
    if payload.selected_plan_id not in {plan.id for plan in payload.generation.plans}:
        raise HTTPException(status_code=422, detail="The selected plan is not part of this itinerary.")
    shared = await store.create(payload)
    return CreateShareResponse(id=shared.id, path=f"/share/{shared.id}", expires_at=shared.expires_at)


@app.get("/v1/shares/{share_id}", response_model=SharedItineraryResponse)
async def get_share(
    request: Request,
    share_id: str = Path(pattern=r"^[A-Za-z0-9_-]{22}$"),
) -> SharedItineraryResponse:
    await enforce_limit(request, "share-read", 120, 600)
    store = request.app.state.share_store
    if store is None:
        raise HTTPException(status_code=503, detail="Sharing is unavailable in this environment.")
    shared, expired = await store.get(share_id)
    if expired:
        raise HTTPException(status_code=410, detail="This shared itinerary has expired.")
    if shared is None:
        raise HTTPException(status_code=404, detail="Shared itinerary not found.")
    return shared
