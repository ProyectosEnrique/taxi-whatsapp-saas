"""Regalo de FarmaCerca para el pasajero en su PRIMER viaje terminado.

El link (FARMACERCA_GIFT_URL = /r/taxi, sin número de taxi desde 2026-11-13) lo maneja FarmaCerca: abre su
WhatsApp y le abona $5 de bienvenida UNA sola vez por número (el mismo regalo que da la tarjetita QR; si ya lo
recibió, FarmaCerca se lo dice). Ya no hay que dar de alta cada taxi en FarmaCerca: los choferes reciben su
propio regalo de alta (services/farmacerca_driver_gift.py).

Se menciona una sola vez: en el aviso de "Llegaste" y como banner en la página
de seguimiento. FARMACERCA_GIFT_URL vacío = apagado.

Franja fija (2026-12-10, `promo_for`): en los demás viajes (el pasajero ya recibió o no le toca regalo) la página de
seguimiento muestra una línea discreta de FarmaCerca (envío gratis) que abre su WhatsApp. No manda mensajes: es solo la
página que el pasajero ya tiene abierta mientras espera su taxi. FARMACERCA_PROMO_ON=false = apagada.
"""
from urllib.parse import quote

from sqlalchemy.orm import Session, object_session

from ..config import settings
from ..models import Driver, Trip, TripStatus


def gift_for(trip: Trip, driver: Driver | None, db: Session | None = None) -> dict | None:
    """{"amount": 5, "url": ".../r/taxi/23"} si a este viaje le toca regalo."""
    base = (settings.FARMACERCA_GIFT_URL or "").rstrip("/")
    if not base or not trip.customer_phone or trip.status == TripStatus.CANCELLED:
        return None
    db = db or object_session(trip)
    if db is None:
        return None
    earlier = (db.query(Trip.id)
                 .filter(Trip.customer_phone == trip.customer_phone,
                         Trip.status == TripStatus.COMPLETED,
                         Trip.id != trip.id)
                 .first())
    if earlier:
        return None
    return {"amount": settings.FARMACERCA_GIFT_AMOUNT, "url": base}


def gift_line(trip: Trip, driver: Driver | None) -> str:
    """Línea extra del aviso de "Llegaste a tu destino" (vacía si no aplica)."""
    gift = gift_for(trip, driver)
    if not gift:
        return ""
    return (f"\n\n🎁 Por viajar con TaxiCerca te regalamos *${gift['amount']}* en tu "
            f"Monedero FarmaCerca, _la app de farmacia que funciona en tu WhatsApp_.\n"
            f"Recógelo aquí 👉 {gift['url']}")


def promo_for(trip: Trip, gift: dict | None) -> dict | None:
    """Franja de FarmaCerca para la página de seguimiento cuando el viaje no lleva regalo (o None)."""
    if gift or not settings.FARMACERCA_PROMO_ON or trip.status == TripStatus.CANCELLED:
        return None
    num = "".join(ch for ch in (settings.FARMACERCA_WA_NUMBER or "") if ch.isdigit())
    if not num:
        return None
    text = "Hola, vengo de TaxiCerca 🚕"
    return {"url": f"https://wa.me/{num}?text={quote(text)}"}
