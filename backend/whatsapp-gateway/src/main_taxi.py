"""
Taxi WhatsApp Gateway — Meta Cloud API + Twilio fallback
Receives webhooks from Meta WhatsApp Cloud API, calls TaxiFSM, responds via Meta Graph API.
"""
import os
import re
import time
import logging
import xml.etree.ElementTree as ET
from fastapi import FastAPI, Form, Header, Request, Query
from fastapi.responses import Response, PlainTextResponse
import httpx

from .stt_client import get_stt_client

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# El monitor del VPS (vps-deploy/scripts/06-monitor-containers.sh) toca el webhook cada 2 min con este
# número y sin firma: el 403 prueba que el gateway vive. No se anota (ensuciaba ~720 líneas/día).
MONITOR_FROM = "whatsapp:+10000000000"


class _QuietWebhook403(logging.Filter):
    """Quita del access log los 403 del webhook; los rechazos reales igual quedan en el WARNING."""
    def filter(self, record):
        a = record.args
        return not (isinstance(a, tuple) and len(a) >= 5 and a[2] == "/webhook/twilio" and a[4] == 403)


logging.getLogger("uvicorn.access").addFilter(_QuietWebhook403())

app = FastAPI(title="Taxi WhatsApp Gateway")

# Dedup cache: {message_id: timestamp} — prevents double-processing Meta retries
_seen: dict[str, float] = {}
_DEDUP_TTL = 300  # seconds


def _is_duplicate(msg_id: str) -> bool:
    now = time.time()
    # Purge old entries
    expired = [k for k, t in _seen.items() if now - t > _DEDUP_TTL]
    for k in expired:
        del _seen[k]
    if msg_id in _seen:
        return True
    _seen[msg_id] = now
    return False


# Rate limit por teléfono: {phone: [timestamps]} — cada mensaje procesado
# dispara una llamada real al LLM y potencialmente un envío real de WhatsApp,
# ambos con costo. Ventana fija simple, suficiente para una sola instancia
# de proceso (taxi-whatsapp corre un solo worker uvicorn, sin fragmentación
# entre procesos).
_msg_times: dict[str, list[float]] = {}
_RATE_LIMIT_WINDOW = 60      # segundos
_RATE_LIMIT_MAX_MSGS = 20    # mensajes por teléfono por ventana


def _is_rate_limited(phone: str) -> bool:
    now = time.time()
    times = [t for t in _msg_times.get(phone, []) if now - t < _RATE_LIMIT_WINDOW]
    if len(times) >= _RATE_LIMIT_MAX_MSGS:
        _msg_times[phone] = times
        return True
    times.append(now)
    _msg_times[phone] = times
    return False

SALES_AGENT_URL      = os.getenv("SALES_AGENT_URL", "http://taxi-agent:5000")
META_VERIFY_TOKEN    = os.getenv("META_VERIFY_TOKEN", "taxi2026")
META_ACCESS_TOKEN    = os.getenv("META_ACCESS_TOKEN", "")
META_PHONE_ID        = os.getenv("META_PHONE_NUMBER_ID", "988164724391332")
# Set META_WEBHOOK_ENABLED=true only when the Meta Business account is validated.
# Default is false (Twilio-only mode) to avoid double-processing the same message.
META_WEBHOOK_ENABLED = os.getenv("META_WEBHOOK_ENABLED", "false").lower() == "true"
# Línea principal de WhatsApp: subcuenta Twilio propia de TaxiCerca
# (TWILIO_WA_*). Si no está configurada, se usa la cuenta principal como antes.
TWILIO_ACCOUNT_SID   = os.getenv("TWILIO_WA_ACCOUNT_SID") or os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN    = os.getenv("TWILIO_WA_AUTH_TOKEN") or os.getenv("TWILIO_AUTH_TOKEN", "")
TWILIO_WA_NUMBER     = os.getenv("TWILIO_WHATSAPP_NUMBER", "whatsapp:+16204077336")

