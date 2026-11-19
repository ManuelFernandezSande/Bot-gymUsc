"""Cola de peticiones que todavía no se pueden reservar.

Una petición por fecha; se procesa por orden de fecha. La persistencia en SQLite
llega en la fase 5: aquí solo está la lógica.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from gymbot.domain.rules import QueueReason
from gymbot.domain.timeutil import local_date


@dataclass(frozen=True)
class QueueItem:
    start: datetime
    reasons: tuple[QueueReason, ...]


class Queue:
    def __init__(self) -> None:
        self._items: list[QueueItem] = []

    def __len__(self) -> int:
        return len(self._items)

    def items(self) -> list[QueueItem]:
        return sorted(self._items, key=lambda i: i.start.timestamp())

    def add(self, start: datetime, reasons: tuple[QueueReason, ...]) -> QueueItem:
        """Añade la petición; si ya había una para esa fecha, la sustituye."""
        self.discard(start)
        item = QueueItem(start, reasons)
        self._items.append(item)
        return item

    def discard(self, start: datetime) -> QueueItem | None:
        """Quita la petición de esa fecha, si la hay, y la devuelve."""
        day = local_date(start)
        match = next((i for i in self._items if local_date(i.start) == day), None)
        if match is not None:
            self._items.remove(match)
        return match

    def get_day(self, day) -> QueueItem | None:
        return next((i for i in self._items if local_date(i.start) == day), None)

    def remove(self, item: QueueItem) -> bool:
        """Quita ese objeto exacto si sigue en la cola."""
        if any(i is item for i in self._items):
            self._items = [i for i in self._items if i is not item]
            return True
        return False

    def pop_weekday(self, weekday: int) -> QueueItem | None:
        """Quita la petición más próxima de ese día de la semana (comando «quita»)."""
        match = next((i for i in self.items() if local_date(i.start).weekday() == weekday), None)
        if match is not None:
            self._items.remove(match)
        return match
