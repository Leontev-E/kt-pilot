"""Shared switch for external changes to Keitaro and Facebook."""
from . import db

MESSAGE = "Включён режим «Только чтение»: изменения отключены овнером"


class WriteDisabled(RuntimeError):
    pass


def allowed() -> bool:
    return db.setting_bool("write_enabled")


def require_enabled() -> None:
    if not allowed():
        raise WriteDisabled(MESSAGE)
