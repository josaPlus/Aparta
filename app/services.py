"""Lógica de negocio: apartar, confirmar con el pago CoDi y liberar horarios."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import and_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload

from .config import Settings
from .events import broadcaster
from .models import ACTIVE_STATUSES, Booking, Payment, Slot

PAYMENT_EVENTS = {"codi.qr.payment_received", "codi.pn.payment_received"}


class SlotUnavailable(Exception):
    pass


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------- horarios

async def seed_slots(session: AsyncSession, s: Settings) -> int:
    """Crea los horarios de los próximos días (idempotente)."""
    tz = ZoneInfo(s.timezone)
    today = datetime.now(tz).date()
    rows = []
    for d in range(s.seed_days):
        day: date = today + timedelta(days=d)
        t = datetime.combine(day, time(s.open_hour), tz)
        end = datetime.combine(day, time(s.close_hour), tz)
        while t < end:
            rows.append({"starts_at": t, "duration_min": s.slot_minutes})
            t += timedelta(minutes=s.slot_minutes)
    if not rows:
        return 0
    stmt = pg_insert(Slot).values(rows).on_conflict_do_nothing(index_elements=["starts_at"])
    res = await session.execute(stmt)
    await session.commit()
    return res.rowcount or 0


async def available_slots(session: AsyncSession, days: int = 3) -> list[Slot]:
    now = now_utc()
    active = select(Booking.slot_id).where(Booking.status.in_(ACTIVE_STATUSES))
    q = (
        select(Slot)
        .where(Slot.starts_at > now, Slot.starts_at < now + timedelta(days=days))
        .where(Slot.id.not_in(active))
        .order_by(Slot.starts_at)
    )
    return list((await session.scalars(q)).all())


async def agenda(session: AsyncSession, days: int = 3) -> list[tuple[Slot, Booking | None]]:
    tz_start = now_utc() - timedelta(hours=2)
    q = (
        select(Slot, Booking)
        # Sin esto, el eager-load (INNER JOIN) de Booking.slot anula el OUTER JOIN
        # y desaparecen los horarios libres.
        .options(lazyload(Booking.slot))
        .outerjoin(
            Booking,
            and_(Booking.slot_id == Slot.id, Booking.status.in_(ACTIVE_STATUSES)),
        )
        .where(Slot.starts_at > tz_start, Slot.starts_at < tz_start + timedelta(days=days))
        .order_by(Slot.starts_at)
    )
    return [(row[0], row[1]) for row in (await session.execute(q)).unique().all()]


async def incidents(session: AsyncSession, limit: int = 20) -> list[Payment]:
    """Pagos que el negocio debe revisar (duplicados, tardíos, incompletos o sin cita)."""
    q = (
        select(Payment)
        .where(Payment.outcome.in_(("duplicate", "late", "underpaid", "unmatched")))
        .order_by(Payment.received_at.desc())
        .limit(limit)
    )
    return list((await session.scalars(q)).unique().all())


# ---------------------------------------------------------------------- apartar

async def create_booking(
    session: AsyncSession, s: Settings, slot_id: int, name: str, phone: str, method: str
) -> Booking:
    slot = await session.get(Slot, slot_id)
    if slot is None or slot.starts_at <= now_utc():
        raise SlotUnavailable()
    booking = Booking(
        slot_id=slot_id,
        customer_name=name.strip()[:80],
        phone=phone,
        method=method,
        amount=s.deposit_amount,
        expires_at=now_utc() + timedelta(seconds=s.hold_seconds + s.grace_seconds),
    )
    session.add(booking)
    try:
        await session.flush()  # aquí truena el índice único si el horario ya está ocupado
    except IntegrityError:
        await session.rollback()
        raise SlotUnavailable()
    booking.num_ref = str(booking.id % 10_000_000)  # numRef de Pey: 1 a 7 dígitos
    await session.commit()
    broadcaster.publish({"type": "booking", "status": "pending", "slot_id": slot_id})
    return booking


async def fail_booking(session: AsyncSession, booking: Booking, error: str) -> None:
    booking.status = "failed"
    booking.error = error[:1000]
    await session.commit()
    broadcaster.publish({"type": "booking", "status": "failed", "slot_id": booking.slot_id})


async def expire_stale(session: AsyncSession) -> int:
    """Libera los horarios cuyo cobro no se pagó a tiempo."""
    res = await session.execute(
        update(Booking)
        .where(Booking.status == "pending", Booking.expires_at < now_utc())
        .values(status="expired")
        .returning(Booking.slot_id)
    )
    slot_ids = [r[0] for r in res.all()]
    await session.commit()
    for sid in slot_ids:
        broadcaster.publish({"type": "booking", "status": "expired", "slot_id": sid})
    return len(slot_ids)


# ------------------------------------------------------------------ confirmar

async def _find_booking(session: AsyncSession, payload: dict) -> Booking | None:
    def locked(q):
        return q.with_for_update(of=Booking)

    booking_id = (payload.get("metadata") or {}).get("bookingId")
    if booking_id and str(booking_id).isdigit():
        b = (await session.scalars(locked(select(Booking).where(Booking.id == int(booking_id))))).first()
        if b:
            return b
    # Respaldo por si el metadata no viene: identificadores de Pey/Banxico
    if payload.get("codiQrId"):
        q = select(Booking).where(Booking.codi_qr_id == payload["codiQrId"])
        b = (await session.scalars(locked(q))).first()
        if b:
            return b
    if payload.get("transactionId"):
        q = select(Booking).where(Booking.pey_transaction_id == payload["transactionId"])
        return (await session.scalars(locked(q))).first()
    return None


async def process_payment(session: AsyncSession, payload: dict, webhook_id: str | None) -> str:
    """Aplica un pago recibido por webhook. Es idempotente: el mismo transactionId
    solo se procesa una vez aunque Pey reintente la entrega."""
    event_type = payload.get("type", "")
    if event_type not in PAYMENT_EVENTS:
        return "ignored"
    tx_id = payload["transactionId"]
    if await session.get(Payment, tx_id) is not None:
        return "already_processed"

    amount = Decimal(str(payload.get("amount", 0)))
    booking = await _find_booking(session, payload)
    outcome: str

    if booking is None:
        outcome = "unmatched"
    elif booking.status == "confirmed":
        # Un QR CoDi se puede pagar varias veces antes de expirar: no confirmamos dos veces.
        outcome = "duplicate"
    elif amount < booking.amount:
        outcome = "underpaid"
    elif booking.status == "pending":
        booking.status = "confirmed"
        booking.confirmed_at = now_utc()
        outcome = "applied"
    else:
        # Pagó después de que se liberó el horario: lo recuperamos si sigue libre.
        try:
            async with session.begin_nested():
                booking.status = "confirmed"
                booking.confirmed_at = now_utc()
                await session.flush()
            outcome = "revived"
        except IntegrityError:
            await session.refresh(booking)
            outcome = "late"

    session.add(
        Payment(
            transaction_id=tx_id,
            webhook_id=webhook_id,
            booking_id=booking.id if booking else None,
            event_type=event_type,
            amount=amount,
            outcome=outcome,
            payload=payload,
        )
    )
    try:
        await session.commit()
    except IntegrityError:  # otra entrega del mismo pago ganó la carrera
        await session.rollback()
        return "already_processed"

    broadcaster.publish(
        {
            "type": "payment",
            "outcome": outcome,
            "slot_id": booking.slot_id if booking else None,
            "status": booking.status if booking else None,
        }
    )
    return outcome
