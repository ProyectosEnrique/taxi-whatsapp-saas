"""Reporte diario de precios (2026-12-14).

Cada mañana (FARE_REPORT_HOUR, hora de México) se revisan los viajes del día anterior y se manda por Telegram al
operador y a los encargados principales de base:
- cuántos se cobraron con la lista de la Central, con los precios entre lugares firmados por la base y con la fórmula;
- los cobrados con fórmula (algún punto no es un lugar de la lista: hay que agregarlo o estaba mal ubicado);
- los que se alejan mucho de lo normal (lista o parejas a más de FARE_REPORT_OFF_PCT % de la fórmula, o un viaje con
  fórmula de más de FARE_REPORT_LONG_KM km: casi siempre una dirección que se encontró en otro lado).
Se guarda `fare_daily_reports` para no mandarlo dos veces. Sin viajes ese día no se manda nada.
"""
import html
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.orm import Session

from .. import fare_service as fs
from ..config import settings
from ..models import BaseManager, FareDailyReport, Trip
from .location_history import MX, _aware, day_bounds, fmt_day, local_today

logger = logging.getLogger(__name__)

MAX_LINES = 15
METHOD_NAMES = {"lista": "lista de la Central", "parejas": "precios entre lugares", "formula": "fórmula"}


def _short(address: str | None) -> str:
    text = (address or "?").split(",")[0].strip() or "?"
    return text[:40]


def _label(pois, place, lat, lng, address) -> str:
    if lat and lng and fs._at_central(pois, lat, lng):
        return "Central"
    return place.name if place is not None else _short(address)


def _hour(dt: datetime) -> str:
    t = _aware(dt).astimezone(MX)
    h = t.hour % 12 or 12
    return f"{h}:{t.minute:02d} {'am' if t.hour < 12 else 'pm'}"


def build(db: Session, day: date) -> dict:
    start, end = day_bounds(day)
    trips = (db.query(Trip).filter(Trip.created_at >= start, Trip.created_at < end)
               .order_by(Trip.created_at).all())
    cfg = fs.get_fare_config(db)
    pois = fs._active_pois(db)
    counts = {"lista": 0, "parejas": 0, "formula": 0}
    formula, odd = [], []
    for t in trips:
        olat, olng = float(t.origin_lat or 0), float(t.origin_lng or 0)
        dlat, dlng = float(t.destination_lat or 0), float(t.destination_lng or 0)
        method, o, d = fs.fare_method(db, cfg, olat, olng, dlat, dlng, pois=pois)
        counts[method] += 1
        km = float(t.distance_km or 0)
        fare = float(t.fare or 0)
        night = fs.is_night_hour(cfg, _aware(t.created_at).astimezone(MX).hour) if t.created_at else False
        expected = fs.day_formula(cfg, km, night)
        row = {
            "hora": _hour(t.created_at) if t.created_at else "?",
            "de": _label(pois, o, olat, olng, t.origin_address),
            "a": _label(pois, d, dlat, dlng, t.destination_address),
            "km": round(km, 1), "precio": round(fare), "formula": round(expected),
            "metodo": method, "cancelado": (t.status.value if t.status else "") == "cancelled",
        }
        if method == "formula":
            row["sin_lugar"] = [x for x, p, lat, lng in (("origen", o, olat, olng), ("destino", d, dlat, dlng))
                                if p is None and not (lat and lng and fs._at_central(pois, lat, lng))]
            row["largo"] = km > settings.FARE_REPORT_LONG_KM
            formula.append(row)
            if row["largo"]:
                odd.append(row)
        elif expected and abs(fare - expected) >= 30 and abs(fare - expected) / expected * 100 > settings.FARE_REPORT_OFF_PCT:
            odd.append(row)
    return {"dia": day.isoformat(), "viajes": len(trips), "por_metodo": counts, "formula": formula, "raros": odd}


def _line(r: dict, with_formula: bool) -> str:
    extra = " <i>(cancelado)</i>" if r.get("cancelado") else ""
    text = (f"• {r['hora']} · {html.escape(r['de'])} → {html.escape(r['a'])} · {r['km']} km · "
            f"<b>${r['precio']}</b>{extra}")
    if with_formula:
        if r["metodo"] == "formula":
            text += f" — {r['km']} km es mucho: ¿lugar mal ubicado?"
        else:
            text += f" — con la fórmula serían ${r['formula']} ({METHOD_NAMES[r['metodo']]})"
    elif r.get("sin_lugar"):
        text += f" — no está en la lista: {' y '.join(r['sin_lugar'])}"
    return text


def _section(title: str, rows: list, with_formula: bool) -> list[str]:
    out = ["", title] + [_line(r, with_formula) for r in rows[:MAX_LINES]]
    if len(rows) > MAX_LINES:
        out.append(f"… y {len(rows) - MAX_LINES} más")
    return out


def report_text(s: dict) -> str:
    c = s["por_metodo"]
    lines = [f"📊 <b>Precios de los viajes del {fmt_day(date.fromisoformat(s['dia']))}</b>",
             f"{s['viajes']} viaje{'s' if s['viajes'] != 1 else ''}: {c['lista']} con la lista de la Central · "
             f"{c['parejas']} con precios entre lugares · {c['formula']} con fórmula"]
    if s["formula"]:
        lines += _section("⚠️ <b>Cobrados con fórmula</b> (algún punto no es un lugar de la lista):", s["formula"], False)
    if s["raros"]:
        lines += _section("🔍 <b>Revisar: precio muy distinto a lo normal</b>", s["raros"], True)
    if not s["formula"] and not s["raros"]:
        lines += ["", "✅ Todos los precios salieron de las listas de la base."]
    else:
        lines += ["", "<i>Si un lugar falta o salió mal, se agrega o corrige en el panel → Lugares locales.</i>"]
    return "\n".join(lines)


def pending_day(db: Session, now: datetime | None = None) -> date | None:
    """Ayer, si ya pasó la hora del reporte y no se ha mandado."""
    now = now or datetime.now(timezone.utc)
    if now.astimezone(MX).hour < settings.FARE_REPORT_HOUR:
        return None
    day = local_today(now) - timedelta(days=1)
    if db.query(FareDailyReport).filter(FareDailyReport.day == day).first():
        return None
    return day


def mark_done(db: Session, day: date, summary: dict) -> None:
    db.add(FareDailyReport(day=day, trips=summary["viajes"], summary=summary))
    db.commit()


def recipients(db: Session) -> list[str]:
    chats = [settings.TELEGRAM_ALERT_CHAT_ID] if settings.TELEGRAM_ALERT_CHAT_ID else []
    for m in (db.query(BaseManager)
                .filter(BaseManager.priority == 1, BaseManager.is_active == True,  # noqa: E712
                        BaseManager.telegram_chat_id.isnot(None)).all()):
        if m.telegram_chat_id not in chats:
            chats.append(m.telegram_chat_id)
    return chats
