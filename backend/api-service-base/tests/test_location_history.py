"""Historial de ubicaciones → reporte diario → se borran las fotos."""
from datetime import date, datetime, timedelta, timezone

from conftest import TestingSessionLocal
from src.auth import hash_password
from src.config import settings
from src.models import Driver, DriverPosition, LocalPOI, LocationDailyReport
from src.services import location_history as lh

CENTRAL = (20.5400, -100.8000)
DAY = date(2026, 12, 8)


def _driver(db, i, live=True, chat="1"):
    now = datetime.now(timezone.utc)
    d = Driver(phone=f"+52461000000{i}", name=f"Chofer {i}", password_hash=hash_password("x"),
               driver_code=f"c{i}", taxi_number=str(10 + i), telegram_chat_id=chat and f"{chat}{i}",
               current_lat=CENTRAL[0], current_lng=CENTRAL[1], location_updated_at=now,
               location_live_until=now + timedelta(hours=2) if live else None, is_online=live)
    db.add(d)
    db.commit()
    return d


def _setup_places(db):
    db.add(LocalPOI(name="Central de Autobuses", lat=CENTRAL[0], lng=CENTRAL[1], kind="central"))
    db.add(LocalPOI(name="Colonia Cerca", lat=CENTRAL[0] + 0.005, lng=CENTRAL[1], kind="colonia"))
    db.add(LocalPOI(name="Colonia Lejos", lat=CENTRAL[0] - 0.06, lng=CENTRAL[1] - 0.03, kind="colonia"))
    db.commit()


def _fill_day(db, parked, moving):
    """parked: 10:00–14:00 quieto en la Central; moving: 10:00–11:00 avanzando ~0.5 km/min."""
    start, _ = lh.day_bounds(DAY)
    for m in range(10 * 60, 14 * 60):
        db.add(DriverPosition(driver_id=parked.id, lat=CENTRAL[0], lng=CENTRAL[1],
                              recorded_at=start + timedelta(minutes=m)))
    for k, m in enumerate(range(10 * 60, 11 * 60)):
        db.add(DriverPosition(driver_id=moving.id, lat=CENTRAL[0] + 0.0045 * (k % 20), lng=CENTRAL[1],
                              recorded_at=start + timedelta(minutes=m)))
    db.commit()


def test_snapshot_solo_choferes_en_vivo(monkeypatch):
    monkeypatch.setattr(settings, "CITY_LAT", CENTRAL[0])
    db = TestingSessionLocal()
    _driver(db, 1, live=True)
    _driver(db, 2, live=False)
    assert lh.snapshot(db) == 1
    assert db.query(DriverPosition).count() == 1
    db.close()


def test_resumen_del_dia(monkeypatch):
    monkeypatch.setattr(settings, "CITY_LAT", CENTRAL[0])
    monkeypatch.setattr(settings, "CITY_LNG", CENTRAL[1])
    monkeypatch.setattr(settings, "COVERAGE_HOURS", "7-22")
    db = TestingSessionLocal()
    _setup_places(db)
    a, b = _driver(db, 1), _driver(db, 2)
    _driver(db, 3)                                   # con Telegram, nunca compartió
    _fill_day(db, a, b)
    s, points = lh.build_summary(db, DAY)

    assert s["conectados"] == 2 and s["con_telegram"] == 3
    assert s["sin_conectar"] == ["Chofer 3"]
    quieto = next(c for c in s["choferes"] if c["nombre"] == "Chofer 1")
    anda = next(c for c in s["choferes"] if c["nombre"] == "Chofer 2")
    assert quieto["horas"] == 4.0 and quieto["km"] == 0 and quieto["pct_movimiento"] == 0
    assert quieto["desde"] == "10:00" and quieto["hasta"] == "13:59"
    assert anda["km"] > 20 and anda["pct_movimiento"] > 80
    assert s["por_hora"][10]["choferes"] == 2 and s["por_hora"][13]["choferes"] == 1
    cov = {c["nombre"]: c["pct"] for c in s["cobertura"]["colonias"]}
    assert cov["Colonia Cerca"] == round(100 * 240 / 900)   # 4 h de 15 con taxi a ≤ 2 km
    assert cov["Colonia Lejos"] == 0
    assert s["espera"] and s["espera"][0]["lugar"] == "Central de Autobuses"

    text = lh.report_text(s)
    assert "Chofer 1 (U-11)" in text and "Colonia Lejos" in text
    png = lh.draw_map(s, points)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    db.close()


def test_reporte_guarda_y_borra(monkeypatch):
    monkeypatch.setattr(settings, "CITY_LAT", CENTRAL[0])
    monkeypatch.setattr(settings, "CITY_LNG", CENTRAL[1])
    db = TestingSessionLocal()
    _setup_places(db)
    a, b = _driver(db, 1), _driver(db, 2)
    _fill_day(db, a, b)
    # una foto de "hoy" no se debe borrar
    _, end = lh.day_bounds(DAY)
    db.add(DriverPosition(driver_id=a.id, lat=CENTRAL[0], lng=CENTRAL[1], recorded_at=end + timedelta(hours=1)))
    db.commit()

    seis = end + timedelta(hours=6, minutes=5)       # 06:05 de México del día siguiente
    assert lh.pending_days(db, now=seis) == [DAY]
    assert lh.pending_days(db, now=end + timedelta(hours=5)) == []    # antes de las 6: nada

    rep = lh.make_report(db, DAY)
    assert rep.positions == 300 and rep.map_png
    assert db.query(DriverPosition).count() == 1
    assert db.query(LocationDailyReport).count() == 1
    # ya hecho: no se repite; el día siguiente sale aunque nadie se conecte
    assert lh.pending_days(db, now=seis) == []
    assert lh.pending_days(db, now=seis + timedelta(days=1)) == [DAY + timedelta(days=1)]
    db.close()


def test_dia_sin_nadie():
    db = TestingSessionLocal()
    _driver(db, 1, live=False)
    s, _ = lh.build_summary(db, DAY)
    assert s["conectados"] == 0
    assert "Nadie compartió" in lh.report_text(s)
    db.close()
