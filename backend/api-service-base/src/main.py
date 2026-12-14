"""
================================================================================
MENU SERVICE - Main Application
================================================================================
Servicio de gestión de menú y productos para el sistema de restaurante
Versión: 1.0.0
================================================================================
"""

import asyncio
import logging
import re
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Histogram, generate_latest
from starlette.responses import Response

# Importar routers
from .routers.payments import router as payments_router, cleanup_expired_pending_payments
from .models import Trip, TripStatus, Incident, LocalPOI, DriverPosition, LocationDailyReport  # noqa: F401 — needed for create_all
from .database import SessionLocal
from .routers.customer_rides import router as customer_router
from .routers.driver_rides import router as driver_router
from .routers.landing import router as landing_router
from .routers.locations import router as locations_router
from .routers.incidents import customer_router as incidents_customer_router
from .routers.incidents import driver_router as incidents_driver_router
from .routers.incidents import admin_router as incidents_admin_router
from .routers.admin import router as admin_router
from .routers.whatsapp import router as whatsapp_router
from .routers.telegram_bot import router as telegram_bot_router
from .routers.sos import router as sos_router, admin_router as sos_admin_router
from .routers.contact_card import router as contact_card_router
from .routers.nav_link import router as nav_link_router
from .routers.taxi_qr import router as taxi_qr_router
from .routers.sse import router as sse_router
from .database import engine, Base
from .config import settings
from fastapi.staticfiles import StaticFiles
from pathlib import Path

# ==============================================================================
# CONFIGURACIÓN DE LOGGING
# ==============================================================================

class _RedactBotTokenFormatter(logging.Formatter):
    """httpx loguea la URL completa de cada llamada a Telegram, que lleva el
    token del bot (api.telegram.org/bot<id>:<token>/...). Se tacha sobre el
    texto ya formateado para cubrir también tracebacks y mensajes de error."""
    _BOT_TOKEN_RE = re.compile(r"bot(\d+):[A-Za-z0-9_-]+")

    def format(self, record):
        return self._BOT_TOKEN_RE.sub(r"bot\1:***", super().format(record))


_log_handler = logging.StreamHandler(sys.stdout)
_log_handler.setFormatter(_RedactBotTokenFormatter(
    '{"timestamp":"%(asctime)s","level":"%(levelname)s","service":"%(name)s","message":"%(message)s"}'
))
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper()),
    handlers=[_log_handler]
)

logger = logging.getLogger("taxi_api")

# ==============================================================================
# MÉTRICAS PROMETHEUS
# ==============================================================================

request_count = Counter(
    'http_requests_total',
    'Total HTTP requests',
    ['method', 'endpoint', 'status']
)

request_duration = Histogram(
    'http_request_duration_seconds',
    'HTTP request duration',
    ['method', 'endpoint']
)

# ==============================================================================
# LIFESPAN - Startup/Shutdown Events
# ==============================================================================

async def _dead_mans_switch():
    """
    Cada 30 s: alertas SOS que nadie atendió ("✅ Ya lo atiendo") en
    SOS_ESCALATE_MIN → a los encargados de respaldo y al operador (services/sos.py).
    """
    from .services.sos import escalate_pending
    await asyncio.sleep(30)
    while True:
        try:
            db = SessionLocal()
            try:
                await escalate_pending(db)
            finally:
                db.close()
        except Exception as exc:
            logger.error(f"[DeadMansSwitch] Error: {exc}")
        await asyncio.sleep(30)


async def _live_location_monitor():
    """Cada 2 min: choferes cuya ubicación en vivo de Telegram ya venció → descanso
    (compartir la ubicación = disponible; ver telegram_bot.expire_live_locations)."""
    from .routers.telegram_bot import check_waiting_drivers, expire_live_locations
    await asyncio.sleep(60)
    while True:
        try:
            db = SessionLocal()
            try:
                await expire_live_locations(db)
                await check_waiting_drivers(db)
            finally:
                db.close()
        except Exception as exc:
            logger.error(f"[LiveLocation] Error: {exc}")
        await asyncio.sleep(120)


