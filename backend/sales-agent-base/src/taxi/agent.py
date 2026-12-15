"""
TaxiAgent — Agente LLM para reserva de taxis via WhatsApp.
Usa LLM con function calling (cascada de proveedores en llm_cascade.py) en lugar de FSM.

Orquestador delgado: la cascada de proveedores vive en llm_cascade.py,
las herramientas en tools.py, la sesión en session.py, las llamadas a
taxi-api en taxi_client.py y el prompt en prompts.py.
"""
import json
import logging
import re
import time
from typing import Optional

from . import llm_cascade, prompts, session as sess, taxi_client, tools

logger = logging.getLogger(__name__)

_GPS_RE = re.compile(r'^\[GPS:([-\d.]+),([-\d.]+)(?::(.+))?\]$')
# "Cancelar" con un viaje activo no pasa por la IA (2026-11-16: la IA contestó "no se ha creado
# ningún viaje" y el taxi siguió en camino)
_CANCEL_RE = re.compile(
    r"^\s*(cancel[ae]r?|canc[eé]lalo|cancelo|cancela(r)? (el |mi )?(viaje|taxi)|"
    r"ya no (lo )?(quiero|necesito)( el taxi| el viaje)?)\W*$", re.I)
_FINISHED = {"completed", "cancelled"}
# Texto descompuesto del modelo: líneas de puros puntos, "Oops", signos sueltos, mensajes enormes
_DOTS_LINE_RE = re.compile(r"^[\s.…?¿!*_-]*$")


def _looks_broken(text: str) -> bool:
    if len(text) > 1200 or re.search(r"\boops\b", text, re.I):
        return True
    lines = [l for l in text.splitlines() if l.strip()]
    junk = sum(1 for l in lines if _DOTS_LINE_RE.match(l))
    return junk >= 3


# Candado del precio (2026-12-14): la IA copia la tarifa de estimar_tarifa() en el resumen, pero nada revisaba
# que el número fuera el mismo. En las líneas de precio (💰, "MXN", "tarifa", "precio", "cuesta", "cobra") todo
# "$N" de $30 o más que no coincida se cambia por la tarifa calculada. Montos chicos (regalos de $5–$20) no se tocan.
# Viaje foráneo (2026-12-15): mismo texto que taxi-api (fare_service.FORANEO_AVISO)
FORANEO_AVISO = "Viaje foráneo: casetas aparte; el chofer confirma el precio al aceptar."
FARE_GUARD_MAX_AGE_S = 30 * 60
_PRICE_LINE_RE = re.compile(r"💰|\bMXN\b|tarifa|precio|cuesta|cobr", re.I)
# Con coma de miles ("$1,455") o sin ella ("$1455"). Antes el primer patrón aceptaba "145" de "$1455" y el
# candado escribía "$14555" (solo pasaba con tarifas de 4 cifras: viajes foráneos).
_AMOUNT_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?")


def guard_fare(text: str, ctx: dict, now: float | None = None) -> tuple[str, bool]:
    """Devuelve (texto, ¿se corrigió?). Solo actúa con una cotización de los últimos 30 min."""
    fare, ts = ctx.get("last_fare"), ctx.get("last_fare_ts")
    if not fare or not ts or (now or time.time()) - ts > FARE_GUARD_MAX_AGE_S:
        return text, False
    good = round(float(fare))
    changed = False

    def _fix(m):
        nonlocal changed
        value = float(m.group(1).replace(",", ""))
        if value < 30 or round(value) == good:
            return m.group(0)
        changed = True
        return f"${good}"

    lines = [(_AMOUNT_RE.sub(_fix, l) if _PRICE_LINE_RE.search(l) else l) for l in text.split("\n")]
    return "\n".join(lines), changed


def _ride_confirmation_text(session: dict) -> str:
    """Confirmación del viaje creado. La arma el código, no la IA: el viaje es real
    e irreversible y el cliente debe recibir siempre un mensaje claro (un error o un
    texto descompuesto lo llevaría a pedir el taxi otra vez)."""
    ride = (session.get("context") or {}).get("active_ride") or {}
    lines = ["✅ *¡Viaje solicitado!*", ""]
    if ride.get("dest"):
        lines.append(f"🔴 Destino: *{ride['dest']}*")
    if ride.get("fare"):
        lines.append(f"💰 Tarifa aproximada: *${float(ride['fare']):.0f} MXN*")
    if ride.get("foraneo"):
        lines.append(f"🛣 {FORANEO_AVISO}")
    lines += ["", "🔍 Buscando conductor disponible...",
              "Te avisaremos cuando un conductor acepte tu viaje.", "",
              "_Escribe *cancelar* si cambias de opinión._"]
    return "\n".join(lines)


def _active_ride(ctx: dict) -> Optional[dict]:
    """Viaje que el bot recuerda, si sigue vivo en taxi-api (si ya terminó, lo olvida)."""
    ride = ctx.get("active_ride")
    if not ride:
        return None
    data = taxi_client.get_ride(ride["ride_id"]) or {}
    if not data.get("status") or data["status"] in _FINISHED:
        ctx.pop("active_ride", None)
        return None
    return ride


