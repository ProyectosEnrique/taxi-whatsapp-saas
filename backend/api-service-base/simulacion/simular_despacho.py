"""Simulación del despacho de viajes de TaxiCerca (sin choferes reales, sin internet).

Usa el código REAL del despacho (telegram_bot.notify_drivers_new_ride / _dispatch /
_expand_later y el botón "Aceptar" del webhook), con:
  - base de datos SQLite en memoria (no toca Postgres de producción),
  - Telegram y WhatsApp reemplazados por funciones que solo anotan en la bitácora,
  - la red bloqueada (si algo intentara conectarse, truena en vez de mandar),
  - reloj simulado: los 60 s entre círculos pasan al instante.

Uso (desde backend/api-service-base):
    python simulacion/simular_despacho.py [carpeta_salida]
Genera un mapa PNG + bitácora por escenario y un PDF con todo.
"""
import os
import sys
import json
import math
import socket
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
os.environ["DATABASE_URL"] = "postgresql://sim:sim@localhost/no_se_usa"  # nunca se conecta: todo va a SQLite en memoria
os.environ["REDIS_URL"] = ""
os.environ.setdefault("ENVIRONMENT", "test")

# ── 1) Red bloqueada: nada puede salir a Telegram, Twilio, etc. ──────────────
_real_connect = socket.socket.connect


def _no_network(self, addr):
    # Solo se permite el tubo interno que abre asyncio en Windows (socketpair a 127.0.0.1)
    if self is not None and isinstance(addr, tuple) and addr[0] == "127.0.0.1" and _LOOP_PAIR[0]:
        return _real_connect(self, addr)
    raise RuntimeError(f"SIMULACIÓN: conexión bloqueada a {addr}")


_LOOP_PAIR = [False]
_real_socketpair = socket.socketpair


def _socketpair(*a, **k):
    _LOOP_PAIR[0] = True
    try:
        return _real_socketpair(*a, **k)
    finally:
        _LOOP_PAIR[0] = False


socket.socketpair = _socketpair


socket.socket.connect = _no_network
socket.create_connection = lambda *a, **k: _no_network(None, a[0] if a else None)

from sqlalchemy import create_engine                       # noqa: E402
from sqlalchemy.orm import sessionmaker                    # noqa: E402
from sqlalchemy.pool import StaticPool                     # noqa: E402
from starlette.requests import Request                     # noqa: E402

from src.config import settings                            # noqa: E402
from src.database import Base                              # noqa: E402
from src.models import Driver, Trip, TripStatus            # noqa: E402
from src.routers import telegram_bot                       # noqa: E402
from src.services import ride_notifs, trip_chat            # noqa: E402
from src.auth import hash_password                         # noqa: E402

engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
telegram_bot.SessionLocal = Session
ride_notifs._redis_client = None
settings.TELEGRAM_WEBHOOK_SECRET = ""
settings.DISPATCH_RINGS_KM = "2,4"
settings.DISPATCH_RING_WAIT_S = 60
NEAREST_S = settings.DISPATCH_NEAREST_FIRST_S   # lo que diga config.py (0 = como antes)
RINGS = [2.0, 4.0]

# ── 2) Reloj simulado ────────────────────────────────────────────────────────
CLOCK = [0.0]
_real_sleep = asyncio.sleep


async def _fake_sleep(s, *a, **k):
    target = CLOCK[0] + float(s)
    while CLOCK[0] < target:
        await _real_sleep(0)


asyncio.sleep = _fake_sleep   # lo usan _expand_later y drop_taken_notices

# ── 3) Telegram / WhatsApp falsos: solo anotan en la bitácora ────────────────
LOG: list[tuple[float, str, str]] = []     # (segundo, tipo, texto)
CHAT2NAME: dict[str, str] = {}
_msg_ids = iter(range(1, 1_000_000))


def anota(tipo, texto):
    LOG.append((CLOCK[0], tipo, texto))


async def f_send_with_buttons(chat_id, text, buttons):
    data = " ".join(b.get("callback_data", "") for row in buttons for b in row)
    if "accept_" in data:
        km = ""
        if "Estás a" in text:
            km = text.split("Estás a", 1)[1].split("km", 1)[0].strip() + " km"
        anota("aviso", f"📲 Aviso de viaje a {CHAT2NAME.get(chat_id, chat_id)}" + (f" (a {km})" if km else " (sin ubicación reciente)"))
    return {"message_id": next(_msg_ids)}


