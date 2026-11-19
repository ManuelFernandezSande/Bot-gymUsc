"""Cliente real de la web de Deportes USC con Playwright (API async).

Ritmo: una operación web a la vez (cerrojo del sistema operativo
compartido por el bot y la consola), sin imágenes ni fuentes, y el navegador se
cierra al terminar cada orden. Con dry=True, reservar, cambiar y anular se paran
antes del clic final.

Las credenciales solo se usan en `fill()`. Los errores se muestran sin su texto
completo para que no arrastren nada de la página ni de los argumentos.
"""

from __future__ import annotations

import asyncio
import os
import re
from contextlib import asynccontextmanager
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import AsyncIterator, Callable

from filelock import FileLock, Timeout
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright

from gymbot.config import Secret
from gymbot.domain.models import Account, Booking, Slot
from gymbot.domain.timeutil import same_instant
from gymbot.usc_parse import ParseError, SlotRow, parse_account, parse_header_date, parse_slots
from gymbot.login_guard import LoginBlocked, LoginGuard
from gymbot.sanitize import clean_url, sanitize_html
from gymbot.usc import (
    DryRunStop,
    FatalUSCError,
    LimitReached,
    LoginFailed,
    PaymentRequired,
    Penalized,
    SlotFull,
    UncertainOutcome,
    UnexpectedPage,
    USCError,
    WebBusy,
)

PORTAL_URL = "https://aplicacions.usc.es/deportes/publica/categorias/index.xhtml"
PRIVATE_URL = "https://aplicacions.usc.es/deportes/privada/usuario/index.xhtml"
BLOCKED_RESOURCES = {"image", "font", "media"}
TIMEOUT_MS = 30_000
DEBUG_KEEP = 30  # ficheros en debug/ antes de rotar
LOCK_TIMEOUT_S = 300  # espera máxima por el cerrojo de la web
SSO_WAIT_MS = 15_000  # espera a la casilla de contraseña antes de mirar si el CAS ya dejó entrar
LOGIN_PASSWORD, LOGIN_SSO = "login con contraseña", "login único (CAS)"


class LoginResult(Enum):
    OK = "ok"
    FORM_ERROR = "el formulario de login llegó incompleto (fallo del bot, no de la contraseña)"
    REJECTED = "contraseña rechazada"
    CAPTCHA = "captcha en el login"
    SECOND_FACTOR = "segundo factor en el login"
    UNKNOWN = "página de login desconocida"


class NetworkProblem(Exception):
    """Timeout o error de red: no cuenta como rechazo de contraseña."""


class LoginFormProblem(Exception):
    """El formulario no quedó bien rellenado o la web lo rechazó por incompleto. No se cuenta ni bloquea."""


def short_error(exc: BaseException) -> str:
    """Tipo y primera línea, recortada; nunca el «call log» de Playwright."""
    first = str(exc).splitlines()[0] if str(exc) else ""
    return f"{type(exc).__name__}: {first[:120]}"


@asynccontextmanager
async def web_lock(path: Path, timeout: float = LOCK_TIMEOUT_S) -> AsyncIterator[None]:
    """Cerrojo del sistema operativo compartido por el bot y la consola: una operación web a la vez.

    Si el proceso muere, el sistema lo libera solo (no queda un «ocupado» colgado). La espera
    se hace en un hilo para no bloquear el bucle de asyncio del bot.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(path), timeout=timeout, thread_local=False, fallback_to_soft=False)
    try:
        await asyncio.to_thread(lock.acquire)
    except Timeout:
        raise WebBusy(f"otro proceso lleva más de {int(timeout)} s usando la web") from None
    try:
        yield
    finally:
        lock.release()


async def save_storage_atomically(context, path: Path) -> None:
    """Guarda la sesión en un temporal y lo renombra: nunca queda un fichero a medias."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    await context.storage_state(path=str(tmp))
    os.replace(tmp, path)


@asynccontextmanager
async def open_page(storage: Path | None, *, headless: bool) -> AsyncIterator[Page]:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=headless, slow_mo=0 if headless else 250)
        try:
            context = await browser.new_context(
                storage_state=str(storage) if storage is not None and storage.is_file() else None,
                locale="es-ES",
                timezone_id="Europe/Madrid",
            )

            async def block(route):
                if route.request.resource_type in BLOCKED_RESOURCES:
                    await route.abort()
                else:
                    await route.continue_()

            await context.route("**/*", block)
            page = await context.new_page()
            page.set_default_timeout(TIMEOUT_MS)
            yield page
        finally:
            await browser.close()


