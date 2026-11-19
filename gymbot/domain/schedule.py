"""Momentos en los que el bot tiene que actuar.

Las duraciones («2 h antes», «cada 3 min») son tiempo real; «7 días antes a la
misma hora» y «3 días antes» son de calendario, a la misma hora de reloj.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta

from gymbot.domain.models import Pass
from gymbot.domain.timeutil import TZ, before, local, local_date, shift

LIMIT_POLL_BEFORE = timedelta(minutes=15)
LIMIT_POLL_AFTER = timedelta(hours=2)
LIMIT_POLL_EVERY = timedelta(minutes=3)
WATCH_POLL_EVERY = timedelta(minutes=2)  # como mucho una consulta cada 2 min por vigilancia
DEFAULT_SLOT_LENGTH = timedelta(minutes=90)  # franjas de 1 h 30
REMINDER_BEFORE = timedelta(hours=2)
CANCEL_MARGIN = timedelta(hours=1)
# Modo anular: si no confirma que va, se anula con margen sobre la 1 h de la plataforma
# para que una web lenta o un reintento no hagan pasar el límite.
AUTO_CANCEL_BEFORE = timedelta(hours=1, minutes=15)
HORIZON_DAYS = 7
HORIZON_OPEN = time(0, 1)
PASS_WARNING_DAYS = 3
PASS_WARNING_AT = time(10, 0)


def every(start: datetime, end: datetime, step: timedelta) -> list[datetime]:
    """De `start` a `end`, ambos incluidos, cada `step` de tiempo real."""
    times = []
    t = start
    while not before(end, t):
        times.append(t)
        t = shift(t, step)
    return times


def limit_poll_times(session_start: datetime) -> list[datetime]:
    """Consultas de pendientes alrededor de una sesión del usuario (disparador «tope»)."""
    return every(shift(session_start, -LIMIT_POLL_BEFORE), shift(session_start, LIMIT_POLL_AFTER), LIMIT_POLL_EVERY)


def horizon_attempts(session_start: datetime) -> list[datetime]:
    """Intentos para una fecha aún fuera de la semana: 00:01 y la hora de la franja, 7 días antes."""
    day = local_date(session_start) - timedelta(days=HORIZON_DAYS)
    at_open = local(day, HORIZON_OPEN)
    at_slot = local(day, session_start.astimezone(TZ).time())
    return [at_open] if at_open.timestamp() == at_slot.timestamp() else [at_open, at_slot]


def watch_deadline(wanted: datetime, held: datetime | None = None, wanted_end: datetime | None = None) -> datetime:
    """Fin de una vigilancia.

    Sin otra reserva ese día: cuando acaba la sesión vigilada (si se libera ya
    empezada, se avisa en vez de reservar). Con otra reserva (`held`): además,
    1 h antes de esa, porque después la plataforma ya no deja cambiarla.
    """
    end = wanted_end or shift(wanted, DEFAULT_SLOT_LENGTH)
    if held is None:
        return end
    change_limit = shift(held, -CANCEL_MARGIN)
    return change_limit if before(change_limit, end) else end


def watch_poll_times(now: datetime, wanted: datetime, held: datetime | None = None) -> list[datetime]:
    return every(now, watch_deadline(wanted, held), WATCH_POLL_EVERY)


def reminder_time(session_start: datetime) -> datetime:
    return shift(session_start, -REMINDER_BEFORE)


def cancel_deadline(session_start: datetime) -> datetime:
    return shift(session_start, -CANCEL_MARGIN)


def auto_cancel_time(session_start: datetime) -> datetime:
    return shift(session_start, -AUTO_CANCEL_BEFORE)


def can_cancel(now: datetime, session_start: datetime) -> bool:
    return not before(cancel_deadline(session_start), now)


def pass_warning_times(pass_: Pass) -> list[datetime]:
    """Avisos de caducidad: 3 días antes y el último día del abono (que está incluido)."""
    return [
        local(pass_.last_day - timedelta(days=PASS_WARNING_DAYS), PASS_WARNING_AT),
        local(pass_.last_day, PASS_WARNING_AT),
    ]
