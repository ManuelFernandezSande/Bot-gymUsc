"""Parser de los comandos del bot."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import time

DAYS = {
    "lunes": 0, "lun": 0,
    "martes": 1, "mar": 1,
    "miercoles": 2, "mie": 2,
    "jueves": 3, "jue": 3,
    "viernes": 4, "vie": 4,
    "sabado": 5, "sab": 5,
    "domingo": 6, "dom": 6,
}
DAY_NAMES = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
SUNDAY = 6

_HOUR_RE = re.compile(r"^(\d{1,2}):?(\d{2})$")


@dataclass(frozen=True)
class DayTime:
    weekday: int  # 0 = lunes
    at: time


@dataclass(frozen=True)
class ReserveCmd:
    requests: tuple[DayTime, ...]
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class WatchCmd:
    """«vigilar día hora»: reservar (o cambiar a) esa franja cuando quede plaza."""

    requests: tuple[DayTime, ...]
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class SlotsCmd:
    """«horarios día»: franjas de ese día con su cupo."""

    weekday: int


# Lo que se puede listar o quitar.
BOOKINGS, WATCHES, QUEUE = "reserva", "vigilancia", "cola"
_KINDS = {"reserva": BOOKINGS, "reservas": BOOKINGS, "vigilancia": WATCHES, "vigilancias": WATCHES, "cola": QUEUE, "colas": QUEUE}


@dataclass(frozen=True)
class ListCmd:
    what: str  # BOOKINGS, WATCHES o QUEUE


@dataclass(frozen=True)
class RemoveCmd:
    what: str
    weekday: int


@dataclass(frozen=True)
class SafeModeCmd:
    """«modo seguro sí/no». None: solo consultar."""

    enabled: bool | None


@dataclass(frozen=True)
class StatusCmd:
    pass


@dataclass(frozen=True)
class HelpCmd:
    pass


@dataclass(frozen=True)
class InvalidCmd:
    """Comando reconocido con argumentos inválidos, o comando desconocido."""

    message: str


Command = (
    ReserveCmd | WatchCmd | SlotsCmd | ListCmd | RemoveCmd | SafeModeCmd | StatusCmd | HelpCmd | InvalidCmd
)


def normalize(word: str) -> str:
    decomposed = unicodedata.normalize("NFKD", word)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def parse_day(token: str) -> int | None:
    return DAYS.get(normalize(token))


def parse_hour(token: str) -> time | None:
    """`1840`, `18:40` o `840`. None si no tiene forma de hora o no existe."""
    m = _HOUR_RE.match(token)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return time(h, mi)


def _looks_like_hour(token: str) -> bool:
    return bool(re.fullmatch(r"\d{1,2}:?\d{2}", token))


def _tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[\s,;]+", text.strip()) if t]


def parse(text: str) -> Command:
    tokens = _tokens(text)
    if not tokens:
        return InvalidCmd("Escribe «ayuda» para ver los comandos.")
    # Con o sin «/», y sin el «@nombre_del_bot» que añade Telegram en grupos.
    name = normalize(tokens[0].lstrip("/").split("@", 1)[0])
    args = tokens[1:]

    if name == "reserva":
        return ReserveCmd(*_parse_pairs(args, "reserva"))
    if name == "vigilar":
        return WatchCmd(*_parse_pairs(args, "vigilar"))
    if name == "horarios":
        day = _single_day(args, "horarios lunes")
        return day if isinstance(day, InvalidCmd) else SlotsCmd(day)
    if name in ("reservas", "vigilancias", "cola", "colas") and not args:
        return ListCmd(_KINDS[name])
    if name == "quitar":
        return _parse_remove(args)
    if name == "modo":
        return _parse_mode(args)
    if name == "estado" and not args:
        return StatusCmd()
    if name in ("ayuda", "start"):
        return HelpCmd()
    return InvalidCmd(f"No entiendo «{tokens[0]}». Escribe «ayuda» para ver los comandos.")


def _single_day(args: list[str], example: str) -> int | InvalidCmd:
    if len(args) != 1:
        return InvalidCmd(f"Uso: {example}.")
    day = parse_day(args[0])
    if day is None:
        return InvalidCmd(f"«{args[0]}» no es un día.")
    if day == SUNDAY:
        return InvalidCmd("El domingo está cerrado.")
    return day


def _parse_remove(args: list[str]) -> Command:
    usage = InvalidCmd("Uso: quitar reserva lunes · quitar vigilancia lunes · quitar cola lunes.")
    if not args or normalize(args[0]) not in _KINDS:
        return usage
    what = _KINDS[normalize(args[0])]
    day = _single_day(args[1:], f"quitar {what} lunes")
    return day if isinstance(day, InvalidCmd) else RemoveCmd(what, day)


def _parse_mode(args: list[str]) -> Command:
    usage = InvalidCmd("Uso: modo seguro sí · modo seguro no.")
    if not args or normalize(args[0]) != "seguro" or len(args) > 2:
        return usage
    if len(args) == 1:
        return SafeModeCmd(None)
    value = normalize(args[1])
    if value in ("si", "on"):
        return SafeModeCmd(True)
    if value in ("no", "off"):
        return SafeModeCmd(False)
    return usage


def _parse_pairs(args: list[str], name: str) -> tuple[tuple[DayTime, ...], tuple[str, ...]]:
    """Pares día-hora. Devuelve los válidos y la explicación de lo descartado."""
    requests: list[DayTime] = []
    errors: list[str] = []
    seen: set[int] = set()
    i = 0
    while i < len(args):
        token = args[i]
        day = parse_day(token)
        if day is None:
            if _looks_like_hour(token):
                errors.append(f"La hora «{token}» no tiene día delante.")
            else:
                errors.append(f"«{token}» no es un día ni una hora.")
            i += 1
            continue

        nxt = args[i + 1] if i + 1 < len(args) else None
        if nxt is None or parse_day(nxt) is not None:
            errors.append(f"Falta la hora de «{token}».")
            i += 1
            continue
        i += 2

        hour = parse_hour(nxt)
        if hour is None:
            errors.append(f"«{nxt}» no es una hora válida ({token}).")
            continue
        if day == SUNDAY:
            errors.append("El domingo está cerrado: lo descarto.")
            continue
        if day in seen:
            errors.append(f"El {DAY_NAMES[day]} está repetido: me quedo con el primero.")
            continue
        seen.add(day)
        requests.append(DayTime(day, hour))

    if not requests and not errors:
        errors.append(f"Dime día y hora. Por ejemplo: {name} lunes 1840.")
    return tuple(requests), tuple(errors)
