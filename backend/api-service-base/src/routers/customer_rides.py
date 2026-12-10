"""
Endpoints para clientes: auth, solicitar viaje, tracking, historial.
Rutas: /api/v1/customer/*
"""
import logging
import math
import random
import string
from datetime import datetime, timezone, timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Customer, Driver, Trip, TripRating, TripStatus, PromoCode
from ..auth import hash_password, verify_password, create_token, get_current_customer
from ..fare_service import get_fare_config, trip_fare, route_km_min
from ..config import settings
from ..services import trip_chat
from ..services.farmacerca_gift import gift_for, promo_for
from ..rate_limit import limiter

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/customer", tags=["customer"])


def web_rides_on():
    """Cuenta y pedidos desde la web: apagados mientras solo se pide por WhatsApp."""
    if not settings.WEB_RIDES_ENABLED:
        raise HTTPException(403, "Por ahora los taxis se piden solo por WhatsApp: wa.me/13162412111")


_WEB = [Depends(web_rides_on)]

# OTP temporal en memoria: phone → {code, expires_at}
_otp_store: dict = {}
_OTP_TTL_MINUTES = 15


# ── Helpers ───────────────────────────────────────────────────────────────────

def _haversine_km(lat1, lon1, lat2, lon2) -> float:
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.asin(math.sqrt(a))


def _sf(val):
    """Return float(val) if val is set, else None — avoids sending 0.0 for missing coords."""
    return float(val) if val is not None else None


def _trip_to_dict(trip: Trip, driver: Driver | None = None) -> dict:
    d = {
        "ride_id":      trip.trip_id,
        "status":       trip.status.value if trip.status else "requested",
        "origin":       {"address": trip.origin_address, "lat": _sf(trip.origin_lat), "lng": _sf(trip.origin_lng)},
        "destination":  {"address": trip.destination_address, "lat": _sf(trip.destination_lat), "lng": _sf(trip.destination_lng)},
        "total_fare":   float(trip.fare or 0),
        "distance_km":  float(trip.distance_km or 0),
        "duration_minutes": max(5, int(float(trip.distance_km or 0) * 2.5)),
        "payment_method":  trip.payment_method,
        "payment_status":  trip.payment_status,
        "customer_rating": trip.customer_rating,
        "created_at":   trip.created_at.isoformat() if trip.created_at else None,
        "scheduled_at":          trip.scheduled_at.isoformat() if trip.scheduled_at else None,
        "preferred_driver_name": trip.preferred_driver_name,
        "preferred_driver_phone":trip.preferred_driver_phone,
        "driver": None,
    }
    if driver:
        d["driver"] = {
            "name":   driver.name,
            "phone":  driver.phone,
            "rating": float(driver.rating or 5.0),
            "current_lat": _sf(driver.current_lat),
            "current_lon": _sf(driver.current_lng),
            "vehicle": {
                "brand":  driver.vehicle_brand,
                "model":  driver.vehicle_model,
                "plates": driver.vehicle_plates,
                "color":  driver.vehicle_color,
            },
        }
    return d


# ── Auth ──────────────────────────────────────────────────────────────────────

@router.post("/register", dependencies=_WEB)
@limiter.limit("5/minute")
def register(request: Request, payload: dict, db: Session = Depends(get_db)):
    phone    = (payload.get("phone") or "").strip()
    password = payload.get("password") or ""
    name     = payload.get("name") or ""
    email    = payload.get("email") or None
    if not phone or not password:
        raise HTTPException(400, "phone y password requeridos")
    if db.query(Customer).filter(Customer.phone == phone).first():
        raise HTTPException(409, "Teléfono ya registrado")
    customer = Customer(phone=phone, name=name, email=email, password_hash=hash_password(password))
    db.add(customer)
    db.commit()
    db.refresh(customer)
    token = create_token(customer.phone, "customer")
    return {"token": token, "customer": {"id": customer.id, "phone": customer.phone, "name": customer.name}}