# Línea anterior (+1 978 541 3145, cuenta principal de Twilio). Mientras dure
# el cambio de número, a quien escriba ahí solo se le contesta con el número
# nuevo: no se procesan viajes, porque los avisos del viaje saldrían del
# número nuevo y fuera de la ventana de 24 h no llegarían.
LEGACY_ACCOUNT_SID   = os.getenv("TWILIO_ACCOUNT_SID", "")
LEGACY_AUTH_TOKEN    = os.getenv("TWILIO_AUTH_TOKEN", "")
HAS_LEGACY_LINE      = bool(LEGACY_ACCOUNT_SID) and LEGACY_ACCOUNT_SID != TWILIO_ACCOUNT_SID
_NEW_WA_DIGITS       = TWILIO_WA_NUMBER.replace("whatsapp:", "").lstrip("+")
LEGACY_REPLY = (
    "🚕 *TaxiCerca cambió de número.*\n"
    "Pide tu taxi aquí 👉 "
    f"https://wa.me/{_NEW_WA_DIGITS}?text=Hola%2C%20quiero%20pedir%20un%20taxi\n"
    "Guárdanos en tus contactos como *TaxiCerca*."
)
WHATSAPP_SECRET      = os.getenv("WHATSAPP_SECRET", "")
PUBLIC_URL           = os.getenv("PUBLIC_URL", "https://taxi.nexoai.lat")
TAXI_API_URL         = os.getenv("TAXI_API_URL", "http://taxi-api:5011")

# ─── SOS: "sos", "auxilio", "socorro", "emergencia", "pánico" como mensaje
# completo (no dentro de una frase: "es urgente, necesito taxi" no es alerta).
# No pasa por la IA ni por el límite de mensajes: taxi-api avisa al encargado
# de la base del taxi y al operador (services/sos.py) y devuelve la respuesta.
_SOS_RE = re.compile(r"^\W*(sos|auxilio|socorro|emergencia|p[aá]nico|ayuda urgente)\W*$", re.IGNORECASE)
_SOS_FALLBACK = ("🚨 Si estás en peligro, llama al *911* ahora. "
                 "No pudimos enviar tu alerta al encargado; inténtalo de nuevo escribiendo *SOS*.")


# ─── Tarjeta de contacto "TaxiCerca" en el primer mensaje de cada cliente ──
# Así guardarnos es tocar "Guardar" (con el nombre ya puesto) en cualquier
# celular. taxi-api recuerda a quién ya se le mandó (Redis), no este proceso.
CONTACT_CARD_URL = os.getenv("CONTACT_CARD_URL", f"{PUBLIC_URL}/taxicerca.vcf")


async def _send_contact_card_once(phone: str) -> None:
    if not CONTACT_CARD_URL:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(f"{TAXI_API_URL}/api/v1/contact-card/claim",
                                     json={"phone": phone},
                                     headers={"X-Taxi-Internal-Key": WHATSAPP_SECRET})
            resp.raise_for_status()
            if not resp.json().get("send"):
                return
    except Exception as e:
        logger.warning(f"[TaxiGW] tarjeta de contacto: no se pudo consultar ({e})")
        return
    # WhatsApp no muestra el texto que acompaña a una tarjeta de contacto:
    # la instrucción va en un mensaje propio, antes de la tarjeta.
    _send_twilio(phone, "📇 Aquí va nuestra tarjeta: tócala y elige *Añadir a contactos* "
                        "(o *Guardar*) para tenernos como *TaxiCerca*.")
    _send_twilio(phone, "", CONTACT_CARD_URL)


async def _handle_sos(phone: str, name: str) -> str:
    try:
        # < 15 s: la respuesta va en el TwiML y Twilio espera como máximo 15 s
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{TAXI_API_URL}/api/v1/sos/whatsapp",
                                     json={"phone": phone, "name": name},
                                     headers={"X-Taxi-Internal-Key": WHATSAPP_SECRET})
            resp.raise_for_status()
            return resp.json().get("reply") or _SOS_FALLBACK
    except Exception as e:
        logger.error(f"[TaxiGW] SOS de {phone} no se pudo enviar: {e}")
        return _SOS_FALLBACK


