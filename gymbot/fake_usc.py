"""USCClient simulado para tests y para el modo simulado del bot.

Imita las normas vistas en franjas por día de la semana, cupo de
45, tope de 3 pendientes, 1 reserva al día, penalización por fecha de sesión,
1 h de margen para cambiar o anular y cobro si la fecha queda fuera del abono.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Callable

from gymbot.domain.models import Account, Booking, Pass, Penalty, Slot
from gymbot.domain.timeutil import before, local, local_date, same_instant, seconds_between
from gymbot.usc import (
    AlreadyBookedThatDay,
    LimitReached,
    PaymentRequired,
    Penalized,
    SlotFull,
    TooLate,
    USCError,
)

SLOT_LENGTH = timedelta(minutes=90)
WEEKDAY_STARTS = tuple(time(h, m) for h, m in [(8, 10), (9, 40), (11, 10), (12, 40), (14, 10), (15, 40), (17, 10), (18, 40), (20, 10)])
SATURDAY_STARTS = (time(9, 10), time(10, 40), time(12, 10))
DEFAULT_SCHEDULE: dict[int, tuple[time, ...]] = {d: WEEKDAY_STARTS for d in range(5)} | {5: SATURDAY_STARTS}


def _key(dt: datetime) -> tuple[date, time]:
    return local_date(dt), dt.time()


class FakeUSC:
    def __init__(
        self,
        clock: Callable[[], datetime],
        *,
        pass_: Pass | None = None,
        penalty: Penalty | None = None,
        capacity: int = 45,
        schedule: dict[int, tuple[time, ...]] | None = None,
    ) -> None:
        self.clock = clock
        self.pass_ = pass_
        self.penalty = penalty
        self.capacity = capacity
        self.schedule = DEFAULT_SCHEDULE if schedule is None else schedule
        self.closed_days: set[date] = set()
        self.occupied: dict[tuple[date, time], int] = {}
        self.bookings: list[Booking] = []
        self.ops: list[tuple[str, datetime]] = []  # operaciones web, para los tests
        self._next_ref = 1

    # --- Preparación del escenario ---

    def set_occupied(self, start: datetime, n: int) -> None:
        self.occupied[_key(start)] = n

    def fill(self, start: datetime) -> None:
        self.set_occupied(start, self.capacity)

    def add_booking(self, start: datetime, ref: str | None = None) -> Booking:
        if ref is None:
            ref, self._next_ref = f"{self._next_ref}/2027", self._next_ref + 1
        booking = Booking(start, start + SLOT_LENGTH, ref)
        self.bookings.append(booking)
        return booking

    # --- USCClient ---

    async def get_account(self) -> Account:
        self.ops.append(("account", self.clock()))
        bookings = tuple(sorted(self.bookings, key=lambda b: b.start.timestamp()))
        return Account(bookings, self.pass_, self.penalty)

    async def get_slots(self, day: date) -> list[Slot]:
        self.ops.append(("slots", local(day, time(0))))
        if day in self.closed_days:
            return []
        slots = []
        for t in self.schedule.get(day.weekday(), ()):
            start = local(day, t)
            n = self.occupied.get((day, t), 0)
            slots.append(Slot(start, start + SLOT_LENGTH, n, self.capacity, full=n >= self.capacity))
        return slots

    async def book(self, start: datetime) -> Booking:
        self.ops.append(("book", start))
        slot = await self._slot(start)
        self._check_can_take(start, slot)
        if len(self.bookings) >= 3:
            raise LimitReached("Só se poden ter un máximo de 3 reservas pendentes")
        if any(local_date(b.start) == local_date(start) for b in self.bookings):
            raise AlreadyBookedThatDay("Xa ten unha reserva ese día")
        booking = self.add_booking(slot.start)
        self.occupied[_key(start)] = self.occupied.get(_key(start), 0) + 1
        return booking

    async def change(self, booking: Booking, new_start: datetime) -> Booking:
        self.ops.append(("change", new_start))
        self._check_margin(booking)
        slot = await self._slot(new_start)
        self._check_can_take(new_start, slot)
        self._release(booking)
        new = self.add_booking(slot.start)
        self.occupied[_key(new_start)] = self.occupied.get(_key(new_start), 0) + 1
        return new

    async def cancel(self, booking: Booking) -> None:
        self.ops.append(("cancel", booking.start))
        self._check_margin(booking)
        self._release(booking)

    def _release(self, booking: Booking) -> None:
        self.bookings.remove(booking)
        k = _key(booking.start)
        if self.occupied.get(k, 0) > 0:
            self.occupied[k] -= 1

    # --- Normas ---

    async def _slot(self, start: datetime) -> Slot:
        slots = await self.get_slots(local_date(start))
        self.ops.pop()  # la consulta interna no cuenta como operación aparte
        slot = next((s for s in slots if same_instant(s.start, start)), None)
        # El usuario dice que la web deja reservar una sesión en curso (hasta que acaba).
        if slot is None or not before(self.clock(), slot.end):
            raise USCError("Franja inexistente o ya terminada")
        return slot

    def _check_can_take(self, start: datetime, slot: Slot) -> None:
        p = self.pass_
        if p is None or not (p.first_day <= local_date(start) <= p.last_day):
            raise PaymentRequired("Importe: 2,33€")
        if self.penalty is not None and before(start, self.penalty.until):
            raise Penalized("Non poderá facer reservas nesta actividade ata a data …")
        if slot.is_full:
            raise SlotFull("Sen prazas libres")

    def _check_margin(self, booking: Booking) -> None:
        if seconds_between(self.clock(), booking.start) < 3600:
            raise TooLate("Menos de 1 h de margen")
