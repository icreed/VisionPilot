"""Application entrypoint and wiring."""

from __future__ import annotations

import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from visionpilot_core import Bus
from visionpilot_core.actions.relay import set_relay_dispatcher
from visionpilot_core.actions.runtime import set_action_runtime
from visionpilot_core.telemetry import init_tracing

from .clientip import parse_networks
from .config import get_settings
from .db import dispose_engine, session_scope
from .logging_filters import install_redaction
from .middleware import (
    BodySizeLimitMiddleware,
    MetricsMiddleware,
    RateLimitConfig,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)
from .realtime import Realtime, build_client_manager
from .requestid import RequestIdMiddleware
from .routers import (
    account,
    admin,
    admin_ai,
    admin_billing,
    admin_compliance,
    admin_console,
    admin_views,
    alarm_monitoring,
    auth,
    billing,
    camera_alerts,
    camera_sources,
    catalog,
    compliance,
    connectors,
    custom_detectors,
    deliveries,
    developer,
    devices,
    eval_harness,
    events,
    feedback_learning,
    flags,
    health,
    impersonation,
    incidents,
    invites,
    metrics,
    nl_setup,
    notifications,
    oncall,
    ota,
    privacy_masks,
    public_v1,
    push,
    rules_engine,
    semantic_search,
    sources,
    triggers,
    usage,
    voice,
)
from .services.accounting import Accounting
from .services.action_runtime import ActionRuntimeService
from .services.broker_control import CommandBrokerControl
from .services.camera_health import CameraHealthService
from .services.connection_test import FfmpegGrabber
from .services.consumers import (
    CameraHealthConsumer,
    ClipConsumer,
    EventConsumer,
    SourceControlConsumer,
)
from .services.device_certs import CertError
from .services.devices import DeviceService
from .services.egress_policy import verify_no_direct_egress
from .services.email import build_sender
from .services.flags import EvalContext, FlagService
from .services.keyring import configure_from_settings
from .services.leases import RedisLease
from .services.metering import RedisBuffer
from .services.mosquitto_export import BrokerSync, build_issuer
from .services.mqtt import AiomqttTransport, MqttTransport, MqttUnavailable
from .services.notifications import DeliveryGate, Dispatcher, default_senders
from .services.orchestrator import ActionOrchestrator
from .services.ratelimit import RateLimiter, RedisBackend
from .services.rules_engine import WORKER_TICK_SECONDS, RulesWorker
from .services.safefetch import safe_request
from .services.stepup import build_verifier
from .services.storage import Storage
from .services.sweeps import Sweeps, traced
from .services.trigger_cache import TriggerCache

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Start shared clients, consumers, and sweeps; tear them down cleanly.

    The consumers and sweeps live in the API process for now, which keeps deployment to one
    service. Nothing here touches the request lifecycle, so moving them into their own process
    later is a change to this function only — ``RUN_BACKGROUND_WORKERS`` already switches them
    off per replica.
    """
    settings = get_settings()
    if settings.EGRESS_POLICY_ENFORCED:
        # Fail closed: a policy the network does not enforce is worse than no policy.
        await verify_no_direct_egress(settings.EGRESS_CANARY)

    bus = Bus(settings.REDIS_URL)
    storage = Storage(
        endpoint=settings.S3_ENDPOINT,
        region=settings.S3_REGION,
        bucket=settings.S3_BUCKET,
        access_key=settings.S3_ACCESS_KEY_ID,
        secret_key=settings.S3_SECRET_ACCESS_KEY,
    )
    orchestrator = ActionOrchestrator(storage=storage)
    realtime: Realtime = app.state.realtime
    trigger_cache = TriggerCache(bus, flags=app.state.flags)

    app.state.bus = bus
    if settings.RATE_LIMIT_BACKEND == "redis":
        # Shared limits across replicas. Redis errors then follow the documented policy: auth
        # routes fail closed, everything else fails open.
        app.state.rate_limiter.backend = RedisBackend(bus.client)
    app.state.storage = storage
    app.state.orchestrator = orchestrator
    app.state.trigger_cache = trigger_cache

    # Device platform. The service always exists so third-party (HTTP) devices work without a
    # broker; own relays need MQTT_URL and fail their commands cleanly without it.
    transport: MqttTransport | None = None
    if settings.MQTT_URL:
        try:
            transport = AiomqttTransport(
                settings.MQTT_URL,
                username=settings.MQTT_USERNAME,
                password=settings.MQTT_PASSWORD,
                ca_file=settings.MQTT_CA_FILE,
            )
        except ValueError as exc:
            log.error("MQTT disabled: %s", exc)
    device_service = DeviceService(
        transport,
        app.state.flags,
        http_sender=safe_request,
        ack_timeout=settings.DEVICE_ACK_TIMEOUT_SECONDS,
        command_ttl=settings.DEVICE_COMMAND_TTL_SECONDS,
        heartbeat_seconds=settings.DEVICE_HEARTBEAT_SECONDS,
        missed_heartbeats=settings.DEVICE_MISSED_HEARTBEATS,
    )
    app.state.devices = device_service
    app.state.cert_issuer = None
    try:
        app.state.cert_issuer = build_issuer()
    except CertError as exc:
        log.error("device certificates disabled: %s", exc)

    async def broker_flag(key: str) -> bool:
        async with session_scope() as flag_session:
            return await app.state.flags.is_enabled(flag_session, key, EvalContext())

    broker_lease = RedisLease(bus.client)
    app.state.broker_sync = (
        BrokerSync(
            Path(settings.MQTT_SYNC_DIR),
            settings.MQTT_RELOAD_COMMAND,
            settings.MQTT_SYNC_RECONCILE_SECONDS,
            lease=broker_lease,
            control=(
                CommandBrokerControl(settings.MQTT_DISCONNECT_COMMAND)
                if settings.MQTT_DISCONNECT_COMMAND
                else None
            ),
            issuer=app.state.cert_issuer,
            flag=broker_flag,
        )
        if settings.MQTT_SYNC_DIR and settings.MQTT_PASSWORD
        else None
    )
    try:
        if await broker_flag("feature.tracing"):
            init_tracing("visionpilot-api")
    except Exception as exc:  # noqa: BLE001 - tracing must never block startup
        log.warning("tracing not initialised: %s", exc)
    set_relay_dispatcher(device_service)
    action_runtime = ActionRuntimeService(app.state.flags, safe_request)
    app.state.action_runtime = action_runtime
    set_action_runtime(action_runtime)
    dispatcher = Dispatcher(
        default_senders(action_runtime, app.state.email_sender), app.state.flags
    )
    camera_health = CameraHealthService(dispatcher, app.state.flags)
    app.state.dispatcher = dispatcher
    app.state.frame_grabber = FfmpegGrabber(settings.FFMPEG_BINARY, settings.FFPROBE_BINARY)
    app.state.camera_health = camera_health
    orchestrator.gate = DeliveryGate(dispatcher)
    accounting: Accounting = app.state.accounting
    if settings.METER_BUFFER == "redis":
        accounting.meter.buffer = RedisBuffer(bus.client)
    orchestrator.accounting = accounting
    device_service.notifier = lambda org_id, message: action_runtime.push_send(org_id, "*", message)
    if transport is not None:
        try:
            await transport.start()
        except MqttUnavailable as exc:
            log.error("MQTT bridge not started: %s", exc)

    consumers: list = []
    scheduler: AsyncIOScheduler | None = None

    try:
        await bus.ping()
    except Exception as exc:  # noqa: BLE001
        # The HTTP surface is still useful without Redis (readiness will report degraded), so
        # this is a warning rather than a refusal to boot.
        log.error("Redis is unreachable at startup: %s", exc)

    if settings.RUN_BACKGROUND_WORKERS:
        try:
            await trigger_cache.republish_all()
        except Exception as exc:  # noqa: BLE001
            log.error("initial config publish failed: %s", exc)

        consumers = [
            EventConsumer(bus, orchestrator, realtime, app.state.flags, accounting),
            ClipConsumer(bus, orchestrator, realtime),
            SourceControlConsumer(bus, trigger_cache),
            CameraHealthConsumer(bus, camera_health),
        ]
        for consumer in consumers:
            try:
                await consumer.start()
            except Exception as exc:  # noqa: BLE001
                log.error("could not start %s: %s", type(consumer).__name__, exc)

        sweeps = Sweeps(
            orchestrator,
            storage,
            device_service,
            broker_sync=app.state.broker_sync,
            dispatcher=dispatcher,
            camera_health=camera_health,
            accounting=accounting,
            redis=bus.client,
            email=app.state.email_sender,
            flags=app.state.flags,
        )
        scheduler = AsyncIOScheduler(timezone="UTC")
        scheduler.add_job(
            traced(sweeps.retry_due_deliveries),
            IntervalTrigger(seconds=30),
            id="retry-deliveries",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.escalate_unacknowledged),
            IntervalTrigger(minutes=1),
            id="escalate",
            max_instances=1,
        )
        scheduler.add_job(
            traced(trigger_cache.republish_all),
            IntervalTrigger(minutes=1),
            id="reconcile-config",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.reap_expired_media),
            IntervalTrigger(hours=1),
            id="reap-media",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.reap_expired_events),
            CronTrigger(hour=3, minute=0),
            id="reap-events",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.prune_fewshot_examples),
            CronTrigger(hour=3, minute=15),
            id="prune-fewshot",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.index_embeddings),
            IntervalTrigger(minutes=5),
            id="index-embeddings",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.prune_account_tokens),
            CronTrigger(hour=3, minute=30),
            id="prune-account-tokens",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.mark_stale_devices),
            IntervalTrigger(seconds=30),
            id="device-presence",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.revert_third_party_devices),
            IntervalTrigger(seconds=15),
            id="device-auto-off",
            max_instances=1,
        )

        # Owner token per lease, so a tick that outlives its TTL cannot delete the lease the next
        # replica took over (a plain DEL would).
        evaluator_lease = RedisLease(bus.client)
        evaluator_tokens: dict[str, str] = {}

        async def rules_lease(name: str, ttl: int) -> bool:
            token = await evaluator_lease.acquire(name, ttl)
            if token is None:
                return False
            evaluator_tokens[name] = token
            return True

        async def rules_release(name: str) -> None:
            token = evaluator_tokens.pop(name, None)
            if token is not None:
                await evaluator_lease.release(name, token)

        async def rules_renew(name: str, ttl: int) -> bool:
            token = evaluator_tokens.get(name)
            return token is not None and await evaluator_lease.renew(name, token, ttl)

        rules_worker = RulesWorker(
            app.state.flags,
            realtime,
            lease=rules_lease,
            release=rules_release,
            renew=rules_renew,
            orchestrator=orchestrator,
        )
        scheduler.add_job(
            rules_worker.tick,
            IntervalTrigger(seconds=WORKER_TICK_SECONDS),
            id="rules-evaluator",
            max_instances=1,
        )
        scheduler.add_job(
            rules_worker.prune,
            IntervalTrigger(hours=1),
            id="rules-prune",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.escalate_oncall_pages),
            IntervalTrigger(seconds=30),
            id="oncall-escalation",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.release_held_notifications),
            IntervalTrigger(minutes=1),
            id="release-held",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.sweep_camera_offline),
            IntervalTrigger(minutes=1),
            id="camera-offline",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.sync_broker),
            IntervalTrigger(seconds=10),
            id="broker-sync",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.flush_usage),
            IntervalTrigger(seconds=settings.METER_FLUSH_SECONDS),
            id="meter-flush",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.snapshot_usage_gauges),
            IntervalTrigger(minutes=15),
            id="meter-gauges",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.ensure_usage_partitions),
            CronTrigger(day=1, hour=2, minute=0),
            id="meter-partitions",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.deliver_webhooks),
            IntervalTrigger(seconds=15),
            id="webhook-delivery",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.deliver_alarm_forwards),
            IntervalTrigger(seconds=15),
            id="alarm-forward-delivery",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.prune_discoveries),
            IntervalTrigger(hours=1),
            id="discovery-prune",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.prune_webhook_log),
            CronTrigger(hour=4, minute=0),
            id="webhook-prune",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.prune_costs),
            CronTrigger(hour=4, minute=30),
            id="cost-prune",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.run_exports),
            IntervalTrigger(seconds=30),
            id="tenant-exports",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.expire_exports),
            IntervalTrigger(hours=1),
            id="export-expiry",
            max_instances=1,
        )
        scheduler.add_job(
            traced(sweeps.run_deletions),
            IntervalTrigger(minutes=10),
            id="tenant-deletions",
            max_instances=1,
        )
        scheduler.start()
        log.info("background workers running (consumers + %d sweeps)", 22)
    else:
        log.info("RUN_BACKGROUND_WORKERS=false — serving HTTP only")

    log.info(
        "VisionPilot API ready on :%d (notifications dry-run: %s)",
        settings.API_PORT,
        settings.NOTIFICATIONS_DRY_RUN,
    )

    try:
        yield
    finally:
        # Let in-flight deliveries finish rather than being killed mid-send on a deploy.
        if scheduler is not None:
            scheduler.shutdown(wait=False)
        for consumer in consumers:
            await consumer.stop()
        set_relay_dispatcher(None)
        set_action_runtime(None)
        if transport is not None:
            await transport.stop()
        await bus.close()
        await dispose_engine()
        log.info("shutdown complete")


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="VisionPilot API",
        version="0.1.0",
        description="AI-powered surveillance monitoring control plane.",
        lifespan=lifespan,
        # Matches the previous NestJS global prefix, so the frontend needs no change.
        root_path="",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )

    install_redaction()
    configure_from_settings(settings)
    app.state.flags = FlagService()
    app.state.accounting = Accounting(app.state.flags)
    app.state.quotas = app.state.accounting.quotas
    app.state.rate_limiter = RateLimiter()
    app.state.email_sender = build_sender(settings)
    app.state.step_up_verifier = build_verifier(settings)
    rate_config = RateLimitConfig(
        enabled=settings.RATE_LIMIT_ENABLED,
        auth_limit=settings.RATE_LIMIT_AUTH_PER_MINUTE,
        write_limit=settings.RATE_LIMIT_WRITE_PER_MINUTE,
        trusted_proxies=parse_networks(settings.TRUSTED_PROXIES),
    )
    app.state.rate_limit_config = rate_config

    # add_middleware wraps outward: the last one added runs first. CORS is outermost so 413 and
    # 429 responses still carry CORS headers and the browser shows the real error.
    app.add_middleware(RateLimitMiddleware, limiter=app.state.rate_limiter, config=rate_config)
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.MAX_REQUEST_BYTES)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=["Retry-After"],
        max_age=600,
    )
    # Outermost, so 413 and 429 answers are counted too.
    app.add_middleware(MetricsMiddleware)
    app.add_middleware(RequestIdMiddleware)

    for router in (
        health.router,
        auth.router,
        account.router,
        billing.router,
        billing.webhook_router,
        usage.router,
        compliance.status_router,
        compliance.retention_router,
        compliance.export_router,
        compliance.deletion_router,
        developer.keys_router,
        developer.hooks_router,
        privacy_masks.router,
        feedback_learning.thresholds_router,
        feedback_learning.fewshot_router,
        nl_setup.router,
        semantic_search.router,
        eval_harness.router,
        custom_detectors.router,
        incidents.router,
        alarm_monitoring.router,
        invites.router,
        catalog.router,
        sources.router,
        camera_sources.router,
        camera_alerts.router,
        camera_sources.media_router,
        triggers.router,
        events.router,
        deliveries.router,
        devices.router,
        devices.claim_router,
        ota.device_router,
        ota.check_router,
        connectors.router,
        connectors.agent_router,
        push.router,
        notifications.router,
        oncall.router,
        voice.router,
        rules_engine.router,
        flags.router,
        admin.router,
        admin_console.router,
        admin_billing.router,
        admin_compliance.router,
        ota.admin_router,
        impersonation.admin_router,
        impersonation.user_router,
        impersonation.history_router,
        admin_views.router,
        admin_ai.router,
    ):
        app.include_router(router, prefix="/api")

    # Scrape endpoint at the root, where Prometheus expects it. Flag, token and network gated.
    app.include_router(metrics.router)

    # Public API: its own app (own OpenAPI and docs at /api/public/docs) sharing flags and limits.
    public_app = public_v1.build_public_app()
    public_app.state.flags = app.state.flags
    public_app.state.rate_limiter = app.state.rate_limiter
    app.mount("/api/public", public_app)

    @app.exception_handler(Exception)
    async def unhandled(_request: Request, exc: Exception) -> JSONResponse:
        """Never leak an internal error to a client.

        A stack trace or SQL fragment in a response body is an information disclosure; the detail
        belongs in the log where operators can see it.
        """
        log.exception("unhandled error: %s", exc)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"message": "Internal server error"},
        )

    # Socket.IO is mounted by wrapping the ASGI app, so it owns /socket.io and passes everything
    # else through to FastAPI.
    app.state.realtime = Realtime(
        settings.CORS_ORIGINS,
        limiter=app.state.rate_limiter,
        client_manager=build_client_manager(settings),
    )
    return app


app = create_app()
#: What uvicorn should serve: Socket.IO wrapping FastAPI.
asgi_app = app.state.realtime.asgi_app(app)


def run() -> None:
    import uvicorn

    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    # Handlers exist only now, and the filter must sit on handlers to see child loggers.
    install_redaction()
    uvicorn.run(
        "app.main:asgi_app",
        host="0.0.0.0",  # noqa: S104 - containerised; the platform controls exposure
        port=settings.API_PORT,
        reload=not settings.is_production,
    )


if __name__ == "__main__":
    run()