async def _location_history_loop():
    """Cada minuto: foto de los choferes que comparten ubicación en vivo. Después de las
    LOCATION_REPORT_HOUR (hora de México): reporte del día anterior al operador por Telegram
    y se borran las fotos de ese día (services/location_history.py)."""
    from .services import location_history as lh
    from .services.telegram import send_message, send_photo
    if not settings.LOCATION_HISTORY_ENABLED:
        return
    await asyncio.sleep(30)

    def _work():
        db = SessionLocal()
        try:
            lh.snapshot(db)
            made = []
            for day in lh.pending_days(db):
                rep = lh.make_report(db, day)
                made.append((rep.summary, rep.map_png))
            return made
        finally:
            db.close()

    while True:
        try:
            # El resumen hace cuentas pesadas (cobertura por colonia): fuera del event loop
            for summary, png in await asyncio.to_thread(_work):
                chat = settings.TELEGRAM_ALERT_CHAT_ID
                if png:
                    await send_photo(chat, png, f"📍 Mapa del {lh.fmt_day(lh.date.fromisoformat(summary['dia']))}")
                await send_message(chat, lh.report_text(summary))
                logger.info(f"[LocationHistory] reporte {summary['dia']}: {summary['fotos']} fotos resumidas y borradas")
        except Exception as exc:
            logger.error(f"[LocationHistory] Error: {exc}")
        await asyncio.sleep(settings.LOCATION_SNAPSHOT_S)


async def _fare_report_loop():
    """Después de FARE_REPORT_HOUR (hora de México): reporte de precios de los viajes de ayer al operador y a los
    encargados principales de base (services/fare_report.py). Una vez por día; sin viajes no se manda."""
    from .services import fare_report as fr
    from .services.telegram import send_message
    if not settings.FARE_REPORT_ENABLED:
        return
    await asyncio.sleep(60)

    def _work():
        db = SessionLocal()
        try:
            day = fr.pending_day(db)
            if day is None:
                return None
            summary = fr.build(db, day)
            chats = fr.recipients(db) if summary["viajes"] else []
            fr.mark_done(db, day, summary)          # antes de mandar: si Telegram falla no se repite cada 10 min
            return summary, chats
        finally:
            db.close()

    while True:
        try:
            done = await asyncio.to_thread(_work)
            if done:
                summary, chats = done
                text = fr.report_text(summary) if chats else ""
                for chat in chats:
                    await send_message(chat, text)
                logger.info(f"[FareReport] {summary['dia']}: {summary['viajes']} viajes, "
                            f"{len(summary['formula'])} con fórmula, {len(summary['raros'])} a revisar → {len(chats)} chats")
        except Exception as exc:
            logger.error(f"[FareReport] Error: {exc}")
        await asyncio.sleep(600)


async def _ride_timeout_monitor():
    """
    Cada 60 s revisa viajes REQUESTED sin conductor asignado.
    - 3 min sin aceptar  → re-notifica por SSE + Telegram (urgencia moderada)
    - 8 min sin aceptar  → re-notifica con ⚠️ prioridad alta
    - 12 min sin aceptar → alerta directa al operador para intervención manual
    Usa la columna last_notified_at para evitar spam.
    """
    from .services.telegram import send_to_operator
    from .routers.sse import broadcast_event
    from .routers.telegram_bot import notify_drivers_new_ride
    await asyncio.sleep(90)   # espera que el sistema arranque
    while True:
        try:
            db = SessionLocal()
            now = datetime.now(timezone.utc)
            stale = (
                db.query(Trip)
                .filter(
                    Trip.status       == TripStatus.REQUESTED,
                    Trip.driver_phone.is_(None),
                    Trip.scheduled_at.is_(None),   # solo viajes inmediatos
                )
                .all()
            )
            for trip in stale:
                if not trip.created_at:
                    continue
                created = trip.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                elapsed = (now - created).total_seconds()

                last = trip.last_notified_at
                if last and last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                # No re-notificar si ya avisamos hace menos de 3 min
                if last and (now - last).total_seconds() < 180:
                    continue

                ride_data = {
                    "ride_id":     trip.trip_id,
                    "origin":      {"address": trip.origin_address, "lat": float(trip.origin_lat or 0), "lng": float(trip.origin_lng or 0)},
                    "destination": {"address": trip.destination_address, "lat": float(trip.destination_lat or 0), "lng": float(trip.destination_lng or 0)},
                    "fare":        float(trip.fare or 0),
                    "distance_km": float(trip.distance_km or 0),
                    "customer":    trip.customer_name or "",
                    "elapsed_min": round(elapsed / 60, 1),
                }

                if elapsed >= 720:   # 12 min → alerta al operador
                    maps = f"https://maps.google.com/?q={trip.origin_lat},{trip.origin_lng}"
                    await send_to_operator(
                        f"🚨 <b>Viaje sin conductor — +12 min</b>\n"
                        f"ID: <code>{trip.trip_id}</code> | {trip.customer_name}\n"
                        f"📍 <a href='{maps}'>Origen</a>: {trip.origin_address}\n"
                        f"🏁 Destino: {trip.destination_address}\n"
                        f"💰 ${float(trip.fare or 0):.0f} MXN — Intervención manual requerida."
                    )
                    logger.warning(f"[RideMonitor] Viaje {trip.trip_id} sin conductor +12 min — alertando operador")
                elif elapsed >= 480:   # 8 min → re-broadcast prioridad alta
                    await broadcast_event("new_ride", {**ride_data, "priority": "high"})
                    await notify_drivers_new_ride(trip, db, everyone=True)
                    logger.info(f"[RideMonitor] Re-broadcast ⚠️ {trip.trip_id} ({elapsed/60:.0f} min)")
                elif elapsed >= 180:   # 3 min → re-broadcast normal
                    await broadcast_event("new_ride", ride_data)
                    await notify_drivers_new_ride(trip, db, everyone=True)
                    logger.info(f"[RideMonitor] Re-broadcast {trip.trip_id} ({elapsed/60:.0f} min)")

                trip.last_notified_at = now

            if stale:
                db.commit()
            db.close()
        except Exception as exc:
            logger.error(f"[RideMonitor] Error: {exc}")
        await asyncio.sleep(60)


