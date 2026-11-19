"""Fecha que corresponde a cada día pedido."""

from __future__ import annotations

from datetime import datetime, time, timedelta

from gymbot.domain.timeutil import before, local, local_date


def resolve(weekday: int, at: time, now: datetime) -> datetime:
    """El `weekday` más cercano cuya franja de las `at` aún no haya empezado, hoy incluido."""
    today = local_date(now)
    candidate = local(today + timedelta(days=(weekday - today.weekday()) % 7), at)
    if not before(now, candidate):
        candidate = local(candidate.date() + timedelta(days=7), at)
    return candidate
