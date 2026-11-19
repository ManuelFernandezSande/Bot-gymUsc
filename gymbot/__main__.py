"""Punto de entrada: python -m gymbot <comando>."""

from __future__ import annotations

import argparse
import os
import sys
from typing import Mapping, Sequence

from gymbot import config


def check_config(environ: Mapping[str, str]) -> int:
    try:
        checks, env_file = config.check(environ)
    except config.ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1

    print(f"Fichero: {env_file if env_file else 'ninguno (solo variables de entorno)'}")
    width = max(len(c.name) for c in checks)
    for c in checks:
        extra = []
        if c.source:
            extra.append(c.source)
        if c.note:
            extra.append(c.note)
        suffix = f" ({', '.join(extra)})" if extra else ""
        print(f"  {c.name:<{width}}  {c.status}{suffix}")

    bad = [c.name for c in checks if c.status != config.OK]
    if bad:
        print(f"Revisa: {', '.join(bad)}")
        return 1
    print("Configuración correcta.")
    return 0


def run(environ: Mapping[str, str]) -> int:
    try:
        cfg = config.load(environ)
    except config.ConfigError as exc:
        print(f"{exc}. Revisa con: python -m gymbot check-config", file=sys.stderr)
        return 1
    # Importes aquí: check-config no necesita Telegram.
    from datetime import datetime, timedelta

    from telegram import Update

    from gymbot.app import GymBot
    from gymbot.domain.models import Pass
    from gymbot.domain.timeutil import TZ
    from gymbot.fake_usc import FakeUSC
    from gymbot.logsafe import setup_logging
    from gymbot.telegram_bot import build_application

    import logging

    token = cfg.telegram_token.get()

    def clock() -> datetime:
        return datetime.now(TZ)

    if cfg.mode == "real":
        from gymbot.usc_real import RealUSC, Session

        setup_logging([token, cfg.usc_user.get(), cfg.usc_pass.get()])
        log = logging.getLogger("gymbot.web")
        from gymbot.store import Store

        from gymbot.domain.timeutil import local_date

        store = Store(config.data_dir(environ) / "gymbot.db")
        session = Session(cfg.usc_user, cfg.usc_pass, config.state_dir(environ), clock,
                          on_request=lambda: store.count_page_load(local_date(clock())),
                          on_event=lambda kind, detail: store.log_event(clock(), kind, detail))
        gym = GymBot(RealUSC(session, dry_run=cfg.dry_run, report=log.info), clock, store=store,
                     automation=True, auto_dry_run=cfg.auto_dry_run)
        orders = "SIMULACRO (DRY_RUN=1)" if cfg.dry_run else "REALES (DRY_RUN=0)"
        auto = "SIMULACRO (AUTO_DRY_RUN=1)" if cfg.auto_dry_run or cfg.dry_run else "REAL (AUTO_DRY_RUN=0)"
        print(f"Bot en modo REAL. Tus órdenes: {orders}. Lo automático: {auto}. Ctrl+C para parar.")
    else:
        setup_logging([token])
        today = clock().date()
        fake = FakeUSC(clock, pass_=Pass(today - timedelta(days=1), today + timedelta(days=30)))
        gym = GymBot(fake, clock, sim=fake)
        print("Bot en modo simulado. Ctrl+C para parar.")
    from gymbot.scheduler import PTBJobs, Scheduler
    from gymbot.telegram_bot import send

    chat_id = cfg.telegram_chat_id.get()
    app = build_application(gym, chat_id, token=token)

    async def send_replies(replies) -> None:
        await send(app.bot, chat_id, replies)

    Scheduler(gym, PTBJobs(app.job_queue), send_replies, clock,
              daily_requests=cfg.daily_requests if cfg.mode == "real" else None).start()
    # drop_pending_updates: no procesar órdenes que llegaron con el bot apagado.
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)
    return 0