@router.post("/login", dependencies=_WEB)
@limiter.limit("10/minute")
def login(request: Request, payload: dict, db: Session = Depends(get_db)):
    phone    = (payload.get("phone") or "").strip()
    password = payload.get("password") or ""
    customer = db.query(Customer).filter(Customer.phone == phone).first()
    if not customer or not verify_password(password, customer.password_hash):
        raise HTTPException(401, "Credenciales incorrectas")
    token = create_token(customer.phone, "customer")
    return {"token": token, "customer": {"id": customer.id, "phone": customer.phone, "name": customer.name}}


@router.post("/logout")
def logout():
    return {"status": "ok"}


@router.post("/forgot-password", dependencies=_WEB)
@limiter.limit("3/minute")
async def forgot_password(request: Request, payload: dict, db: Session = Depends(get_db)):
    phone = (payload.get("phone") or "").strip()
    if not phone:
        raise HTTPException(400, "phone requerido")

    code = "".join(random.choices(string.digits, k=6))
    _otp_store[phone] = {
        "code": code,
        "expires_at": datetime.now(timezone.utc) + timedelta(minutes=_OTP_TTL_MINUTES),
    }

    customer = db.query(Customer).filter(Customer.phone == phone).first()
    if customer and settings.TWILIO_ACCOUNT_SID and settings.TWILIO_SMS_FROM:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(
                    f"https://api.twilio.com/2010-04-01/Accounts/{settings.TWILIO_ACCOUNT_SID}/Messages.json",
                    auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN),
                    data={
                        "From": settings.TWILIO_SMS_FROM,
                        "To": phone,
                        "Body": (
                            f"{settings.BUSINESS_NAME}: tu código de recuperación es {code}. "
                            f"Válido {_OTP_TTL_MINUTES} min. No lo compartas."
                        ),
                    },
                )
            logger.info(f"[forgot-password] SMS enviado a {phone}")
        except Exception as exc:
            logger.warning(f"[forgot-password] SMS no enviado a {phone}: {exc}")
    elif customer:
        logger.warning(f"[forgot-password] Twilio no configurado — código para {phone}: {code}")

    # Misma respuesta exista o no el número (evita enumeración de teléfonos)
    return {"message": "Si el número está registrado recibirás un código por WhatsApp"}


@router.post("/reset-password", dependencies=_WEB)
@limiter.limit("10/minute")
def reset_password(request: Request, payload: dict, db: Session = Depends(get_db)):
    phone = (payload.get("phone") or "").strip()
    code = (payload.get("code") or "").strip()
    new_password = payload.get("new_password") or ""

    if not phone or not code or not new_password:
        raise HTTPException(400, "phone, code y new_password requeridos")

    entry = _otp_store.get(phone)
    if not entry:
        raise HTTPException(400, "Código inválido o expirado")

    if datetime.now(timezone.utc) > entry["expires_at"]:
        _otp_store.pop(phone, None)
        raise HTTPException(400, "El código ha expirado. Solicita uno nuevo")

    if entry["code"] != code:
        raise HTTPException(400, "Código incorrecto")

    customer = db.query(Customer).filter(Customer.phone == phone).first()
    if not customer:
        raise HTTPException(404, "Cliente no encontrado")

    customer.password_hash = hash_password(new_password)
    db.commit()
    _otp_store.pop(phone, None)

    return {"message": "Contraseña actualizada correctamente"}


@router.get("/verify")
def verify(current: Customer = Depends(get_current_customer)):
    return {"valid": True, "customer": {"id": current.id, "phone": current.phone, "name": current.name}}


@router.get("/profile")
def get_profile(current: Customer = Depends(get_current_customer)):
    return {"id": current.id, "phone": current.phone, "name": current.name, "email": current.email}