async def f_send_message(chat_id, text, parse_mode="HTML"):
    return True


async def f_edit(chat_id, message_id, text, *a, **k):
    if "ya fue tomado" in text:
        anota("tomado", f"🚫 A {CHAT2NAME.get(chat_id, chat_id)} se le marca \"ya fue tomado\"")
    return True


async def f_noop(*a, **k):
    return True


telegram_bot.send_with_buttons = f_send_with_buttons
telegram_bot.send_message = f_send_message
telegram_bot.edit_message_text = f_edit
telegram_bot.answer_callback = f_noop
telegram_bot.send_to_operator = f_noop
telegram_bot._notify_customer_wa = lambda *a, **k: anota("pasajero", "💬 WhatsApp al pasajero: \"Conductor asignado\"")
trip_chat.send_message = f_send_message
trip_chat.delete_message = f_noop
trip_chat.remove_buttons = f_noop

# ── 4) Lugares de referencia (Celaya) ────────────────────────────────────────
# Central de Autobuses: ubicación estimada a partir de los km de la lista de tarifas.
CENTRAL = (20.5116, -100.8044)
LUGARES = {
    "Central": CENTRAL,
    "Alameda": (20.5292, -100.8081),
    "Las Insurgentes": (20.5216, -100.7958),
    "Tierras Negras": (20.5279, -100.8247),
    "San José de Torres": (20.5029, -100.7898),
    "Rancho Seco": (20.4899, -100.8085),
    "Galerías": (20.5319, -100.7792),
    "Las Fuentes": (20.5231, -100.8303),
    "Zona de Oro": (20.5250, -100.8353),
    "Valle Hermoso": (20.5413, -100.8219),
    "Hospital General": (20.5254, -100.8462),
    "Ciudad Industrial": (20.5529, -100.8127),
    "Trojes": (20.5112, -100.7758),
    "Arboledas": (20.5017, -100.8391),
}


def cerca(lugar, dlat=0.0, dlng=0.0):
    la, ln = LUGARES[lugar]
    return la + dlat, ln + dlng


# ── 5) Escenarios ────────────────────────────────────────────────────────────
# taxi: (número, dónde, estado)  estado: "vivo" | "viejo" (ubicación de hace 30 min) | "descanso" | "sin_ubic"
ESCENARIOS = [
    dict(
        clave="1_normal",
        titulo="1. Día normal: le llega solo al más cercano y acepta",
        desc="Pasajero en la Alameda. 8 taxis repartidos por la ciudad; uno en descanso.",
        origen=("Alameda", LUGARES["Alameda"]),
        taxis=[("23", cerca("Alameda", 0.004, 0.003), "vivo"), ("41", cerca("Tierras Negras"), "vivo"),
               ("15", cerca("Las Insurgentes"), "vivo"), ("8", cerca("Central"), "vivo"),
               ("32", cerca("Galerías"), "vivo"), ("12", cerca("Zona de Oro"), "vivo"),
               ("50", cerca("Ciudad Industrial"), "vivo"), ("7", cerca("Alameda", -0.002, -0.002), "descanso")],
        aceptan=[(18, "23")],
    ),
    dict(
        clave="2_amplia",
        titulo="2. El más cercano no contesta: se amplía a 2 y luego a 4 km",
        desc="Mismo pedido. El más cercano y los de menos de 2 km no contestan; acepta uno a 2.9 km.",
        origen=("Alameda", LUGARES["Alameda"]),
        taxis=[("23", cerca("Alameda", 0.004, 0.003), "vivo"), ("41", cerca("Tierras Negras"), "vivo"),
               ("15", cerca("Las Insurgentes"), "vivo"), ("8", cerca("Central"), "vivo"),
               ("32", cerca("Galerías"), "vivo"), ("12", cerca("Zona de Oro"), "vivo"),
               ("50", cerca("Ciudad Industrial"), "vivo")],
        aceptan=[(95, "12")],
    ),
    dict(
        clave="3_nadie",
        titulo="3. Pedido en la orilla y nadie acepta",
        desc="Pasajero en Rancho Seco. Nadie a 4 km, así que al minuto se avisa a todos; nadie contesta.",
        origen=("Rancho Seco", LUGARES["Rancho Seco"]),
        taxis=[("23", cerca("Alameda"), "vivo"), ("8", cerca("Central"), "vivo"),
               ("19", cerca("San José de Torres"), "vivo"), ("32", cerca("Galerías"), "vivo"),
               ("50", cerca("Ciudad Industrial"), "vivo"), ("27", None, "sin_ubic")],
        aceptan=[],
    ),
    dict(
        clave="4_central",
        titulo="4. Pedido desde la Central con 5 taxis formados",
        desc="Le llega primero al formado más cercano por metros; si no acepta en 20 s, a los demás formados.",
        origen=("Central", LUGARES["Central"]),
        taxis=[("1", cerca("Central", 0.0002, 0.0001), "vivo"), ("2", cerca("Central", 0.0003, -0.0002), "vivo"),
               ("3", cerca("Central", -0.0002, 0.0002), "vivo"), ("4", cerca("Central", 0.0001, -0.0003), "vivo"),
               ("5", cerca("Central", -0.0003, -0.0001), "vivo"), ("23", cerca("Tierras Negras"), "vivo"),
               ("32", cerca("Galerías"), "vivo")],
        aceptan=[(26, "4"), (28, "2")],
    ),
    dict(
        clave="5_sin_ubic",
        titulo="5. Nadie comparte ubicación: aviso a todos de una vez",
        desc="Los choferes están en línea pero su ubicación es de hace 30 min (o no la mandan).",
        origen=("Alameda", LUGARES["Alameda"]),
        taxis=[("23", cerca("Alameda", 0.004, 0.003), "viejo"), ("41", cerca("Tierras Negras"), "viejo"),
               ("8", cerca("Central"), "viejo"), ("27", None, "sin_ubic"), ("7", None, "descanso")],
        aceptan=[(30, "8")],
    ),
]


