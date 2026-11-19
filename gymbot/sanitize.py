"""HTML sin datos personales ni tokens, para estudiar la estructura de la web.

Se conserva: etiquetas, clases, ids, roles y tipos (lo que sirve para los
selectores) y solo los textos útiles: fechas, horas, contadores (n/45), números
pequeños (días del calendario) y vocabulario conocido de la interfaz.
Todo lo demás (nombres, DNI, teléfonos, numeraciones, correos) se sustituye por ▒.
Fuera: <script>, <style>, comentarios, `value` de los inputs (ViewState), `src`,
y de los enlaces la query y cualquier `;jsessionid=…`.
"""

from __future__ import annotations

import re
import unicodedata
from html import escape
from html.parser import HTMLParser

MASK = "▒"

_KEEP_PATTERNS = [
    re.compile(r"^\d{1,2}/\d{1,2}(/\d{4})?$"),  # 2/11, 02/11/2026
    re.compile(r"^\d{1,2}:\d{2}(-\d{1,2}:\d{2})?$"),  # 18:40, 18:40-20:10
    re.compile(r"^\d{1,2}/\d{1,2}/\d{4}-\d{1,2}/\d{1,2}/\d{4}$"),  # 16/10/2026-15/11/2026
    re.compile(r"^\(\d{1,2}/\d{1,2}\)$"),  # (31/45)
    re.compile(r"^\d{1,2}$"),  # días del calendario
    re.compile(r"^\d{4}$"),  # año
    re.compile(r"^\d+,\d{2}€?$"),  # importes: 0,00€
    re.compile(r"^[^\w]+$"),  # puntuación y símbolos sueltos
]

# Vocabulario de la interfaz (sin tildes, en minúsculas). Lo que no esté aquí se enmascara.
_VOCAB = set("""
a o os as e de do da dos das en no na nos nas ao para por con sen que un unha non si ata desde ou y
nova novo operacion entrada sesion inscricion abono bono reserva reservas instalacion solicitude
devolucion creditos xustificante alta colectivo especial usuario usuaria usuarioa tutelado tutelada
competicion interna modulos practicas xogador xogadora xogadora historico categorias actividade actividades
fisico fisica deportiva dirixida instalacions practica libre deportes usc campus todos lugo santiago
compostela acondicionamento sala complexo deportivo estadio cuadrante entradas data actual mostrar
completo horas hora datas reservar volver confirmar cambiar anular pechar entendido ampliar resumen
avisos aviso mensaxe mensaxes unds tipo numeracion estado activo activa pendente inicio finalizado
finalizada pagada tarifa importe gratuita gratuíta multideporte acondicionam fis dias dia periodo
cotas descontos forma pagamento pedido asistencias asistencia cuestionarios cuestionario cubrir aptitude
existe existen penalizacion falta notificacions novas ler erro error so se poden ter maximo reservas
pendentes nesta debe seleccionar franxa horaria prazas libres sin plazas identificacion datos persoais
carro compra buscar entrar rexistrarse autenticacion comunidade universitaria persoas externas idioma
galego espanol ingles lunes martes miercoles jueves viernes sabado domingo luns mercores xoves venres
xaneiro febreiro marzo abril maio xuno xullo agosto setembro outubro novembro decembro
out nov dec xan feb mar abr mai xun xul ago set l m x v s d
consentimento tratamento lexislacion vixente acepto termos condicions declaro presento ningun
enfermidade limitacion impida esta recomenda encarecidamente recoñecemento recoñecemento medico previo
garantir saude opcionais curso responsable bloquear instalacions cambio cambios anulacion
nombre identificacion contrasena contraseña iniciar sesion acceder usuario clave login cas
nome apelidos nif sexo legal rexistral nacemento direccion telefonos emails codigo qr categoria
colectivos alumnado webcam instalar app tutelados novo
""".split())

_DROP_CONTENT = {"script", "style", "noscript", "svg"}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_KEEP_ATTRS_RAW = {"class", "id", "role", "type", "for", "name", "data-handler", "data-event",
                   "data-month", "data-year", "colspan", "rowspan", "disabled", "checked", "selected",
                   "aria-selected", "aria-disabled", "aria-checked", "aria-expanded"}
_KEEP_ATTRS_TEXT = {"title", "aria-label", "placeholder", "alt", "data-label"}


def _plain(word: str) -> str:
    decomposed = unicodedata.normalize("NFKD", word)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def mask_text(text: str) -> str:
    out = []
    for token in re.split(r"(\s+)", text):
        if not token or token.isspace():
            out.append(token)
            continue
        core = token.strip(".,:;«»\"'¿?¡!")
        if any(p.match(token) or p.match(core) for p in _KEEP_PATTERNS):
            out.append(token)
            continue
        core = core.strip("()")
        words = [w for w in re.split(r"[/\-]", _plain(core)) if w]
        if words and all(w in _VOCAB for w in words):
            out.append(token)
        else:
            out.append(MASK)
    return "".join(out)


def clean_url(url: str) -> str:
    """Solo la ruta: sin query, sin fragmento y sin ;jsessionid."""
    url = re.sub(r";jsessionid=[^?#/]*", "", url, flags=re.IGNORECASE)
    return re.split(r"[?#]", url, maxsplit=1)[0]


class _Sanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._drop_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in _DROP_CONTENT:
            self._drop_depth += 1
            return
        if self._drop_depth:
            return
        kept = []
        for name, value in attrs:
            if value is None:
                kept.append(name)
            elif name in _KEEP_ATTRS_RAW:
                kept.append(f'{name}="{escape(value)}"')
            elif name in _KEEP_ATTRS_TEXT:
                kept.append(f'{name}="{escape(mask_text(value))}"')
            elif name in ("href", "action"):
                kept.append(f'{name}="{escape(clean_url(value))}"')
            elif name == "value" and dict(attrs).get("type") in ("submit", "button"):
                kept.append(f'value="{escape(mask_text(value))}"')
            # el resto (value, src, onclick, style…) fuera
        self.out.append(f"<{tag}{' ' if kept else ''}{' '.join(kept)}>")

    def handle_endtag(self, tag):
        if tag in _DROP_CONTENT:
            self._drop_depth = max(self._drop_depth - 1, 0)
            return
        if self._drop_depth or tag in _VOID:
            return
        self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if not self._drop_depth and data.strip():
            self.out.append(escape(mask_text(data)))
        elif not self._drop_depth:
            self.out.append(" " if data else "")

    def handle_comment(self, data):
        pass


def sanitize_html(html: str) -> str:
    parser = _Sanitizer()
    parser.feed(html)
    parser.close()
    return re.sub(r"\s{2,}", " ", "".join(parser.out))
