"""Tiempo en Europe/Madrid sin las trampas de zoneinfo.

Con dos datetimes que comparten tzinfo, Python compara y resta la hora de reloj e
ignora el desfase: el día del cambio de hora, 03:30 - 01:30 da 2 h aunque solo
haya pasado 1 h. Por eso las comparaciones, restas y desplazamientos de duración
pasan aquí por UTC. Lo que es «el mismo reloj otro día» usa `local()`.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Madrid")


def local(d: date, t: time) -> datetime:
    """Hora de reloj `t` del día `d` en Madrid."""
    return datetime.combine(d, t, tzinfo=TZ)


def shift(dt: datetime, delta: timedelta) -> datetime:
    """`dt` desplazado una duración real (no de reloj)."""
    return (dt.astimezone(timezone.utc) + delta).astimezone(TZ)


def seconds_between(a: datetime, b: datetime) -> float:
    """Segundos reales de `a` a `b`."""
    return b.timestamp() - a.timestamp()


def before(a: datetime, b: datetime) -> bool:
    return a.timestamp() < b.timestamp()


def same_instant(a: datetime, b: datetime) -> bool:
    return a.timestamp() == b.timestamp()


def local_date(dt: datetime) -> date:
    return dt.astimezone(TZ).date()