def km(a, b):
    return telegram_bot._haversine_km(a[0], a[1], b[0], b[1])


async def aceptar(trip_id, chat):
    """Toca 'Aceptar' con el handler real del webhook de Telegram."""
    body = json.dumps({"update_id": 1, "callback_query": {
        "id": "cq", "from": {"id": chat}, "data": f"accept_{trip_id}",
        "message": {"message_id": 1, "chat": {"id": chat}}}}).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    req = Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive)
    db = Session()
    try:
        trip = db.query(Trip).filter(Trip.trip_id == trip_id).first()
        antes = trip.driver_phone
        pos = len(LOG)
        await telegram_bot.telegram_webhook(req, db=db, _=None)
        db.refresh(trip)
        nombre = CHAT2NAME[chat]
        if trip.driver_phone and trip.driver_phone != antes and trip.driver_name == nombre:
            LOG.insert(pos, (CLOCK[0], "acepta", f"✅ {nombre} toca \"Aceptar\" y se queda con el viaje"))
        else:
            anota("tarde", f"⏱️ {nombre} toca \"Aceptar\" tarde: \"ya fue tomado por otro conductor\"")
    finally:
        db.close()


async def correr(esc):
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    ride_notifs._memory_store.clear()
    LOG.clear()
    CHAT2NAME.clear()
    CLOCK[0] = 0.0
    db = Session()
    now = datetime.now(timezone.utc)
    taxis = []
    for k, (num, pos, estado) in enumerate(esc["taxis"]):
        nombre = f"Taxi {num}"
        chat = f"chat{num}"
        CHAT2NAME[chat] = nombre
        lat, lng = pos if pos else (None, None)
        d = Driver(phone=f"+5246100{k:05d}", name=nombre, password_hash=hash_password("x"),
                   is_online=estado != "descanso", is_active=True, telegram_chat_id=chat,
                   current_lat=lat, current_lng=lng,
                   location_updated_at=(now - timedelta(minutes=30 if estado == "viejo" else 1)) if pos else None,
                   location_live_until=(now + timedelta(hours=6)) if estado == "vivo" else None)
        db.add(d)
        taxis.append(dict(num=num, pos=pos, estado=estado, chat=chat,
                          km=km(pos, esc["origen"][1]) if pos else None))
    db.commit()
    o = esc["origen"][1]
    trip = Trip(customer_phone="+524610009999", customer_name="Pasajero de prueba",
                origin_address=esc["origen"][0], destination_address="Centro",
                origin_lat=o[0], origin_lng=o[1], fare=70, distance_km=3, status=TripStatus.REQUESTED)
    db.add(trip)
    db.commit()
    db.refresh(trip)
    anota("pedido", f"🧍 El pasajero pide un taxi en {esc['origen'][0]}")
    await telegram_bot.notify_drivers_new_ride(trip, db)
    db.close()
    pendientes = sorted(esc["aceptan"])
    for _ in range(0, 241):              # 4 minutos simulados, de segundo en segundo
        while pendientes and pendientes[0][0] <= CLOCK[0]:
            _, num = pendientes.pop(0)
            await aceptar(trip.trip_id, f"chat{num}")
        for _ in range(20):
            await _real_sleep(0)
        CLOCK[0] += 1
    for t in taxis:
        t["avisado"] = next((s for s, tipo, txt in LOG if tipo == "aviso" and f"Taxi {t['num']} " in txt + " "), None)
    db = Session()
    tr = db.query(Trip).filter(Trip.trip_id == trip.trip_id).first()
    ganador = tr.driver_name
    db.close()
    if not ganador:
        anota("fin", "⌛ A los 4 min nadie lo tomó. En el servidor real se vuelve a avisar a todos a los 3 y 8 min, y a los 12 min le llega alerta al operador")
    return taxis, ganador, list(LOG)


