"""Historial de ubicaciones de los choferes → un reporte diario y se borra.

- Cada minuto (`snapshot`) se guarda una foto de cada chofer que comparte su ubicación
  en tiempo real (`driver_positions`). ~40 choferes × 1 440 min = 58 mil filas/día como
  máximo (~6 MB): Postgres ni lo siente.
- A las `LOCATION_REPORT_HOUR` (hora de México) `build_report` resume el día anterior:
  horas conectadas por hora del día, cobertura por colonia (taxi a ≤ 2 km), puntos de
  espera, km y tiempo en movimiento por chofer, cortes de ubicación. Se guarda el resumen
  (JSON + mapa PNG) en `location_daily_reports`, se manda al operador por Telegram y
  SOLO ENTONCES se borran las fotos de ese día.
"""
from __future__ import annotations

import io
import logging
import math
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Driver, DriverPosition, LocalPOI, LocationDailyReport

logger = logging.getLogger(__name__)

MX = timezone(timedelta(hours=-6))        # México sin horario de verano desde 2022
GAP_MIN = 3                                # más de 3 min sin foto = se cortó la ubicación
CUT_MIN = 10                               # cortes que se reportan
MOVING_KMH = 8.0                           # más rápido que esto entre dos fotos = en movimiento
CELL_KM = 0.4                              # cuadrícula del mapa y de los puntos de espera
MAP_RADIUS_KM = 9.0                        # radio del mapa alrededor del centro de operación
DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


# ── utilidades ────────────────────────────────────────────────────────────────

def _km(lat1, lng1, lat2, lng2) -> float:
    """Distancia aproximada (equirectangular): sobra para distancias de una ciudad."""
    x = math.radians(lng2 - lng1) * math.cos(math.radians((lat1 + lat2) / 2))
    y = math.radians(lat2 - lat1)
    return 6371.0 * math.hypot(x, y)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """Inicio y fin (UTC) del día `day` en hora de México."""
    start = datetime.combine(day, time(0), MX).astimezone(timezone.utc)
    return start, start + timedelta(days=1)