class Session:
    """Abre la web con la sesión guardada y hace login solo si ha caducado."""

    def __init__(
        self,
        user: Secret[str],
        password: Secret[str],
        state_dir: Path,
        clock: Callable[[], datetime],
        *,
        headless: bool = True,
        fresh: bool = False,
        debug_dir: Path = Path("debug"),
        lock_timeout: float = LOCK_TIMEOUT_S,
        on_request: Callable[[], None] | None = None,
        on_event: Callable[[str, str], None] | None = None,
    ) -> None:
        self.on_request = on_request  # cuenta cada petición real a la web (presupuesto diario)
        self.on_event = on_event  # registra cada login con contraseña (para medir la vida de la sesión)
        self._last_valid: datetime | None = None  # última vez que la sesión sirvió (en memoria)
        self.user, self.password, self.clock = user, password, clock
        self.storage = state_dir / "usc.storage.json"
        self.lock_path, self.lock_timeout = state_dir / "web.lock", lock_timeout
        self.guard = LoginGuard(state_dir / "login_state.json")
        self.headless, self.fresh, self.debug_dir = headless, fresh, debug_dir
        self.how: str | None = None  # «sesión reutilizada», «login con contraseña» o «login único (CAS)»

    @asynccontextmanager
    async def page(self) -> AsyncIterator[Page]:
        if self.guard.locked:
            raise LoginBlocked(f"Login bloqueado: {self.guard.locked}. Desbloquéalo tú con: python -m gymbot unlock")
        async with web_lock(self.lock_path, self.lock_timeout):
            async with open_page(None if self.fresh else self.storage, headless=self.headless) as page:
                if self.on_request is not None:
                    page.on("request", self._count)
                try:
                    await page.goto(PRIVATE_URL)
                    if not self.fresh and await is_logged_in(page):
                        self.how = "sesión reutilizada"
                    else:
                        self.how = await self._logged_login(page)
                    self._last_valid = self.clock()
                except PlaywrightError as exc:
                    if "Timeout" in type(exc).__name__ or "net::" in str(exc):
                        raise NetworkProblem(short_error(exc)) from None
                    raise
                yield page

    def _count(self, request) -> None:
        """Cuenta las peticiones que llegan al servidor (páginas y AJAX), no imágenes ni scripts."""
        if request.resource_type in ("document", "xhr", "fetch") and "usc.es" in request.url:
            self.on_request()

    async def _logged_login(self, page: Page) -> str:
        """_login dejando constancia: resultado, duración y cuánto hacía que la sesión servía."""
        started = self.clock()
        since = ""
        if self._last_valid is not None:
            since = f"; la sesión sirvió por última vez hace {(started - self._last_valid).total_seconds() / 60:.0f} min"
        try:
            how = await self._login(page)
        except BaseException as exc:
            error = short_error(exc) if isinstance(exc, PlaywrightError) else f"{type(exc).__name__}: {exc}"
            self._event("login_contraseña", f"fallo ({error}){since}")
            raise
        kind = "login_sso" if how == LOGIN_SSO else "login_contraseña"
        self._event(kind, f"ok en {(self.clock() - started).total_seconds():.0f} s{since}")
        return how

    def _event(self, kind: str, detail: str) -> None:
        if self.on_event is not None:
            self.on_event(kind, detail)

    async def _login(self, page: Page) -> str:
        """Devuelve LOGIN_PASSWORD o LOGIN_SSO."""
        await page.goto(PORTAL_URL)
        # Ruta grabada por el usuario en la fase 1 (recon/flujo.py).
        await page.get_by_role("link", name="Rexistrarse").click()
        await page.get_by_role("list").locator("a").filter(has_text="Comunidade universitaria").click()
        password_box = page.locator("input[type=password]")
        try:
            await password_box.wait_for(timeout=SSO_WAIT_MS)
        except PlaywrightError:
            # 11/11/2026: caducada la sesión de Deportes (~30 min) pero viva la del CAS, el CAS
            # deja entrar sin pedir contraseña y la casilla nunca sale. Antes: timeout, 5 veces.
            await page.goto(PRIVATE_URL)
            if await is_logged_in(page):
                self.guard.success()
                await save_storage_atomically(page.context, self.storage)
                return LOGIN_SSO
            await save_sanitized(page, Path("debug") / "inspect", "00_login_sin_contrasena")
            raise LoginFormProblem("tras «Comunidade universitaria» no sale la contraseña ni hay sesión iniciada") from None
        try:
            await page.wait_for_load_state("networkidle", timeout=15_000)  # que no se recargue tras rellenar
        except PlaywrightError:
            pass
        await save_sanitized(page, Path("debug") / "inspect", "00_login_cas")  # página pública: estructura
        user_box = page.get_by_role("textbox", name="Nombre de identificación")
        if await user_box.count() != 1:
            raise LoginFormProblem("no encuentro un único campo de usuario en el login")

        self.guard.before_password_login(self.clock().date())  # cuenta el intento; puede lanzar LoginBlocked
        await user_box.fill(self.user.get())
        await password_box.fill(self.password.get())
        # No se envía nada si los campos no quedaron como deben (no se muestran los valores).
        if (await user_box.input_value() != self.user.get()
                or len(await password_box.input_value()) != len(self.password.get())):
            raise LoginFormProblem("los campos del login no quedaron rellenos; no lo envío")
        await page.get_by_role("button", name="Identificarse").click()
        try:
            await page.wait_for_load_state("networkidle", timeout=20_000)
        except PlaywrightError:
            pass  # se clasifica con lo que haya

        result = await classify_login(page)
        if result is LoginResult.FORM_ERROR:
            await self.screenshot(page, "login_form")
            raise LoginFormProblem(result.value)
        if result is LoginResult.OK and "/deportes/privada/" not in page.url:
            await page.goto(PRIVATE_URL)
            if not await is_logged_in(page):
                result = LoginResult.UNKNOWN

        if result is LoginResult.OK:
            self.guard.success()
            await save_storage_atomically(page.context, self.storage)
            return LOGIN_PASSWORD
        await self.screenshot(page, "login")
        if result is LoginResult.REJECTED:
            self.guard.rejected(self.clock())
        else:
            self.guard.block(result.value, self.clock())
        raise LoginFailed(result.value)

    async def screenshot(self, page: Page, name: str) -> Path:
        """Captura para depurar. Puede tener datos personales: no sale de debug/."""
        self.debug_dir.mkdir(exist_ok=True)
        files = sorted(self.debug_dir.glob("*.png"))
        for old in files[: max(len(files) - DEBUG_KEEP + 1, 0)]:
            old.unlink()
        path = self.debug_dir / f"{self.clock():%Y%m%d-%H%M%S}_{name}.png"
        await page.screenshot(path=str(path), full_page=True)
        return path


