import asyncio
import json
import logging
import re
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from standardwebhooks.webhooks import Webhook, WebhookVerificationError

from . import services
from .config import get_settings
from .db import Base, SessionLocal, engine, get_session
from .events import broadcaster
from .models import Booking
from .pey import PeyClient, PeyError

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("aparta")
settings = get_settings()
pey = PeyClient(settings)
TZ = ZoneInfo(settings.timezone)
PHONE_RE = re.compile(r"^[0-9]{10}$")
DAYS_ES = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MONTHS_ES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


async def _expirer_loop() -> None:
    while True:
        try:
            async with SessionLocal() as session:
                await services.expire_stale(session)
        except Exception:  # noqa: BLE001 — el ciclo no debe morir
            log.exception("Error liberando citas vencidas")
        await asyncio.sleep(settings.expire_interval_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as session:
        await services.seed_slots(session, settings)
    task = asyncio.create_task(_expirer_loop())
    yield
    task.cancel()


app = FastAPI(title="Aparta", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")


def local(dt: datetime) -> datetime:
    return dt.astimezone(TZ)


def day_label(dt: datetime) -> str:
    d = local(dt)
    today = datetime.now(TZ).date()
    if d.date() == today:
        return "Hoy"
    if (d.date() - today).days == 1:
        return "Mañana"
    return f"{DAYS_ES[d.weekday()].capitalize()} {d.day} {MONTHS_ES[d.month - 1]}"


templates.env.filters["hora"] = lambda dt: local(dt).strftime("%H:%M")
templates.env.filters["dia"] = day_label
templates.env.globals["s"] = settings


def group_by_day(items, key):
    groups: OrderedDict[str, list] = OrderedDict()
    for it in items:
        groups.setdefault(day_label(key(it)), []).append(it)
    return groups


# ------------------------------------------------------------------- cliente

@app.get("/", response_class=HTMLResponse)
async def home(request: Request, session: AsyncSession = Depends(get_session)):
    # Además del ciclo en segundo plano: si el servidor estuvo dormido (Render free),
    # libera aquí los horarios vencidos antes de mostrarlos.
    await services.expire_stale(session)
    slots =await services.available_slots(session)
    return templates.TemplateResponse(
        request, "index.html", {"days": group_by_day(slots, lambda s: s.starts_at)}
    )


@app.post("/reservar")
async def reservar(
    request: Request,
    slot_id: int = Form(...),
    name: str = Form(...),
    phone: str = Form(...),
    method: str = Form("qr"),
    session: AsyncSession = Depends(get_session),
):
    phone = re.sub(r"\D", "", phone)[-10:]
    if not PHONE_RE.match(phone) or method not in ("qr", "pn") or not name.strip():
        raise HTTPException(400, "Datos inválidos")
    await services.expire_stale(session)
    try:
        booking = await services.create_booking(session, settings, slot_id, name, phone, method)
    except services.SlotUnavailable:
        return templates.TemplateResponse(
            request, "error.html",
            {"msg": "Ese horario acaba de ser apartado por alguien más. Elige otro."},
            status_code=409,
        )

    concept = f"Anticipo cita {booking.num_ref}"
    metadata = {"bookingId": booking.id, "slotId": booking.slot_id}
    try:
        if method == "pn":
            try:
                pn = await pey.create_push(booking.amount, phone, concept, booking.num_ref, metadata)
                booking.pey_transaction_id = pn.transaction_id
            except PeyError as e:
                # Lo más común: el celular no está dado de alta en CoDi en su banco.
                # En vez de fallar, ofrecemos el mismo cobro como QR.
                log.warning("Cobro push rechazado por Pey; se usa QR. %s", e)
                booking.method = "qr"
                booking.error = f"pn_fallback: {e}"[:1000]
        if booking.method == "qr":
            qr = await pey.create_qr(booking.amount, concept, booking.num_ref, metadata)
            booking.codi_qr_id, booking.qr_string, booking.qr_image = qr.id, qr.qr_string, qr.qr_image
        await session.commit()
    except Exception as e:  # noqa: BLE001
        log.exception("No se pudo crear el cobro CoDi: %s", e)
        await services.fail_booking(session, booking, str(e))
        return templates.TemplateResponse(
            request, "error.html",
            {"msg": "No pudimos generar el cobro CoDi. Intenta de nuevo en un momento."},
            status_code=502,
        )
    return RedirectResponse(f"/cita/{booking.token}", status_code=303)


async def _booking_by_token(session: AsyncSession, token: str) -> Booking:
    b = (await session.scalars(select(Booking).where(Booking.token == token))).first()
    if b is None:
        raise HTTPException(404, "Cita no encontrada")
    return b


@app.get("/cita/{token}", response_class=HTMLResponse)
async def cita(request: Request, token: str, session: AsyncSession = Depends(get_session)):
    b = await _booking_by_token(session, token)
    return templates.TemplateResponse(request, "cita.html", {"b": b})


@app.get("/api/citas/{token}")
async def cita_estado(token: str, session: AsyncSession = Depends(get_session)):
    b = await _booking_by_token(session, token)
    return {"status": b.status, "expires_at": b.expires_at.isoformat()}


# ------------------------------------------------------------------- negocio

def _check_admin(request: Request) -> None:
    key = request.query_params.get("key") or request.cookies.get("aparta_admin")
    if key != settings.admin_key:
        raise HTTPException(401, "Agrega ?key=TU_CLAVE a la URL")


@app.get("/negocio", response_class=HTMLResponse)
async def negocio(request: Request, session: AsyncSession = Depends(get_session)):
    _check_admin(request)
    await services.expire_stale(session)
    resp = templates.TemplateResponse(request, "negocio.html", await _agenda_ctx(session))
    resp.set_cookie("aparta_admin", settings.admin_key, httponly=True, samesite="lax")
    return resp


@app.get("/negocio/agenda", response_class=HTMLResponse)
async def negocio_agenda(request: Request, session: AsyncSession = Depends(get_session)):
    _check_admin(request)
    return templates.TemplateResponse(request, "_agenda.html", await _agenda_ctx(session))


async def _agenda_ctx(session: AsyncSession) -> dict:
    rows = await services.agenda(session)
    confirmed = [b for _, b in rows if b and b.status == "confirmed"]
    return {
        "days": group_by_day(rows, lambda r: r[0].starts_at),
        "confirmed_count": len(confirmed),
        "deposits": sum((b.amount for b in confirmed), start=0),
        "incidents": await services.incidents(session),
    }


@app.get("/negocio/eventos")
async def negocio_eventos(request: Request):
    _check_admin(request)
    q = broadcaster.subscribe()

    async def stream():
        try:
            yield "retry: 3000\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    data = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {data}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"  # mantiene viva la conexión detrás de proxies
        finally:
            broadcaster.unsubscribe(q)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ------------------------------------------------------------------ webhook

@app.post("/webhooks/pey")
async def pey_webhook(request: Request, session: AsyncSession = Depends(get_session)):
    raw = (await request.body()).decode()
    headers = {k.lower(): v for k, v in request.headers.items()}
    if settings.pey_webhook_secret:
        try:
            # Standard Webhooks: se verifica con el cuerpo crudo, no con el JSON parseado
            Webhook(settings.pey_webhook_secret).verify(raw, headers)
        except WebhookVerificationError:
            log.warning("Webhook con firma inválida rechazado")
            return JSONResponse({"error": "firma inválida"}, status_code=401)
    elif not settings.pey_dry_run:
        return JSONResponse({"error": "PEY_WEBHOOK_SECRET no configurado"}, status_code=500)

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return JSONResponse({"error": "JSON inválido"}, status_code=400)

    outcome = await services.process_payment(session, payload, headers.get("webhook-id"))
    log.info("Webhook %s -> %s", payload.get("transactionId"), outcome)
    return {"ok": True, "outcome": outcome}


# --------------------------------------------------- solo desarrollo local

@app.post("/dev/simular-pago/{token}")
async def simular_pago(token: str, session: AsyncSession = Depends(get_session)):
    """Simula el webhook de Pey. Solo existe con PEY_DRY_RUN=true."""
    if not settings.pey_dry_run:
        raise HTTPException(404)
    import secrets as _s

    b = await _booking_by_token(session, token)
    payload = {
        "type": f"codi.{b.method}.payment_received",
        "transactionId": "SIM" + _s.token_hex(10),
        "amount": float(b.amount),
        "codiQrId": b.codi_qr_id,
        "numRef": b.num_ref,
        "datePaid": int(datetime.now().timestamp()),
        "metadata": {"bookingId": str(b.id)},
    }
    return {"outcome": await services.process_payment(session, payload, None)}


@app.get("/health")
async def health():
    return {"ok": True}