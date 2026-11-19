"""Lo que el bot hace solo, a su hora.

- Lectura diaria (07:00, y al arrancar): relee la cuenta, reprograma los avisos de cada
  sesión y los del abono, avisa de penalizaciones nuevas y reintenta lo que haya en cola.
- Por cada sesión: aviso 2 h antes (recordatorio, o pregunta con el modo seguro) y, con el
  modo seguro, anulación a falta de 1 h 15 si no se respondió «Sí, voy». Si la web falla,
  reintento cada 3 min mientras se pueda anular; si no se consigue, alarma muy visible.
- Vigilancias: una ronda cada 2 min, nunca dos a la vez (si una tarda, la siguiente se salta).
- Nada se ejecuta tarde: al arrancar, lo que caducó con el bot apagado se descarta y,
  si importa (una anulación del modo seguro), se avisa.
- Presupuesto: peticiones reales a la web por día. Si se agota, se paran las vigilancias
  y se avisa; las relecturas previas a una acción no se recortan.

La parte de python-telegram-bot está aislada en `PTBJobs`; el resto se prueba sin red.
"""

from __future__ import annotations

import functools
from datetime import datetime, time, timedelta
from typing import Awaitable, Callable, Protocol

from gymbot import messages as msg
from gymbot.app import GymBot, Reply
from gymbot.domain.models import Account, Booking, Pass
from gymbot.domain.rules import MAX_PENDING, same_booking
from gymbot.domain.schedule import (
    WATCH_POLL_EVERY,
    auto_cancel_time,
    cancel_deadline,
    pass_warning_times,
    reminder_time,
)
from gymbot.domain.timeutil import TZ, before, local_date, shift

DAILY_AT = time(7, 0, tzinfo=TZ)
CANCEL_RETRY_EVERY = timedelta(minutes=3)
# Disparador del tope. Experimento del 02/11: pasar el QR no libera el hueco; la entrada
# cuenta al menos durante la sesión. Se consulta alrededor del final de cada sesión.
LIMIT_FROM_END = timedelta(minutes=-2)
LIMIT_UNTIL_END = timedelta(minutes=30)
LIMIT_EVERY = timedelta(minutes=3)
REPLAN_AFTER = timedelta(seconds=5)
STARTUP_AFTER = timedelta(seconds=5)

Callback = Callable[[], Awaitable[None]]


class Jobs(Protocol):
    def once(self, name: str, when: datetime, callback: Callback) -> None: ...
    def daily(self, name: str, at: time, callback: Callback) -> None: ...
    def repeating(self, name: str, every: timedelta, callback: Callback) -> None: ...
    def cancel(self, name: str) -> None: ...
    def cancel_prefix(self, prefix: str) -> None: ...