def _web_session(environ: Mapping[str, str], *, visible: bool, fresh: bool):
    """Sesión real con la web de la USC. Devuelve (sesión, secretos) o lanza ConfigError."""
    from datetime import datetime

    from gymbot.domain.timeutil import TZ
    from gymbot.logsafe import setup_logging
    from gymbot.usc_real import Session

    user, password = config.load_usc_credentials(environ)
    setup_logging([user.get(), password.get()])
    session = Session(user, password, config.state_dir(environ), lambda: datetime.now(TZ),
                      headless=not visible, fresh=fresh)
    return session


def inspect_web(environ: Mapping[str, str], *, visible: bool, fresh: bool) -> int:
    import asyncio
    from pathlib import Path

    from datetime import date

    from gymbot.login_guard import LoginBlocked
    from gymbot.usc import LoginFailed
    from gymbot.usc_real import LoginFormProblem, NetworkProblem, inspect

    try:
        session = _web_session(environ, visible=visible, fresh=fresh)
    except config.ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1
    try:
        ok = asyncio.run(inspect(session, Path("debug") / "inspect", print))
    except LoginBlocked as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 1
    except LoginFailed as exc:
        print(f"⛔ Login: {exc}.\n{session.guard.status(date.today())}", file=sys.stderr)
        return 1
    except LoginFormProblem as exc:
        print(f"⚠️ Login no enviado o incompleto (no cuenta como rechazo): {exc}", file=sys.stderr)
        return 1
    except NetworkProblem as exc:
        print(f"🌐 Problema de red (no cuenta como fallo de login): {exc}", file=sys.stderr)
        return 1
    return 0 if ok else 1


def parse_probe_day(spec: str, today):
    """«miércoles» (el próximo, hoy incluido), «8/12» o «8/12/2026»."""
    import re
    from datetime import date, timedelta

    from gymbot.domain.parser import parse_day

    weekday = parse_day(spec)
    if weekday is not None:
        return today + timedelta(days=(weekday - today.weekday()) % 7)
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{4}))?", spec)
    if not m:
        raise ValueError(f"«{spec}» no es un día ni una fecha dd/mm[/aaaa]")
    return date(int(m[3]) if m[3] else today.year, int(m[2]), int(m[1]))


def probe(environ: Mapping[str, str], what: str, day_spec: str | None, *, visible: bool) -> int:
    """Lectura real de la web (fase 4a)."""
    import asyncio
    from datetime import date

    from gymbot.login_guard import LoginBlocked
    from gymbot.usc import LoginFailed
    from gymbot.usc_parse import ParseError
    from gymbot.usc_real import DayNotAvailable, LoginFormProblem, NetworkProblem, RealUSC

    try:
        session = _web_session(environ, visible=visible, fresh=False)
    except config.ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1
    client = RealUSC(session, dry_run=True)  # solo lectura

    async def go() -> None:
        if what == "cuenta":
            acc = await client.get_account()
            print(f"Acceso: {session.how}.")
            print(f"Pendientes ({len(acc.bookings)}):")
            for b in acc.bookings:
                print(f"  {b.start:%a %d/%m/%Y %H:%M}-{b.end:%H:%M}")
            print(f"Abono: {acc.pass_.first_day:%d/%m/%Y} – {acc.pass_.last_day:%d/%m/%Y}" if acc.pass_ else "Abono: ninguno activo")
            print(f"Penalización: hasta {acc.penalty.until:%d/%m/%Y %H:%M}" if acc.penalty else "Penalización: ninguna")
        else:
            day = parse_probe_day(day_spec or "", date.today())
            slots = await client.get_slots(day)
            print(f"Acceso: {session.how}.")
            print(f"{day:%a %d/%m/%Y}: " + ("cerrado (sin franjas)" if not slots else f"{len(slots)} franjas"))
            for s in slots:
                cupo = "llena" if s.is_full else f"{s.occupied}/{s.capacity}"
                print(f"  {s.start:%H:%M}-{s.end:%H:%M}  {cupo}")

    try:
        asyncio.run(go())
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    except LoginBlocked as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 1
    except LoginFailed as exc:
        print(f"⛔ Login: {exc}.\n{session.guard.status(date.today())}", file=sys.stderr)
        return 1
    except LoginFormProblem as exc:
        print(f"⚠️ Login no enviado o incompleto (no cuenta como rechazo): {exc}", file=sys.stderr)
        return 1
    except NetworkProblem as exc:
        print(f"🌐 Problema de red (no cuenta como fallo de login): {exc}", file=sys.stderr)
        return 1
    except DayNotAvailable as exc:
        print(f"📅 {exc}", file=sys.stderr)
        return 1
    except ParseError as exc:
        print(f"❓ Página inesperada: {exc}", file=sys.stderr)
        return 1
    return 0


