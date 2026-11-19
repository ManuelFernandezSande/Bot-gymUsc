"""Estado y registros en SQLite (modo WAL: `gymbot datos` puede leer mientras el bot escribe).

Estado que sobrevive a reinicios: cola, vigilancias, modo seguro, «Sí, voy» y contadores.
Registros: cada consulta de disponibilidad y cada evento.
Las fechas se guardan en ISO con zona y se leen de vuelta en Europe/Madrid.
"""

from __future__ import annotations

import csv
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Iterable

from gymbot.domain.models import Slot
from gymbot.domain.queue import QueueItem
from gymbot.domain.rules import QueueReason
from gymbot.domain.timeutil import TZ
from gymbot.domain.watch import Watch

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS queue (start TEXT PRIMARY KEY, reasons TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watches (
    wanted TEXT PRIMARY KEY, held TEXT, notify_only INTEGER NOT NULL, wanted_end TEXT, held_ref TEXT
);
CREATE TABLE IF NOT EXISTS attending (start TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS checks (
    at TEXT NOT NULL, day TEXT NOT NULL, slot TEXT NOT NULL,
    occupied INTEGER, capacity INTEGER, free INTEGER, full INTEGER NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (at TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS page_loads (day TEXT PRIMARY KEY, count INTEGER NOT NULL);
"""


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(TZ).isoformat()


def _dt(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text).astimezone(TZ)


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        if str(path) != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)
        # Migración: bases creadas antes de guardar la numeración de la reserva vigilada.
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(watches)")}
        if "held_ref" not in columns:
            self.db.execute("ALTER TABLE watches ADD COLUMN held_ref TEXT")

    def close(self) -> None:
        self.db.close()

    # --- Ajustes sueltos ---

    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, value))

    # --- Estado: se guarda entero (son pocas filas) en una transacción ---

    def save_state(self, queue: Iterable[QueueItem], watches: Iterable[Watch], attending: Iterable[float]) -> None:
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("DELETE FROM queue")
            self.db.executemany("INSERT INTO queue VALUES(?, ?)",
                                [(_iso(i.start), ",".join(r.value for r in i.reasons)) for i in queue])
            self.db.execute("DELETE FROM watches")
            self.db.executemany("INSERT INTO watches VALUES(?, ?, ?, ?, ?)",
                                [(_iso(w.wanted), _iso(w.held), int(w.notify_only), _iso(w.wanted_end), w.held_ref)
                                 for w in watches])
            self.db.execute("DELETE FROM attending")
            self.db.executemany("INSERT INTO attending VALUES(?)",
                                [(_iso(datetime.fromtimestamp(ts, TZ)),) for ts in attending])

    def load_queue(self) -> list[QueueItem]:
        rows = self.db.execute("SELECT start, reasons FROM queue ORDER BY start").fetchall()
        return [QueueItem(_dt(s), tuple(QueueReason(r) for r in reasons.split(",") if r)) for s, reasons in rows]

    def load_watches(self) -> list[Watch]:
        rows = self.db.execute("SELECT wanted, held, notify_only, wanted_end, held_ref FROM watches ORDER BY wanted").fetchall()
        return [Watch(_dt(w), _dt(h), bool(n), _dt(e), r) for w, h, n, e, r in rows]

    def load_attending(self) -> set[float]:
        return {_dt(s).timestamp() for (s,) in self.db.execute("SELECT start FROM attending")}

    # --- Registros ---

    def log_check(self, at: datetime, slots: Iterable[Slot], reason: str, day: date | None = None) -> None:
        rows = [(_iso(at), s.start.astimezone(TZ).date().isoformat(), s.start.astimezone(TZ).strftime("%H:%M"),
                 s.occupied, s.capacity, s.free, int(s.is_full), reason) for s in slots]
        if not rows and day is not None:
            rows = [(_iso(at), day.isoformat(), "", None, None, None, 0, reason + " (sin franjas)")]
        self.db.executemany("INSERT INTO checks VALUES(?, ?, ?, ?, ?, ?, ?, ?)", rows)

    def log_event(self, at: datetime, kind: str, detail: str) -> None:
        self.db.execute("INSERT INTO events VALUES(?, ?, ?)", (_iso(at), kind, detail))

    def count_page_load(self, day: date, n: int = 1) -> int:
        self.db.execute("INSERT INTO page_loads VALUES(?, ?) ON CONFLICT(day) DO UPDATE SET count = count + excluded.count",
                        (day.isoformat(), n))
        return self.page_loads(day)

    def page_loads(self, day: date) -> int:
        row = self.db.execute("SELECT count FROM page_loads WHERE day = ?", (day.isoformat(),)).fetchone()
        return row[0] if row else 0

    # --- Exportación ---

    def export_csv(self, out_dir: Path) -> list[Path]:
        out_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for table in ("checks", "events", "page_loads"):
            cursor = self.db.execute(f"SELECT * FROM {table} ORDER BY 1")
            path = out_dir / f"{table}.csv"
            with path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow([c[0] for c in cursor.description])
                writer.writerows(cursor.fetchall())
            paths.append(path)
        return paths