async def is_logged_in(page: Page) -> bool:
    return "/deportes/privada/" in page.url and await page.get_by_text("Nova operación").count() > 0


async def classify_login(page: Page) -> LoginResult:
    if await is_logged_in(page) or "aplicacions.usc.es/deportes" in page.url:
        return LoginResult.OK
    html = (await page.content()).lower()
    if any(k in html for k in ("captcha", "recaptcha", "hcaptcha", "turnstile")):
        return LoginResult.CAPTCHA
    has_password = await page.locator("input[type=password]").count() > 0
    if has_password:
        # Solo si el aviso se ve: si el texto estuviera escondido en la plantilla, todo
        # fallo parecería «formulario incompleto» y nunca se bloquearía.
        required = page.get_by_text(re.compile(r"campo obligatorio", re.IGNORECASE))
        if await required.count() > 0 and await required.first.is_visible():
            return LoginResult.FORM_ERROR
        error = page.locator(".alert-danger, .errors, #msg, [role=alert], [class*=error]")
        if await error.count() > 0:
            return LoginResult.REJECTED
        return LoginResult.UNKNOWN
    if any(k in html for k in ("otp", "código", "codigo", "verificaci", "token", "mfa", "authenticator", "duo")):
        return LoginResult.SECOND_FACTOR
    return LoginResult.UNKNOWN


# --- Inspección (solo lectura): guarda HTML saneado para estudiar los selectores ---