class AgentResult:
    def __init__(self, text: str):
        self.response_text = text
        self.intent = "llm"

    class _State:
        value = "llm"

    new_state = _State()


class TaxiAgent:
    def __init__(self):
        self._cascade = llm_cascade.LLMCascade()

    def process(self, phone: str, message: str) -> AgentResult:
        taxi_client.init_customer(phone)

        session = sess.load(phone)
        session.pop("_ride_sent", None)
        session.pop("_ride_data", None)
        history = session.get("history", [])
        ctx     = session.setdefault("context", {})

        # Convertir GPS a texto con dirección resuelta para el LLM
        # Hacemos reverse geocode aquí para que el LLM nunca vea coordenadas crudas
        # y no intente llamar buscar_lugar() con números de latitud/longitud.
        gps_match = _GPS_RE.match(message.strip())
        if gps_match:
            lat   = float(gps_match.group(1))
            lng   = float(gps_match.group(2))
            label = gps_match.group(3) or "Mi ubicación"
            rev = taxi_client.reverse_geocode(lat, lng)
            if rev and rev.get("name"):
                address_str = rev.get("short_address") or rev.get("name")
                if rev.get("ciudad") and rev["ciudad"] not in address_str:
                    address_str = f"{address_str}, {rev['ciudad']}"
                message = (
                    f"Mi ubicación actual es: {address_str} "
                    f"(coordenadas: {lat}, {lng})"
                )
                ctx["last_gps"] = {"lat": lat, "lng": lng, "address": address_str}
                logger.info(f"[TaxiAgent] GPS resuelto: {address_str} [{lat},{lng}]")
            else:
                message = f"Mi ubicación actual es: {label} (coordenadas: {lat}, {lng})"
                ctx["last_gps"] = {"lat": lat, "lng": lng, "address": label}

        history.append({"role": "user", "content": message})

        ride = _active_ride(ctx)
        if ride and _CANCEL_RE.match(message):
            result = json.loads(tools.run_tool("cancelar_viaje", {"ride_id": ride["ride_id"]}, phone, session))
            logger.info(f"[TaxiAgent] cancelar directo {ride['ride_id']} → {result} [{phone}]")
            reply = ("❌ Listo, cancelé tu viaje. Si necesitas otro taxi, aquí estoy 🚕" if result.get("success")
                     else "Tu viaje ya había terminado. ¿Necesitas otro taxi? 🚕")
            history.append({"role": "assistant", "content": reply})
            session["history"] = history
            sess.save(phone, session)
            return AgentResult(reply)

        system_prompt = prompts.SYSTEM_PROMPT
        if ride:
            system_prompt += (f"\n\nVIAJE ACTIVO DE ESTE CLIENTE: {ride['ride_id']} (destino: {ride.get('dest', '')}). "
                              f"Úsalo en cancelar_viaje y ver_estado_viaje.")

        if not self._cascade.has_primary_provider:
            err = "Servicio temporalmente no disponible. Por favor intenta de nuevo."
            history.append({"role": "assistant", "content": err})
            session["history"] = history
            sess.save(phone, session)
            return AgentResult(err)

        messages = [{"role": "system", "content": system_prompt}] + history
        skipped: set = set()   # proveedores que respondieron texto descompuesto

        # Bucle de tool calling (máximo 4 rondas)
        for round_num in range(4):
            try:
                resp, provider = self._cascade.create(
                    messages,
                    tools=tools.TOOLS,
                    skip=skipped,
                    max_tokens=600,
                    temperature=0.3,
                )
            except Exception as e:
                err_str = str(e)

                if session.get("_ride_sent"):
                    # crear_viaje ya se ejecutó con éxito en una ronda anterior — el viaje
                    # es real e irreversible. NUNCA responder con un error genérico aquí
                    # (llevaría al cliente a pensar que debe pedir el taxi de nuevo) ni
                    # reintentar/reset del historial (podría hacer que el LLM, sin memoria
                    # de que ya se creó el viaje, vuelva a llamar crear_viaje).
                    logger.warning(
                        f"[TaxiAgent] Proveedor falló tras crear_viaje (viaje ya confirmado) "
                        f"[{phone}]: {err_str[:120]}"
                    )
                    reply = _ride_confirmation_text(session)
                    history.append({"role": "assistant", "content": reply})
                    session["history"] = history
                    sess.save(phone, session)
                    return AgentResult(reply)

                # Groq occasionally generates malformed XML tool calls
                if "tool_use_failed" in err_str:
                    # Attempt to parse & execute the malformed tool call
                    recovered = llm_cascade.recover_tool_call(err_str, messages, phone, session)
                    if recovered:
                        messages = recovered
                        continue  # let the loop produce a final text response
                    # Can't recover — fall back to plain-text reply without tools
                    logger.warning(f"[TaxiAgent] tool_use_failed (no recovery), retrying text [{phone}]")
                    try:
                        resp, provider = self._cascade.create(messages, max_tokens=600, temperature=0.3)
                    except Exception as e2:
                        logger.error(f"[TaxiAgent] retry error [{phone}]: {e2}")
                        err = "Lo siento, hubo un error. Por favor intenta de nuevo."
                        history.append({"role": "assistant", "content": err})
                        session["history"] = history
                        sess.save(phone, session)
                        return AgentResult(err)
                elif "tool call validation failed" in err_str or "400" in err_str:
                    # Historial corrupto — limpiar y reintentar con solo el mensaje actual
                    logger.warning(f"[TaxiAgent] Historial corrupto, limpiando sesión [{phone}]")
                    history = []
                    messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": message}]
                    session["history"] = []
                    sess.save(phone, session)
                    try:
                        resp, provider = self._cascade.create(messages, tools=tools.TOOLS, max_tokens=600, temperature=0.3)
                    except Exception as e2:
                        logger.error(f"[TaxiAgent] retry after reset error [{phone}]: {e2}")
                        return AgentResult("Lo siento, hubo un problema. Por favor escríbeme de nuevo.")
                else:
                    logger.error(f"[TaxiAgent] LLM error [{phone}]: {e}")
                    err = "Lo siento, hubo un error. Por favor intenta de nuevo."
                    history.append({"role": "assistant", "content": err})
                    session["history"] = history
                    sess.save(phone, session)
                    return AgentResult(err)

            choice = resp.choices[0]
            msg    = choice.message

            if msg.tool_calls:
                # Agregar respuesta del asistente con tool calls al hilo
                messages.append({
                    "role":       "assistant",
                    "content":    None,
                    "tool_calls": [
                        {
                            "id":       tc.id,
                            "type":     "function",
                            "function": {
                                "name":      tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                            # Firma de Gemini 3 (llm_cascade._for_provider la quita para los demás)
                            **({"extra_content": (tc.model_extra or {})["extra_content"]}
                               if (tc.model_extra or {}).get("extra_content") else {}),
                        }
                        for tc in msg.tool_calls
                    ],
                })

                for tc in msg.tool_calls:
                    try:
                        args = json.loads(tc.function.arguments)
                    except Exception:
                        args = {}
                    result_str = tools.run_tool(tc.function.name, args, phone, session)
                    tools.mark_ride_sent_if_success(session, tc.function.name, result_str)
                    logger.info(f"[TaxiAgent] {tc.function.name} → {result_str[:100]}")
                    messages.append({
                        "role":         "tool",
                        "tool_call_id": tc.id,
                        "name":         tc.function.name,
                        "content":      result_str,
                    })
                # Continuar bucle para respuesta final
            else:
                # Respuesta de texto final
                final_text = (msg.content or "").strip()

                # Detectar tool calls XML embebidas en el contenido (Groq quirk)
                xml_m = llm_cascade.CONTENT_FUNC_RE.search(final_text)
                if xml_m and round_num < 3:
                    func_name = xml_m.group(1)
                    try:
                        args = json.loads(xml_m.group(2))
                    except Exception:
                        args = {}
                    logger.warning(f"[TaxiAgent] XML tool en contenido: {func_name}({args})")
                    import uuid
                    tc_id      = f"call_{uuid.uuid4().hex[:8]}"
                    result_str = tools.run_tool(func_name, args, phone, session)
                    tools.mark_ride_sent_if_success(session, func_name, result_str)
                    messages.append({
                        "role": "assistant", "content": None,
                        "tool_calls": [{"id": tc_id, "type": "function",
                                        "function": {"name": func_name, "arguments": json.dumps(args)}}],
                    })
                    messages.append({"role": "tool", "tool_call_id": tc_id, "name": func_name, "content": result_str})
                    continue  # siguiente ronda para respuesta final limpia

                if session.get("_ride_sent"):
                    # Viaje creado: la confirmación la arma el código (nunca texto descompuesto)
                    final_text = _ride_confirmation_text(session)
                elif _looks_broken(final_text):
                    logger.warning(f"[TaxiAgent] {provider} respondió texto descompuesto "
                                   f"({len(final_text)} chars), se pide a otro proveedor [{phone}]")
                    skipped.add(provider)
                    if round_num < 3:
                        continue
                    final_text = "Perdón, se me trabó el mensaje 🙏 ¿Me lo repites?"
                else:
                    final_text, fixed = guard_fare(final_text, ctx)
                    if fixed:
                        logger.warning(f"[TaxiAgent] {provider} escribió otro precio; corregido a "
                                       f"${round(float(ctx['last_fare']))} [{phone}]")

                history.append({"role": "assistant", "content": final_text})
                session["history"] = history
                sess.save(phone, session)
                return AgentResult(final_text)

        # Fallback si se agotaron rondas
        if session.get("_ride_sent"):
            fallback = _ride_confirmation_text(session)
        else:
            fallback = "Perdón, no pude completar la solicitud. ¿Puedes repetirla?"
        history.append({"role": "assistant", "content": fallback})
        session["history"] = history
        sess.save(phone, session)
        return AgentResult(fallback)


# ── Singleton ──────────────────────────────────────────────────────────────────

_instance: Optional[TaxiAgent] = None


def get_taxi_agent() -> TaxiAgent:
    global _instance
    if _instance is None:
        _instance = TaxiAgent()
    return _instance
