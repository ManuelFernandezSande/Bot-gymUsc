"""Lectura de lo que muestra la web de la USC, sin navegador (se prueba con tests).

Entradas: los textos de las celdas, ya extraídos de la página por usc_real.py.
Estructuras vistas en la fase 4a (debug/inspect, HTML saneado):
- Resumen (tablaResumenVentas): Tipo | Usuario/a | Numeración | Actividade | Datas | Campus | Estado | botón.
- Avisos (tablaAvisosUsuarios): «Existe unha penalización … ata o día 'dd/mm/aaaa hh:mm'».
- Cuadrante (#tablaCuadrante): fila de cabecera con dd/mm/aaaa y, por franja, la hora
  «HH:MM-HH:MM» y una celda con casilla y «(n/45)», o «Sen prazas libres».
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Sequence

from gymbot.domain.models import Account, Booking, Pass, Penalty, Slot
from gymbot.domain.timeutil import local

ACTIVITY_MARK = "Acondicionamento físico en sala"
PASS_MARK = "Abono acondicionamento físico en sala"
PENDING = "Pendente inicio"
ACTIVE = "Activo"

_DATE = r"(\d{2})/(\d{2})/(\d{4})"
_SPAN = re.compile(rf"^{_DATE}\s+(\d{{2}}):(\d{{2}})-(\d{{2}}):(\d{{2}})$")
_RANGE = re.compile(rf"^{_DATE}\s*-\s*{_DATE}$")
_PENALTY = re.compile(rf"penalizaci[oó]n por falta de asistencia.*?ata o d[ií]a\s*'{_DATE}\s+(\d{{2}}):(\d{{2}})'", re.I)
_HOURS = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")
_COUNT = re.compile(r"\((\d{1,3})/(\d{1,3})\)")


class ParseError(Exception):
    """La página no tiene la forma esperada: se trata como «página inesperada»."""


def _d(dd: str, mm: str, yyyy: str) -> date:
    return date(int(yyyy), int(mm), int(dd))


def _clean(text: str) -> str:
    return " ".join(text.split())


def parse_account(resumen_rows: Sequence[Sequence[str]], avisos_rows: Sequence[Sequence[str]]) -> Account:
    bookings: list[Booking] = []
    passes: list[Pass] = []
    for cells in resumen_rows:
        cells = [_clean(c) for c in cells]
        if len(cells) < 7:
            continue  # fila vacía («Sen rexistros») u otra cosa
        kind, activity, span, state = cells[0], cells[3], cells[4], cells[6]
        if kind == "Entrada" and state == PENDING and ACTIVITY_MARK in activity:
            m = _SPAN.match(span)
            if not m:
                raise ParseError(f"fecha de entrada con forma inesperada: {span!r}")
            day = _d(*m.group(1, 2, 3))
            bookings.append(Booking(local(day, time(int(m[4]), int(m[5]))), local(day, time(int(m[6]), int(m[7]))),
                                    ref=cells[2] or None))
        # «Pendente inicio»: abono ya pagado que empieza otro día (14/11/2026: renovado antes de empezar).
        elif kind == "Abono" and state in (ACTIVE, PENDING) and activity.startswith(PASS_MARK):
            m = _RANGE.match(span)
            if not m:
                raise ParseError(f"fechas de abono con forma inesperada: {span!r}")
            passes.append(Pass(_d(*m.group(1, 2, 3)), _d(*m.group(4, 5, 6))))

    penalty = None
    for cells in avisos_rows:
        text = _clean(" ".join(cells)).replace("&#x27;", "'")
        if ACTIVITY_MARK not in text:
            continue
        m = _PENALTY.search(text)
        if m:
            until = local(_d(*m.group(1, 2, 3)), time(int(m[4]), int(m[5])))
            if penalty is None or until.timestamp() > penalty.until.timestamp():
                penalty = Penalty(until)

    bookings.sort(key=lambda b: b.start.timestamp())
    pass_ = _merge_passes(passes)
    return Account(tuple(bookings), pass_, penalty)


def _merge_passes(passes: list[Pass]) -> Pass | None:
    """Un solo periodo cubierto: el primer abono, alargado con los que lo continúan sin hueco.

    El activo y el renovado (pendiente, desde el día siguiente) son un periodo seguido.
    Si hubiera un hueco entre dos, solo cuenta el primero: es mejor no reservar que pagar.
    """
    merged = None
    for p in sorted(passes, key=lambda p: p.first_day):
        if merged is None:
            merged = p
        elif p.first_day <= merged.last_day + timedelta(days=1):
            merged = Pass(merged.first_day, max(merged.last_day, p.last_day))
    return merged


@dataclass(frozen=True)
class SlotRow:
    """Una fila del cuadrante tal como sale de la página."""

    hours: str  # «18:40-20:10»
    text: str  # texto de la celda de la franja: «18:40-20:10 (11/45)» o «Sen prazas libres»
    has_checkbox: bool


def parse_header_date(header: str) -> date:
    m = re.search(_DATE, header)
    if not m:
        raise ParseError(f"cabecera del cuadrante sin fecha: {header!r}")
    return _d(*m.group(1, 2, 3))


def parse_slots(day: date, rows: Sequence[SlotRow]) -> list[Slot]:
    """Franjas del cuadrante. Sin filas: día cerrado (lista vacía)."""
    slots = []
    for row in rows:
        m = _HOURS.match(_clean(row.hours))
        if not m:
            continue  # cabeceras («Horas», nombre de la actividad…)
        start = local(day, time(int(m[1]), int(m[2])))
        end = local(day, time(int(m[3]), int(m[4])))
        text = _clean(row.text)
        count = _COUNT.search(text)
        full = "Sen prazas libres" in text or not row.has_checkbox
        if count:
            occupied, capacity = int(count[1]), int(count[2])
            slots.append(Slot(start, end, occupied, capacity, full=full or occupied >= capacity))
        elif full:
            slots.append(Slot(start, end, None, None, full=True))
        else:
            raise ParseError(f"franja {row.hours} sin contador ni «Sen prazas libres»: {text!r}")
    return slots