@router.put("/profile")
def update_profile(payload: dict, current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    if "name" in payload:
        current.name = payload["name"]
    if "email" in payload:
        current.email = payload["email"]
    db.commit()
    return {"id": current.id, "phone": current.phone, "name": current.name, "email": current.email}


@router.get("/profile/emergency-contact")
def get_emergency_contact(current: Customer = Depends(get_current_customer)):
    return {
        "name":        current.emergency_contact_name or "",
        "phone":       current.emergency_contact_phone or "",
        "telegram_id": current.emergency_contact_telegram_id or "",
    }


@router.put("/profile/password")
def change_password(
    payload: dict,
    current: Customer = Depends(get_current_customer),
    db: Session = Depends(get_db),
):
    current_password = payload.get("current_password") or ""
    new_password     = payload.get("new_password") or ""
    if not current_password or not new_password:
        raise HTTPException(400, "current_password y new_password requeridos")
    if len(new_password) < 6:
        raise HTTPException(400, "La nueva contraseña debe tener al menos 6 caracteres")
    if not verify_password(current_password, current.password_hash):
        raise HTTPException(401, "Contraseña actual incorrecta")
    current.password_hash = hash_password(new_password)
    db.commit()
    return {"success": True}


@router.put("/profile/emergency-contact")
def set_emergency_contact(
    payload: dict,
    current: Customer = Depends(get_current_customer),
    db: Session = Depends(get_db),
):
    current.emergency_contact_name        = (payload.get("name") or "").strip()
    current.emergency_contact_phone       = (payload.get("phone") or "").strip()
    current.emergency_contact_telegram_id = (payload.get("telegram_id") or "").strip()
    db.commit()
    return {"success": True}


# ── Rides ─────────────────────────────────────────────────────────────────────

def _apply_promo(code: str | None, fare: float, db: Session) -> tuple[float, str | None]:
    """Aplica descuento de promo si el código es válido. Retorna (fare_final, promo_code_usado)."""
    if not code:
        return fare, None
    code = code.strip().upper()
    promo = db.query(PromoCode).filter(
        PromoCode.code == code,
        PromoCode.is_active == True,
    ).first()
    if not promo:
        return fare, None
    if promo.expires_at and promo.expires_at < datetime.now(timezone.utc):
        return fare, None
    if promo.max_uses > 0 and promo.used_count >= promo.max_uses:
        return fare, None
    promo.used_count += 1
    discounted = round(fare * (1 - float(promo.discount_pct)), 2)
    return discounted, code


@router.post("/promo/validate")
def validate_promo(payload: dict, current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    code = (payload.get("code") or "").strip().upper()
    if not code:
        raise HTTPException(400, "code requerido")
    promo = db.query(PromoCode).filter(
        PromoCode.code == code,
        PromoCode.is_active == True,
    ).first()
    if not promo:
        return {"valid": False, "message": "Código no válido"}
    if promo.expires_at and promo.expires_at < datetime.now(timezone.utc):
        return {"valid": False, "message": "Código expirado"}
    if promo.max_uses > 0 and promo.used_count >= promo.max_uses:
        return {"valid": False, "message": "Código agotado"}
    pct = int(float(promo.discount_pct) * 100)
    return {
        "valid": True,
        "discount_pct": float(promo.discount_pct),
        "description": promo.description or f"{pct}% de descuento",
        "message": f"¡{pct}% de descuento aplicado!",
    }


@router.post("/rides/estimate", dependencies=_WEB)
def estimate_fare(payload: dict, current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    origin      = payload.get("origin", {})
    destination = payload.get("destination", {})
    def _lng(obj): return float(obj.get("lng") or obj.get("lon") or 0)
    try:
        dist, mins = route_km_min(float(origin.get("lat", 0)), _lng(origin),
                                  float(destination.get("lat", 0)), _lng(destination))
    except Exception:
        dist, mins = 3.0, 8
    cfg   = get_fare_config(db)
    fare  = trip_fare(db, cfg, float(origin.get("lat") or 0), _lng(origin),
                      float(destination.get("lat") or 0), _lng(destination), dist)
    return {"estimate": {"fare": fare, "distance_km": round(dist, 2), "duration_minutes": mins, "currency": "MXN"}}


@router.post("/rides/request", dependencies=_WEB)
async def request_ride(payload: dict, current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    origin      = payload.get("origin", {})
    destination = payload.get("destination", {})

    def _lng(obj): return obj.get("lng") or obj.get("lon")
    try:
        dist, _ = route_km_min(float(origin.get("lat", 0)), float(_lng(origin) or 0),
                               float(destination.get("lat", 0)), float(_lng(destination) or 0))
    except Exception:
        dist = 3.0
    cfg  = get_fare_config(db)
    fare = trip_fare(db, cfg, float(origin.get("lat") or 0), float(_lng(origin) or 0),
                     float(destination.get("lat") or 0), float(_lng(destination) or 0), dist)
    fare, promo_used = _apply_promo(payload.get("promo_code"), fare, db)

    trip = Trip(
        customer_phone      = current.phone,
        customer_name       = current.name,
        origin_address      = origin.get("address", ""),
        destination_address = destination.get("address", ""),
        origin_lat          = origin.get("lat"),
        origin_lng          = _lng(origin),
        destination_lat     = destination.get("lat"),
        destination_lng     = _lng(destination),
        fare                = fare,
        distance_km         = round(dist, 2),
        payment_method      = payload.get("payment_method", "cash"),
        status              = TripStatus.REQUESTED,
        payment_status      = "pending",
    )
    db.add(trip)
    db.commit()
    db.refresh(trip)
    logger.info(f"[Rides] Viaje {trip.trip_id} solicitado por {current.phone}" + (f" promo={promo_used}" if promo_used else ""))

    try:
        from .telegram_bot import notify_drivers_new_ride
        await notify_drivers_new_ride(trip, db)
    except Exception as drv_err:
        logger.warning(f"[Rides] Driver Telegram notify failed: {drv_err}")

    try:
        from ..services.telegram import send_to_operator
        olat = origin.get("lat", 0) or 0
        olng = origin.get("lng") or origin.get("lon") or 0
        dlat = destination.get("lat", 0) or 0
        dlng = destination.get("lng") or destination.get("lon") or 0
        maps_orig = f"https://maps.google.com/?q={olat},{olng}" if (olat and olng) else "Sin coords"
        maps_dest = f"https://maps.google.com/?q={dlat},{dlng}"
        await send_to_operator(
            f"🚖 <b>Viaje App</b>\n"
            f"ID: <code>{trip.trip_id}</code>\n"
            f"Cliente: {current.name} | <code>{current.phone}</code>\n"
            f"📍 <a href='{maps_orig}'>Origen</a>: {trip.origin_address}\n"
            f"🏁 <a href='{maps_dest}'>Destino</a>: {trip.destination_address}\n"
            f"💰 Tarifa aprox.: ${float(trip.fare):.0f} | {trip.distance_km} km"
        )
    except Exception as tg_err:
        logger.warning(f"[Rides] Telegram notify failed: {tg_err}")

    return {"ride": _trip_to_dict(trip)}


@router.get("/rides/active")
def get_active_ride(current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    trip = (
        db.query(Trip)
        .filter(
            Trip.customer_phone == current.phone,
            Trip.status.in_([TripStatus.REQUESTED, TripStatus.CONFIRMED, TripStatus.DRIVER_ARRIVED, TripStatus.IN_PROGRESS]),
        )
        .order_by(Trip.created_at.desc())
        .first()
    )
    if not trip:
        return {"ride": None}
    driver = db.query(Driver).filter(Driver.phone == trip.driver_phone).first() if trip.driver_phone else None
    return {"ride": _trip_to_dict(trip, driver)}


@router.get("/rides/history")
def get_history(current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    trips = (
        db.query(Trip)
        .filter(Trip.customer_phone == current.phone)
        .order_by(Trip.created_at.desc())
        .limit(20)
        .all()
    )
    return {"rides": [_trip_to_dict(t) for t in trips]}


@router.post("/rides/schedule", dependencies=_WEB)
def schedule_ride(payload: dict, current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    origin      = payload.get("origin", {})
    destination = payload.get("destination", {})
    scheduled_at_str = payload.get("scheduled_at")

    if not settings.SCHEDULED_RIDES_ENABLED:
        raise HTTPException(409, "Por ahora solo hay viajes para este momento. Pide tu taxi cuando lo necesites.")
    if not scheduled_at_str:
        raise HTTPException(400, "scheduled_at es requerido (ISO 8601)")

    try:
        scheduled_at = datetime.fromisoformat(scheduled_at_str.replace("Z", "+00:00"))
        if scheduled_at.tzinfo is None:
            scheduled_at = scheduled_at.replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(400, "Formato de fecha inválido. Usa ISO 8601")

    min_advance = datetime.now(timezone.utc) + timedelta(minutes=30)
    if scheduled_at < min_advance:
        raise HTTPException(400, "El viaje debe programarse con al menos 30 minutos de anticipación")

    def _lng(obj): return obj.get("lng") or obj.get("lon")
    try:
        dist, _ = route_km_min(float(origin.get("lat", 0)), float(_lng(origin) or 0),
                               float(destination.get("lat", 0)), float(_lng(destination) or 0))
    except Exception:
        dist = 3.0
    cfg  = get_fare_config(db)
    fare = trip_fare(db, cfg, float(origin.get("lat") or 0), float(_lng(origin) or 0),
                     float(destination.get("lat") or 0), float(_lng(destination) or 0), dist)

    # Pre-asignar al conductor preferido del cliente
    preferred = None
    if current.preferred_driver_id:
        preferred = db.query(Driver).filter(Driver.id == current.preferred_driver_id).first()

    trip = Trip(
        customer_phone         = current.phone,
        customer_name          = current.name,
        origin_address         = origin.get("address", ""),
        destination_address    = destination.get("address", ""),
        origin_lat             = origin.get("lat"),
        origin_lng             = _lng(origin),
        destination_lat        = destination.get("lat"),
        destination_lng        = _lng(destination),
        fare                   = fare,
        distance_km            = round(dist, 2),
        payment_method         = payload.get("payment_method", "cash"),
        status                 = TripStatus.SCHEDULED,
        payment_status         = "pending",
        scheduled_at           = scheduled_at,
        driver_phone           = preferred.phone if preferred else None,
        driver_name            = preferred.name  if preferred else None,
        preferred_driver_phone = preferred.phone if preferred else None,
        preferred_driver_name  = preferred.name  if preferred else None,
    )
    db.add(trip)
    db.commit()
    db.refresh(trip)
    logger.info(f"[Rides] Viaje programado {trip.trip_id} para {scheduled_at.isoformat()} → conductor: {preferred.name if preferred else 'pool'}")
    return {"ride": _trip_to_dict(trip)}


@router.get("/rides/scheduled")
def get_scheduled_rides(current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    trips = (
        db.query(Trip)
        .filter(
            Trip.customer_phone == current.phone,
            Trip.status.in_([TripStatus.SCHEDULED, TripStatus.DRIVER_RELEASED]),
        )
        .order_by(Trip.scheduled_at.asc())
        .all()
    )
    return {"rides": [_trip_to_dict(t) for t in trips]}


@router.post("/rides/{ride_id}/reassign")
def reassign_ride(ride_id: str, current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    """El cliente acepta que se asigne a otro conductor (después de que el preferido liberó)."""
    trip = db.query(Trip).filter(Trip.trip_id == ride_id, Trip.customer_phone == current.phone).first()
    if not trip:
        raise HTTPException(404, "Viaje no encontrado")
    if trip.status != TripStatus.DRIVER_RELEASED:
        raise HTTPException(400, "El viaje no está en estado de liberación")
    trip.status      = TripStatus.SCHEDULED
    trip.driver_phone = None
    trip.driver_name  = None
    db.commit()
    logger.info(f"[Rides] Cliente {current.phone} acepta reasignación del viaje {ride_id} al pool")
    return {"success": True, "ride": _trip_to_dict(trip)}


@router.post("/preferred-driver")
def set_preferred_driver(payload: dict, current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    """Guarda el conductor preferido del cliente (se llama tras escanear el QR del taxi)."""
    driver_code = (payload.get("driver_code") or "").strip()
    if not driver_code:
        raise HTTPException(400, "driver_code requerido")
    driver = db.query(Driver).filter(Driver.driver_code == driver_code).first()
    if not driver:
        raise HTTPException(404, "Conductor no encontrado")
    current.preferred_driver_id = driver.id
    db.commit()
    return {"success": True, "driver": {"name": driver.name, "phone": driver.phone}}


@router.get("/rides/{ride_id}/public-track")
def public_track(ride_id: str, db: Session = Depends(get_db)):
    """Endpoint público (sin auth) para seguimiento de viaje en tiempo real."""
    trip = db.query(Trip).filter(Trip.trip_id == ride_id).first()
    if not trip:
        raise HTTPException(404, "Viaje no encontrado")
    driver = db.query(Driver).filter(Driver.phone == trip.driver_phone).first() if trip.driver_phone else None
    vehicle = ""
    if driver:
        parts = [f"Taxi {driver.taxi_number} ·" if driver.taxi_number else "",
                 driver.vehicle_brand or "", driver.vehicle_model or "", driver.vehicle_plates or ""]
        vehicle = " ".join(p for p in parts if p).strip().rstrip("·").strip()
    return {
        "ride_id": trip.trip_id,
        "status": trip.status.value if trip.status else "requested",
        "origin": {
            "address": trip.origin_address or "",
            "lat": _sf(trip.origin_lat),
            "lng": _sf(trip.origin_lng),
        },
        "destination": {
            "address": trip.destination_address or "",
            "lat": _sf(trip.destination_lat),
            "lng": _sf(trip.destination_lng),
        },
        "driver": {
            "name": driver.name,
            "vehicle": vehicle,
            "plates": driver.vehicle_plates or "",
            "lat": _sf(driver.current_lat),
            "lng": _sf(driver.current_lng),
        } if driver else None,
        "fare": float(trip.fare or 0),
        # Banner "regalo de FarmaCerca" (solo primer viaje) o, si no le toca, franja fija de FarmaCerca
        "gift": (gift := gift_for(trip, driver, db)),
        "farmacerca": promo_for(trip, gift),
    }


@router.get("/rides/{ride_id}")
def get_ride(ride_id: str, current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    trip = db.query(Trip).filter(Trip.trip_id == ride_id, Trip.customer_phone == current.phone).first()
    if not trip:
        raise HTTPException(404, "Viaje no encontrado")
    driver = db.query(Driver).filter(Driver.phone == trip.driver_phone).first() if trip.driver_phone else None
    return {"ride": _trip_to_dict(trip, driver)}


@router.post("/rides/{ride_id}/cancel")
async def cancel_ride(ride_id: str, payload: dict, current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    trip = db.query(Trip).filter(Trip.trip_id == ride_id, Trip.customer_phone == current.phone).first()
    if not trip:
        raise HTTPException(404, "Viaje no encontrado")
    if trip.status == TripStatus.IN_PROGRESS:
        raise HTTPException(400, "No se puede cancelar un viaje en curso")
    if trip.status == TripStatus.COMPLETED:
        raise HTTPException(400, "El viaje ya fue completado")
    trip.status              = TripStatus.CANCELLED
    trip.cancellation_reason = payload.get("reason", "Cliente canceló")
    trip.cancelled_at        = datetime.now(timezone.utc)
    db.commit()
    await trip_chat.notify_cancelled(trip, db)
    return {"success": True}


@router.post("/rides/{ride_id}/rate")
def rate_ride(ride_id: str, payload: dict, current: Customer = Depends(get_current_customer), db: Session = Depends(get_db)):
    trip = db.query(Trip).filter(Trip.trip_id == ride_id, Trip.customer_phone == current.phone).first()
    if not trip:
        raise HTTPException(404, "Viaje no encontrado")
    if trip.status != TripStatus.COMPLETED:
        raise HTTPException(400, "Solo se pueden calificar viajes completados")
    if db.query(TripRating).filter(TripRating.trip_id == ride_id).first():
        raise HTTPException(409, "Este viaje ya fue calificado")

    stars = int(payload.get("rating", 5))
    stars = max(1, min(5, stars))
    rating = TripRating(trip_id=ride_id, stars=stars, comment=payload.get("comment", ""))
    db.add(rating)

    trip.customer_rating = stars

    # Actualizar rating promedio del conductor
    if trip.driver_phone:
        driver = db.query(Driver).filter(Driver.phone == trip.driver_phone).first()
        if driver:
            all_ratings = db.query(TripRating).join(
                Trip, TripRating.trip_id == Trip.trip_id
            ).filter(Trip.driver_phone == trip.driver_phone).all()
            avg = (sum(r.stars for r in all_ratings) + stars) / (len(all_ratings) + 1)
            driver.rating = round(avg, 2)

    db.commit()
    return {"success": True}
