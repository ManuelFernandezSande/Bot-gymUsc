"""Carga de configuración desde GYMBOT_ENV_FILE (o el fichero por defecto) y el entorno.

Las variables de entorno tienen prioridad sobre el fichero. Ningún valor secreto
aparece en repr, str, mensajes de error ni salida de check-config.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, Mapping, TypeVar

from dotenv import dotenv_values

DEFAULT_ENV_FILE = Path.home() / ".config" / "gymbot" / ".env"

KEYS = ("GYMBOT_MODE", "USC_USER", "USC_PASS", "TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "DRY_RUN", "AUTO_DRY_RUN",
        "GYMBOT_DAILY_REQUESTS")
DEFAULT_DAILY_REQUESTS = 1500  # peticiones a la web por día (documentos y AJAX)
USC_KEYS = ("USC_USER", "USC_PASS")
MODES = ("sim", "real")
DEFAULT_MODE = "sim"

# Valores de env.example que no deben tomarse por reales.
EXAMPLE_VALUES = {"USC_USER": "nome.apelido@rai.usc.es"}

_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]+$")
_CHAT_ID_RE = re.compile(r"^-?\d+$")

OK = "OK"
MISSING = "falta"
EXAMPLE = "valor de ejemplo"
INVALID = "formato inválido"

T = TypeVar("T")


class Secret(Generic[T]):
    """Envuelve un valor para que no se filtre al imprimirlo o formatearlo."""

    __slots__ = ("_value",)

    def __init__(self, value: T) -> None:
        self._value = value

    def get(self) -> T:
        return self._value

    def __repr__(self) -> str:
        return "Secret('***')"

    def __str__(self) -> str:
        return "***"

    def __format__(self, spec: str) -> str:
        return "***"


class ConfigError(Exception):
    """Error de configuración. El mensaje nunca contiene valores."""


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    source: str | None  # "entorno", "fichero" o None si falta
    note: str = ""


@dataclass(frozen=True)
class Config:
    mode: str  # "sim" o "real"
    usc_user: Secret[str] | None  # None en modo simulado
    usc_pass: Secret[str] | None
    telegram_token: Secret[str]
    telegram_chat_id: Secret[int]
    dry_run: bool
    auto_dry_run: bool  # lo automático (cola, vigilancias, modo seguro) en simulacro
    daily_requests: int
    env_file: Path | None


def resolve_env_file(environ: Mapping[str, str]) -> Path | None:
    explicit = environ.get("GYMBOT_ENV_FILE", "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise ConfigError(f"GYMBOT_ENV_FILE apunta a un fichero que no existe: {path}")
        return path
    return DEFAULT_ENV_FILE if DEFAULT_ENV_FILE.is_file() else None


def read_values(environ: Mapping[str, str]) -> tuple[dict[str, tuple[str, str]], Path | None]:
    """Devuelve {clave: (valor, origen)} solo con las claves conocidas y no vacías."""
    env_file = resolve_env_file(environ)
    merged: dict[str, tuple[str, str]] = {}
    if env_file is not None:
        # interpolate=False: una contraseña con "${...}" no debe expandirse.
        for key, value in dotenv_values(env_file, interpolate=False).items():
            if key in KEYS and value is not None and value.strip():
                merged[key] = (value.strip(), "fichero")
    for key in KEYS:
        value = environ.get(key)
        if value is not None and value.strip():
            merged[key] = (value.strip(), "entorno")
    return merged, env_file


def _status(key: str, value: str) -> tuple[str, str]:
    if key == "GYMBOT_MODE":
        if value not in MODES:
            return INVALID, "se espera sim o real"
        return OK, "simulado" if value == "sim" else "web real"
    if EXAMPLE_VALUES.get(key) == value:
        return EXAMPLE, ""
    if key == "TELEGRAM_TOKEN" and not _TOKEN_RE.match(value):
        return INVALID, "se espera <número>:<cadena>"
    if key == "TELEGRAM_CHAT_ID" and not _CHAT_ID_RE.match(value):
        return INVALID, "se espera un número entero"
    if key in ("DRY_RUN", "AUTO_DRY_RUN"):
        if value not in ("0", "1"):
            return INVALID, "se espera 0 o 1"
        return OK, "simulado" if value == "1" else "acciones reales"
    if key == "GYMBOT_DAILY_REQUESTS":
        if not value.isdigit() or int(value) < 50:
            return INVALID, "se espera un número entero ≥ 50"
        return OK, f"{value} peticiones al día"
    return OK, ""


def check(environ: Mapping[str, str] | None = None) -> tuple[list[Check], Path | None]:
    """Estado de cada variable, sin valores. Puede lanzar ConfigError."""
    values, env_file = read_values(os.environ if environ is None else environ)
    mode = values.get("GYMBOT_MODE", (DEFAULT_MODE, ""))[0]
    checks = []
    for key in KEYS:
        if key in USC_KEYS and mode == "sim":
            # En simulado no se usan: ni se exigen ni se validan.
            checks.append(Check(key, OK, None, "no se usa en modo simulado"))
            continue
        if key not in values:
            if key == "GYMBOT_MODE":
                checks.append(Check(key, OK, None, "por defecto sim, simulado"))
            elif key == "DRY_RUN":
                checks.append(Check(key, OK, None, "por defecto 1, simulado"))
            elif key == "AUTO_DRY_RUN":
                checks.append(Check(key, OK, None, "por defecto 1: lo automático, en simulacro"))
            elif key == "GYMBOT_DAILY_REQUESTS":
                checks.append(Check(key, OK, None, f"por defecto {DEFAULT_DAILY_REQUESTS} peticiones al día"))
            else:
                checks.append(Check(key, MISSING, None))
            continue
        value, source = values[key]
        status, note = _status(key, value)
        checks.append(Check(key, status, source, note))
    return checks, env_file


def state_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Carpeta de estado fuera del repo: sesión de Playwright y freno de logins.

    Por defecto, la del fichero de secretos (~/.config/gymbot). En Docker, GYMBOT_STATE_DIR.
    """
    environ = os.environ if environ is None else environ
    explicit = environ.get("GYMBOT_STATE_DIR", "").strip()
    return Path(explicit).expanduser() if explicit else DEFAULT_ENV_FILE.parent


