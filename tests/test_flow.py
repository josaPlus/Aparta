"""Pruebas de punta a punta contra un PostgreSQL real.

Requiere TEST_DATABASE_URL (por defecto postgresql+asyncpg://aparta:aparta@localhost:5432/aparta_test).
"""

import base64
import json
import os
import secrets
from datetime import datetime, timedelta, timezone

SECRET = "whsec_" + base64.b64encode(secrets.token_bytes(24)).decode()
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://aparta:aparta@localhost:5432/aparta_test"
)
os.environ["PEY_WEBHOOK_SECRET"] = SECRET
os.environ["PEY_DRY_RUN"] = "true"
os.environ["EXPIRE_INTERVAL_SECONDS"] = "3600"
os.environ["ADMIN_KEY"] = "test"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select, text, update  # noqa: E402
from standardwebhooks.webhooks import Webhook  # noqa: E402

from app import services  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Booking  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def clean(client):
    async def _clean():
        async with SessionLocal() as s:
            await s.execute(text("TRUNCATE payments, bookings RESTART IDENTITY CASCADE"))
            await s.commit()
    client.portal.call(_clean)


def run(client, fn):
    async def _wrap():
        async with SessionLocal() as s:
            return await fn(s)
    return client.portal.call(_wrap)


def first_free_slot(client) -> int:
    return run(client, lambda s: services.available_slots(s, days=7))[0].id


def book(client, slot_id, method="qr", name="Ana"):
    return client.post(
        "/reservar",
        data={"slot_id": slot_id, "name": name, "phone": "4771234567", "method": method},
        follow_redirects=False,
    )


def get_booking(client) -> Booking:
    async def q(s):
        return (await s.scalars(select(Booking).order_by(Booking.id.desc()))).first()
    return run(client, q)


def send_webhook(client, booking, tx_id=None, msg_id=None, amount=None, secret=SECRET):
    body = json.dumps({
        "type": f"codi.{booking.method}.payment_received",
        "transactionId": tx_id or "01TX" + secrets.token_hex(8),
        "amount": float(amount if amount is not None else booking.amount),
        "codiQrId": booking.codi_qr_id,
        "numRef": booking.num_ref,
        "datePaid": 1790724818,
        "metadata": {"bookingId": str(booking.id)},
    })
    msg_id = msg_id or "msg_" + secrets.token_hex(6)
    sig = Webhook(secret).sign(msg_id, datetime.now(timezone.utc), body)
    headers = {
        "webhook-id": msg_id,
        "webhook-timestamp": str(int(datetime.now(timezone.utc).timestamp())),
        "webhook-signature": sig,
        "content-type": "application/json",
    }
    return client.post("/webhooks/pey", content=body, headers=headers)


def test_home_y_reserva(client):
    assert client.get("/").status_code == 200
    r = book(client, first_free_slot(client))
    assert r.status_code == 303 and r.headers["location"].startswith("/cita/")
    b = get_booking(client)
    assert b.status == "pending" and b.codi_qr_id and b.num_ref == str(b.id)
    assert client.get(r.headers["location"]).status_code == 200


def test_no_se_puede_apartar_dos_veces(client):
    slot = first_free_slot(client)
    assert book(client, slot).status_code == 303
    assert book(client, slot, name="Beto").status_code == 409


def test_webhook_confirma_una_sola_vez(client):
    book(client, first_free_slot(client), method="pn")
    b = get_booking(client)
    r = send_webhook(client, b, tx_id="TX1", msg_id="m1")
    assert r.json()["outcome"] == "applied"
    # Pey reintenta la misma entrega
    assert send_webhook(client, b, tx_id="TX1", msg_id="m1").json()["outcome"] == "already_processed"
    assert get_booking(client).status == "confirmed"
    agenda = client.get("/negocio?key=test")
    assert agenda.status_code == 200 and "Pagado" in agenda.text
    assert "Libre" in agenda.text  # los horarios sin cita también se muestran


def test_firma_invalida_rechazada(client):
    book(client, first_free_slot(client))
    b = get_booking(client)
    bad = "whsec_" + base64.b64encode(b"x" * 24).decode()
    assert send_webhook(client, b, secret=bad).status_code == 401
    assert get_booking(client).status == "pending"


def test_pago_doble_se_marca_para_devolucion(client):
    book(client, first_free_slot(client))
    b = get_booking(client)
    assert send_webhook(client, b, tx_id="A").json()["outcome"] == "applied"
    assert send_webhook(client, b, tx_id="B").json()["outcome"] == "duplicate"
    assert "Pago doble" in client.get("/negocio?key=test").text


def test_monto_incompleto_no_confirma(client):
    book(client, first_free_slot(client))
    b = get_booking(client)
    assert send_webhook(client, b, amount=0).json()["outcome"] == "underpaid"
    assert get_booking(client).status == "pending"


def _vencer(client, booking_id):
    async def f(s):
        await s.execute(update(Booking).where(Booking.id == booking_id)
                        .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        await s.commit()
        return await services.expire_stale(s)
    return run(client, f)


def test_expira_y_libera_y_pago_tardio_recupera(client):
    slot = first_free_slot(client)
    book(client, slot)
    b = get_booking(client)
    assert _vencer(client, b.id) == 1
    assert get_booking(client).status == "expired"
    assert slot in [s.id for s in run(client, lambda s: services.available_slots(s, days=7))]
    # Pagó tarde pero el horario sigue libre: se recupera
    assert send_webhook(client, b).json()["outcome"] == "revived"
    assert get_booking(client).status == "confirmed"


def test_pago_tardio_con_horario_ocupado(client):
    slot = first_free_slot(client)
    book(client, slot)
    first = get_booking(client)
    _vencer(client, first.id)
    book(client, slot, name="Beto")  # alguien más lo apartó
    assert send_webhook(client, first).json()["outcome"] == "late"
    assert "Llegó tarde" in client.get("/negocio?key=test").text


def test_agenda_requiere_clave(client):
    client.cookies.clear()
    assert client.get("/negocio").status_code == 401


def test_push_rechazado_cae_a_qr(client, monkeypatch):
    from app import main
    from app.pey import PeyError

    async def falla(*a, **k):
        raise PeyError(400, '{"message":"phone not registered in CoDi"}')

    monkeypatch.setattr(main.pey, "create_push", falla)
    r = book(client, first_free_slot(client), method="pn")
    assert r.status_code == 303
    b = get_booking(client)
    assert b.method == "qr" and b.codi_qr_id and b.status == "pending"
    assert "No pudimos enviar el cobro a tu celular" in client.get(r.headers["location"]).text
    assert send_webhook(client, b).json()["outcome"] == "applied"