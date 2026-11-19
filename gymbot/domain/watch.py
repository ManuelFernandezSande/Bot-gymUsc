"""Vigilancias de franjas llenas.

- «Esperar a Y»: si se libera Y, se reserva.
- «Coger X y cambiar si se libera Y» o «reserva» con otra hora ya reservada ese
  día: se tiene X; si se libera Y, se hace un cambio X → Y con la función de la
  plataforma (nunca anular y reservar).
- «vigilar» con otra hora ya reservada ese día (`notify_only`): si se libera Y,
  solo se avisa; el cambio lo decide el usuario con un botón.
Termina 1 h antes de Y, o de la primera de las dos.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

from gymbot.domain.models import Account
from gymbot.domain.rules import Kind, evaluate
from gymbot.domain.schedule import watch_deadline
from gymbot.domain.timeutil import before, local_date, same_instant, seconds_between
from gymbot.usc import DryRunStop, SlotFull, USCClient, USCError


@dataclass(frozen=True)
class Watch:
    wanted: datetime
    held: datetime | None = None  # franja que se tiene mientras tanto
    notify_only: bool = False  # al liberarse, avisar en vez de cambiar
    wanted_end: datetime | None = None
    held_ref: str | None = None  # numeración de la reserva que se tiene (para no tocar otra)

    @property
    def deadline(self) -> datetime:
        return watch_deadline(self.wanted, self.held, self.wanted_end)


class WatchResult(Enum):
    BOOKED = "booked"
    CHANGED = "changed"
    AVAILABLE = "available"  # hay plaza; solo se avisa (notify_only)
    EXPIRED = "expired"  # terminó sin éxito
    DROPPED = "dropped"  # dejó de tener sentido (fuera del abono, penalización…)
    FAILED = "failed"
    SIMULATED = "simulated"  # AUTO_DRY_RUN: habría reservado o cambiado


@dataclass(frozen=True)
class WatchEvent:
    watch: Watch
    result: WatchResult
    detail: str | None = None


class Watches:
    """Una vigilancia por fecha."""

    def __init__(self) -> None:
        self._items: list[Watch] = []

    def __len__(self) -> int:
        return len(self._items)

    def items(self) -> list[Watch]:
        return sorted(self._items, key=lambda w: w.wanted.timestamp())

    def add(self, watch: Watch) -> None:
        day = local_date(watch.wanted)
        self._items = [w for w in self._items if local_date(w.wanted) != day] + [watch]

    def remove(self, watch: Watch) -> None:
        self._items.remove(watch)

    def get_day(self, day) -> Watch | None:
        return next((w for w in self._items if local_date(w.wanted) == day), None)

    def remove_if_present(self, watch: Watch) -> bool:
        """Quita ese objeto exacto si sigue vigilándose."""
        if any(w is watch for w in self._items):
            self._items = [w for w in self._items if w is not watch]
            return True
        return False

    def pop_day(self, day) -> Watch | None:
        match = next((w for w in self._items if local_date(w.wanted) == day), None)
        if match is not None:
            self._items.remove(match)
        return match

    def pop_weekday(self, weekday: int) -> Watch | None:
        match = next((w for w in self.items() if local_date(w.wanted).weekday() == weekday), None)
        if match is not None:
            self._items.remove(match)
        return match


async def check_watches(
    client: USCClient, watches: Watches, now: datetime, confirm_within: timedelta | None = None
) -> list[WatchEvent]:
    """Una pasada por todas las vigilancias: una consulta de cuadrante por vigilancia.

    Nunca reserva sola una sesión ya empezada; tampoco una que empieza antes de
    `confirm_within` (modo seguro). En esos casos avisa (AVAILABLE) y el usuario decide.
    """
    events: list[WatchEvent] = []
    account: Account | None = None
    for watch in watches.items():
        if not before(now, watch.deadline):
            watches.remove(watch)
            events.append(WatchEvent(watch, WatchResult.EXPIRED))
            continue

        slots = await client.get_slots(local_date(watch.wanted))
        slot = next((s for s in slots if same_instant(s.start, watch.wanted)), None)
        if slot is None or slot.is_full:
            continue
        lead = seconds_between(now, watch.wanted)
        too_close = confirm_within is not None and lead < confirm_within.total_seconds()
        if watch.notify_only or lead <= 0 or too_close:
            watches.remove(watch)
            events.append(WatchEvent(watch, WatchResult.AVAILABLE))
            continue

        if account is None:
            account = await client.get_account()
        decision = evaluate(watch.wanted, slots, account, now)
        try:
            if decision.kind is Kind.CHANGE:
                # Solo se cambia la reserva que se tenía al apuntar la vigilancia (fecha, hora y
                # numeración). Si es otra (se cambió o se hizo a mano), no se toca nada y se avisa.
                existing = decision.existing
                if watch.held is None or not same_instant(existing.start, watch.held) or (
                        watch.held_ref is not None and existing.ref != watch.held_ref):
                    watches.remove(watch)
                    events.append(WatchEvent(watch, WatchResult.DROPPED, f"ese día ya tienes otra reserva ({existing.start:%H:%M}) que yo no esperaba; no la toco"))
                    continue
                await client.change(existing, watch.wanted)
                result = WatchResult.CHANGED
            elif decision.kind is Kind.BOOK:
                await client.book(watch.wanted)
                result = WatchResult.BOOKED
            elif decision.kind is Kind.QUEUE:
                continue  # hay plaza pero el tope está lleno: se sigue vigilando
            elif decision.kind is Kind.ALREADY_BOOKED:
                result = WatchResult.BOOKED
            else:
                watches.remove(watch)
                events.append(WatchEvent(watch, WatchResult.DROPPED, decision.kind.value))
                continue
        except SlotFull:
            continue  # alguien la cogió antes: se sigue vigilando
        except DryRunStop as exc:
            watches.remove(watch)
            events.append(WatchEvent(watch, WatchResult.SIMULATED, str(exc)))
            continue
        except USCError as exc:
            watches.remove(watch)
            events.append(WatchEvent(watch, WatchResult.FAILED, str(exc)))
            continue

        watches.remove(watch)
        account = None  # cambió: se vuelve a leer si hace falta
        events.append(WatchEvent(watch, result))
    return events