# ─── QR de la tarjetita del taxi (2026-11-13, taxi-api routers/taxi_qr.py) ──
# /t/23 abre este chat con "Hola TaxiCerca 🚕 voy en el taxi 23". No es un
# pedido: no pasa por la IA; taxi-api contesta "guarda este chat" + el regalo
# de FarmaCerca de ese taxi. Solo mensajes cortos, para no confundirlo con
# "voy en el taxi 23 y se me olvidó mi bolsa".
# "voy en un taxi" = tarjetita igual para todos (2026-11-13); "voy en el taxi 23" = QR viejos con número
_TAXI_SCAN_RE = re.compile(r"^\W*(?:hola\W+)?(?:taxicerca\W+)?voy en (?:el|un) taxi(?:\s*#?\s*([A-Za-z0-9]{1,10}))?\W*$",
                           re.IGNORECASE)
_TAXI_SCAN_FALLBACK = ("🚕 ¡Hola! Esto es *TaxiCerca*, *la app de taxis que funciona en tu WhatsApp*.\n\n"
                       "📲 *Guarda este chat:* la próxima vez pide tu taxi aquí. Solo escríbenos a dónde vas "
                       "o mándanos tu ubicación 📍.")


async def _handle_taxi_scan(phone: str, taxi: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(f"{TAXI_API_URL}/api/v1/whatsapp/taxi-scan",
                                     json={"phone": phone, "taxi": taxi},
                                     headers={"X-Taxi-Internal-Key": WHATSAPP_SECRET})
            resp.raise_for_status()
            return resp.json().get("reply") or _TAXI_SCAN_FALLBACK
    except Exception as e:
        logger.warning(f"[TaxiGW] QR del taxi {taxi}: no se pudo consultar ({e})")
        return _TAXI_SCAN_FALLBACK


# ─── Verificación de firma del webhook de Twilio ───────────────────────────────
# Sin esto, cualquiera que conozca la URL del webhook puede mandar mensajes
# falsos suplantando cualquier número de teléfono — cada mensaje falso dispara
# una llamada real al LLM y potencialmente una respuesta real de WhatsApp,
# ambas con costo. Twilio firma cada request con HMAC-SHA1 usando el Auth
# Token; recalculamos la firma y la comparamos.
def _verify_twilio_signature(url: str, form_dict: dict, signature: str | None,
                             auth_token: str = TWILIO_AUTH_TOKEN) -> bool:
    if not auth_token:
        # Sin Auth Token configurado no hay forma de verificar — no bloquear
        # el servicio por una variable de entorno faltante, pero avisar fuerte.
        logger.warning("[TaxiGW] TWILIO_AUTH_TOKEN no configurado — firma del webhook SIN verificar")
        return True
    if not signature:
        return False
    from twilio.request_validator import RequestValidator
    validator = RequestValidator(auth_token)
    return validator.validate(url, form_dict, signature)


# ─── FSM caller ───────────────────────────────────────────────────────────────

async def _call_fsm(phone: str, message: str, customer_name: str) -> list[str]:
    url = f"{SALES_AGENT_URL}/api/v1/sales/message"
    payload = {
        "session_id": phone,
        "message": message,
        "channel": "whatsapp",
        "context": {"tenant_id": "taxi", "phone": phone, "customer_name": customer_name},
    }
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            text = data.get("response") or data.get("text") or ""
            messages = data.get("messages", [])
            if messages:
                return [m if isinstance(m, str) else m.get("text", "") for m in messages]
            return [text] if text else []
    except Exception as e:
        logger.error(f"[TaxiGW] FSM error for {phone}: {e}")
        return ["Servicio temporalmente no disponible. Por favor intenta de nuevo."]


# ─── Send via Twilio (primary for Twilio-managed WhatsApp numbers) ────────────

_DOUBLE_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.S)