async def save_sanitized(page: Page, out_dir: Path, name: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{name}.html"
    header = f"<!-- url: {clean_url(page.url)} -->\n"
    path.write_text(header + sanitize_html(await page.content()), encoding="utf-8")
    return path


async def inspect(session: Session, out_dir: Path, report: Callable[[str], None]) -> bool:
    """Recorre usuario → formulario → cuadrante → día → mes siguiente, sin reservar nada."""
    async with session.page() as page:
        report(f"Acceso: {session.how}.")
        steps = [
            ("01_usuario", None),
            ("02_formulario", _open_new_entry),
            ("03_cuadrante", _choose_campus_and_activity),
            ("04_dia_4", _click_day_4),
            ("05_dia_8_12", _next_month),
        ]
        for name, action in steps:
            try:
                if action is not None:
                    await action(page)
                    await page.wait_for_load_state("networkidle", timeout=15_000)
            except PlaywrightError as exc:
                path = await save_sanitized(page, out_dir, name + "_fallo")
                report(f"✗ {name}: {short_error(exc)}. Página guardada en {path}.")
                return False
            path = await save_sanitized(page, out_dir, name)
            report(f"✓ {name}: {clean_url(page.url)} → {path}")
        return True


CUADRANTE_URL = "https://aplicacions.usc.es/deportes/privada/usuario/venta/entrada/cuadrante.xhtml"


async def _open_new_entry(page: Page) -> None:
    # La grabación de la fase 1 acababa en cuadrante.xhtml: primero se prueba ir directo.
    await page.goto(CUADRANTE_URL)
    if "cuadrante.xhtml" in page.url and await page.locator('[id$="iTActividad_input"]').count() > 0:
        return
    # Si no, el menú: <a role="menuitem" class="ui-menuitem-link">, que sale tres veces (menús
    # duplicados). Se pulsa uno visible y se espera a que cambie la URL.
    await page.goto(PRIVATE_URL)
    async with page.expect_navigation(url=re.compile(r"cuadrante\.xhtml")):
        await page.locator("a.ui-menuitem-link:visible", has_text="Nova entrada/sesión").first.click()


ACTIVITY = "Acondicionamento físico en sala - Compostela"


async def _choose_campus_and_activity(page: Page) -> None:
    # Visto en 02_formulario: ids estables formPpl:sOMCampus (selectonemenu de PrimeFaces,
    # vacío al entrar) y formPpl:iTActividad:iTActividad (autocompletar con botón desplegable).
    campus = page.locator('[id="formPpl:sOMCampus"]')
    if "Santiago de Compostela" not in (await campus.inner_text()):
        await campus.locator(".ui-selectonemenu-trigger").click()
        await page.locator('[id="formPpl:sOMCampus_items"] li[data-label="Santiago de Compostela"]').click()
        await page.wait_for_load_state("networkidle", timeout=15_000)
    await page.locator('[id="formPpl:iTActividad:iTActividad"] button.ui-autocomplete-dropdown').click()
    panel = page.locator('[id="formPpl:iTActividad:iTActividad_panel"]')
    await panel.locator("li", has_text=ACTIVITY).first.click()


def day_cell(page: Page, d: int, month: int, year: int):
    """Celda exacta del calendario (jQuery UI): data-month empieza en 0. Sustituye al `.nth(1)`."""
    return page.locator(
        f'td[data-handler="selectDay"][data-month="{month - 1}"][data-year="{year}"] > a'
    ).filter(has_text=re.compile(rf"^{d}$"))


async def _click_day_4(page: Page) -> None:
    # El 4 sale dos veces en noviembre (4/11 y 4/12); con data-month no hay ambigüedad.
    await day_cell(page, 4, 11, 2026).click()


async def _next_month(page: Page) -> None:
    # Cambio de mes con el desplegable del calendario, y luego el 8/12 (festivo, martes).
    await page.locator("select.ui-datepicker-month:visible").select_option(label="Dec")
    await page.wait_for_load_state("networkidle", timeout=15_000)
    await day_cell(page, 8, 12, 2026).click()


# --- JavaScript para leer la página ---

_ROWS_JS = """(sel) => Array.from(document.querySelectorAll(sel)).map(tr =>
    Array.from(tr.children).map(td => {
        const c = td.cloneNode(true);
        c.querySelectorAll('.ui-column-title').forEach(e => e.remove());  // títulos en modo responsive
        return c.textContent;
    }))"""

_CUADRANTE_JS = """() => {
    const t = document.querySelector('#tablaCuadrante');
    if (!t) return null;
    const rows = Array.from(t.querySelectorAll(':scope > tbody > tr'));
    return {
        header: rows.length ? rows[0].textContent : '',
        rows: rows.map(tr => {
            const tds = Array.from(tr.querySelectorAll(':scope > td'));
            return {
                hours: tds[0] ? tds[0].textContent : '',
                text: tds[1] ? tds[1].textContent : '',
                has_checkbox: !!(tds[1] && tds[1].querySelector('input[type=checkbox]')),
            };
        }),
    };
}"""

_HEADER_IS_JS = """(d) => {
    const t = document.querySelector('#tablaCuadrante');
    const first = t && t.querySelector('tr');
    return !!first && first.textContent.includes(d);
}"""


class DayNotAvailable(Exception):
    """El calendario no ofrece ese día (por ejemplo, demasiado lejano)."""


# --- Lectura ---

async def read_account_on(page: Page) -> Account:
    """Página de usuario recién cargada (el Resumen tarda en reflejar cambios: nunca se reutiliza)."""
    await page.goto(PRIVATE_URL)
    resumen = await page.evaluate(_ROWS_JS, '[id$="tablaResumenVentas_data"] > tr')
    avisos = await page.evaluate(_ROWS_JS, '[id$="tablaAvisosUsuarios_data"] > tr')
    return parse_account(resumen, avisos)


async def read_slots_on(page: Page, day: date) -> list[Slot]:
    await open_cuadrante(page, day)
    data = await page.evaluate(_CUADRANTE_JS)
    if data is None:
        raise ParseError("no hay #tablaCuadrante")
    if parse_header_date(data["header"]) != day:
        raise ParseError("el cuadrante no muestra la fecha pedida")
    return parse_slots(day, [SlotRow(r["hours"], r["text"], r["has_checkbox"]) for r in data["rows"]])


async def open_cuadrante(page: Page, day: date) -> None:
    """Cuadrante de `day`: formulario, campus y actividad, mes del calendario y día exacto."""
    await _open_new_entry(page)
    await _choose_campus_and_activity(page)
    await page.wait_for_load_state("networkidle", timeout=15_000)
    month = page.locator("select.ui-datepicker-month:visible")
    year = page.locator("select.ui-datepicker-year:visible")
    if await year.count() and await year.input_value() != str(day.year):
        await year.select_option(label=str(day.year))
    await month.select_option(index=day.month - 1)
    cell = day_cell(page, day.day, day.month, day.year)
    if await cell.count() == 0:
        raise DayNotAvailable(f"el calendario no ofrece el {day:%d/%m/%Y}")
    await cell.first.click()
    # El cuadrante se actualiza con retraso: se espera a que la cabecera muestre esa fecha.
    await page.wait_for_function(_HEADER_IS_JS, arg=f"{day:%d/%m/%Y}", timeout=20_000)


async def open_booking_detail(page: Page, start: datetime) -> None:
    """Detalle (ampliar.xhtml) de la entrada que empieza en `start`, desde un Resumen recién cargado."""
    await page.goto(PRIVATE_URL)
    stamp = f"{start:%d/%m/%Y %H:%M}-"
    rows = page.locator('[id$="tablaResumenVentas_data"] > tr').filter(has_text=stamp).filter(has_text="Pendente inicio")
    if await rows.count() != 1:
        raise ParseError(f"no encuentro una única entrada pendiente del {stamp[:-1]}")
    async with page.expect_navigation(url=re.compile(r"ampliar\.xhtml")):
        await rows.locator('button[title="Ampliar"]').click()
    await page.wait_for_load_state("networkidle", timeout=15_000)


# --- Utilidades de página ---

_BUTTONS_JS = """(names) => Array.from(document.querySelectorAll('button, a')).filter(b =>
        names.some(n => (b.textContent || '').trim() === n) && b.offsetParent !== null)
    .map(b => ({tag: b.tagName, type: b.getAttribute('type'), id: b.id,
                onclick: (b.getAttribute('onclick') || '').slice(0, 300),
                cls: b.className}))"""

_DIALOGS_JS = """() => Array.from(document.querySelectorAll('.ui-dialog, .ui-confirm-dialog')).map(d => ({
        id: d.id, cls: d.className, visible: d.offsetParent !== null || getComputedStyle(d).display !== 'none',
        buttons: Array.from(d.querySelectorAll('button')).map(b => (b.textContent || '').trim())}))"""

_VISIBLE_DIALOG_JS = r"""() => Array.from(document.querySelectorAll('.ui-dialog')).filter(d =>
        getComputedStyle(d).display !== 'none' && getComputedStyle(d).visibility !== 'hidden')
    .map(d => ({id: d.id, text: (d.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 300)}))"""

_AMOUNT = re.compile(r"Importe:\s*([\d.,]+)\s*€")


def slot_checkbox(page: Page, start: datetime):
    hours = f"{start:%H:%M}-"
    return page.locator("#tablaCuadrante .ui-selectbooleancheckbox").filter(
        has_text=re.compile(rf"^\s*{re.escape(hours)}\d{{2}}:\d{{2}}\s*$")
    )


async def tick(checkbox) -> None:
    """Marca una casilla de PrimeFaces (el input real está oculto) y comprueba que quedó marcada."""
    await checkbox.locator(".ui-chkbox-box").click()
    if await checkbox.locator("input[type=checkbox]").get_attribute("aria-checked") != "true":
        raise ParseError("la casilla no quedó marcada")


def visible_button(page: Page, label: str):
    return page.locator("button:visible").filter(has_text=re.compile(rf"^\s*{re.escape(label)}\s*$"))


async def visible_dialogs(page: Page) -> list[dict]:
    return await page.evaluate(_VISIBLE_DIALOG_JS)


def classify_dialog(text: str) -> Exception:
    """Avisos de la plataforma. Se conserva el texto literal (distingue tope de penalización)."""
    if "máximo de 3 reservas" in text:
        return LimitReached(text)
    if "penalización" in text:
        return Penalized(text)
    return UnexpectedPage(f"aviso no reconocido: {text}")


async def look_at_booking(session: Session, start: datetime, out_dir: Path, report: Callable[[str], None]) -> None:
    """Solo mirar: abre el detalle y describe «Cambiar» y «Anular» sin pulsarlos."""
    async with session.page() as page:
        report(f"Acceso: {session.how}.")
        await open_booking_detail(page, start)
        path = await save_sanitized(page, out_dir, "4b_detalle")
        report(f"Detalle: {clean_url(page.url)} → {path}")
        for b in await page.evaluate(_BUTTONS_JS, ["Cambiar", "Anular"]):
            report(f"  botón {b['id'] or '(sin id)'}: <{b['tag']} type={b['type']} class='{b['cls'][:60]}'>")
            report(f"    onclick: {b['onclick'] or '(vacío)'}")
        for d in await page.evaluate(_DIALOGS_JS):
            report(f"  diálogo {d['id']}: visible={d['visible']} botones={d['buttons']} class='{d['cls'][:60]}'")


# --- Operaciones. Con dry=True se paran ANTES del clic final con DryRunStop. ---

async def _verify(page: Page, want_present: bool, start: datetime, report: Callable[[str], None]) -> Account:
    """Relee el Resumen hasta 3 veces: tarda en reflejar los cambios (visto el 01/11)."""
    for attempt in range(3):
        account = await read_account_on(page)
        if any(same_instant(b.start, start) for b in account.bookings) == want_present:
            return account
        report(f"  el Resumen aún no lo refleja (lectura {attempt + 1}/3); espero 10 s")
        await page.wait_for_timeout(10_000)
    return account


async def final_click(page: Page, button, what: str, report: Callable[[str], None]) -> None:
    """El clic que hace la operación. Si después falla la red, no se sabe si se hizo:
    no se reintenta, se relee la cuenta y se lanza UncertainOutcome."""
    report(f"CLIC REAL: {what}.")
    try:
        async with page.expect_response(lambda r: r.request.method == "POST", timeout=30_000) as resp:
            await button.click()
        response = await resp.value
        report(f"  respuesta del servidor: {response.status} {clean_url(response.url)}")
    except PlaywrightError as exc:
        account = None
        try:
            account = await read_account_on(page)
        except Exception:  # noqa: BLE001 - si tampoco se puede leer, se dice
            pass
        raise UncertainOutcome(f"la web no respondió tras {what} ({short_error(exc)})", account) from None
    try:
        await page.wait_for_load_state("networkidle", timeout=20_000)
    except PlaywrightError:
        pass
    await page.wait_for_timeout(2_000)  # avisos que PrimeFaces pinta tras la respuesta


async def book_on(page: Page, start: datetime, *, dry: bool, out_dir: Path, report: Callable[[str], None]) -> Account:
    """Reserva. Antes del clic final: importe 0,00 €, tarifa de abono, día y hora, y las 2 casillas."""
    await open_cuadrante(page, start.date())
    box = slot_checkbox(page, start)
    if await box.count() != 1:
        raise SlotFull(f"no hay casilla para las {start:%H:%M} (llena o inexistente)")
    await tick(box)
    await visible_button(page, "Reservar").first.click()  # lleva a la confirmación; no reserva
    try:
        await page.wait_for_url(re.compile(r"confirmacion\.xhtml"), timeout=15_000)
    except PlaywrightError:
        dialogs = await visible_dialogs(page)
        await save_sanitized(page, out_dir, "reservar_aviso")
        if dialogs:
            raise classify_dialog(dialogs[0]["text"]) from None
        raise ParseError("ni pantalla de confirmación ni aviso tras «Reservar»") from None
    await page.wait_for_load_state("networkidle", timeout=15_000)
    await save_sanitized(page, out_dir, "confirmacion")

    body = await page.locator("body").inner_text()
    amount = _AMOUNT.search(body)
    # Visto el 01/11: la tarifa es un autocompletar; su texto está en el valor del input.
    tarifa = await page.locator('[id="formPpl:iTTarifa:iTTarifa_input"]').input_value()
    report(f"Confirmación: importe={amount.group(1) if amount else '¿?'} € | tarifa: {tarifa.strip() or '¿?'}")
    if not amount:
        raise UnexpectedPage("no encuentro el importe en la confirmación: no confirmo")
    if amount.group(1) != "0,00":
        raise PaymentRequired(f"importe {amount.group(1)} €")
    if "gratuíta con Abono" not in tarifa:
        raise UnexpectedPage(f"no puedo verificar que la tarifa sea la del abono ({tarifa.strip() or 'vacía'}): no confirmo")
    if f"{start:%d/%m/%Y}" not in body or f"{start:%H:%M}" not in body:
        raise UnexpectedPage("la confirmación no muestra el día y la hora pedidos")
    boxes = page.locator(".ui-selectbooleancheckbox:visible")
    if await boxes.count() != 2:
        raise UnexpectedPage(f"se esperaban 2 casillas (consentimiento y salud) y hay {await boxes.count()}")
    for i in range(2):
        await tick(boxes.nth(i))
    confirm = visible_button(page, "Confirmar entrada")
    if await confirm.count() != 1:
        raise UnexpectedPage("no hay un único botón «Confirmar entrada»")
    if dry:
        raise DryRunStop(f"habría reservado {start:%d/%m %H:%M} (importe 0,00 €, tarifa de abono); "
                         "paré antes de «Confirmar entrada»")

    await final_click(page, confirm, f"«Confirmar entrada» ({start:%d/%m %H:%M}, 0,00 €)", report)
    await save_sanitized(page, out_dir, "reservar_despues")
    for d in await visible_dialogs(page):
        report(f"  aviso tras el clic: {d['text']}")
    return await _verify(page, True, start, report)


async def change_on(page: Page, current: datetime, new: datetime, *, dry: bool, out_dir: Path,
                    report: Callable[[str], None]) -> Account:
    """Cambio con la función «Cambiar» de la plataforma (nunca anular y reservar).

    En el cambio, el «Reservar» del cuadrante YA CONFIRMA (no hay pantalla intermedia):
    el simulacro se para antes de ese clic.
    """
    await open_booking_detail(page, current)
    await visible_button(page, "Cambiar").first.click()
    await page.wait_for_load_state("networkidle", timeout=15_000)
    dialogs = await visible_dialogs(page)
    if dialogs:
        raise classify_dialog(dialogs[0]["text"])
    try:
        await page.wait_for_function(_HEADER_IS_JS, arg=f"{new:%d/%m/%Y}", timeout=15_000)
    except PlaywrightError:
        raise ParseError("tras «Cambiar» no aparece el cuadrante de ese día") from None
    box = slot_checkbox(page, new)
    if await box.count() != 1:
        raise SlotFull(f"no hay casilla para las {new:%H:%M} (llena o inexistente)")
    await tick(box)
    reserve = visible_button(page, "Reservar")
    if await reserve.count() != 1:
        raise UnexpectedPage("no hay un único botón «Reservar» en el modo cambio")
    if dry:
        raise DryRunStop(f"habría cambiado {current:%d/%m %H:%M} a las {new:%H:%M}; "
                         "paré antes de «Reservar» (en el cambio, ese clic confirma)")

    await final_click(page, reserve, f"«Reservar» en modo cambio ({current:%d/%m %H:%M} → {new:%H:%M})", report)
    await save_sanitized(page, out_dir, "cambio_despues")
    amount = _AMOUNT.search(await page.locator("body").inner_text())
    if "confirmacion.xhtml" in page.url or (amount and amount.group(1) != "0,00"):
        raise PaymentRequired("tras «Reservar» en el cambio apareció confirmación o importe: no sigo")
    for d in await visible_dialogs(page):
        report(f"  aviso tras el clic: {d['text']}")
        if "Erro" in d["text"]:
            raise UnexpectedPage(d["text"])
    return await _verify(page, True, new, report)


async def cancel_on(page: Page, start: datetime, *, dry: bool, out_dir: Path, report: Callable[[str], None]) -> Account:
    """Anulación: «Anular» → diálogo «Desexa eliminar esta entrada?» → «Si».

    El simulacro no pulsa ni «Anular»: comprueba que el botón está y que pide confirmación.
    """
    await open_booking_detail(page, start)
    cancel = visible_button(page, "Anular")
    if await cancel.count() != 1:
        raise UnexpectedPage("no hay un único botón «Anular»")
    if "PrimeFaces.confirm" not in (await cancel.get_attribute("onclick") or ""):
        raise UnexpectedPage("«Anular» ya no pide confirmación: no lo toco")
    if dry:
        raise DryRunStop(f"habría anulado {start:%d/%m %H:%M}; el botón «Anular» está y pide confirmación, "
                         "y no lo he pulsado")

    await cancel.click()  # solo abre el diálogo (PrimeFaces.confirm)
    dialog = page.locator('[id="formPpl:idEliminarObjeto"]')
    await dialog.wait_for(state="visible", timeout=10_000)
    text = " ".join((await dialog.inner_text()).split())
    if "eliminar esta entrada" not in text:
        raise UnexpectedPage(f"diálogo inesperado: {text}")
    yes = dialog.locator("button").filter(has_text=re.compile(r"^\s*Si\s*$"))
    await final_click(page, yes, f"«Si» en «{text}» ({start:%d/%m %H:%M})", report)
    await save_sanitized(page, out_dir, "anular_despues")
    for d in await visible_dialogs(page):
        report(f"  aviso tras el clic: {d['text']}")
    return await _verify(page, False, start, report)


# --- Envoltorios para la consola (python -m gymbot dry|real …) ---

async def _cli(session: Session, op, report: Callable[[str], None]) -> Account | None:
    async with session.page() as page:
        report(f"Acceso: {session.how}.")
        try:
            return await op(page)
        except DryRunStop as stop:
            report(f"SIMULACRO: {stop}. No se ha hecho nada.")
            return None


async def dry_book(session, start, out_dir, report):
    return await _cli(session, lambda p: book_on(p, start, dry=True, out_dir=out_dir, report=report), report)


async def dry_change(session, current, new, out_dir, report):
    return await _cli(session, lambda p: change_on(p, current, new, dry=True, out_dir=out_dir, report=report), report)


async def dry_cancel(session, start, out_dir, report):
    return await _cli(session, lambda p: cancel_on(p, start, dry=True, out_dir=out_dir, report=report), report)


async def real_book(session, start, out_dir, report):
    return await _cli(session, lambda p: book_on(p, start, dry=False, out_dir=out_dir, report=report), report)


async def real_change(session, current, new, out_dir, report):
    return await _cli(session, lambda p: change_on(p, current, new, dry=False, out_dir=out_dir, report=report), report)


async def real_cancel(session, start, out_dir, report):
    return await _cli(session, lambda p: cancel_on(p, start, dry=False, out_dir=out_dir, report=report), report)


# --- Cliente del bot ---

class RealUSC:
    """USCClient contra la web real.

    - `dry_run`: reservar, cambiar y anular se paran antes del clic final (DryRunStop).
    - `batch()`: un único navegador para toda una orden del bot; se cierra al acabarla.
    - Los errores se traducen a los del dominio: los fatales (pago, página inesperada,
      login) pausan el bot; los de red no.
    """

    def __init__(self, session: Session, *, dry_run: bool, out_dir: Path = Path("debug") / "inspect",
                 report: Callable[[str], None] | None = None) -> None:
        self.session = session
        self.dry_run = dry_run
        self.out_dir = out_dir
        self.report = report or (lambda message: None)
        self._batch_page: Page | None = None

    @asynccontextmanager
    async def batch(self) -> AsyncIterator[None]:
        if self._batch_page is not None:
            yield
            return
        async with _translate_errors():
            async with self.session.page() as page:
                self._batch_page = page
                try:
                    yield
                finally:
                    self._batch_page = None

    @asynccontextmanager
    async def _page(self) -> AsyncIterator[Page]:
        async with _translate_errors():
            if self._batch_page is not None:
                yield self._batch_page
            else:
                async with self.session.page() as page:
                    yield page

    @asynccontextmanager
    async def forced_dry(self) -> AsyncIterator[None]:
        """AUTO_DRY_RUN: durante lo automático, simulacro aunque las órdenes sean reales."""
        previous, self.dry_run = self.dry_run, True
        try:
            yield
        finally:
            self.dry_run = previous

    async def get_account(self) -> Account:
        async with self._page() as page:
            return await read_account_on(page)

    async def get_slots(self, day: date) -> list[Slot]:
        async with self._page() as page:
            return await read_slots_on(page, day)

    async def book(self, start: datetime) -> Booking:
        async with self._page() as page:
            account = await book_on(page, start, dry=self.dry_run, out_dir=self.out_dir, report=self.report)
            return _booking_at(account, start)

    async def change(self, booking: Booking, new_start: datetime) -> Booking:
        async with self._page() as page:
            account = await change_on(page, booking.start, new_start, dry=self.dry_run,
                                      out_dir=self.out_dir, report=self.report)
            return _booking_at(account, new_start)

    async def cancel(self, booking: Booking) -> None:
        async with self._page() as page:
            account = await cancel_on(page, booking.start, dry=self.dry_run, out_dir=self.out_dir, report=self.report)
            if any(same_instant(b.start, booking.start) for b in account.bookings):
                raise UncertainOutcome("pulsé «Si» pero la reserva sigue en tu cuenta", account)


def _booking_at(account: Account, start: datetime) -> Booking:
    booking = next((b for b in account.bookings if same_instant(b.start, start)), None)
    if booking is None:
        raise UncertainOutcome("hice el clic final, pero la reserva no aparece en tu cuenta", account)
    return booking


@asynccontextmanager
async def _translate_errors() -> AsyncIterator[None]:
    """Errores de esta capa → errores del dominio (gymbot.usc)."""
    try:
        yield
    except (USCError, FatalUSCError):
        raise
    except LoginBlocked as exc:
        raise LoginFailed(str(exc)) from None
    except ParseError as exc:
        raise UnexpectedPage(str(exc)) from None
    except (NetworkProblem, LoginFormProblem, DayNotAvailable) as exc:
        raise USCError(str(exc)) from None
    except PlaywrightError as exc:
        # Antes del clic final (después lo trata final_click): no se hizo nada.
        raise USCError(f"la web tardó demasiado o falló ({short_error(exc)})") from None
