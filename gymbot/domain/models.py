"""Datos que el bot lee de la plataforma."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime


@dataclass(frozen=True)
class Slot:
    """Franja de un día. `occupied` y `capacity` vienen del indicador (n/45)."""

    start: datetime
    end: datetime
    occupied: int | None = None
    capacity: int | None = None
    full: bool = False

    @property
    def free(self) -> int | None:
        if self.full:
            return 0
        if self.occupied is None or self.capacity is None:
            return None
        return max(self.capacity - self.occupied, 0)

    @property
    def is_full(self) -> bool:
        return self.full or self.free == 0


@dataclass(frozen=True)
class Booking:
    """Entrada en estado «Pendente inicio». `ref` es su numeración en la web (p. ej. 12345/2027)."""

    start: datetime
    end: datetime
    ref: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Pass:
    """Abono de la sala. Fechas tal como salen en el Resumen."""

    first_day: date
    last_day: date


@dataclass(frozen=True)
class Penalty:
    """Penalización por falta de asistencia: «ata o día dd/mm/aaaa hh:mm»."""

    until: datetime


@dataclass(frozen=True)
class Account:
    """Lo que muestra la página de usuario: pendientes, abono y penalización."""

    bookings: tuple[Booking, ...] = ()
    pass_: Pass | None = None
    penalty: Penalty | None = None
