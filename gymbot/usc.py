"""Interfaz con la web de la USC y errores que puede dar.

Los errores `Fatal*` paran todo lo automático y avisan. Los demás
son respuestas normales de la plataforma que el bot sabe tratar.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Protocol

from gymbot.domain.models import Account, Booking, Slot


class USCError(Exception):
    """Respuesta de la plataforma que impide la operación."""


class SlotFull(USCError):
    pass


class LimitReached(USCError):
    """«Só se poden ter un máximo de 3 reservas pendentes nesta actividade»."""


class AlreadyBookedThatDay(USCError):
    pass


class Penalized(USCError):
    pass


class TooLate(USCError):
    """Cambio o anulación con menos de 1 h de margen."""


class DryRunStop(USCError):
    """DRY_RUN: se llegó hasta justo antes del clic final y se paró. El mensaje dice qué habría hecho."""


class UncertainOutcome(USCError):
    """Falló la red DESPUÉS del clic final: no se sabe si se hizo. No se reintenta nunca.

    `account` es la cuenta releída tras el fallo (None si tampoco se pudo leer).
    """

    def __init__(self, message: str, account: Account | None = None) -> None:
        super().__init__(message)
        self.account = account


class WebBusy(USCError):
    """Otro proceso (bot o consola) está usando la web y se agotó la espera."""


class FatalUSCError(Exception):
    """Situación en la que hay que pausar todo y avisar."""


class PaymentRequired(FatalUSCError):
    """Importe mayor que 0 € o pasarela de pago."""


class UnexpectedPage(FatalUSCError):
    pass


class LoginFailed(FatalUSCError):
    pass


class USCClient(Protocol):
    async def get_account(self) -> Account:
        """Página de usuario: pendientes, abono y penalización (una sola carga)."""
        ...

    async def get_slots(self, day: date) -> list[Slot]:
        """Franjas del cuadrante de ese día. Lista vacía si el día está cerrado."""
        ...

    async def book(self, start: datetime) -> Booking: ...

    async def change(self, booking: Booking, new_start: datetime) -> Booking:
        """Función «Cambiar» de la plataforma. Nunca anular y reservar."""
        ...

    async def cancel(self, booking: Booking) -> None: ...