def _run_web(session, coro_factory) -> int:
    """Ejecuta una operación web y traduce los errores conocidos a mensajes."""
    import asyncio
    from datetime import date

    from playwright.async_api import Error as PlaywrightError

    from gymbot.login_guard import LoginBlocked
    from gymbot.messages import uncertain
    from gymbot.usc import FatalUSCError, LoginFailed, UncertainOutcome, USCError
    from gymbot.usc_parse import ParseError
    from gymbot.usc_real import DayNotAvailable, LoginFormProblem, NetworkProblem, short_error

    try:
        asyncio.run(coro_factory())
    except UncertainOutcome as exc:
        print(uncertain(str(exc), exc.account), file=sys.stderr)
    except PlaywrightError as exc:
        print(f"🌐 La web tardó demasiado o falló antes del clic final (no se hizo nada): {short_error(exc)}", file=sys.stderr)
    except ValueError as exc:
        print(exc, file=sys.stderr)
    except LoginBlocked as exc:
        print(f"⛔ {exc}", file=sys.stderr)
    except LoginFailed as exc:
        print(f"⛔ Login: {exc}.\n{session.guard.status(date.today())}", file=sys.stderr)
    except LoginFormProblem as exc:
        print(f"⚠️ Login no enviado o incompleto (no cuenta como rechazo): {exc}", file=sys.stderr)
    except NetworkProblem as exc:
        print(f"🌐 Problema de red (no cuenta como fallo de login): {exc}", file=sys.stderr)
    except DayNotAvailable as exc:
        print(f"📅 {exc}", file=sys.stderr)
    except ParseError as exc:
        print(f"❓ Página inesperada: {exc}", file=sys.stderr)
    except FatalUSCError as exc:
        print(f"🛑 {type(exc).__name__}: {exc}", file=sys.stderr)
    except USCError as exc:
        print(f"⚠️ La web no dejó: {type(exc).__name__}: {exc}", file=sys.stderr)
    else:
        return 0
    return 1


def parse_slot_spec(day_spec: str, hour_spec: str, today):
    from gymbot.domain.parser import parse_hour
    from gymbot.domain.timeutil import local

    hour = parse_hour(hour_spec)
    if hour is None:
        raise ValueError(f"«{hour_spec}» no es una hora")
    return local(parse_probe_day(day_spec, today), hour)


def dry(environ: Mapping[str, str], action: str, args: list[str], *, visible: bool) -> int:
    """Fase 4b. Nunca da el último clic: «mirar» no pulsa nada; el resto para antes de confirmar."""
    from datetime import date
    from pathlib import Path

    from gymbot.usc_real import dry_book, dry_cancel, dry_change, look_at_booking

    try:
        session = _web_session(environ, visible=visible, fresh=False)
    except config.ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1
    out = Path("debug") / "inspect"

    async def go() -> None:
        if action == "mirar":
            if len(args) != 2:
                raise ValueError("Uso: dry mirar <día|dd/mm> <hora>  (una entrada pendiente)")
            await look_at_booking(session, parse_slot_spec(args[0], args[1], date.today()), out, print)
        elif action == "reservar":
            if len(args) != 2:
                raise ValueError("Uso: dry reservar <día|dd/mm> <hora>")
            await dry_book(session, parse_slot_spec(args[0], args[1], date.today()), out, print)
        elif action == "cambiar":
            if len(args) != 3:
                raise ValueError("Uso: dry cambiar <día|dd/mm> <hora actual> <hora nueva>")
            current = parse_slot_spec(args[0], args[1], date.today())
            await dry_change(session, current, parse_slot_spec(args[0], args[2], date.today()), out, print)
        elif action == "anular":
            if len(args) != 2:
                raise ValueError("Uso: dry anular <día|dd/mm> <hora>")
            await dry_cancel(session, parse_slot_spec(args[0], args[1], date.today()), out, print)
        else:
            raise ValueError(f"acción desconocida: {action}")

    return _run_web(session, go)


