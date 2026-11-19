"""Procesa peticiones de reserva y la cola contra un USCClient.

Pide la cuenta una sola vez y la actualiza en local tras cada acción, para no
hacer más consultas a la web de las necesarias. Los errores `FatalUSCError`
(pago, página inesperada, login) no se capturan: suben para pausar todo.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Sequence

from gymbot.domain.dates import resolve
from gymbot.domain.models import Account, Booking
from gymbot.domain.parser import DayTime
from gymbot.domain.queue import Queue
from gymbot.domain.rules import Decision, Kind, QueueReason, evaluate, pass_covers, penalized, queue_reasons
from gymbot.domain.timeutil import before, local_date, same_instant, seconds_between
from gymbot.usc import DryRunStop, LimitReached, SlotFull, UncertainOutcome, USCClient, USCError


class Result(Enum):
    BOOKED = "booked"
    CHANGED = "changed"
    QUEUED = "queued"
    NEEDS_CHOICE = "needs_choice"  # franja llena: el usuario elige
    NEEDS_CONFIRM = "needs_confirm"  # se podría, pero empieza demasiado pronto para hacerlo solo
    REJECTED = "rejected"  # cerrado, hora inválida, fuera del abono, penalización, tarde, caducada
    NOTHING = "nothing"  # ya tenía esa misma reserva
    FAILED = "failed"
    SIMULATED = "simulated"  # DRY_RUN: se llegó hasta justo antes del clic final
    UNCERTAIN = "uncertain"  # falló la red tras el clic final: no se sabe si se hizo


@dataclass(frozen=True)
class Outcome:
    start: datetime
    result: Result
    decision: Decision
    booking: Booking | None = None
    error: str | None = None


_REJECTED = {Kind.CLOSED, Kind.INVALID_HOUR, Kind.OUT_OF_PASS, Kind.PENALIZED, Kind.TOO_LATE, Kind.EXPIRED, Kind.DAY_TAKEN}


async def handle_reserve(client: USCClient, queue: Queue, requests: Sequence[DayTime], now: datetime) -> list[Outcome]:
    """Peticiones de un mensaje «reserva …», procesadas por orden de fecha."""
    return await handle_starts(client, queue, [resolve(r.weekday, r.at, now) for r in requests], now)


async def handle_starts(client: USCClient, queue: Queue, starts: Sequence[datetime], now: datetime) -> list[Outcome]:
    """Igual que `handle_reserve` pero con las fechas ya resueltas (botones)."""
    return (await reserve_starts(client, queue, starts, now))[0]


async def reserve_starts(
    client: USCClient, queue: Queue, starts: Sequence[datetime], now: datetime, allow_started: bool = False
) -> tuple[list[Outcome], Account]:
    """Procesa las fechas y devuelve también la cuenta tal como queda, para los mensajes."""
    starts = sorted(starts, key=lambda s: s.timestamp())
    account = await client.get_account()
    outcomes = []
    for start in starts:
        slots = await client.get_slots(local_date(start))
        decision = evaluate(start, slots, account, now, allow_started)
        outcome, account = await execute(client, queue, decision, account, now)
        outcomes.append(outcome)
    return outcomes, account


async def process_queue(client: USCClient, queue: Queue, now: datetime) -> list[Outcome]:
    """Intenta reservar lo que hay en cola. Devuelve solo lo que sale de la cola.

    Las peticiones que siguen sin poder reservarse por tope o antelación se quedan
    sin consultar el cuadrante, para ahorrar consultas a la web.
    """
    return (await drain_queue(client, queue, now))[0]


async def drain_queue(
    client: USCClient, queue: Queue, now: datetime, confirm_within: timedelta | None = None
) -> tuple[list[Outcome], Account | None]:
    """`process_queue` devolviendo también la cuenta (None si la cola estaba vacía).

    Con `confirm_within` (modo seguro), lo que empieza antes de ese margen no se
    reserva solo: sale de la cola como NEEDS_CONFIRM para que el usuario decida.
    """
    if not len(queue):
        return [], None
    account = await client.get_account()
    outcomes = []
    for item in queue.items():
        start = item.start
        if not before(now, start):
            queue.discard(start)
            outcomes.append(Outcome(start, Result.REJECTED, Decision(Kind.EXPIRED, start)))
            continue
        if not pass_covers(account, start):
            queue.discard(start)
            outcomes.append(Outcome(start, Result.REJECTED, Decision(Kind.OUT_OF_PASS, start)))
            continue
        if penalized(account, start):
            queue.discard(start)
            outcomes.append(Outcome(start, Result.REJECTED, Decision(Kind.PENALIZED, start, until=account.penalty.until)))
            continue
        reasons = queue_reasons(account, start, now)
        if reasons:
            queue.add(start, reasons)
            continue

        slots = await client.get_slots(local_date(start))
        decision = evaluate(start, slots, account, now)
        if decision.kind is Kind.QUEUE:
            queue.add(start, decision.reasons)
            continue
        if decision.kind is Kind.CHANGE:
            # Ese día ya hay otra reserva (hecha a mano después): la cola no la cambia sola.
            queue.discard(start)
            outcomes.append(Outcome(start, Result.REJECTED, replace(decision, kind=Kind.DAY_TAKEN)))
            continue
        queue.discard(start)
        too_close = confirm_within is not None and seconds_between(now, start) < confirm_within.total_seconds()
        if too_close and decision.kind in (Kind.BOOK, Kind.CHANGE):
            outcomes.append(Outcome(start, Result.NEEDS_CONFIRM, decision))
            continue
        outcome, account = await execute(client, queue, decision, account, now)
        if outcome.result is Result.QUEUED:
            continue  # la plataforma dijo tope: sigue en cola, no hay nada que avisar
        outcomes.append(outcome)
    return outcomes, account


async def execute(
    client: USCClient, queue: Queue, decision: Decision, account: Account, now: datetime
) -> tuple[Outcome, Account]:
    start = decision.start
    kind = decision.kind

    if kind in _REJECTED:
        return Outcome(start, Result.REJECTED, decision), account
    if kind is Kind.ALREADY_BOOKED:
        return Outcome(start, Result.NOTHING, decision), account
    if kind is Kind.QUEUE:
        queue.add(start, decision.reasons)
        return Outcome(start, Result.QUEUED, decision), account
    if kind is Kind.FULL:
        return Outcome(start, Result.NEEDS_CHOICE, decision), account

    try:
        if kind is Kind.BOOK:
            booking = await client.book(start)
            account = replace(account, bookings=account.bookings + (booking,))
            return Outcome(start, Result.BOOKED, decision, booking), account
        if kind is Kind.CHANGE:
            old = decision.existing
            booking = await client.change(old, start)
            rest = tuple(b for b in account.bookings if not same_instant(b.start, old.start))
            account = replace(account, bookings=rest + (booking,))
            return Outcome(start, Result.CHANGED, decision, booking), account
    except LimitReached as exc:
        # La plataforma cuenta más pendientes de las que vimos: a la cola. Se guarda su texto literal.
        queued = replace(decision, kind=Kind.QUEUE, reasons=(QueueReason.LIMIT,))
        queue.add(start, queued.reasons)
        return Outcome(start, Result.QUEUED, queued, error=str(exc)), account
    except SlotFull:
        # Se llenó entre la consulta y el clic: se vuelve a mirar el cuadrante.
        slots = await client.get_slots(local_date(start))
        return Outcome(start, Result.NEEDS_CHOICE, evaluate(start, slots, account, now)), account
    except DryRunStop as exc:
        return Outcome(start, Result.SIMULATED, decision, error=str(exc)), account
    except UncertainOutcome as exc:
        # No se reintenta: la cuenta releída (si la hay) pasa a ser la verdad.
        return Outcome(start, Result.UNCERTAIN, decision, error=str(exc)), exc.account or account
    except USCError as exc:
        return Outcome(start, Result.FAILED, decision, error=str(exc)), account

    raise AssertionError(f"Decisión sin tratar: {kind}")