async def _activate_scheduled_rides():
    """
    Cada minuto:
    - SCHEDULED + driver asignado + <= 15 min → CONFIRMED (el conductor está listo)
    - SCHEDULED + sin driver    + <= 15 min → REQUESTED (abierto al pool)
    - DRIVER_RELEASED + sin respuesta del cliente en 30 min → SCHEDULED sin driver (pool)
    """
    await asyncio.sleep(10)
    while True:
        try:
            db = SessionLocal()
            now = datetime.now(timezone.utc)
            activation_cutoff  = now + timedelta(minutes=15)
            auto_pool_cutoff   = now - timedelta(minutes=30)

            # Activar programados
            scheduled = (
                db.query(Trip)
                .filter(Trip.status == TripStatus.SCHEDULED, Trip.scheduled_at <= activation_cutoff)
                .all()
            )
            for trip in scheduled:
                if trip.driver_phone:
                    trip.status = TripStatus.CONFIRMED
                    logger.info(f"[Scheduler] {trip.trip_id} → CONFIRMED (conductor {trip.driver_name})")
                else:
                    trip.status = TripStatus.REQUESTED
                    logger.info(f"[Scheduler] {trip.trip_id} → REQUESTED (pool)")

            # Auto-reasignar viajes liberados sin respuesta del cliente
            released = (
                db.query(Trip)
                .filter(Trip.status == TripStatus.DRIVER_RELEASED, Trip.driver_released_at <= auto_pool_cutoff)
                .all()
            )
            for trip in released:
                trip.status       = TripStatus.SCHEDULED
                trip.driver_phone = None
                trip.driver_name  = None
                logger.info(f"[Scheduler] {trip.trip_id} → pool (cliente no respondió en 30 min)")

            if scheduled or released:
                db.commit()
            db.close()
        except Exception as exc:
            logger.error(f"[Scheduler] Error: {exc}")
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manejo de eventos de inicio y cierre de la aplicación"""

    # Startup
    logger.info("================================================================================")
    logger.info(f"Starting {settings.SERVICE_NAME} v{settings.VERSION}")
    logger.info(f"Environment: {settings.ENVIRONMENT}")
    logger.info(f"Database: {settings.DATABASE_URL.split('@')[1] if '@' in settings.DATABASE_URL else 'configured'}")
    logger.info("================================================================================")

    # Crear tablas si no existen
    Base.metadata.create_all(bind=engine)
    logger.info("Database tables verified/created")

    # Migraciones en caliente
    _migrations = [
        ("trips",     "scheduled_at",                    "TIMESTAMP WITH TIME ZONE"),
        ("trips",     "preferred_driver_phone",           "VARCHAR(30)"),
        ("trips",     "preferred_driver_name",            "VARCHAR(150)"),
        ("trips",     "driver_released_at",               "TIMESTAMP WITH TIME ZONE"),
        # Emergency contact — customers
        ("customers", "emergency_contact_name",           "VARCHAR(150)"),
        ("customers", "emergency_contact_phone",          "VARCHAR(30)"),
        ("customers", "emergency_contact_telegram_id",    "VARCHAR(50)"),
        # Emergency contact — drivers
        ("drivers",   "emergency_contact_name",           "VARCHAR(150)"),
        ("drivers",   "emergency_contact_phone",          "VARCHAR(30)"),
        ("drivers",   "emergency_contact_telegram_id",    "VARCHAR(50)"),
        # Incident enhancements
        ("incidents", "audio_url",                        "VARCHAR(500)"),
        ("incidents", "escalated",                        "BOOLEAN DEFAULT 0"),
        ("incidents", "last_location_lat",                "NUMERIC(10,7)"),
        ("incidents", "last_location_lng",                "NUMERIC(10,7)"),
        ("incidents", "last_location_at",                 "TIMESTAMP WITH TIME ZONE"),
        # Rating stored on trip row
        ("trips",     "customer_rating",                  "INTEGER"),
        # Telegram bot — propio chat_id del chofer para notificaciones y aceptar viajes
        ("drivers",   "telegram_chat_id",                 "VARCHAR(50)"),
        # Ride timeout monitor — última vez que se re-notificó este viaje
        ("trips",     "last_notified_at",                 "TIMESTAMP WITH TIME ZONE"),
        # Foto del vehículo del conductor
        ("drivers",   "vehicle_photo_url",                "VARCHAR(255)"),
        # MercadoPago Connect — cobros con tarjeta directo a la cuenta del conductor
        ("drivers",   "mp_user_id",                       "VARCHAR(50)"),
        ("drivers",   "mp_access_token",                  "VARCHAR(255)"),
        ("drivers",   "mp_refresh_token",                 "VARCHAR(255)"),
        ("drivers",   "mp_token_expires_at",              "TIMESTAMP WITH TIME ZONE"),
        ("drivers",   "mp_connected_at",                  "TIMESTAMP WITH TIME ZONE"),
        # Despacho por cercanía — hora de la última ubicación del chofer
        ("drivers",   "location_updated_at",              "TIMESTAMP WITH TIME ZONE"),
        ("drivers",   "location_live_until",              "TIMESTAMP WITH TIME ZONE"),
        # Regalo FarmaCerca — número económico del taxi
        ("drivers",   "taxi_number",                      "VARCHAR(20)"),
        # SOS: base del taxi y quién atendió la alerta
        ("incidents", "group_id",                         "INTEGER"),
        ("incidents", "acknowledged_by",                  "VARCHAR(150)"),
        ("incidents", "acknowledged_at",                  "TIMESTAMP WITH TIME ZONE"),
        # Tarifa de noche fija + lista de precios de la Central (2026-11-24)
        ("fare_config", "night_surcharge",                "NUMERIC(10,2) DEFAULT 10"),
        ("fare_config", "night_start_hour",               "INTEGER DEFAULT 22"),
        ("fare_config", "night_end_hour",                 "INTEGER DEFAULT 6"),
        ("local_pois",  "kind",                           "VARCHAR(20) DEFAULT 'lugar'"),
        ("local_pois",  "central_price_day",              "NUMERIC(10,2)"),
        ("local_pois",  "central_price_night",            "NUMERIC(10,2)"),
        # Extra por lugar lejano (revisión de la base 2026-12-12); pair_fares la crea create_all
        ("local_pois",  "surcharge",                      "NUMERIC(10,2)"),
    ]
    # Tablas nuevas (incidents, fare_config) las crea create_all automáticamente
    # Sembrar fare_config fila única si no existe
    try:
        from .models import FareConfig
        with SessionLocal() as _db:
            if not _db.query(FareConfig).filter(FareConfig.id == 1).first():
                _db.add(FareConfig(id=1))
                _db.commit()
                logger.info("fare_config: fila inicial creada")
    except Exception as _fc_err:
        logger.debug(f"fare_config seed: {_fc_err}")

    from sqlalchemy import text
    for table, col, col_type in _migrations:
        try:
            with engine.connect() as _conn:
                _conn.execute(text(
                    f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {col_type}"
                ))
                _conn.commit()
                logger.debug(f"Migration ok: {table}.{col}")
        except Exception as _mig_err:
            logger.warning(f"Migration failed ({table}.{col}): {_mig_err}")

    # Background tasks
    asyncio.create_task(cleanup_expired_pending_payments())
    asyncio.create_task(_activate_scheduled_rides())
    asyncio.create_task(_dead_mans_switch())
    asyncio.create_task(_ride_timeout_monitor())
    asyncio.create_task(_live_location_monitor())
    asyncio.create_task(_location_history_loop())
    asyncio.create_task(_fare_report_loop())

    # Registrar webhook del bot de Telegram con Telegram API
    if settings.TELEGRAM_BOT_TOKEN and settings.PUBLIC_URL:
        from .services.telegram import set_webhook
        webhook_url = f"{settings.PUBLIC_URL}/api/v1/telegram/webhook"
        asyncio.create_task(set_webhook(webhook_url, settings.TELEGRAM_WEBHOOK_SECRET))

    yield

    # Shutdown
    logger.info("================================================================================")
    logger.info(f"Shutting down {settings.SERVICE_NAME}")
    logger.info("================================================================================")

# ==============================================================================
# APLICACIÓN FASTAPI
# ==============================================================================

app = FastAPI(
    title="TaxiCerca API",
    description="API para gestión de menú y productos del restaurante",
    version=settings.VERSION,
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json"
)

# Rate limiting — protege login/registro (fuerza bruta) y forgot-password
# (manda SMS real vía Twilio, con costo por envío)
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from .rate_limit import limiter

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# ==============================================================================
# MIDDLEWARE
# ==============================================================================

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Middleware para logging y métricas
@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Middleware para logging de requests y métricas"""

    start_time = datetime.now()

    # Generar correlation ID si no existe
    correlation_id = request.headers.get("X-Correlation-ID", f"req-{datetime.now().timestamp()}")

    # Log de request entrante
    logger.info(
        f"Request started",
        extra={
            "correlation_id": correlation_id,
            "method": request.method,
            "path": request.url.path,
            "client_ip": request.client.host if request.client else "unknown"
        }
    )

    # Procesar request
    response = await call_next(request)

    # Calcular duración
    duration = (datetime.now() - start_time).total_seconds()

    # Actualizar métricas
    request_count.labels(
        method=request.method,
        endpoint=request.url.path,
        status=response.status_code
    ).inc()

    request_duration.labels(
        method=request.method,
        endpoint=request.url.path
    ).observe(duration)

    # Log de response
    logger.info(
        f"Request completed",
        extra={
            "correlation_id": correlation_id,
            "method": request.method,
            "path": request.url.path,
            "status_code": response.status_code,
            "duration_seconds": duration
        }
    )

    # Agregar correlation ID al response
    response.headers["X-Correlation-ID"] = correlation_id

    return response