def real(environ: Mapping[str, str], action: str, args: list[str], *, confirmed: bool, visible: bool) -> int:
    """Fase 4c: operación REAL, supervisada. Exige --si-confirmo y verifica el resultado leyendo la cuenta."""
    from datetime import date
    from pathlib import Path

    from gymbot.usc_real import real_book, real_cancel, real_change

    if not confirmed:
        print("Operación real: añade --si-confirmo solo con el OK del usuario en este momento.", file=sys.stderr)
        return 1
    try:
        session = _web_session(environ, visible=visible, fresh=False)
    except config.ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1

    out = Path("debug") / "inspect"

    def show(acc) -> list[float]:
        print("Pendientes después:")
        for b in acc.bookings:
            print(f"  {b.start:%a %d/%m/%Y %H:%M}-{b.end:%H:%M}")
        return [b.start.timestamp() for b in acc.bookings]

    async def go() -> None:
        if action == "cambiar" and len(args) == 3:
            current = parse_slot_spec(args[0], args[1], date.today())
            new = parse_slot_spec(args[0], args[2], date.today())
            starts = show(await real_change(session, current, new, out, print))
            ok = new.timestamp() in starts and current.timestamp() not in starts
            what = "la reserva está a la hora nueva y no a la antigua"
        elif action in ("anular", "reservar") and len(args) == 2:
            start = parse_slot_spec(args[0], args[1], date.today())
            if action == "anular":
                starts = show(await real_cancel(session, start, out, print))
                ok, what = start.timestamp() not in starts, "la reserva ya no está"
            else:
                starts = show(await real_book(session, start, out, print))
                ok, what = start.timestamp() in starts, "la reserva aparece en la cuenta"
        else:
            raise ValueError("Uso: real cambiar <día> <hora actual> <hora nueva> | real anular <día> <hora> | "
                             "real reservar <día> <hora>   (siempre con --si-confirmo)")
        print(f"✅ Verificado: {what}." if ok else f"❌ NO verificado ({what}): revisa la web y no repitas sin releer.")
        if not ok:
            raise ValueError("operación no verificada")

    return _run_web(session, go)


def login_test(environ: Mapping[str, str], *, visible: bool) -> int:
    """Login con contraseña sin reutilizar la sesión (criterio de recorte: captcha o segundo factor)."""
    import asyncio
    from datetime import date

    from gymbot.login_guard import LoginBlocked
    from gymbot.usc import LoginFailed
    from gymbot.usc_real import LoginFormProblem, NetworkProblem

    try:
        session = _web_session(environ, visible=visible, fresh=True)
    except config.ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1

    async def go() -> None:
        async with session.page():
            pass

    try:
        asyncio.run(go())
    except LoginBlocked as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 1
    except LoginFailed as exc:
        print(f"⛔ Resultado del login: {exc}.\n{session.guard.status(date.today())}", file=sys.stderr)
        return 1
    except LoginFormProblem as exc:
        print(f"⚠️ Login no enviado o incompleto (no cuenta como rechazo): {exc}", file=sys.stderr)
        return 1
    except NetworkProblem as exc:
        print(f"🌐 Problema de red (no cuenta como fallo de login): {exc}", file=sys.stderr)
        return 1
    mode = "visible" if visible else "headless"
    print(f"✅ Login con contraseña en {mode}: correcto, sin captcha ni segundo factor.")
    print(session.guard.status(date.today()))
    return 0


def export_data(environ: Mapping[str, str]) -> int:
    """Exporta los registros (consultas de plazas, eventos y cargas de página) a CSV."""
    from gymbot.store import Store

    db = config.data_dir(environ) / "gymbot.db"
    if not db.is_file():
        print(f"Aún no hay datos ({db} no existe).", file=sys.stderr)
        return 1
    store = Store(db)
    for path in store.export_csv(config.data_dir(environ) / "export"):
        print(f"→ {path}")
    store.close()
    return 0


