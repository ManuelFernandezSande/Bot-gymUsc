"""Lógica del bot, independiente de Telegram: texto o botón dentro, respuestas fuera.

Botones:
- Telegram limita `callback_data` a 64 bytes: el botón solo lleva un id corto y
  la acción vive aquí (`ActionStore`).
- Cada botón es de un solo uso y anula a sus hermanos del mismo mensaje: una
  doble pulsación o pulsar otra opción después no hace nada.
- Al pulsarse se revalida todo contra el estado actual (plazos, reservas).
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Awaitable, Callable, Sequence

from gymbot import messages as msg
from gymbot.domain.booking import Outcome, Result, drain_queue, execute, reserve_starts
from gymbot.domain.dates import resolve
from gymbot.domain.models import Account
from gymbot.domain.parser import (
    BOOKINGS,
    QUEUE,
    WATCHES,
    HelpCmd,
    InvalidCmd,
    ListCmd,
    RemoveCmd,
    ReserveCmd,
    SafeModeCmd,
    SlotsCmd,
    StatusCmd,
    WatchCmd,
    normalize,
    parse,
    parse_day,
    parse_hour,
)
from gymbot.domain.queue import Queue
from gymbot.domain.rules import Decision, Kind, booking_on, evaluate, same_booking
from gymbot.domain.schedule import (
    AUTO_CANCEL_BEFORE,
    CANCEL_MARGIN,
    DEFAULT_SLOT_LENGTH,
    auto_cancel_time,
    can_cancel,
    cancel_deadline,
    watch_deadline,
)
from gymbot.domain.timeutil import TZ, before, local, local_date, same_instant, seconds_between, shift
from gymbot.domain.watch import Watch, Watches, WatchResult, check_watches
from gymbot.fake_usc import FakeUSC
from gymbot.store import Store
from gymbot.usc import (
    DryRunStop,
    FatalUSCError,
    LoginFailed,
    PaymentRequired,
    TooLate,
    UncertainOutcome,
    USCClient,
    USCError,
)

CALLBACK_PREFIX = "a:"
MAX_CALLBACK_BYTES = 64
MAX_STORED_GROUPS = 200


@dataclass(frozen=True)
class Button:
    text: str
    data: str


@dataclass(frozen=True)
class Reply:
    text: str
    buttons: tuple[tuple[Button, ...], ...] = ()


class ActionKind(Enum):
    WAIT = "wait"  # vigilar `start`, manteniendo `other` si lo hay
    TAKE = "take"  # reservar (o cambiar a) `start`; si hay `other`, vigilarla después
    NOTHING = "nothing"
    CANCEL_ASK = "cancel_ask"  # botón «Anular» del recordatorio: pide confirmación
    CANCEL_YES = "cancel_yes"
    CANCEL_NO = "cancel_no"
    ATTEND = "attend"  # modo seguro: «Sí, voy»
    REMOVE_QUEUE = "remove_queue"  # «quitar reserva» de un día que solo está en cola
    REMOVE_WATCH = "remove_watch"  # … o solo en vigilancia


@dataclass(frozen=True)
class Action:
    kind: ActionKind
    start: datetime | None = None
    other: datetime | None = None
    expires: datetime | None = None
    ref: str | None = None  # numeración de la entrada (anular solo esa)


class ActionStore:
    def __init__(self) -> None:
        self._actions: dict[str, tuple[str, Action]] = {}  # id → (grupo, acción)
        self._groups: dict[str, list[str]] = {}  # grupo → ids, en orden de creación

    def __len__(self) -> int:
        return len(self._actions)

    def buttons(self, rows: Sequence[Sequence[tuple[str, Action]]]) -> tuple[tuple[Button, ...], ...]:
        """Registra un grupo de acciones (un mensaje) y devuelve sus botones."""
        group = secrets.token_urlsafe(6)
        ids: list[str] = []
        out = []
        for row in rows:
            out_row = []
            for text, action in row:
                action_id = secrets.token_urlsafe(6)
                self._actions[action_id] = (group, action)
                ids.append(action_id)
                data = CALLBACK_PREFIX + action_id
                assert len(data.encode()) <= MAX_CALLBACK_BYTES
                out_row.append(Button(text, data))
            out.append(tuple(out_row))
        self._groups[group] = ids
        while len(self._groups) > MAX_STORED_GROUPS:
            self._drop(next(iter(self._groups)))
        return tuple(out)

    def take(self, action_id: str) -> Action | None:
        """Devuelve la acción y borra todo su grupo. None si ya no existe."""
        entry = self._actions.get(action_id)
        if entry is None:
            return None
        group, action = entry
        self._drop(group)
        return action

    def _drop(self, group: str) -> None:
        for action_id in self._groups.pop(group, []):
            self._actions.pop(action_id, None)


class GymBot:
    def __init__(self, client: USCClient, clock: Callable[[], datetime], *, sim: FakeUSC | None = None,
                 automation: bool | None = None, store: Store | None = None, auto_dry_run: bool = False) -> None:
        self.store = store
        self.auto_dry_run = auto_dry_run  # lo automático, en simulacro (si el cliente lo admite)
        self.cancel_failed = False  # la última anulación falló por la web: el programador reintenta
        self.on_bookings_changed: Callable[[], None] | None = None  # el programador reprograma avisos
        self.reason = "orden"  # motivo de las consultas de plazas que se registren
        self.client = _Recorder(client, store, clock, lambda: self.reason) if store is not None else client
        self.clock = clock
        self.sim = sim  # solo en modo simulado; sin él, los comandos «sim» no existen
        # Vigilancias, cola, recordatorios y modo seguro necesitan las rondas automáticas de la
        # fase 5. Hasta entonces solo existen en simulado: en real, mejor no apuntarlas que
        # apuntarlas sin que hagan nada.
        self.automation = (sim is not None) if automation is None else automation
        self.queue = Queue()
        self.watches = Watches()
        self.actions = ActionStore()
        self.lock = asyncio.Lock()  # una operación web a la vez
        self.paused: str | None = None
        # Modo seguro (apagado por defecto): pregunta 2 h antes y anula si no confirma;
        # y no reserva solo nada que empiece antes de AUTO_CANCEL_BEFORE.
        self.safe_mode = False
        self.attending: set[float] = set()  # sesiones (timestamp) en las que dijo «Voy»
        if store is not None:
            for item in store.load_queue():
                self.queue.add(item.start, item.reasons)
            for watch in store.load_watches():
                self.watches.add(watch)
            self.attending = store.load_attending()
            self.safe_mode = store.get("safe_mode", "0") == "1"

    # --- Persistencia y registros ---

    def _persist(self) -> None:
        if self.store is not None:
            self.store.save_state(self.queue.items(), self.watches.items(), self.attending)
            self.store.set("safe_mode", "1" if self.safe_mode else "0")

    def log(self, kind: str, detail: str) -> None:
        if self.store is not None:
            self.store.log_event(self.clock(), kind, detail)

    def _changed(self) -> None:
        if self.on_bookings_changed is not None:
            self.on_bookings_changed()

    def _record(self, outcomes: Sequence[Outcome]) -> None:
        if any(o.result in (Result.BOOKED, Result.CHANGED, Result.UNCERTAIN) for o in outcomes):
            self._changed()
        for o in outcomes:
            if o.result not in (Result.REJECTED, Result.NOTHING, Result.NEEDS_CHOICE):
                self.log(o.result.value, f"{o.start:%d/%m/%Y %H:%M}" + (f" | {o.error}" if o.error else ""))

    # --- Entradas ---

    async def handle_text(self, text: str) -> list[Reply]:
        try:
            return await self._handle_text(text)
        finally:
            self._persist()

    async def _handle_text(self, text: str) -> list[Reply]:
        words = text.split()
        if self.sim is not None and words and normalize(words[0].lstrip("/").split("@", 1)[0]) == "sim":
            return await self._sim(words[1:])

        cmd = parse(text)
        if isinstance(cmd, (ReserveCmd, WatchCmd)):
            replies = [Reply("⚠️ " + "\n⚠️ ".join(cmd.errors))] if cmd.errors else []
            if cmd.requests:
                now = self.clock()
                today = local_date(now)
                starts = [resolve(r.weekday, r.at, now) for r in cmd.requests]
                # Pidió hoy, pero esa franja ya empezó: se resolvió a la semana que viene.
                moved = {
                    s.timestamp() for r, s in zip(cmd.requests, starts)
                    if r.weekday == today.weekday() and local_date(s) != today
                }
                if isinstance(cmd, ReserveCmd):
                    replies += await self._web(lambda: self._reserve(starts, moved))
                elif not self.automation:
                    replies.append(Reply(msg.NOT_YET_WATCH))
                else:
                    replies += await self._web(lambda: self._watch(starts, moved))
            return replies
        if isinstance(cmd, SlotsCmd):
            return await self._web(lambda: self._slots(cmd.weekday))
        if isinstance(cmd, ListCmd):
            if cmd.what == BOOKINGS:
                return await self._web(self._bookings)
            if cmd.what == WATCHES:
                return [Reply(msg.watches_list(self.watches.items()))]
            return [Reply(msg.queue_list(self.queue.items()))]
        if isinstance(cmd, RemoveCmd):
            if cmd.what == BOOKINGS:
                return await self._web(lambda: self._cancel_prompt(weekday=cmd.weekday))
            return [self._remove(cmd.what, cmd.weekday)]
        if isinstance(cmd, SafeModeCmd):
            if not self.automation:
                return [Reply(msg.NOT_YET_SAFE_MODE)]
            if cmd.enabled is not None:
                self.safe_mode = cmd.enabled
            return [Reply(msg.safe_mode(self.safe_mode))]
        if isinstance(cmd, StatusCmd):
            return await self._web(self._status)
        if isinstance(cmd, HelpCmd):
            return [Reply(msg.HELP + (msg.SIM_HELP if self.sim is not None else "")
                          + ("" if self.automation else msg.REAL_MODE_NOTE))]
        assert isinstance(cmd, InvalidCmd)
        return [Reply(cmd.message)]

    async def handle_button(self, data: str) -> list[Reply]:
        try:
            return await self._handle_button(data)
        finally:
            self._persist()

    async def _handle_button(self, data: str) -> list[Reply]:
        if not data.startswith(CALLBACK_PREFIX):
            return [Reply("Ese botón no es válido.")]
        action = self.actions.take(data[len(CALLBACK_PREFIX):])
        if action is None:
            return [Reply("Ese botón ya no vale: ya se usó o es de un mensaje antiguo.")]
        if action.expires is not None and not before(self.clock(), action.expires):
            return [Reply("Ese botón ha caducado.")]

        if action.kind is ActionKind.NOTHING:
            return [Reply("Vale, no hago nada.")]
        if action.kind is ActionKind.CANCEL_NO:
            return [Reply("Vale, la mantengo.")]
        if action.kind is ActionKind.ATTEND:
            self.attending.add(action.start.timestamp())
            return [Reply(f"👍 Perfecto, mantengo {msg.fmt_slot(action.start)}.")]
        if action.kind is ActionKind.REMOVE_QUEUE:
            item = self.queue.discard(action.start)
            return [Reply(f"🗑️ Saco {msg.fmt_slot(item.start)} de la cola." if item else "Ya no estaba en la cola.")]
        if action.kind is ActionKind.REMOVE_WATCH:
            watch = self.watches.pop_day(local_date(action.start))
            return [Reply(f"👋 Dejo de vigilar {msg.fmt_slot(watch.wanted)}." if watch else "Ya no lo estaba vigilando.")]
        if action.kind is ActionKind.WAIT:
            return [self._start_watch(Watch(action.start, action.other))]
        if action.kind is ActionKind.TAKE:
            return await self._web(lambda: self._take(action.start, action.other))
        if action.kind is ActionKind.CANCEL_ASK:
            return await self._web(lambda: self._cancel_prompt(start=action.start))
        if action.kind is ActionKind.CANCEL_YES:
            return await self._web(lambda: self._cancel(action.start, ref=action.ref))
        raise AssertionError(action.kind)

    # --- Avisos de cada sesión (los programará la fase 5) ---

    def session_notice(self, start: datetime, ref: str | None = None) -> Reply:
        """Aviso 2 h antes. Con modo seguro, pregunta si va; si no, recordatorio con «Anular»."""
        if self.safe_mode:
            deadline = auto_cancel_time(start)
            buttons = self.actions.buttons([
                [("Sí, voy", Action(ActionKind.ATTEND, start, expires=deadline))],
                [("No voy: anúlala", Action(ActionKind.CANCEL_YES, start, expires=cancel_deadline(start), ref=ref))],
            ])
            return Reply(msg.attendance_question(start), buttons)
        buttons = self.actions.buttons([[("Anular", Action(ActionKind.CANCEL_ASK, start, expires=cancel_deadline(start)))]])
        return Reply(msg.reminder(start), buttons)

    async def auto_cancel_due(self, start: datetime, ref: str | None = None) -> list[Reply]:
        """A falta de 1 h 15: si el modo seguro sigue activo y no dijo «Sí, voy», anula.

        Solo la entrada que se preguntó (fecha, hora y numeración), releída justo antes.
        """
        if not self.safe_mode or start.timestamp() in self.attending:
            return []
        # Fallida hasta que _cancel llegue a ejecutarse: si la web falla al abrirse (antes de
        # la operación), el programador también tiene que reintentar.
        self.cancel_failed = True
        return await self._automatic("modo seguro", lambda: self._cancel(start, auto=True, ref=ref))

    @property
    def confirm_within(self):
        """Margen por debajo del cual nada se reserva solo (solo en modo seguro)."""
        return AUTO_CANCEL_BEFORE if self.safe_mode else None

    async def run_watches(self) -> list[Reply]:
        return await self._automatic("vigilancia", self._check_watches)

    async def run_queue(self) -> list[Reply]:
        return await self._automatic("cola", self._drain)

    async def fetch_account(self) -> tuple[Account | None, list[Reply]]:
        """Lectura de la cuenta para el programador. (None, avisos) si no se pudo."""
        result: list[Account] = []

        async def read() -> list[Reply]:
            result.append(await self.client.get_account())
            return []

        self.reason = "lectura diaria"
        try:
            replies = await self._web(read)
        finally:
            self.reason = "orden"
        return (result[0] if result else None), replies

    async def _automatic(self, reason: str, operation) -> list[Reply]:
        """Lo que el bot hace solo. Con AUTO_DRY_RUN, en simulacro aunque las órdenes sean reales."""
        self.reason = reason
        forced = getattr(self.client, "forced_dry", None) if self.auto_dry_run else None
        try:
            async with (forced() if forced is not None else contextlib.nullcontext()):
                return await self._web(operation)
        finally:
            self.reason = "orden"
            self._persist()

    # --- Web: lock, pausa y errores fatales ---

    async def _web(self, operation: Callable[[], Awaitable[list[Reply]]]) -> list[Reply]:
        if self.paused is not None:
            return [Reply(f"🛑 Estoy en pausa: {self.paused} No hago nada en la web hasta que me reinicies.")]
        async with self.lock:
            # Un solo navegador para toda la orden (si el cliente lo admite) y cerrado al acabar.
            batch = getattr(self.client, "batch", None)
            try:
                async with (batch() if batch is not None else contextlib.nullcontext()):
                    return await operation()
            except FatalUSCError as exc:
                self.paused = _fatal_reason(exc)
                self.log("pausa", f"{type(exc).__name__}: {exc}")
                return [Reply(f"🛑 {self.paused} Pauso todo lo automático y no hago nada más en la web.")]
            except USCError as exc:
                self.log("error_web", f"{self.reason}: {type(exc).__name__}: {exc}")
                return [Reply(f"⚠️ La web no respondió como esperaba: {exc}")]

    # --- Operaciones ---

    async def _reserve(self, starts: list[datetime], moved: set[float] = frozenset()) -> list[Reply]:
        """«reserva». Llena y con otra hora ese día: vigila y cambia sola (sin botones)."""
        replies = []
        if moved:
            starts, replies = await self._split_in_progress(starts, moved)
        before_ = {s.timestamp(): self._snapshot(local_date(s)) for s in starts}
        outcomes, account = await reserve_starts(self.client, self.queue, starts, self.clock())
        self._record(outcomes)
        for o in outcomes:
            d = o.decision
            if o.result is Result.NEEDS_CHOICE and d.kind is Kind.FULL and d.action is Kind.CHANGE:
                if self.automation:
                    watch = Watch(o.start, d.existing.start, wanted_end=d.slot.end, held_ref=d.existing.ref)
                    reply = Reply(msg.full(o.start) + " " + self._start_watch(watch).text)
                else:
                    reply = Reply(msg.full(o.start) + f" Mantengo tu {msg.hhmm(d.existing.start)}. " + msg.NOT_YET_AUTO)
            elif o.result is Result.QUEUED and not self.automation:
                self.queue.discard(o.start)  # sin rondas automáticas, la cola no haría nada
                reply = Reply(msg.not_queued(o.start, o.decision.reasons, len(account.bookings), o.error))
            else:
                reply = self._outcome_reply(o, account)
            accepted = o.result not in (Result.REJECTED, Result.FAILED)
            gone = self._supersede(before_[o.start.timestamp()], o.start) if accepted else []
            replies.append(self._annotate(reply, o.start, moved, gone))
        return replies

    async def _watch(self, starts: list[datetime], moved: set[float] = frozenset()) -> list[Reply]:
        """«vigilar». Sin reserva ese día: la reserva en cuanto haya plaza.

        Con otra hora reservada ese día nunca cambia sola: avisa con un botón.
        """
        before_ = {s.timestamp(): self._snapshot(local_date(s)) for s in starts}
        now = self.clock()
        account = await self.client.get_account()
        replies = []
        for start in sorted(starts, key=lambda s: s.timestamp()):
            slots = await self.client.get_slots(local_date(start))
            d = evaluate(start, slots, account, now)
            if d.kind is Kind.CHANGE:
                reply, accepted = self._available_reply(start, d.existing.start), True
            elif d.kind is Kind.FULL:
                held = d.existing.start if d.action is Kind.CHANGE else None
                watch = Watch(start, held, notify_only=held is not None, wanted_end=d.slot.end,
                              held_ref=d.existing.ref if held is not None else None)
                reply = self._start_watch(watch)
                accepted = self.watches.get_day(local_date(start)) is watch
            else:
                outcome, account = await execute(self.client, self.queue, d, account, now)
                self._record([outcome])
                reply = self._outcome_reply(outcome, account)
                accepted = outcome.result not in (Result.REJECTED, Result.FAILED)
            gone = self._supersede(before_[start.timestamp()], start) if accepted else []
            replies.append(self._annotate(reply, start, moved, gone))
        return replies

    def _snapshot(self, day) -> tuple:
        return self.queue.get_day(day), self.watches.get_day(day)

    def _supersede(self, snapshot: tuple, start: datetime) -> list[str]:
        """La orden nueva sustituye a lo que hubiera ese día. Devuelve lo sustituido a otra hora.

        Lo anterior puede seguir ahí (se quita) o haberlo reemplazado ya la cola o la
        vigilancia nueva del mismo día; en ambos casos se avisa si era otra hora.
        """
        item, watch = snapshot
        gone = []
        if item is not None:
            self.queue.remove(item)
            if not same_instant(item.start, start):
                gone.append(f"la cola de las {msg.hhmm(item.start)}")
        if watch is not None:
            self.watches.remove_if_present(watch)
            if not same_instant(watch.wanted, start):
                gone.append(f"la vigilancia de las {msg.hhmm(watch.wanted)}")
        return gone

    def _clear_day(self, day) -> list[str]:
        """Quita lo que hubiera en cola y vigilancia ese día. Devuelve qué era."""
        gone = []
        item = self.queue.discard(local(day, datetime.min.time()))
        if item is not None:
            gone.append(f"la cola de las {msg.hhmm(item.start)}")
        watch = self.watches.pop_day(day)
        if watch is not None:
            gone.append(f"la vigilancia de las {msg.hhmm(watch.wanted)}")
        return gone

    def _annotate(self, reply: Reply, start: datetime, moved: set[float], gone: list[str]) -> Reply:
        notes = []
        if start.timestamp() in moved:
            notes.append(msg.NEXT_WEEK)
        if gone:
            notes.append(msg.replaced(" y ".join(gone)))
        if not notes:
            return reply
        return Reply(reply.text + " " + " ".join(notes), reply.buttons)

    def _available_reply(self, wanted: datetime, held: datetime | None = None, wanted_end: datetime | None = None) -> Reply:
        """Hay plaza pero no se hace solo: el usuario decide con un botón.

        Con `held`: vigilar con otra reserva ese día (nunca cambia solo).
        Sin `held`: la sesión ya empezó o empieza demasiado pronto (modo seguro).
        """
        deadline = watch_deadline(wanted, held, wanted_end)
        if held is not None:
            text, label = msg.available(wanted, held), f"Cambiar a {msg.hhmm(wanted)}"
        else:
            end = wanted_end or shift(wanted, DEFAULT_SLOT_LENGTH)
            text, label = msg.available_late(wanted, end, self.clock()), "Reservar"
        buttons = self.actions.buttons([
            [(label, Action(ActionKind.TAKE, wanted, expires=deadline))],
            [("No", Action(ActionKind.NOTHING))],
        ])
        return Reply(text, buttons)

    async def _split_in_progress(self, starts: list[datetime], moved: set[float]) -> tuple[list[datetime], list[Reply]]:
        """Pidió hoy una franja ya empezada pero no terminada: no se reserva sin confirmar."""
        now = self.clock()
        today = local_date(now)
        today_slots = await self.client.get_slots(today)
        keep, replies = [], []
        for start in starts:
            slot = None
            if start.timestamp() in moved:
                wanted_today = local(today, start.astimezone(TZ).time())
                slot = next((s for s in today_slots if same_instant(s.start, wanted_today)), None)
            if slot is None or not before(now, slot.end):
                keep.append(start)
                continue
            buttons = self.actions.buttons([
                [("Sí, la de hoy", Action(ActionKind.TAKE, slot.start, expires=slot.end))],
                [(f"La del {msg.fmt_day(start).lower()}", Action(ActionKind.TAKE, start, expires=start))],
                [("Nada", Action(ActionKind.NOTHING))],
            ])
            replies.append(Reply(msg.in_progress(slot.start, slot.end, now), buttons))
        return keep, replies

    async def _take(self, start: datetime, then_watch: datetime | None) -> list[Reply]:
        # allow_started: los botones que llevan aquí caducan antes de que deje de tener sentido.
        outcomes, account = await reserve_starts(self.client, self.queue, [start], self.clock(), allow_started=True)
        self._record(outcomes)
        replies = [self._outcome_reply(o, account) for o in outcomes]
        if then_watch is not None and outcomes[0].result in (Result.BOOKED, Result.CHANGED):
            held_ref = outcomes[0].booking.ref if outcomes[0].booking is not None else None
            replies.append(self._start_watch(Watch(then_watch, held=start, held_ref=held_ref)))
        return replies

    async def _slots(self, weekday: int) -> list[Reply]:
        now = self.clock()
        today = local_date(now)
        day = today + timedelta(days=(weekday - today.weekday()) % 7)
        slots = [s for s in await self.client.get_slots(day) if before(now, s.start)]
        if day == today and not slots:
            day += timedelta(days=7)  # hoy ya pasaron todas: la semana que viene
            slots = await self.client.get_slots(day)
        account = await self.client.get_account()
        mine = next((b.start for b in account.bookings if local_date(b.start) == day), None)
        return [Reply(msg.slots_list(day, slots, mine))]

    async def _drain(self) -> list[Reply]:
        outcomes, account = await drain_queue(self.client, self.queue, self.clock(), self.confirm_within)
        self._record(outcomes)
        return [self._outcome_reply(o, account) for o in outcomes]

    async def _check_watches(self) -> list[Reply]:
        events = await check_watches(self.client, self.watches, self.clock(), self.confirm_within)
        for e in events:
            self.log(f"vigilancia_{e.result.value}", f"{e.watch.wanted:%d/%m/%Y %H:%M}" + (f" | {e.detail}" if e.detail else ""))
        return [
            self._available_reply(e.watch.wanted, e.watch.held, e.watch.wanted_end)
            if e.result is WatchResult.AVAILABLE else Reply(msg.watch_event(e))
            for e in events
        ]

    async def _bookings(self) -> list[Reply]:
        return [Reply(msg.bookings_list(await self.client.get_account()))]

    async def _status(self) -> list[Reply]:
        return [Reply(msg.status(await self.client.get_account(), self.safe_mode))]

    async def _cancel_prompt(self, *, weekday: int | None = None, start: datetime | None = None) -> list[Reply]:
        account = await self.client.get_account()
        now = self.clock()
        if weekday is not None:
            booking = next((b for b in account.bookings if local_date(b.start).weekday() == weekday), None)
            if booking is None:
                return [self._not_booked(weekday)]
        else:
            booking = next((b for b in account.bookings if same_instant(b.start, start)), None)
            if booking is None:
                return [Reply("Esa reserva ya no está pendiente.")]
        if not can_cancel(now, booking.start):
            return [Reply(f"⌛ Ya no se puede anular {msg.fmt_slot(booking.start)}: quedan menos de 1 h.")]
        deadline = cancel_deadline(booking.start)
        buttons = self.actions.buttons([
            [("Sí, anular", Action(ActionKind.CANCEL_YES, booking.start, expires=deadline))],
            [("No", Action(ActionKind.CANCEL_NO))],
        ])
        return [Reply(f"¿Anulo {msg.fmt_slot(booking.start)}?", buttons)]

    async def _cancel(self, start: datetime, auto: bool = False, ref: str | None = None) -> list[Reply]:
        self.cancel_failed = False
        try:
            return await self._cancel_once(start, auto, ref)
        except USCError:
            self.cancel_failed = True  # la web falló (no es un «no cuadra»): se puede reintentar
            raise

    async def _cancel_once(self, start: datetime, auto: bool, ref: str | None) -> list[Reply]:
        account = await self.client.get_account()  # relectura justo antes de actuar
        booking = same_booking(account, start, ref)
        if booking is None:
            if auto:
                self.log("anulacion_automatica_descartada", f"{start:%d/%m/%Y %H:%M} | ref {ref}")
                return [Reply(msg.auto_cancel_mismatch(start, account))]
            if ref is not None and booking_on(account, start) is not None:
                return [Reply(msg.cancel_mismatch(start))]
            return [Reply("Esa reserva ya no está pendiente.")]
        if not can_cancel(self.clock(), booking.start):
            return [Reply(f"⌛ Ya no se puede anular {msg.fmt_slot(start)}: quedan menos de 1 h.")]
        try:
            await self.client.cancel(booking)
        except DryRunStop as exc:
            return [Reply(f"🧪 Simulacro: {exc}. No he hecho nada.")]
        except UncertainOutcome as exc:
            return [Reply(msg.uncertain(str(exc), exc.account))]
        except TooLate:
            return [Reply(f"⌛ Ya no se puede anular {msg.fmt_slot(start)}: quedan menos de 1 h.")]
        except USCError as exc:
            self.cancel_failed = True
            return [Reply(f"⚠️ No se pudo anular {msg.fmt_slot(start)}: {exc}")]
        done = msg.auto_cancelled(start) if auto else f"🗑️ {msg.fmt_slot(start)} anulada."
        self.log("anulacion_automatica" if auto else "anulacion", f"{start:%d/%m/%Y %H:%M}")
        self._changed()
        # Al anular un día se olvida todo lo pendiente de ese día, para que nada lo vuelva a reservar.
        gone = self._clear_day(local_date(start))
        if gone:
            done += f" También quito {' y '.join(gone)}."
        # Se liberó un hueco: lo que haya en cola puede entrar ya.
        return [Reply(done)] + await self._drain()

    def _not_booked(self, weekday: int) -> Reply:
        """«quitar reserva» sin reserva ese día: si está en cola o vigilancia, ofrece quitarlo."""
        day_name = msg.DAY_NAMES[weekday].lower()
        item = next((i for i in self.queue.items() if local_date(i.start).weekday() == weekday), None)
        watch = next((w for w in self.watches.items() if local_date(w.wanted).weekday() == weekday), None)
        if item is None and watch is None:
            return Reply(f"No tienes ninguna reserva el {day_name}.")
        lines = [f"No tienes reserva el {day_name}, pero:"]
        rows = []
        if item is not None:
            lines.append(f"• {msg.fmt_slot(item.start)} está en la cola.")
            rows.append([("Quitar de la cola", Action(ActionKind.REMOVE_QUEUE, item.start))])
        if watch is not None:
            lines.append(f"• Estoy vigilando {msg.fmt_slot(watch.wanted)}.")
            rows.append([("Quitar vigilancia", Action(ActionKind.REMOVE_WATCH, watch.wanted))])
        rows.append([("No", Action(ActionKind.NOTHING))])
        return Reply(msg.NL.join(lines), self.actions.buttons(rows))

    def _remove(self, what: str, weekday: int) -> Reply:
        day_name = msg.DAY_NAMES[weekday].lower()
        if what == QUEUE:
            item = self.queue.pop_weekday(weekday)
            if item is None:
                return Reply(f"No hay nada del {day_name} en la cola.")
            return Reply(f"🗑️ Saco {msg.fmt_slot(item.start)} de la cola.")
        watch = self.watches.pop_weekday(weekday)
        if watch is None:
            return Reply(f"No estoy vigilando nada del {day_name}.")
        return Reply(f"👋 Dejo de vigilar {msg.fmt_slot(watch.wanted)}.")

    def _start_watch(self, watch: Watch) -> Reply:
        if not before(self.clock(), watch.deadline):
            return Reply(f"⌛ Ya no da tiempo a vigilar {msg.fmt_slot(watch.wanted)}: queda menos de 1 h.")
        self.watches.add(watch)
        return Reply(msg.watching(watch))

    # --- Respuestas ---

    def _outcome_reply(self, o: Outcome, account: Account | None) -> Reply:
        account = account or Account()
        if o.result in (Result.BOOKED, Result.CHANGED):
            text = msg.booked(o.start) if o.result is Result.BOOKED else msg.changed(o.decision.existing.start, o.start)
            left = seconds_between(self.clock(), o.start)
            if left < CANCEL_MARGIN.total_seconds():
                text += " " + msg.starts_soon(-(-int(left) // 60) if left > 0 else 0)  # minutos, redondeando hacia arriba
            return Reply(text)
        if o.result is Result.QUEUED:
            web = f" La web dice: «{o.error}»" if o.error else ""
            return Reply(msg.queued(o.start, o.decision.reasons, len(account.bookings)) + web)
        if o.result is Result.SIMULATED:
            return Reply(f"🧪 Simulacro: {o.error}. No he hecho nada.")
        if o.result is Result.UNCERTAIN:
            return Reply(msg.uncertain(o.error, account))
        if o.result is Result.FAILED:
            return Reply(f"⚠️ {msg.fmt_slot(o.start)}: no se pudo ({o.error}). No se ha hecho nada.")
        if o.result is Result.NEEDS_CHOICE and o.decision.kind is Kind.FULL:
            return self._full_reply(o.decision)
        if o.result is Result.NEEDS_CONFIRM:
            end = o.decision.slot.end if o.decision.slot else None
            return self._available_reply(o.start, wanted_end=end)
        if o.decision.kind in (Kind.BOOK, Kind.CHANGE, Kind.QUEUE, Kind.FULL):
            return Reply(f"⚠️ {msg.fmt_slot(o.start)}: no se pudo, inténtalo otra vez.")
        return Reply(msg.decision_text(o.decision, account))

    def _full_reply(self, d: Decision) -> Reply:
        now = self.clock()
        wanted = d.start
        held = d.existing.start if d.action is Kind.CHANGE else None
        rows: list[list[tuple[str, Action]]] = []
        deadline = watch_deadline(wanted, held)
        # «Esperar» y «… y cambiar si se libera» necesitan vigilancias: solo con automatización.
        if self.automation and before(now, deadline):
            label = f"Esperar a {msg.hhmm(wanted)}" + (f" (mantengo {msg.hhmm(held)})" if held else "")
            rows.append([(label, Action(ActionKind.WAIT, wanted, held, expires=deadline))])
        for alt in d.alternatives:
            verb = "Cambiar a" if held else "Coger"
            rows.append([(f"{verb} {msg.hhmm(alt.start)}{msg.free_label(alt)}", Action(ActionKind.TAKE, alt.start, expires=alt.start))])
            if self.automation and held is None and before(now, watch_deadline(wanted, alt.start)):
                label = f"Coger {msg.hhmm(alt.start)} y cambiar si se libera {msg.hhmm(wanted)}"
                rows.append([(label, Action(ActionKind.TAKE, alt.start, wanted, expires=alt.start))])
        rows.append([("Nada", Action(ActionKind.NOTHING))])
        text = msg.full(wanted) + (f" Tu reserva de las {msg.hhmm(held)} se mantiene." if held else "")
        return Reply(text, self.actions.buttons(rows))

    # --- Modo simulado ---

    async def _sim(self, args: list[str]) -> list[Reply]:
        assert self.sim is not None
        now = self.clock()
        sub = normalize(args[0]) if args else ""
        if sub in ("llena", "libera") and len(args) == 3:
            day, hour = parse_day(args[1]), parse_hour(args[2])
            if day is not None and hour is not None:
                start = resolve(day, hour, now)
                if sub == "llena":
                    self.sim.fill(start)
                    return [Reply(f"🧪 {msg.fmt_slot(start)}: llena.")]
                self.sim.set_occupied(start, self.sim.capacity - 1)
                return [Reply(f"🧪 {msg.fmt_slot(start)}: 1 plaza libre.")] + await self.run_watches()
        if sub == "pendientes" and len(args) == 2 and args[1].isdigit():
            return self._sim_pending(int(args[1])) + await self.run_queue()
        if sub in ("recordatorio", "sinrespuesta") and len(args) == 1:
            upcoming = sorted((b for b in self.sim.bookings if before(now, b.start)), key=lambda b: b.start.timestamp())
            if not upcoming:
                return [Reply("🧪 No tienes reservas pendientes.")]
            if sub == "recordatorio":
                return [self.session_notice(upcoming[0].start)]
            if not self.safe_mode:
                return [Reply("🧪 El modo seguro está apagado: no anulo nada.")]
            replies = await self.auto_cancel_due(upcoming[0].start)
            return replies or [Reply(f"🧪 Dijiste que vas: mantengo {msg.fmt_slot(upcoming[0].start)}.")]
        return [Reply(msg.SIM_HELP.strip())]

    def _sim_pending(self, n: int) -> list[Reply]:
        """Fija el número de pendientes: quita las más próximas o añade de relleno."""
        sim, now = self.sim, self.clock()
        bookings = sorted(sim.bookings, key=lambda b: b.start.timestamp())
        for b in bookings[: max(len(bookings) - n, 0)]:
            sim.bookings.remove(b)  # como si esa sesión ya hubiera pasado
        day = local_date(now)
        for _ in range(8):
            if len(sim.bookings) >= n:
                break
            taken = {local_date(b.start) for b in sim.bookings} | {local_date(i.start) for i in self.queue.items()}
            starts = [t for t in sim.schedule.get(day.weekday(), ()) if day not in sim.closed_days]
            future = [local(day, t) for t in starts if before(now, local(day, t))]
            if day not in taken and future:
                sim.add_booking(future[-1])
            day += timedelta(days=1)
        return [Reply(f"🧪 Ahora tienes {len(sim.bookings)} pendientes.")]


class _Recorder:
    """Envuelve el cliente para registrar cada consulta de plazas con su motivo."""

    def __init__(self, inner: USCClient, store: Store, clock: Callable[[], datetime], reason: Callable[[], str]) -> None:
        self.inner, self.store, self.clock, self.reason = inner, store, clock, reason

    def __getattr__(self, name):
        return getattr(self.inner, name)  # get_account, book, change, cancel, batch…

    async def get_slots(self, day):
        slots = await self.inner.get_slots(day)
        self.store.log_check(self.clock(), slots, self.reason(), day=day)
        return slots


def _fatal_reason(exc: FatalUSCError) -> str:
    if isinstance(exc, PaymentRequired):
        return "La web pedía pagar: he abortado sin confirmar nada."
    if isinstance(exc, LoginFailed):
        return "Falló el login en la web."
    return "La web mostró una página inesperada."