# ==============================================================================
# EXCEPTION HANDLERS
# ==============================================================================

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Handler global de excepciones"""

    correlation_id = request.headers.get("X-Correlation-ID", "unknown")

    logger.error(
        f"Unhandled exception: {str(exc)}",
        extra={
            "correlation_id": correlation_id,
            "exception_type": type(exc).__name__,
            "path": request.url.path
        },
        exc_info=True
    )

    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "error": "Internal server error",
            "message": "An unexpected error occurred",
            "correlation_id": correlation_id
        }
    )

# ==============================================================================
# ROUTERS
# ==============================================================================

app.include_router(payments_router)
app.include_router(customer_router)
app.include_router(driver_router)
app.include_router(landing_router)
app.include_router(locations_router)
app.include_router(incidents_customer_router)
app.include_router(incidents_driver_router)
app.include_router(incidents_admin_router)
app.include_router(admin_router)
app.include_router(whatsapp_router)
app.include_router(telegram_bot_router)
app.include_router(sos_router)
app.include_router(sos_admin_router)
app.include_router(contact_card_router)
app.include_router(nav_link_router)
app.include_router(taxi_qr_router)
app.include_router(sse_router)

# ==============================================================================
# ARCHIVOS ESTÁTICOS - Servir imágenes subidas
# ==============================================================================

# Crear directorio si no existe
UPLOAD_DIR = Path("/app/uploads")
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Montar directorio de uploads para servir imágenes
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")

# ==============================================================================
# HEALTH CHECK
# ==============================================================================

@app.get("/health", tags=["Health"])
async def health_check():
    """Endpoint de health check"""
    return {
        "status": "healthy",
        "service": settings.SERVICE_NAME,
        "version": settings.VERSION,
        "timestamp": datetime.utcnow().isoformat()
    }

@app.get("/ready", tags=["Health"])
async def readiness_check():
    """Endpoint de readiness check (verifica conexión a DB)"""
    try:
        # TODO: Verificar conexión a database
        return {
            "status": "ready",
            "service": settings.SERVICE_NAME
        }
    except Exception as e:
        logger.error(f"Readiness check failed: {str(e)}")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "not_ready",
                "error": str(e)
            }
        )

# ==============================================================================
# METRICS ENDPOINT (Prometheus)
# ==============================================================================

@app.get("/metrics", tags=["Monitoring"])
async def metrics():
    """Endpoint de métricas para Prometheus"""
    return Response(
        generate_latest(),
        media_type="text/plain"
    )

# ==============================================================================
# ROOT ENDPOINT
# ==============================================================================

@app.get("/", tags=["Root"])
async def root():
    """Endpoint raíz con información del servicio"""
    return {
        "service": settings.SERVICE_NAME,
        "version": settings.VERSION,
        "status": "running",
        "docs": "/docs",
        "health": "/health"
    }

# ==============================================================================
# FIN DE ARCHIVO
# ==============================================================================