def local_today(now: datetime | None = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(MX).date()


def _hours_range() -> tuple[int, int]:
    try:
        a, b = (int(x) for x in settings.COVERAGE_HOURS.split("-"))
        return a, b
    except Exception:
        return 7, 22


def fmt_day(day: date) -> str:
    return f"{DIAS[day.weekday()]} {day.day} {MESES[day.month - 1]} {day.year}"


# ── 1) captura ────────────────────────────────────────────────────────────────

def snapshot(db: Session, now: datetime | None = None) -> int:
    """Una foto de cada chofer que comparte ubicación en vivo ahora mismo."""
    now = now or datetime.now(timezone.utc)
    stale = now - timedelta(minutes=settings.LOCATION_LIVE_FRESH_MIN)
    drivers = (db.query(Driver)
                 .filter(Driver.is_active == True, Driver.current_lat.isnot(None),
                         Driver.location_live_until.isnot(None), Driver.location_live_until > now,
                         Driver.location_updated_at.isnot(None), Driver.location_updated_at > stale)
                 .all())
    for d in drivers:
        db.add(DriverPosition(driver_id=d.id, lat=float(d.current_lat), lng=float(d.current_lng),
                              recorded_at=now))
    db.commit()
    return len(drivers)


# ── 2) resumen del día ────────────────────────────────────────────────────────

def _center(db: Session) -> tuple[float, float]:
    central = db.query(LocalPOI).filter(LocalPOI.kind == "central", LocalPOI.is_active == True).first()
    if settings.CITY_LAT and settings.CITY_LNG:
        return settings.CITY_LAT, settings.CITY_LNG
    if central:
        return float(central.lat), float(central.lng)
    return 20.5236, -100.8147


def build_summary(db: Session, day: date) -> tuple[dict, list]:
    """Resumen del día. Devuelve (summary, puntos) — puntos solo sirve para dibujar el mapa."""
    start, end = day_bounds(day)
    rows = (db.query(DriverPosition)
              .filter(DriverPosition.recorded_at >= start, DriverPosition.recorded_at < end)
              .order_by(DriverPosition.driver_id, DriverPosition.recorded_at).all())
    drivers = {d.id: d for d in db.query(Driver).filter(Driver.is_active == True).all()}
    clat, clng = _center(db)
    step = max(settings.LOCATION_SNAPSHOT_S, 1) / 60.0          # minutos que vale cada foto
    h0, h1 = _hours_range()
    radius = settings.COVERAGE_RADIUS_KM

    per_hour = defaultdict(lambda: [0.0, set()])                 # hora → [minutos-taxi, choferes]
    per_minute = defaultdict(list)                               # minuto del día → [(lat, lng)]
    cells_all, cells_parked = defaultdict(float), defaultdict(float)
    per_driver = {}
    points, outside = [], 0

    by_driver = defaultdict(list)
    for r in rows:
        by_driver[r.driver_id].append(r)

    for did, rs in by_driver.items():
        km = moving = parked = 0.0
        cuts, prev = 0, None
        for r in rs:
            t = _aware(r.recorded_at).astimezone(MX)
            minute = t.hour * 60 + t.minute
            per_hour[t.hour][0] += step
            per_hour[t.hour][1].add(did)
            if h0 * 60 <= minute < h1 * 60:
                per_minute[minute].append((r.lat, r.lng))
            far = _km(clat, clng, r.lat, r.lng) > MAP_RADIUS_KM
            outside += far
            cell = (round((r.lat - clat) * 111.0 / CELL_KM),
                    round((r.lng - clng) * 111.0 * math.cos(math.radians(clat)) / CELL_KM))
            if not far:
                cells_all[cell] += step
            is_parked = True
            if prev is not None:
                gap = (_aware(r.recorded_at) - _aware(prev.recorded_at)).total_seconds() / 60
                if gap <= GAP_MIN:
                    d = _km(prev.lat, prev.lng, r.lat, r.lng)
                    km += d
                    if gap > 0 and d / (gap / 60) > MOVING_KMH:
                        moving += gap
                        is_parked = False
                    else:
                        parked += gap
                elif gap >= CUT_MIN:
                    cuts += 1
            if is_parked and not far:
                cells_parked[cell] += step
            points.append((r.lat, r.lng, not is_parked))
            prev = r
        drv = drivers.get(did)
        first = _aware(rs[0].recorded_at).astimezone(MX)
        last = _aware(rs[-1].recorded_at).astimezone(MX)
        per_driver[did] = {
            "nombre": drv.name if drv else f"#{did}",
            "unidad": (drv.taxi_number if drv else None) or "",
            "horas": round(len(rs) * step / 60, 1),
            "km": round(km, 1),
            "pct_movimiento": round(100 * moving / (moving + parked)) if moving + parked else 0,
            "desde": first.strftime("%H:%M"), "hasta": last.strftime("%H:%M"),
            "cortes": cuts,
        }

    # Cobertura por colonia: % de los minutos de servicio con un taxi a ≤ radio
    total_min = (h1 - h0) * 60
    colonias = [p for p in db.query(LocalPOI).filter(LocalPOI.is_active == True, LocalPOI.kind == "colonia").all()
                if _km(clat, clng, float(p.lat), float(p.lng)) <= MAP_RADIUS_KM]
    cov = []
    for p in colonias:
        plat, plng = float(p.lat), float(p.lng)
        hit = sum(1 for pos in per_minute.values() if any(_km(plat, plng, a, b) <= radius for a, b in pos))
        cov.append({"nombre": p.name, "lat": plat, "lng": plng,
                    "pct": round(100 * hit / total_min) if total_min else 0})
    cov.sort(key=lambda c: c["pct"])

    # Puntos de espera: celdas donde más tiempo pasan estacionados, con el lugar conocido más cercano
    pois = db.query(LocalPOI).filter(LocalPOI.is_active == True).all()

    def cell_center(cell):
        return (clat + cell[0] * CELL_KM / 111.0,
                clng + cell[1] * CELL_KM / (111.0 * math.cos(math.radians(clat))))

    def nearest(lat, lng):
        best = min(pois, key=lambda p: _km(lat, lng, float(p.lat), float(p.lng)), default=None)
        if best is None:
            return ""
        d = _km(lat, lng, float(best.lat), float(best.lng))
        return best.name if d < 0.3 else f"cerca de {best.name}"

    espera = []                                   # celdas vecinas (< 800 m) cuentan como el mismo punto
    for cell, mins in sorted(cells_parked.items(), key=lambda kv: -kv[1]):
        if mins < 30 or len(espera) >= 5:
            break
        lat, lng = cell_center(cell)
        near = next((e for e in espera if _km(lat, lng, e["lat"], e["lng"]) < 0.8), None)
        if near:
            near["horas"] = round(near["horas"] + mins / 60, 1)
            continue
        espera.append({"lugar": nearest(lat, lng), "horas": round(mins / 60, 1), "lat": lat, "lng": lng})
    espera.sort(key=lambda e: -e["horas"])

    linked = [d for d in drivers.values() if d.telegram_chat_id]
    sin_conectar = sorted(d.name for d in linked if d.id not in per_driver)
    horas = {h: {"horas_taxi": round(v[0] / 60, 1), "choferes": len(v[1]),
                 "simultaneos": round(v[0] / 60, 1)} for h, v in sorted(per_hour.items())}
    summary = {
        "dia": day.isoformat(),
        "registrados": len(drivers), "con_telegram": len(linked),
        "conectados": len(per_driver),
        "horas_taxi": round(sum(v["horas"] for v in per_driver.values()), 1),
        "km_total": round(sum(v["km"] for v in per_driver.values()), 1),
        "por_hora": horas,
        "choferes": sorted(per_driver.values(), key=lambda v: -v["horas"]),
        "sin_conectar": sin_conectar,
        "cobertura": {"radio_km": radius, "horas": f"{h0}-{h1}", "colonias": cov},
        "espera": espera,
        "fotos": len(rows), "fuera_del_mapa": outside,
        "celdas": [[*cell_center(c), round(m, 1)] for c, m in cells_all.items()],
        "centro": [clat, clng],
        "central": next(([float(p.lat), float(p.lng)] for p in pois if p.kind == "central"), None),
    }
    return summary, points


# ── 3) texto y mapa ───────────────────────────────────────────────────────────

def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def report_text(s: dict) -> str:
    day = date.fromisoformat(s["dia"])
    out = [f"📍 <b>Choferes en la calle — {fmt_day(day)}</b>", ""]
    if not s["conectados"]:
        out.append(f"Nadie compartió su ubicación en vivo ({s['con_telegram']} de {s['registrados']} "
                   "choferes tienen Telegram ligado).")
        return "\n".join(out)
    out.append(f"🚕 Conectados: <b>{s['conectados']}</b> de {s['con_telegram']} con Telegram "
               f"({s['registrados']} registrados)")
    out.append(f"⏱ {s['horas_taxi']} horas-taxi · {s['km_total']} km recorridos")
    ph = s["por_hora"]
    if ph:
        pico = max(ph.items(), key=lambda kv: kv[1]["simultaneos"])
        out.append(f"📈 Más taxis a las {int(pico[0]):02d}:00 (≈{pico[1]['simultaneos']:g} a la vez)")
        out.append("<code>" + " ".join(f"{int(h):02d}h:{v['simultaneos']:g}" for h, v in ph.items()) + "</code>")
    h0, h1 = s["cobertura"]["horas"].split("-")
    cols = s["cobertura"]["colonias"]
    if cols:
        bien = sum(c["pct"] >= 70 for c in cols)
        sin = [c for c in cols if c["pct"] < 30]
        out += ["", f"🗺 <b>Cobertura</b> ({h0}–{h1} h, taxi a ≤ {s['cobertura']['radio_km']:g} km), "
                    f"{len(cols)} colonias:",
                f"🟢 {bien} casi siempre · 🟡 {len(cols) - bien - len(sin)} a ratos · 🔴 {len(sin)} casi nunca"]
        if sin:
            out.append("Sin taxi cerca: " + ", ".join(_esc(c["nombre"]) for c in sin[:12])
                       + ("…" if len(sin) > 12 else ""))
    if s["espera"]:
        out += ["", "🅿️ <b>Dónde se estacionan</b>"]
        out += [f"• {_esc(e['lugar'])} — {e['horas']:g} h" for e in s["espera"]]
    out += ["", "👤 <b>Por chofer</b> (horas · km · % en movimiento · horario)"]
    for c in s["choferes"][:25]:
        u = f" (U-{_esc(c['unidad'])})" if c["unidad"] else ""
        corte = f" · ⚠️ {c['cortes']} cortes" if c["cortes"] else ""
        out.append(f"• {_esc(c['nombre'])}{u}: {c['horas']:g} h · {c['km']:g} km · {c['pct_movimiento']}% · "
                   f"{c['desde']}–{c['hasta']}{corte}")
    if s["sin_conectar"]:
        out += ["", f"😴 Con Telegram pero no compartieron ({len(s['sin_conectar'])}): "
                    + ", ".join(_esc(n) for n in s["sin_conectar"][:20])]
    if s["fuera_del_mapa"]:
        out.append(f"\n({s['fuera_del_mapa']} fotos fuera de la ciudad no entran en el mapa)")
    return "\n".join(out)[:4000]


def _font(size: int):
    from PIL import ImageFont
    # DejaVu viene de fonts-dejavu-core (Dockerfile): la letra por defecto de Pillow no trae
    # acentos ni ≥ – y los dibuja como cuadritos.
    for name in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "DejaVuSans.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def draw_map(s: dict, points: list) -> bytes:
    """Mapa del día: tiempo de taxis por cuadro (amarillo→rojo), colonias según su
    cobertura (verde/ámbar/rojo), puntos de espera numerados y la Central."""
    from PIL import Image, ImageDraw

    W, H, M = 1100, 1100, 60
    pts = ([(c["lat"], c["lng"]) for c in s["cobertura"]["colonias"]] + [(c[0], c[1]) for c in s["celdas"]]
           or [tuple(s["centro"])])
    lat0, lat1 = min(p[0] for p in pts), max(p[0] for p in pts)
    lng0, lng1 = min(p[1] for p in pts), max(p[1] for p in pts)
    clat, clng = (lat0 + lat1) / 2, (lng0 + lng1) / 2           # encuadre: colonias + recorridos
    kx = 111.0 * math.cos(math.radians(clat))
    span = max((lat1 - lat0) * 111.0, (lng1 - lng0) * kx, 2.0) + 1.0
    scale = (W - 2 * M) / span                                    # px por km

    def xy(lat, lng):
        return (W / 2 + (lng - clng) * kx * scale, H / 2 - (lat - clat) * 111.0 * scale)

    img = Image.new("RGB", (W, H + 120), (246, 246, 243))
    d = ImageDraw.Draw(img, "RGBA")
    # cuadrícula de 1 km
    for k in range(-int(span / 2) - 1, int(span / 2) + 2):
        p = W / 2 + k * scale
        if not M <= p <= W - M:
            continue
        d.line([(p, M), (p, H - M)], fill=(225, 225, 220))
        d.line([(M, p), (W - M, p)], fill=(225, 225, 220))
    # tiempo de taxis por celda
    top = max((c[2] for c in s["celdas"]), default=1) or 1
    half = CELL_KM * scale / 2
    for lat, lng, mins in s["celdas"]:
        x, y = xy(lat, lng)
        a = math.log1p(mins) / math.log1p(top)
        color = (255, int(210 - 170 * a), 40, int(70 + 150 * a))
        d.rectangle([x - half, y - half, x + half, y + half], fill=color)
    # recorridos (puntos en movimiento)
    for lat, lng, moving in points:
        if moving:
            x, y = xy(lat, lng)
            d.ellipse([x - 1.5, y - 1.5, x + 1.5, y + 1.5], fill=(90, 90, 90, 140))
    # colonias
    f_small, f_mid, f_big = _font(13), _font(17), _font(26)
    for c in s["cobertura"]["colonias"]:
        x, y = xy(c["lat"], c["lng"])
        col = (46, 160, 67) if c["pct"] >= 70 else (230, 160, 0) if c["pct"] >= 30 else (210, 40, 40)
        d.ellipse([x - 4, y - 4, x + 4, y + 4], fill=col, outline=(255, 255, 255))
    # puntos de espera
    for i, e in enumerate(s["espera"], 1):
        x, y = xy(e["lat"], e["lng"])
        d.ellipse([x - 13, y - 13, x + 13, y + 13], fill=(30, 90, 200), outline=(255, 255, 255), width=2)
        d.text((x, y), str(i), font=f_mid, fill="white", anchor="mm")
    if s.get("central"):
        x, y = xy(*s["central"])
        d.rectangle([x - 8, y - 8, x + 8, y + 8], fill=(20, 20, 20), outline=(255, 255, 255), width=2)
        d.text((x + 13, y), "Central", font=f_mid, fill=(20, 20, 20), anchor="lm")
    # títulos y leyenda (franja arriba por si un cuadro se sale del encuadre)
    day = date.fromisoformat(s["dia"])
    d.rectangle([0, 0, W, M - 8], fill=(246, 246, 243))
    d.text((M, 18), f"TaxiCerca · Choferes en la calle · {fmt_day(day)}", font=f_big, fill=(20, 20, 20))
    y0 = H + 5
    d.text((M, y0), f"{s['conectados']} choferes · {s['horas_taxi']:g} horas-taxi · {s['km_total']:g} km · "
                    f"cuadros de {CELL_KM * 1000:.0f} m, líneas cada 1 km", font=f_mid, fill=(40, 40, 40))
    y1 = y0 + 34
    items = [((255, 120, 40), "más tiempo de taxis", "sq"), ((46, 160, 67), "colonia ≥ 70%", "o"),
             ((230, 160, 0), "30–70%", "o"), ((210, 40, 40), "< 30% con taxi a ≤ "
              f"{s['cobertura']['radio_km']:g} km", "o"), ((30, 90, 200), "dónde se estacionan", "o"),
             ((20, 20, 20), "Central de Autobuses", "sq")]
    x = M
    for col, txt, shape in items:
        if shape == "sq":
            d.rectangle([x, y1 + 3, x + 14, y1 + 17], fill=col)
        else:
            d.ellipse([x, y1 + 3, x + 14, y1 + 17], fill=col)
        d.text((x + 20, y1), txt, font=f_small, fill=(40, 40, 40))
        x += 30 + d.textlength(txt, font=f_small)
        if x > W - 200:
            x, y1 = M, y1 + 26
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ── 4) ciclo diario ───────────────────────────────────────────────────────────

