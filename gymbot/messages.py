"""Textos del bot."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Iterable

from gymbot.domain.models import Account, Slot
from gymbot.domain.queue import QueueItem
from gymbot.domain.rules import Decision, Kind, QueueReason
from gymbot.domain.schedule import auto_cancel_time, cancel_deadline
from gymbot.domain.timeutil import TZ, local_date
from gymbot.domain.watch import Watch, WatchEvent, WatchResult

DAY_NAMES = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")
NL = "\n"


def hhmm(value: datetime | time) -> str:
    if isinstance(value, datetime):
        value = value.astimezone(TZ).time()
    return f"{value.hour:02d}:{value.minute:02d}"


def fmt_day(d: date | datetime) -> str:
    if isinstance(d, datetime):
        d = d.astimezone(TZ).date()
    return f"{DAY_NAMES[d.weekday()]} {d.day}/{d.month}"


def fmt_slot(dt: datetime) -> str:
    return f"{fmt_day(dt)} · {hhmm(dt)}"


def fmt_moment(dt: datetime) -> str:
    """«el 2/11 a las 20:10»."""
    local = dt.astimezone(TZ)
    return f"el {local.day}/{local.month} a las {hhmm(local)}"


def booked(start: datetime) -> str:
    return f"✅ {fmt_slot(start)} reservada."


def changed(old: datetime, new: datetime) -> str:
    return f"🔁 {fmt_day(new)}: tu reserva pasa de {hhmm(old)} a {hhmm(new)}."


def queued(start: datetime, reasons: Iterable[QueueReason], pending: int) -> str:
    reasons = tuple(reasons)
    if QueueReason.LIMIT in reasons:
        why = f"tienes {pending} pendientes. La reservo en cuanto se libere hueco."
    else:
        why = "falta más de una semana. La reservo en cuanto se abra."
    return f"⏳ {fmt_slot(start)} en cola: {why}"


def full(start: datetime) -> str:
    return f"⛔ {fmt_slot(start)} completa."


def free_label(slot: Slot) -> str:
    return f" ({slot.free} libres)" if slot.free is not None else ""


def decision_text(d: Decision, account: Account) -> str:
    """Texto de las decisiones que no hacen nada en la web."""
    s = fmt_slot(d.start)
    if d.kind is Kind.CLOSED:
        return f"🚫 {fmt_day(d.start)}: ese día está cerrado."
    if d.kind is Kind.INVALID_HOUR:
        hours = ", ".join(hhmm(h) for h in d.valid_hours)
        return f"❓ {fmt_day(d.start)} no hay franja a las {hhmm(d.start)}. Horas válidas: {hours}."
    if d.kind is Kind.OUT_OF_PASS:
        p = account.pass_
        if p is None:
            until = " (no tienes abono activo)"
        elif local_date(d.start) < p.first_day:
            until = f" (tu abono empieza el {p.first_day.day}/{p.first_day.month})"
        else:
            until = f" (tu abono acaba el {p.last_day.day}/{p.last_day.month})"
        return f"💳 {s}: fuera del abono{until}. No la reservo: fuera del abono la plataforma cobra."
    if d.kind is Kind.PENALIZED:
        return f"🚷 {s}: tienes penalización hasta {fmt_moment(d.until)}. Esa sesión no se puede reservar."
    if d.kind is Kind.TOO_LATE:
        return f"⌛ {fmt_day(d.start)}: tu reserva de las {hhmm(d.existing.start)} empieza en menos de 1 h; ya no se puede cambiar."
    if d.kind is Kind.ALREADY_BOOKED:
        return f"👌 {s}: ya la tenías."
    if d.kind is Kind.EXPIRED:
        return f"⌛ {s}: ya ha empezado."
    if d.kind is Kind.DAY_TAKEN:
        return (f"⚠️ {s} estaba en la cola, pero ese día ya tienes otra reserva "
                f"({hhmm(d.existing.start)}). No la cambio sola: la saco de la cola.")
    raise ValueError(d.kind)


def watching(watch: Watch) -> str:
    head = f"👀 Vigilo {fmt_slot(watch.wanted)} hasta las {hhmm(watch.deadline)}."
    if watch.held is None:
        return f"{head} Si se libera, la reservo."
    if watch.notify_only:
        return f"{head} Si se libera, te aviso (tienes la de las {hhmm(watch.held)})."
    return f"{head} Mantengo tu {hhmm(watch.held)}; si se libera, te la cambio."


def available(wanted: datetime, held: datetime) -> str:
    return f"🔔 Hay plaza el {fmt_day(wanted).lower()} a las {hhmm(wanted)}. Tienes la de las {hhmm(held)}. ¿Te la cambio?"


def replaced(previous: str) -> str:
    return f"(Sustituye a {previous}.)"


def starts_soon(minutes: int) -> str:
    if minutes <= 0:
        return "⚠️ Ya ha empezado: no podrás anularla; si no vas, te penalizan."
    return f"⚠️ Empieza en {minutes} min: ya no podrás anularla; si no vas, te penalizan."


NEXT_WEEK = "(La de hoy ya terminó: es la de la semana que viene.)"


def in_progress(start: datetime, end: datetime, now: datetime) -> str:
    left = int((end.timestamp() - now.timestamp()) // 60)
    return (f"⏳ La de hoy a las {hhmm(start)} ya empezó y acaba a las {hhmm(end)} (quedan {left} min). "
            "Si la reservo, no podrás anularla. ¿Cuál quieres?")


def available_late(start: datetime, end: datetime, now: datetime) -> str:
    lead = start.timestamp() - now.timestamp()
    if lead <= 0:
        when = f"ya empezó y acaba a las {hhmm(end)}"
    else:
        when = f"empieza en {int(lead // 60)} min"
    warn = " Si la reservo, no podrás anularla." if lead < 3600 else ""
    return f"🔔 Hay plaza el {fmt_day(start).lower()} a las {hhmm(start)}: {when}.{warn} ¿La reservo?"


def watch_event(event: WatchEvent) -> str:
    w = event.watch
    if event.result is WatchResult.CHANGED and w.held is not None:
        return f"🔁 Se liberó {hhmm(w.wanted)} el {fmt_day(w.wanted).lower()}: tu reserva de {hhmm(w.held)} pasa a {hhmm(w.wanted)}."
    if event.result is WatchResult.CHANGED:
        return f"🔁 Se liberó plaza: tu reserva del {fmt_day(w.wanted).lower()} pasa a las {hhmm(w.wanted)}."
    if event.result is WatchResult.BOOKED:
        return f"✅ Se liberó plaza: {fmt_slot(w.wanted)} reservada."
    if event.result is WatchResult.AVAILABLE:
        return available(w.wanted, w.held)
    if event.result is WatchResult.SIMULATED:
        return (f"🧪 Simulacro automático: se liberó {fmt_slot(w.wanted)} y {event.detail}. "
                "No he hecho nada; esta vigilancia termina aquí.")
    if event.result is WatchResult.EXPIRED:
        return f"⌛ Dejo de vigilar {fmt_slot(w.wanted)}: no se liberó plaza."
    if event.result is WatchResult.DROPPED:
        return f"🛑 Dejo de vigilar {fmt_slot(w.wanted)}: ya no se puede reservar ({event.detail})."
    return f"⚠️ Dejo de vigilar {fmt_slot(w.wanted)}: la web dio un error ({event.detail})."


def reminder(start: datetime) -> str:
    return f"⏰ Recordatorio: {fmt_slot(start)}. Si no vas, anúlala antes de las {hhmm(cancel_deadline(start))}."


def attendance_question(start: datetime) -> str:
    return f"⏰ {fmt_slot(start)}. ¿Vas? Si no respondes, la anulo a las {hhmm(auto_cancel_time(start))}."


def auto_cancel_mismatch(start: datetime, account: Account) -> str:
    now_text = ", ".join(fmt_slot(b.start) for b in account.bookings) or "ninguna"
    return (f"⚠️ Modo seguro: iba a anular {fmt_slot(start)} porque no confirmaste, pero esa reserva ya no es la "
            f"que era (¿la cambiaste o anulaste a mano?). No he tocado nada. Ahora tienes: {now_text}.")


def cancel_mismatch(start: datetime) -> str:
    return (f"⚠️ La reserva de {fmt_slot(start)} ya no es la misma que cuando te pregunté "
            "(¿la cambiaste a mano?). No la anulo; pídemelo otra vez si quieres.")


def missed_auto_cancel(start: datetime) -> str:
    return (f"🚨 Estaba apagado a la hora de anular {fmt_slot(start)} (modo seguro, no confirmaste). "
            f"No la anulo tarde. Si no vas, anúlala tú antes de las {hhmm(cancel_deadline(start))} "
            "o te penalizan.")


def auto_cancel_failed(start: datetime) -> str:
    return (f"🚨🚨 NO HE PODIDO ANULAR {fmt_slot(start).upper()}: la web falló varias veces. "
            f"Anúlala tú YA (antes de las {hhmm(cancel_deadline(start))}) o te penalizan.")


def pass_warning(last_day: date, is_last_day: bool) -> str:
    if is_last_day:
        return "💳 Hoy es el último día del abono. A partir de mañana no reservo nada: renuévalo si quieres seguir."
    return f"💳 Tu abono acaba el {last_day.day}/{last_day.month} (incluido). Renuévalo para seguir reservando."


def penalty_notice(until: datetime) -> str:
    return f"🚷 Tienes una penalización por falta de asistencia hasta {fmt_moment(until)}."


def budget_exhausted(limit: int | None, stopped: list[Watch]) -> str:
    which = ", ".join(fmt_slot(w.wanted) for w in stopped)
    return (f"💸 Presupuesto de hoy agotado ({limit} peticiones a la web). Paro las vigilancias: {which}. "
            "Las reservas, cambios y anulaciones siguen funcionando.")


def auto_cancelled(start: datetime) -> str:
    return f"🗑️ {fmt_slot(start)} anulada: no confirmaste que ibas."


def slots_list(day: date, slots: list[Slot], mine: datetime | None) -> str:
    if not slots:
        return f"🚫 {fmt_day(day)}: cerrado."
    lines = [f"🕒 {fmt_day(day)}:"]
    for s in slots:
        if s.is_full:
            cupo = "llena"
        elif s.occupied is not None and s.capacity is not None:
            cupo = f"{s.occupied}/{s.capacity}"
        else:
            cupo = "con plaza"
        tag = "  ← la tuya" if mine is not None and mine.timestamp() == s.start.timestamp() else ""
        lines.append(f"• {hhmm(s.start)}  {cupo}{tag}")
    return NL.join(lines)


def bookings_list(account: Account) -> str:
    if not account.bookings:
        return "No tienes reservas pendientes."
    return NL.join(["📋 Tus reservas:"] + [f"• {fmt_slot(b.start)}" for b in account.bookings])


def watches_list(watches: list[Watch]) -> str:
    if not watches:
        return "No estoy vigilando ninguna hora."
    return NL.join(["👀 Vigilando:"] + [f"• {fmt_slot(w.wanted)} (hasta las {hhmm(w.deadline)})" for w in watches])


def queue_list(queue: list[QueueItem]) -> str:
    if not queue:
        return "La cola está vacía."
    return NL.join(["⏳ En cola (las reservo en cuanto se pueda):"] + [f"• {fmt_slot(i.start)}" for i in queue])


def status(account: Account, safe: bool) -> str:
    p = account.pass_
    return NL.join([
        f"💳 Abono: del {p.first_day.day}/{p.first_day.month} al {p.last_day.day}/{p.last_day.month} (incluidos)."
        if p else "💳 Sin abono activo.",
        f"🚷 Penalización hasta {fmt_moment(account.penalty.until)}." if account.penalty else "🙂 Sin penalización.",
        "🛡️ Modo seguro: sí." if safe else "🛡️ Modo seguro: no.",
    ])


def safe_mode(enabled: bool) -> str:
    if enabled:
        return ("🛡️ Modo seguro: sí. 2 h antes de cada sesión te pregunto si vas; si no pulsas «Sí, voy», "
                "la anulo a falta de 1 h 15. Y no reservo solo nada que empiece en menos de 1 h 15: te aviso y decides.")
    return ("🛡️ Modo seguro: no. 2 h antes solo te recuerdo la sesión, y la cola y las vigilancias "
            "reservan solas aunque falte poco (nunca una sesión ya empezada).")


NOT_YET_AUTO = "Las vigilancias automáticas llegan en la fase 5: de momento no vigilo."
NOT_YET_WATCH = "👀 Las vigilancias aún no funcionan en modo real (llegan en la fase 5). No apunto nada."
NOT_YET_SAFE_MODE = "🛡️ El modo seguro (aviso 2 h antes y anulación automática) aún no funciona en modo real: llega en la fase 5."
REAL_MODE_NOTE = """