class Scheduler:
    def __init__(
        self,
        gym: GymBot,
        jobs: Jobs,
        send: Callable[[list[Reply]], Awaitable[None]],
        clock: Callable[[], datetime],
        *,
        daily_requests: int | None = None,
    ) -> None:
        self.gym, self.jobs, self.send, self.clock = gym, jobs, send, clock
        self.daily_requests = daily_requests
        self._budget_warned_on = None

    # --- Arranque ---

    def start(self) -> None:
        self.jobs.daily("lectura_diaria", DAILY_AT, self.daily_read)
        self.jobs.repeating("vigilancias", WATCH_POLL_EVERY, self.watch_round)
        self.jobs.once("arranque", shift(self.clock(), STARTUP_AFTER), functools.partial(self.daily_read, startup=True))
        self.gym.on_bookings_changed = self.request_replan

    # --- Lectura diaria ---

    async def daily_read(self, startup: bool = False) -> None:
        account, replies = await self.gym.fetch_account()
        await self.send(replies)
        if account is None:
            return
        await self.plan(account, startup=startup)
        await self._penalty_notice(account)
        if len(self.gym.queue):
            await self.send(await self.gym.run_queue())

    def request_replan(self) -> None:
        """Tras reservar, cambiar o anular: reprogramar los avisos con la cuenta nueva."""
        self.jobs.once("replan", shift(self.clock(), REPLAN_AFTER), self.replan)

    async def replan(self) -> None:
        account, replies = await self.gym.fetch_account()
        await self.send(replies)
        if account is not None:
            await self.plan(account, startup=False)

    async def plan(self, account: Account, *, startup: bool) -> None:
        now = self.clock()
        self.jobs.cancel_prefix("sesion:")
        for b in account.bookings:
            key = f"{b.start.timestamp():.0f}"
            notice_at, cancel_at = reminder_time(b.start), auto_cancel_time(b.start)
            if before(now, notice_at):
                self.jobs.once(f"sesion:aviso:{key}", notice_at, functools.partial(self.session_notice, b))
            if before(now, cancel_at):
                self.jobs.once(f"sesion:anular:{key}", cancel_at, functools.partial(self.auto_cancel, b))
            elif (startup and self.gym.automation and self.gym.safe_mode and before(now, b.start)
                  and b.start.timestamp() not in self.gym.attending):
                # Estaba apagado a la hora de anular: no se anula tarde; se avisa.
                self.gym.log("anulacion_automatica_perdida", f"{b.start:%d/%m/%Y %H:%M}")
                await self.send([Reply(msg.missed_auto_cancel(b.start))])
            limit_at, limit_until = shift(b.end, LIMIT_FROM_END), shift(b.end, LIMIT_UNTIL_END)
            if before(now, limit_until):
                first = limit_at if before(now, limit_at) else shift(now, REPLAN_AFTER)
                self.jobs.once(f"sesion:tope:{key}", first, functools.partial(self.limit_check, b, limit_until))
        self._plan_pass(account.pass_)

    def _plan_pass(self, pass_: Pass | None) -> None:
        self.jobs.cancel_prefix("abono:")
        if pass_ is None:
            return
        for i, when in enumerate(pass_warning_times(pass_)):
            if before(self.clock(), when):
                self.jobs.once(f"abono:{i}", when, functools.partial(self.pass_notice, pass_, i == 1))

    async def _penalty_notice(self, account: Account) -> None:
        if account.penalty is None or self.gym.store is None:
            return
        seen = account.penalty.until.isoformat()
        if self.gym.store.get("penalty_seen") != seen:
            self.gym.store.set("penalty_seen", seen)
            self.gym.log("penalizacion", f"hasta {account.penalty.until:%d/%m/%Y %H:%M}")
            await self.send([Reply(msg.penalty_notice(account.penalty.until))])

    # --- Avisos de cada sesión ---

    async def session_notice(self, booking: Booking) -> None:
        account, replies = await self.gym.fetch_account()
        await self.send(replies)
        if account is None or same_booking(account, booking.start, booking.ref) is None:
            return  # ya no está (anulada o cambiada): no se avisa de algo que no existe
        await self.send([self.gym.session_notice(booking.start, booking.ref)])

    async def auto_cancel(self, booking: Booking) -> None:
        if not self.gym.automation or not self.gym.safe_mode or booking.start.timestamp() in self.gym.attending:
            return
        await self.send(await self.gym.auto_cancel_due(booking.start, booking.ref))
        if not self.gym.cancel_failed:
            return
        retry_at = shift(self.clock(), CANCEL_RETRY_EVERY)
        # En pausa no se toca la web: reintentar no serviría, así que la alarma va ya.
        if self.gym.paused is None and before(retry_at, cancel_deadline(booking.start)):
            self.jobs.once(f"sesion:anular:{booking.start.timestamp():.0f}", retry_at,
                           functools.partial(self.auto_cancel, booking))
        else:
            self.gym.log("anulacion_automatica_fallida", f"{booking.start:%d/%m/%Y %H:%M}")
            await self.send([Reply(msg.auto_cancel_failed(booking.start))])

    async def limit_check(self, booking: Booking, until: datetime) -> None:
        """Disparador del tope: ¿dejó de contar esta sesión? Solo si hay algo en la cola."""
        if not self.gym.automation or not len(self.gym.queue):
            return  # sin cola, ninguna consulta a la web
        account, replies = await self.gym.fetch_account()
        await self.send(replies)
        now = self.clock()
        if account is not None and (same_booking(account, booking.start, booking.ref) is None
                                    or len(account.bookings) < MAX_PENDING):
            after_end = (now.timestamp() - booking.end.timestamp()) / 60
            after_start = (now.timestamp() - booking.start.timestamp()) / 60
            self.gym.log("tope_liberado", f"sesión {booking.start:%d/%m %H:%M}: visto libre a {after_end:+.0f} min "
                                          f"del final ({after_start:.0f} min tras el inicio)")
            await self.send(await self.gym.run_queue())
            return
        next_at = shift(now, LIMIT_EVERY)
        if before(next_at, until):
            self.jobs.once(f"sesion:tope:{booking.start.timestamp():.0f}", next_at,
                           functools.partial(self.limit_check, booking, until))
        else:
            self.gym.log("tope_sin_liberar", f"sesión {booking.start:%d/%m %H:%M}: aún contaba 30 min tras el final")

    async def pass_notice(self, pass_: Pass, last_day: bool) -> None:
        await self.send([Reply(msg.pass_warning(pass_.last_day, last_day))])

    # --- Vigilancias ---

    async def watch_round(self) -> None:
        if not len(self.gym.watches):
            return  # sin vigilancias, ninguna consulta a la web
        if self._budget_spent():
            stopped = self.gym.watches.items()
            for w in stopped:
                self.gym.watches.remove(w)
            self.gym._persist()
            self.gym.log("presupuesto_agotado", f"{len(stopped)} vigilancias paradas")
            await self.send([Reply(msg.budget_exhausted(self.daily_requests, stopped))])
            return
        await self.send(await self.gym.run_watches())

    def _budget_spent(self) -> bool:
        store = self.gym.store
        if self.daily_requests is None or store is None:
            return False
        return store.page_loads(local_date(self.clock())) >= self.daily_requests


class PTBJobs:
    """Jobs sobre la JobQueue de python-telegram-bot (APScheduler).

    - Las tareas puntuales tienen 60 s de margen: si el bot va tarde más que eso, se saltan
      (nada se ejecuta tarde).
    - Las repetidas no se solapan ni se acumulan (max_instances=1, coalesce).
    """

    def __init__(self, job_queue) -> None:
        self.jq = job_queue

    @staticmethod
    def _wrap(callback: Callback):
        async def run(context) -> None:
            await callback()
        return run

    def once(self, name: str, when: datetime, callback: Callback) -> None:
        self.cancel(name)
        self.jq.run_once(self._wrap(callback), when=when, name=name, job_kwargs={"misfire_grace_time": 60})

    def daily(self, name: str, at: time, callback: Callback) -> None:
        self.cancel(name)
        self.jq.run_daily(self._wrap(callback), time=at, name=name, job_kwargs={"misfire_grace_time": 600})

    def repeating(self, name: str, every: timedelta, callback: Callback) -> None:
        self.cancel(name)
        self.jq.run_repeating(self._wrap(callback), interval=every, first=30, name=name,
                              job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 30})

    def cancel(self, name: str) -> None:
        for job in self.jq.get_jobs_by_name(name):
            job.schedule_removal()

    def cancel_prefix(self, prefix: str) -> None:
        for job in self.jq.jobs():
            if job.name and job.name.startswith(prefix):
                job.schedule_removal()
