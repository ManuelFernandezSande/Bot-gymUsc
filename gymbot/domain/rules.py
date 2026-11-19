"""Comprobaciones de una petición, en este orden.

1. Día cerrado (y hora que no es inicio de franja).
2. Fuera del abono.
3. Penalización (la sesión empieza antes de que acabe).
4. Ya hay reserva ese día → cambio (o nada si es la misma franja).
5. Tope de 3 o fecha a más de una semana → cola.
6. Reservar. Si la franja está llena, se ofrecen alternativas.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from enum import Enum
from typing import Sequence

from gymbot.domain.models import Account, Booking, Slot
from gymbot.domain.timeutil import TZ, before, local_date, same_instant, seconds_between

# Normas de la plataforma. Los supuestos no confirmados están marcados.
MAX_PENDING = 3
BOOKING_HORIZON_DAYS = 7  # Supuesto: fecha de la sesión <= hoy + 7 días.
CHANGE_MARGIN = timedelta(hours=1)
MAX_ALTERNATIVES = 3


class Kind(Enum):
    CLOSED = "closed"
    INVALID_HOUR = "invalid_hour"
    OUT_OF_PASS = "out_of_pass"
    PENALIZED = "penalized"
    ALREADY_BOOKED = "already_booked"
    TOO_LATE = "too_late"  # cambio con menos de 1 h de margen
    CHANGE = "change"
    QUEUE = "queue"
    BOOK = "book"
    FULL = "full"
    EXPIRED = "expired"  # la sesión ya empezó (peticiones en cola)
    DAY_TAKEN = "day_taken"  # cola: ese día ya hay otra reserva; no se cambia sola


class QueueReason(Enum):
    LIMIT = "limit"  # tope de 3 pendientes
    HORIZON = "horizon"  # más de una semana


@dataclass(frozen=True)
class Decision:
    kind: Kind
    start: datetime
    slot: Slot | None = None
    existing: Booking | None = None  # reserva de ese día que se cambiaría
    action: Kind | None = None  # en FULL: BOOK o CHANGE
    reasons: tuple[QueueReason, ...] = ()
    valid_hours: tuple[time, ...] = ()
    alternatives: tuple[Slot, ...] = ()
    until: datetime | None = None  # fin de la penalización


def pass_covers(account: Account, start: datetime) -> bool:
    p = account.pass_
    # Confirmado por el usuario: el último día del abono está incluido.
    return p is not None and p.first_day <= local_date(start) <= p.last_day


def penalized(account: Account, start: datetime) -> bool:
    return account.penalty is not None and before(start, account.penalty.until)


def same_booking(account: Account, start: datetime, ref: str | None) -> Booking | None:
    """La entrada que el bot cree que hay: misma fecha y hora y, si se conoce, misma numeración."""
    return next((b for b in account.bookings if same_instant(b.start, start) and (ref is None or b.ref == ref)), None)


def booking_on(account: Account, start: datetime) -> Booking | None:
    day = local_date(start)
    return next((b for b in account.bookings if local_date(b.start) == day), None)


def queue_reasons(account: Account, start: datetime, now: datetime) -> tuple[QueueReason, ...]:
    reasons = []
    if len(account.bookings) >= MAX_PENDING:
        reasons.append(QueueReason.LIMIT)
    if (local_date(start) - local_date(now)).days > BOOKING_HORIZON_DAYS:
        reasons.append(QueueReason.HORIZON)
    return tuple(reasons)


def alternatives(slots: Sequence[Slot], wanted: datetime, now: datetime, exclude: Sequence[datetime] = ()) -> tuple[Slot, ...]:
    """Hasta 3 franjas con plaza, sin empezar, las más cercanas en hora a la pedida."""
    candidates = [
        s for s in slots
        if not s.is_full
        and before(now, s.start)
        and not any(same_instant(s.start, e) for e in [wanted, *exclude])
    ]
    candidates.sort(key=lambda s: (abs(seconds_between(wanted, s.start)), s.start.timestamp()))
    return tuple(candidates[:MAX_ALTERNATIVES])


def evaluate(
    start: datetime, slots: Sequence[Slot], account: Account, now: datetime, allow_started: bool = False
) -> Decision:
    """Decide qué hacer con una petición. `slots` son las franjas de ese día.

    `allow_started`: la sesión ya empezada se puede reservar mientras no acabe
    (la web lo permite, según el usuario). Solo tras confirmación explícita.
    """
    if not slots:
        return Decision(Kind.CLOSED, start)
    slot = next((s for s in slots if same_instant(s.start, start)), None)
    if slot is None:
        hours = tuple(s.start.astimezone(TZ).time() for s in slots)
        return Decision(Kind.INVALID_HOUR, start, valid_hours=hours)
    if not before(now, start) and not (allow_started and before(now, slot.end)):
        return Decision(Kind.EXPIRED, start, slot=slot)

    if not pass_covers(account, start):
        return Decision(Kind.OUT_OF_PASS, start, slot=slot)
    if penalized(account, start):
        return Decision(Kind.PENALIZED, start, slot=slot, until=account.penalty.until)

    existing = booking_on(account, start)
    if existing is not None:
        if same_instant(existing.start, start):
            return Decision(Kind.ALREADY_BOOKED, start, slot=slot, existing=existing)
        if seconds_between(now, existing.start) < CHANGE_MARGIN.total_seconds():
            return Decision(Kind.TOO_LATE, start, slot=slot, existing=existing)
        if slot.is_full:
            return Decision(
                Kind.FULL, start, slot=slot, existing=existing, action=Kind.CHANGE,
                alternatives=alternatives(slots, start, now, exclude=[existing.start]),
            )
        return Decision(Kind.CHANGE, start, slot=slot, existing=existing)

    reasons = queue_reasons(account, start, now)
    if reasons:
        return Decision(Kind.QUEUE, start, slot=slot, reasons=reasons)
    if slot.is_full:
        return Decision(Kind.FULL, start, slot=slot, action=Kind.BOOK, alternatives=alternatives(slots, start, now))
    return Decision(Kind.BOOK, start, slot=slot)
