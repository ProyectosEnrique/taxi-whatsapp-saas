"""Reporte diario de precios (2026-12-14): cuántos viajes salieron de la lista, de las parejas y de la fórmula, y
cuáles revisar."""
from datetime import date, datetime, timezone

from src.models import BaseManager, FareConfig, FareDailyReport, LocalPOI, PairFare, Trip, TripStatus
from src.services import fare_report as fr

CENTRAL = (20.5137187, -100.8068808)
VILLAS = (20.5600, -100.8300)
CENTRO = (20.5210, -100.8150)
LEJOS = (20.40, -100.60)                 # un punto que no es lugar de la lista
DAY = date(2026, 12, 13)
NOON = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)    # 12:00 pm México


def _setup(db):
    db.add(FareConfig(id=1, base_fare=30, per_km_rate=9.5, minimum_fare=70, surge_enabled=False,
                      night_surcharge=10, night_start_hour=22, night_end_hour=6))
    db.add_all([
        LocalPOI(name="Central de Autobuses de Celaya", lat=CENTRAL[0], lng=CENTRAL[1], kind="central"),
        LocalPOI(name="Villas del Bajío", lat=VILLAS[0], lng=VILLAS[1], kind="colonia",
                 central_price_day=140, central_price_night=150),
        LocalPOI(name="Centro", lat=CENTRO[0], lng=CENTRO[1], kind="colonia",
                 central_price_day=70, central_price_night=70),
    ])
    db.commit()
    v, c = (db.query(LocalPOI).filter(LocalPOI.name == n).one() for n in ("Villas del Bajío", "Centro"))
    db.add(PairFare(origin_poi_id=c.id, dest_poi_id=v.id, price_day=300, source="t"))
    db.commit()


def _trip(db, n, o, d, fare, km, status=TripStatus.COMPLETED, when=NOON):
    db.add(Trip(trip_id=f"T{n}", customer_phone="+524610000099", origin_address=f"Origen {n}, Celaya",
                destination_address=f"Destino {n}, Celaya", origin_lat=o[0], origin_lng=o[1],
                destination_lat=d[0], destination_lng=d[1], fare=fare, distance_km=km, status=status,
                created_at=when))
    db.commit()


def test_cuenta_por_metodo_y_marca_lo_raro(db_session):
    _setup(db_session)
    _trip(db_session, 1, CENTRAL, VILLAS, 140, 9.4)                 # lista
    _trip(db_session, 2, CENTRO, VILLAS, 300, 5.0)                  # parejas, pero 300 vs fórmula 80 → revisar
    _trip(db_session, 3, CENTRO, LEJOS, 95, 7.0)                    # fórmula: destino fuera de la lista
    _trip(db_session, 4, LEJOS, (20.30, -100.50), 400, 40.0, TripStatus.CANCELLED)   # fórmula y muy largo
    _trip(db_session, 5, CENTRAL, VILLAS, 140, 9.4, when=datetime(2026, 12, 14, 7, tzinfo=timezone.utc))  # otro día

    s = fr.build(db_session, DAY)
    assert s["viajes"] == 4
    assert s["por_metodo"] == {"lista": 1, "parejas": 1, "formula": 2}
    assert [r["de"] for r in s["formula"]] == ["Centro", "Origen 4"]
    assert s["formula"][0]["sin_lugar"] == ["destino"]
    assert {r["de"] for r in s["raros"]} == {"Centro", "Origen 4"}
    raro = next(r for r in s["raros"] if r["metodo"] == "parejas")
    assert raro["precio"] == 300 and raro["formula"] == 80

    text = fr.report_text(s)
    assert "4 viajes: 1 con la lista de la Central · 1 con precios entre lugares · 2 con fórmula" in text
    assert "no está en la lista: destino" in text
    assert "con la fórmula serían $80" in text
    assert "(cancelado)" in text and "¿lugar mal ubicado?" in text
    assert "+52" not in text                                        # nunca teléfonos


def test_todo_de_la_lista(db_session):
    _setup(db_session)
    _trip(db_session, 1, CENTRAL, VILLAS, 140, 9.4)
    text = fr.report_text(fr.build(db_session, DAY))
    assert "✅ Todos los precios salieron de las listas de la base." in text


def test_una_vez_al_dia_y_despues_de_la_hora(db_session):
    antes = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)      # 5 am México
    despues = datetime(2026, 12, 14, 13, 0, tzinfo=timezone.utc)    # 7 am México
    assert fr.pending_day(db_session, antes) is None
    assert fr.pending_day(db_session, despues) == DAY
    fr.mark_done(db_session, DAY, {"viajes": 0})
    assert fr.pending_day(db_session, despues) is None
    assert db_session.query(FareDailyReport).count() == 1


def test_destinatarios_operador_y_encargados_con_telegram(db_session, monkeypatch):
    monkeypatch.setattr(fr.settings, "TELEGRAM_ALERT_CHAT_ID", "111")
    db_session.add_all([
        BaseManager(name="Felipe", phone="+524610000001", priority=1, telegram_chat_id="222"),
        BaseManager(name="Sin Telegram", phone="+524610000002", priority=1),
        BaseManager(name="Respaldo", phone="+524610000003", priority=2, telegram_chat_id="333"),
    ])
    db_session.commit()
    assert fr.recipients(db_session) == ["111", "222"]