# ── 6) Mapa con Pillow ───────────────────────────────────────────────────────
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

FONT = lambda n, b=False: ImageFont.truetype(r"C:\Windows\Fonts\segoeuib.ttf" if b else r"C:\Windows\Fonts\segoeui.ttf", n)
EMOJI = None
try:
    EMOJI = ImageFont.truetype(r"C:\Windows\Fonts\seguiemj.ttf", 22)
except OSError:
    pass


def mapa(esc, taxis, ganador, ruta):
    W, H = 900, 760
    o = esc["origen"][1]
    pts = [o] + [t["pos"] for t in taxis if t["pos"]] + list(LUGARES.values())
    la0, la1 = min(p[0] for p in pts) - 0.006, max(p[0] for p in pts) + 0.006
    ln0, ln1 = min(p[1] for p in pts) - 0.006, max(p[1] for p in pts) + 0.006
    kx = math.cos(math.radians(o[0]))
    sc = min((W - 60) / ((ln1 - ln0) * kx), (H - 140) / (la1 - la0))
    cx, cy = (ln0 + ln1) / 2, (la0 + la1) / 2
    P = lambda p: (W / 2 + (p[1] - cx) * kx * sc, 80 + (H - 140) / 2 - (p[0] - cy) * sc)
    im = Image.new("RGB", (W, H), (246, 244, 238))
    dr = ImageDraw.Draw(im, "RGBA")
    px_km = sc / 111.0
    # círculos de despacho
    for r, col in ((RINGS[1], (247, 196, 72)), (RINGS[0], (90, 170, 100))):
        x, y = P(o)
        rr = r * px_km
        dr.ellipse((x - rr, y - rr, x + rr, y + rr), fill=(*col, 38), outline=(*col, 200), width=3)
        dr.text((x + rr * 0.71 + 4, y - rr * 0.71 - 18), f"{r:g} km", font=FONT(16, True), fill=(*col, 255))
    # posición dibujada de cada taxi: los que quedan encimados se abren en abanico
    reales = [(t, P(t["pos"])) for t in taxis if t["pos"]]
    dib = {}
    grupos = []
    for t, q in reales:
        for g in grupos:
            if math.dist(g[0][1], q) < 30:
                g.append((t, q))
                break
        else:
            grupos.append([(t, q)])
    for g in grupos:
        if len(g) == 1:
            dib[g[0][0]["num"]] = g[0][1]
            continue
        cx0 = sum(q[0] for _, q in g) / len(g)
        cy0 = sum(q[1] for _, q in g) / len(g)
        for k, (t, q) in enumerate(g):
            a = -math.pi / 2 + 2 * math.pi * k / len(g)
            dib[t["num"]] = (cx0 + 58 * math.cos(a), cy0 + 58 * math.sin(a))
            dr.line((cx0, cy0, *dib[t["num"]]), fill=(120, 120, 120, 140), width=2)
    ocupado = list(dib.values()) + [P(o)]
    # lugares de referencia (sin nombre si un taxi o el pasajero lo tapa)
    for nom, p in LUGARES.items():
        x, y = P(p)
        dr.ellipse((x - 3, y - 3, x + 3, y + 3), fill=(150, 145, 135))
        if all(math.dist((x + 40, y), q) > 55 for q in ocupado):
            dr.text((x + 6, y - 9), nom, font=FONT(13), fill=(130, 125, 115))
    # pasajero
    x, y = P(o)
    dr.ellipse((x - 11, y - 11, x + 11, y + 11), fill=(37, 99, 235), outline="white", width=3)
    dr.text((x - 16, y), "Pasajero", font=FONT(15, True), fill=(37, 99, 235), anchor="rm")
    # taxis
    for t in taxis:
        if not t["pos"]:
            continue
        x, y = dib[t["num"]]
        if t["num"] == (ganador or "").replace("Taxi ", ""):
            col = (22, 163, 74)
        elif t["estado"] == "descanso":
            col = (160, 160, 160)
        elif t["avisado"] is None:
            col = (200, 200, 200)
        elif t["avisado"] == 0:
            col = (234, 88, 12)
        else:
            col = (202, 138, 4)
        dr.rounded_rectangle((x - 17, y - 12, x + 17, y + 12), 6, fill=col, outline="white", width=2)
        dr.text((x, y), t["num"], font=FONT(15, True), fill="white", anchor="mm")
        if t["avisado"] is not None:
            dr.text((x, y - 15), f"{int(t['avisado'])} s", font=FONT(12, True), fill=col, anchor="mb")
    # encabezado y leyenda
    dr.rectangle((0, 0, W, 66), fill=(30, 41, 59))
    dr.text((20, 10), esc["titulo"], font=FONT(22, True), fill="white")
    dr.text((20, 40), esc["desc"][:110], font=FONT(14), fill=(203, 213, 225))
    ley = [((22, 163, 74), "Se quedó el viaje"), ((234, 88, 12), "Aviso al instante"),
           ((202, 138, 4), "Aviso después"), ((200, 200, 200), "Sin aviso"), ((160, 160, 160), "En descanso")]
    x = 20
    for col, txt in ley:
        dr.rounded_rectangle((x, H - 40, x + 22, H - 22), 4, fill=col)
        dr.text((x + 28, H - 41), txt, font=FONT(14), fill=(60, 60, 60))
        x += 34 + dr.textlength(txt, font=FONT(14)) + 18
    dr.text((W - 20, H - 41), "Distancias en línea recta · sin calles", font=FONT(12), fill=(140, 140, 140), anchor="ra")
    im.save(ruta)