Modo real: vigilancias, cola automática, recordatorios y modo seguro llegan en la fase 5."""


def not_queued(start: datetime, reasons: Iterable[QueueReason], pending: int, web_text: str | None) -> str:
    reasons = tuple(reasons)
    why = f"tienes {pending} pendientes" if QueueReason.LIMIT in reasons else "falta más de una semana"
    web = f" La web dice: «{web_text}»." if web_text else ""
    return (f"⏳ {fmt_slot(start)}: ahora no se puede reservar ({why}).{web} "
            "La cola automática llega en la fase 5: no la apunto.")


def uncertain(detail: str, account: Account | None) -> str:
    lines = [f"⚠️ No sé si se hizo: {detail}. No lo repito."]
    if account is None:
        lines.append("Tampoco he podido releer tus reservas: mira la web antes de pedir nada más.")
    elif account.bookings:
        lines.append("Ahora mismo tienes:")
        lines += [f"• {fmt_slot(b.start)}" for b in account.bookings]
    else:
        lines.append("Ahora mismo no tienes reservas pendientes.")
    return NL.join(lines)


HELP = """Comandos (con o sin /). Una orden por día: la última sustituye a la anterior.

• reserva día hora (reserva lunes 1840)
  – Si ya tienes ese día, te la cambio a la nueva hora.
  – Llena y ya tienes ese día: la vigilo y te la cambio sola.
  – Llena y no tienes ese día: te doy opciones.
  – Con 3 pendientes: a la cola; la reservo en cuanto puedas.
  – Si la de hoy está en curso: te pregunto (no podrás anularla).
  – Si la de hoy ya terminó: la de la semana que viene.
• vigilar día hora (vigilar lunes 2010)
  – Sin reserva ese día: la reservo en cuanto haya plaza.
  – Con reserva ese día: solo te aviso, con botón para cambiar.
  – Si se libera con la sesión ya empezada: te aviso y decides.
• horarios día (horarios lunes) → franjas y cupo
• reservas · vigilancias · cola → lo que tienes en cada una
• quitar reserva día (pide confirmación) · quitar vigilancia día · quitar cola día
• modo seguro sí/no (apagado por defecto)
  – 2 h antes te pregunto si vas: pulsa «Sí, voy» o la anulo a falta de 1 h 15.
  – No reservo solo nada que empiece en menos de 1 h 15: te aviso y decides.
  – Sin él, la cola y las vigilancias reservan aunque falten 5 min.
• estado → abono, penalización y modo seguro"""

SIM_HELP = """
Simulado:
• sim llena lunes 1840 · sim libera lunes 1840
• sim pendientes 3 → fija cuántas reservas tienes
• sim recordatorio → aviso de 2 h antes de tu próxima sesión
• sim sinrespuesta → pasa el plazo sin que respondas"""