def data_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Base de datos y exportaciones. Por defecto data/ (fuera de git). En Docker, un volumen."""
    environ = os.environ if environ is None else environ
    explicit = environ.get("GYMBOT_DATA_DIR", "").strip()
    return Path(explicit).expanduser() if explicit else Path("data")


def load_usc_credentials(environ: Mapping[str, str] | None = None) -> tuple[Secret[str], Secret[str]]:
    """Usuario y contraseña de la USC, sea cual sea GYMBOT_MODE (para las sondas de la fase 4)."""
    values, _ = read_values(os.environ if environ is None else environ)
    bad = []
    for key in USC_KEYS:
        if key not in values:
            bad.append(f"{key} ({MISSING})")
        elif EXAMPLE_VALUES.get(key) == values[key][0]:
            bad.append(f"{key} ({EXAMPLE})")
    if bad:
        raise ConfigError("Credenciales de la USC: " + ", ".join(bad))
    return Secret(values["USC_USER"][0]), Secret(values["USC_PASS"][0])


def load(environ: Mapping[str, str] | None = None) -> Config:
    environ = os.environ if environ is None else environ
    checks, env_file = check(environ)
    bad = [c.name for c in checks if c.status != OK]
    if bad:
        raise ConfigError("Configuración incompleta o inválida: " + ", ".join(bad))
    values, _ = read_values(environ)
    mode = values.get("GYMBOT_MODE", (DEFAULT_MODE, ""))[0]
    real = mode == "real"
    return Config(
        mode=mode,
        usc_user=Secret(values["USC_USER"][0]) if real else None,
        usc_pass=Secret(values["USC_PASS"][0]) if real else None,
        telegram_token=Secret(values["TELEGRAM_TOKEN"][0]),
        telegram_chat_id=Secret(int(values["TELEGRAM_CHAT_ID"][0])),
        dry_run=values.get("DRY_RUN", ("1", ""))[0] == "1",
        auto_dry_run=values.get("AUTO_DRY_RUN", ("1", ""))[0] == "1",
        daily_requests=int(values.get("GYMBOT_DAILY_REQUESTS", (str(DEFAULT_DAILY_REQUESTS), ""))[0]),
        env_file=env_file,
    )
