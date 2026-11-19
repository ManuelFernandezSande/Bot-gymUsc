"""Freno de logins con contraseña, persistente en disco (sobrevive a reinicios).

- 2 rechazos de contraseña seguidos → bloqueado.
- Captcha, segundo factor o página de login desconocida → bloqueado, sin contar
  como rechazo (no se sabe qué es y no se insiste).
- Como mucho MAX_LOGINS_PER_DAY envíos de contraseña al día.
- Un timeout o un error de red no cuenta como rechazo.
- Solo se desbloquea a mano (`python -m gymbot unlock`, con confirmación escrita).
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

MAX_REJECTIONS = 2
MAX_LOGINS_PER_DAY = 10  # 09/11/2026: con 5 se llegó a 3 un día normal (la sesión dura pocas horas)


class LoginBlocked(Exception):
    """No se debe intentar el login. El mensaje es apto para el usuario."""


@dataclass
class _State:
    rejections: int = 0
    locked: str | None = None
    locked_at: str | None = None
    logins_day: str | None = None
    logins_count: int = 0


@dataclass
class LoginGuard:
    path: Path
    _state: _State = field(default_factory=_State, init=False)

    def __post_init__(self) -> None:
        if self.path.is_file():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._state = _State(**{k: v for k, v in data.items() if k in _State.__dataclass_fields__})

    # --- Consultas ---

    @property
    def locked(self) -> str | None:
        return self._state.locked

    def logins_today(self, today: date) -> int:
        return self._state.logins_count if self._state.logins_day == today.isoformat() else 0

    def status(self, today: date) -> str:
        lines = [
            f"Bloqueado: {self._state.locked} (desde {self._state.locked_at})." if self._state.locked else "No bloqueado.",
            f"Rechazos de contraseña seguidos: {self._state.rejections}/{MAX_REJECTIONS}.",
            f"Logins con contraseña hoy: {self.logins_today(today)}/{MAX_LOGINS_PER_DAY}.",
        ]
        return "\n".join(lines)

    # --- Antes y después de enviar la contraseña ---

    def before_password_login(self, today: date) -> None:
        """Lanza LoginBlocked si no se debe enviar la contraseña. Si se puede, lo cuenta."""
        if self._state.locked:
            raise LoginBlocked(f"Login bloqueado: {self._state.locked}. Desbloquéalo tú con: python -m gymbot unlock")
        if self.logins_today(today) >= MAX_LOGINS_PER_DAY:
            raise LoginBlocked(f"Tope de {MAX_LOGINS_PER_DAY} logins con contraseña por hoy alcanzado.")
        if self._state.logins_day != today.isoformat():
            self._state.logins_day, self._state.logins_count = today.isoformat(), 0
        self._state.logins_count += 1
        self._save()

    def success(self) -> None:
        self._state.rejections = 0
        self._save()

    def rejected(self, now: datetime) -> None:
        self._state.rejections += 1
        if self._state.rejections >= MAX_REJECTIONS:
            self._lock(f"{MAX_REJECTIONS} rechazos de contraseña seguidos", now)
        self._save()

    def block(self, reason: str, now: datetime) -> None:
        """Captcha, segundo factor o página desconocida: bloquear sin contar rechazo."""
        self._lock(reason, now)
        self._save()

    def unlock(self) -> None:
        self._state.locked = None
        self._state.locked_at = None
        self._state.rejections = 0
        self._save()

    # --- Interno ---

    def _lock(self, reason: str, now: datetime) -> None:
        self._state.locked = reason
        self._state.locked_at = now.isoformat(timespec="minutes")

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self._state), indent=1), encoding="utf-8")
        os.replace(tmp, self.path)