def _wa_format(text: str) -> str:
    """WhatsApp marca negritas con *un* asterisco: '**Zona Centro**' se veía con asteriscos."""
    return _DOUBLE_BOLD_RE.sub(r"*\1*", text or "")


def _send_twilio(to: str, body: str, media_url: str | None = None) -> None:
    """Send WhatsApp message via Twilio API."""
    body = _wa_format(body)
    if not TWILIO_ACCOUNT_SID or not TWILIO_AUTH_TOKEN:
        logger.error("[TaxiGW] Twilio credentials not set")
        return
    try:
        from twilio.rest import Client
        client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
        raw = to.replace("whatsapp:", "").lstrip("+")
        wa_to = f"whatsapp:+{raw}"
        extra = {"media_url": [media_url]} if media_url else {}
        client.messages.create(body=body, from_=TWILIO_WA_NUMBER, to=wa_to, **extra)
        logger.info(f"[TaxiGW] Twilio sent to {to}: {(body or media_url)[:60]}...")
    except Exception as e:
        logger.error(f"[TaxiGW] Twilio send error: {e}")


# ─── Send via Meta (fallback) ─────────────────────────────────────────────────

async def _send_meta(to: str, body: str) -> None:
    if not META_ACCESS_TOKEN:
        logger.error("[TaxiGW] META_ACCESS_TOKEN not set")
        return
    url = f"https://graph.facebook.com/v18.0/{META_PHONE_ID}/messages"
    headers = {"Authorization": f"Bearer {META_ACCESS_TOKEN}", "Content-Type": "application/json"}
    payload = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": body}}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code == 200:
                logger.info(f"[TaxiGW] Meta sent to {to}: {body[:60]}...")
            else:
                logger.error(f"[TaxiGW] Meta API error {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"[TaxiGW] Meta send error: {e}")


# ─── Twilio TwiML send (fallback) ─────────────────────────────────────────────

def _twiml(*messages: str) -> Response:
    root = ET.Element("Response")
    for msg in messages:
        if msg:
            ET.SubElement(root, "Message").text = _wa_format(msg)
    xml_str = ET.tostring(root, encoding="unicode")
    return Response(
        content=f'<?xml version="1.0" encoding="UTF-8"?>{xml_str}',
        media_type="application/xml",
    )


# ─── Meta media downloader (for audio messages) ──────────────────────────────

async def _download_meta_media(media_id: str) -> bytes | None:
    """Resolve Meta media_id → URL → download bytes."""
    if not META_ACCESS_TOKEN:
        return None
    headers = {"Authorization": f"Bearer {META_ACCESS_TOKEN}"}
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(
                f"https://graph.facebook.com/v18.0/{media_id}",
                headers=headers,
            )
            if resp.status_code != 200:
                logger.error(f"[TaxiGW] Meta media metadata {resp.status_code}: {resp.text[:100]}")
                return None
            media_url = resp.json().get("url")
            if not media_url:
                return None
            resp = await client.get(media_url, headers=headers)
            if resp.status_code != 200:
                logger.error(f"[TaxiGW] Meta media download {resp.status_code}")
                return None
            return resp.content
    except Exception as e:
        logger.error(f"[TaxiGW] _download_meta_media error: {e}")
        return None


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok", "service": "taxi-whatsapp-gateway"}


# ─── Proactive customer notification (called by taxi-api driver actions) ──────

@app.post("/notify/customer")
async def notify_customer(
    request: Request,
    x_taxi_internal_key: str = Header(...),
):
    if WHATSAPP_SECRET and x_taxi_internal_key != WHATSAPP_SECRET:
        return Response(status_code=403)
    data = await request.json()
    phone   = (data.get("phone") or "").strip()
    message = (data.get("message") or "").strip()
    if not phone or not message:
        return {"status": "ignored"}
    logger.info(f"[TaxiGW] Proactive → {phone}: {message[:60]}...")
    _send_twilio(phone, message)
    return {"status": "sent"}


# ── Meta webhook verification (GET) ───────────────────────────────────────────

@app.get("/webhook/meta")
async def meta_verify(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    if hub_mode == "subscribe" and hub_verify_token == META_VERIFY_TOKEN:
        logger.info("[TaxiGW] Meta webhook verified")
        return PlainTextResponse(hub_challenge)
    logger.warning(f"[TaxiGW] Meta verification failed: mode={hub_mode} token={hub_verify_token}")
    return Response(status_code=403)


# ── Meta incoming messages (POST) ─────────────────────────────────────────────

@app.post("/webhook/meta")
async def meta_webhook(request: Request):
    data = await request.json()
    logger.info(f"[TaxiGW] Meta webhook received")

    # Twilio-only mode: acknowledge without processing to avoid duplicate messages.
    # Enable with META_WEBHOOK_ENABLED=true once Meta Business is validated.
    if not META_WEBHOOK_ENABLED:
        return {"status": "ok"}

    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            # Only handle messages for this gateway's phone number
            metadata = value.get("metadata", {})
            incoming_phone_id = metadata.get("phone_number_id", "")
            if incoming_phone_id and incoming_phone_id != META_PHONE_ID:
                logger.info(f"[TaxiGW] Ignoring message for other number ({incoming_phone_id})")
                continue
            messages = value.get("messages", [])
            contacts = value.get("contacts", [])

            for msg in messages:
                msg_type = msg.get("type")
                if msg_type not in ("text", "location", "audio"):
                    continue
                msg_id = msg.get("id", "")
                if msg_id and _is_duplicate(msg_id):
                    logger.info(f"[TaxiGW] Duplicate msg {msg_id} — skipping")
                    continue
                phone = msg["from"]
                name  = contacts[0]["profile"]["name"] if contacts else "Cliente"

                if msg_type == "location":
                    loc = msg.get("location", {})
                    lat = loc.get("latitude", "")
                    lon = loc.get("longitude", "")
                    label = loc.get("name") or loc.get("address") or "Ubicación compartida"
                    text = f"[GPS:{lat},{lon}:{label}]"

                elif msg_type == "audio":
                    stt = get_stt_client()
                    if not stt.is_available:
                        _send_twilio(phone, "Por el momento no puedo procesar notas de voz. Por favor escríbeme tu mensaje.")
                        continue
                    media_id = (msg.get("audio") or {}).get("id")
                    if not media_id:
                        continue
                    audio_bytes = await _download_meta_media(media_id)
                    if not audio_bytes:
                        # Token expired or unavailable — skip silently; Twilio webhook handles the same message
                        logger.warning(f"[TaxiGW] Meta audio download failed for {phone} — skipping (token expired?)")
                        continue
                    text = await stt.transcribe_bytes(audio_bytes)
                    if not text:
                        _send_twilio(phone, "No entendí tu nota de voz. Por favor escríbeme tu mensaje.")
                        continue
                    logger.info(f"[TaxiGW] Meta audio transcribed for {phone}: {text[:80]}")

                else:
                    text = msg.get("text", {}).get("body", "")

                logger.info(f"[TaxiGW] Meta {msg_type} from {phone} ({name}): {text[:80]}")
                responses = await _call_fsm(phone, text, name)
                for reply in responses:
                    if reply:
                        _send_twilio(phone, reply)

    return {"status": "ok"}


# ── Twilio incoming messages (POST) — kept as fallback ────────────────────────

@app.post("/webhook/twilio")
async def twilio_webhook(
    request: Request,
    x_twilio_signature: str = Header(None, alias="X-Twilio-Signature"),
    From: str = Form(...),
    Body: str = Form(""),
    ProfileName: str = Form(None),
    NumMedia: str = Form("0"),
    MediaContentType0: str = Form(None),
    MediaUrl0: str = Form(None),
    Latitude: str = Form(None),
    Longitude: str = Form(None),
):
    import asyncio as _aio

    form_dict = dict(await request.form())
    webhook_url = f"{PUBLIC_URL}{request.url.path}"
    if HAS_LEGACY_LINE and form_dict.get("AccountSid") == LEGACY_ACCOUNT_SID:
        if not _verify_twilio_signature(webhook_url, form_dict, x_twilio_signature, LEGACY_AUTH_TOKEN):
            logger.warning(f"[TaxiGW] Firma de Twilio inválida (línea anterior) — rechazado (From={From!r})")
            return Response(status_code=403)
        logger.info(f"[TaxiGW] Línea anterior: {From} → aviso de número nuevo")
        return _twiml(LEGACY_REPLY)  # TwiML responde desde el mismo número que recibió
    if not _verify_twilio_signature(webhook_url, form_dict, x_twilio_signature):
        if From != MONITOR_FROM:
            logger.warning(f"[TaxiGW] Firma de Twilio inválida — request rechazado (From={From!r})")
        return Response(status_code=403)

    phone         = From.replace("whatsapp:", "").strip()
    customer_name = ProfileName or "Cliente"

    if _SOS_RE.match(Body or "") and not (Latitude and Longitude):
        logger.warning(f"[TaxiGW] 🚨 SOS por WhatsApp de {phone}")
        return _twiml(await _handle_sos(phone, customer_name))

    if _is_rate_limited(phone):
        logger.warning(f"[TaxiGW] Rate limit alcanzado para {phone} — mensaje descartado")
        # TwiML vacío (200), no un código de error: así Twilio no reintenta
        # el mismo mensaje una y otra vez, empeorando el problema.
        return _twiml()

    # Determinar texto del mensaje antes de lanzar background task
    if Latitude and Longitude:
        label = Body.strip() or "Ubicación compartida"
        text = f"[GPS:{Latitude},{Longitude}:{label}]"
        logger.info(f"[TaxiGW] Twilio location from {phone}: {text}")
    elif int(NumMedia) > 0 and MediaContentType0 and "audio" in MediaContentType0:
        stt = get_stt_client()
        if not stt.is_available:
            _send_twilio(phone, "Por el momento no puedo procesar notas de voz. Por favor escríbeme tu mensaje.")
            return _twiml()
        transcript = await stt.transcribe_audio_url(
            MediaUrl0,
            auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN) if TWILIO_ACCOUNT_SID else None,
            content_type=MediaContentType0 or "audio/ogg",
        )
        if not transcript:
            _send_twilio(phone, "No entendí tu nota de voz. Por favor escríbeme tu mensaje.")
            return _twiml()
        logger.info(f"[TaxiGW] Twilio audio transcribed for {phone}: {transcript[:80]}")
        text = transcript
    else:
        text = Body.strip()
        if not text and int(NumMedia) > 0 and MediaContentType0 and "audio" not in MediaContentType0:
            _send_twilio(phone, "Solo proceso texto y notas de voz. Escríbeme lo que necesitas.")
            return _twiml()
        if not text:
            return _twiml()
        logger.info(f"[TaxiGW] Twilio msg from {phone} ({customer_name}): {text[:80]}")
        scan = _TAXI_SCAN_RE.match(text)
        if scan:
            # Respuesta y luego la tarjeta de contacto, en ese orden (por TwiML la tarjeta podía llegar antes)
            async def _scan_reply():
                _send_twilio(phone, await _handle_taxi_scan(phone, scan.group(1) or ""))
                await _send_contact_card_once(phone)

            _aio.create_task(_scan_reply())
            return _twiml()

    # Procesar en background — responder a Twilio inmediatamente para evitar timeout de 15s
    async def _process():
        responses = await _call_fsm(phone, text, customer_name)
        for reply in responses:
            if reply:
                _send_twilio(phone, reply)
        await _send_contact_card_once(phone)

    _aio.create_task(_process())
    return _twiml()  # 200 inmediato a Twilio