def login_status(environ: Mapping[str, str]) -> int:
    from datetime import date

    from gymbot.login_guard import LoginGuard

    print(LoginGuard(config.state_dir(environ) / "login_state.json").status(date.today()))
    return 0


def unlock(environ: Mapping[str, str]) -> int:
    from datetime import date

    from gymbot.login_guard import LoginGuard

    if not sys.stdin.isatty():
        print("El desbloqueo solo se hace a mano, desde una terminal.", file=sys.stderr)
        return 1
    guard = LoginGuard(config.state_dir(environ) / "login_state.json")
    print(guard.status(date.today()))
    if input("Antes de desbloquear, entra a mano en la web y comprueba que tu cuenta va bien.\n"
             "Escribe DESBLOQUEAR para confirmar: ").strip() != "DESBLOQUEAR":
        print("No se ha desbloqueado.")
        return 1
    guard.unlock()
    print("Desbloqueado.")
    return 0


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m gymbot")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check-config", help="dice qué falta en la configuración sin mostrar valores")
    sub.add_parser("run", help="arranca el bot de Telegram")
    p_inspect = sub.add_parser("inspect", help="recorre la web real (solo lectura) y guarda HTML saneado en debug/inspect")
    p_inspect.add_argument("--visible", action="store_true", help="muestra el navegador")
    p_inspect.add_argument("--fresh", action="store_true", help="ignora la sesión guardada y hace login con contraseña")
    p_probe = sub.add_parser("probe", help="lee la web real (solo lectura): cuenta, o horarios de un día")
    p_probe.add_argument("what", choices=["cuenta", "horarios"])
    p_probe.add_argument("day", nargs="?", help="día de la semana o dd/mm[/aaaa] (para horarios)")
    p_probe.add_argument("--visible", action="store_true", help="muestra el navegador")
    p_dry = sub.add_parser("dry", help="fase 4b: simulacros en la web real; nunca da el último clic")
    p_dry.add_argument("action", choices=["mirar", "reservar", "cambiar", "anular"])
    p_dry.add_argument("args", nargs="*")
    p_dry.add_argument("--visible", action="store_true", help="muestra el navegador")
    p_real = sub.add_parser("real", help="fase 4c: operación REAL supervisada (exige --si-confirmo)")
    p_real.add_argument("action", choices=["cambiar", "anular", "reservar"])
    p_real.add_argument("args", nargs="*")
    p_real.add_argument("--si-confirmo", dest="confirmed", action="store_true")
    p_real.add_argument("--visible", action="store_true", help="muestra el navegador")
    p_login = sub.add_parser("login-test", help="login con contraseña sin sesión guardada (cuenta para el tope diario)")
    p_login.add_argument("--visible", action="store_true", help="muestra el navegador")
    sub.add_parser("login-status", help="estado del freno de logins")
    sub.add_parser("datos", help="exporta los registros a CSV (data/export)")
    sub.add_parser("unlock", help="desbloquea el login (solo a mano)")
    args = parser.parse_args(argv)

    environ = os.environ if environ is None else environ
    if args.command == "check-config":
        return check_config(environ)
    if args.command == "run":
        return run(environ)
    if args.command == "inspect":
        return inspect_web(environ, visible=args.visible, fresh=args.fresh)
    if args.command == "probe":
        return probe(environ, args.what, args.day, visible=args.visible)
    if args.command == "dry":
        return dry(environ, args.action, args.args, visible=args.visible)
    if args.command == "real":
        return real(environ, args.action, args.args, confirmed=args.confirmed, visible=args.visible)
    if args.command == "login-test":
        return login_test(environ, visible=args.visible)
    if args.command == "datos":
        return export_data(environ)
    if args.command == "login-status":
        return login_status(environ)
    if args.command == "unlock":
        return unlock(environ)
    return 2


if __name__ == "__main__":
    sys.exit(main())