def bitacora_txt(esc, taxis, ganador, log):
    lineas = [esc["titulo"], esc["desc"], ""]
    lineas.append("Taxis:  " + " · ".join(
        f"{t['num']} ({'descanso' if t['estado'] == 'descanso' else 'sin ubicación' if not t['pos'] else 'ubicación vieja' if t['estado'] == 'viejo' else '%.1f km' % t['km']})"
        for t in sorted(taxis, key=lambda t: (t['km'] is None, t['km'] or 0))))
    lineas.append("")
    for s, tipo, txt in log:
        lineas.append(f"  seg {int(s):>3}  {txt}")
    lineas.append("")
    lineas.append(f"Resultado: {ganador + ' se quedó el viaje' if ganador else 'nadie lo tomó'}")
    return "\n".join(lineas)


def pdf(resultados, ruta):
    """Una portada con el resumen + una hoja carta por escenario (mapa arriba, bitácora abajo)."""
    W, H, M = 1275, 1650, 60
    COL = {"aviso": (234, 88, 12), "acepta": (22, 163, 74), "pasajero": (37, 99, 235),
           "tomado": (120, 120, 120), "tarde": (180, 83, 9), "pedido": (30, 41, 59), "fin": (185, 28, 28)}
    hojas = []
    pg = Image.new("RGB", (W, H), "white")
    dr = ImageDraw.Draw(pg)
    dr.rectangle((0, 0, W, 210), fill=(30, 41, 59))
    dr.text((M, 50), "TaxiCerca · Simulación del despacho de viajes", font=FONT(44, True), fill="white")
    dr.text((M, 120), f"Celaya · {datetime.now():%d/%m/%Y} · sin choferes reales, sin mensajes reales",
            font=FONT(26), fill=(203, 213, 225))
    y = 260
    texto = [
        ("Qué se probó", True),
        ("El código real que usa el servidor para repartir los viajes: el mismo aviso por Telegram, la", False),
        (f"ronda solo para el más cercano ({NEAREST_S} s), los círculos de 2 y 4 km y el botón \"Aceptar\".", False),
        ("", False),
        ("Cómo se hizo sin riesgo", True),
        ("• Base de datos de mentira en la memoria de la computadora (no se toca la del servidor).", False),
        ("• Telegram y WhatsApp reemplazados: solo se anota en la bitácora a quién le habría llegado.", False),
        ("• Internet bloqueado para el programa: si algo intentara mandar un mensaje, se detiene.", False),
        ("• Reloj simulado: el minuto de espera entre círculos pasa al instante.", False),
        ("", False),
        ("Cómo reparte hoy", True),
        (f"1. Primero le llega SOLO al taxi más cercano (hasta 4 km). Tiene {NEAREST_S} s para aceptar.", False),
        ("2. Si no acepta, avisa a todos los taxis a 2 km o menos del pasajero (con ubicación reciente).", False),
        ("3. Si nadie acepta en 60 s, avisa también a los que están a 4 km o menos; luego a todos.", False),
        ("4. El primero que toca \"Aceptar\" se lo queda; a los demás se les marca \"ya fue tomado\".", False),
        ("Los círculos sin taxis se brincan. Si nadie comparte su ubicación, se avisa a todos de una vez.", False),
        ("", False),
        ("Resultados", True),
    ]
    for t, b in texto:
        dr.text((M, y), t, font=FONT(30 if b else 23, b), fill=(30, 41, 59) if b else (60, 60, 60))
        y += 46 if b else 34
    for r in resultados:
        res = f"{r['ganador']} se quedó el viaje" if r["ganador"] else "nadie lo tomó (era lo esperado)"
        dr.ellipse((M, y + 8, M + 18, y + 26), fill=(22, 163, 74))
        dr.text((M + 30, y), r["esc"]["titulo"], font=FONT(23, True), fill=(22, 101, 52))
        dr.text((M + 34, y + 32), res, font=FONT(21), fill=(80, 80, 80))
        y += 72
    dr.text((M, H - 80), "Distancias en línea recta (como el servidor). Ubicaciones aproximadas de colonias de Celaya.",
            font=FONT(19), fill=(140, 140, 140))
    hojas.append(pg)
    for r in resultados:
        pg = Image.new("RGB", (W, H), "white")
        mp = Image.open(r["png"]).convert("RGB")
        mp = mp.resize((W - 2 * M, int(mp.height * (W - 2 * M) / mp.width)), Image.LANCZOS)
        pg.paste(mp, (M, M))
        dr = ImageDraw.Draw(pg)
        y = M + mp.height + 30
        dr.text((M, y), "Bitácora", font=FONT(30, True), fill=(30, 41, 59))
        y += 50
        for s_, tipo, txt in r["log"]:
            dr.text((M, y), f"seg {int(s_):>3}", font=FONT(20, True), fill=(140, 140, 140))
            col = COL.get(tipo, (60, 60, 60))
            dr.ellipse((M + 100, y + 8, M + 114, y + 22), fill=col)
            dr.text((M + 124, y), txt.split(" ", 1)[1], font=FONT(20), fill=col)
            y += 29
        hojas.append(pg)
    hojas[0].save(ruta, save_all=True, append_images=hojas[1:], resolution=150)


def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "salida"
    out.mkdir(parents=True, exist_ok=True)
    resultados = []
    for esc in ESCENARIOS:
        taxis, ganador, log = asyncio.run(correr(esc))
        png = out / f"{esc['clave']}.png"
        mapa(esc, taxis, ganador, png)
        txt = bitacora_txt(esc, taxis, ganador, log)
        (out / f"{esc['clave']}.txt").write_text(txt, encoding="utf-8")
        print(txt, "\n" + "─" * 70)
        resultados.append(dict(esc=esc, taxis=taxis, ganador=ganador, log=log, png=str(png)))
    json.dump([dict(clave=r["esc"]["clave"], titulo=r["esc"]["titulo"], desc=r["esc"]["desc"], ganador=r["ganador"],
                    log=r["log"], png=r["png"],
                    taxis=[{k: v for k, v in t.items() if k != "chat"} for t in r["taxis"]]) for r in resultados],
              open(out / "resultados.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    pdf(resultados, out / "TaxiCerca - Simulacion del despacho.pdf")
    print("OK", out)


if __name__ == "__main__":
    main()
