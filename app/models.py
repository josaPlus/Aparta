import secrets
from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, ForeignKey, Index, Numeric, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

# Estados en los que una cita "ocupa" su horario
ACTIVE_STATUSES = ("pending", "confirmed")


class Slot(Base):
    __tablename__ = "slots"

    id: Mapped[int] = mapped_column(primary_key=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), unique=True)
    duration_min: Mapped[int] = mapped_column(default=60)


class Booking(Base):
    __tablename__ = "bookings"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(
        String(32), unique=True, default=lambda: secrets.token_urlsafe(16)
    )
    slot_id: Mapped[int] = mapped_column(ForeignKey("slots.id"), nullable=False)
    customer_name: Mapped[str] = mapped_column(String(80))
    phone: Mapped[str] = mapped_column(String(10))
    method: Mapped[str] = mapped_column(String(2))  # "qr" | "pn"
    # pending -> confirmed | expired | failed
    status: Mapped[str] = mapped_column(String(12), default="pending")
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    num_ref: Mapped[str | None] = mapped_column(String(7))
    codi_qr_id: Mapped[str | None] = mapped_column(String(64), index=True)
    pey_transaction_id: Mapped[str | None] = mapped_column(String(64), index=True)
    qr_string: Mapped[str | None] = mapped_column(Text)
    qr_image: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    slot: Mapped[Slot] = relationship(lazy="joined", innerjoin=True)

    __table_args__ = (
        # La base de datos garantiza que un horario no tenga dos citas activas,
        # aunque dos personas aprieten "Apartar" en el mismo milisegundo.
        Index(
            "uq_bookings_active_slot",
            "slot_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'confirmed')"),
        ),
    )


class Payment(Base):
    """Cada pago CoDi recibido por webhook. La PK (transactionId) hace el procesamiento idempotente."""

    __tablename__ = "payments"

    transaction_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    webhook_id: Mapped[str | None] = mapped_column(String(128))
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("bookings.id"))
    event_type: Mapped[str] = mapped_column(String(64))
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    # applied | revived | duplicate | late | underpaid | unmatched
    outcome: Mapped[str] = mapped_column(String(20))
    payload: Mapped[dict] = mapped_column(JSONB)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    booking: Mapped[Booking | None] = relationship(lazy="joined")