def make_report(db: Session, day: date) -> LocationDailyReport:
    """Arma y guarda el reporte del día y borra sus fotos (en la misma transacción)."""
    summary, points = build_summary(db, day)
    try:
        png = draw_map(summary, points)
    except Exception as exc:                                  # sin mapa, pero el resumen se guarda
        logger.warning(f"[LocationReport] mapa falló: {exc}")
        png = None
    start, end = day_bounds(day)
    rep = LocationDailyReport(day=day, summary=summary, map_png=png, positions=summary["fotos"])
    db.add(rep)
    db.query(DriverPosition).filter(DriverPosition.recorded_at < end).delete(synchronize_session=False)
    db.commit()
    return rep


def pending_days(db: Session, now: datetime | None = None) -> list[date]:
    """Días sin reporte que ya se pueden cerrar: ayer (después de la hora del reporte) y
    cualquier día anterior que aún tenga fotos (p. ej. si el servidor estuvo apagado)."""
    now = now or datetime.now(timezone.utc)
    today = local_today(now)
    if now.astimezone(MX).hour < settings.LOCATION_REPORT_HOUR:
        return []
    done = {r[0] for r in db.query(LocationDailyReport.day).all()}
    days = set()
    first = db.query(func.min(DriverPosition.recorded_at)).scalar()
    if first is not None:
        d = local_today(_aware(first))
        while d < today:
            days.add(d)
            d += timedelta(days=1)
    if done:                                   # ya funcionando: ayer sale aunque nadie se haya conectado
        days.add(today - timedelta(days=1))    # (el primer día después de instalarlo no: no hubo captura)
    return sorted(d for d in days if d not in done)
