"""Local terminal language preference and application message translation."""

import json
import os
import tempfile
from functools import cache
from pathlib import Path

from ui_tr import MESSAGES

SETTINGS_PATH = Path(__file__).resolve().with_name(".mkvcleaner-ui.json")
LANGUAGES = {"en", "tr"}


@cache
def read_language(path: Path) -> str:
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "en"
    language = settings.get("language") if isinstance(settings, dict) else None
    return language if isinstance(language, str) and language in LANGUAGES else "en"


def get_language() -> str:
    return read_language(SETTINGS_PATH)


def set_language(language: str) -> None:
    if language not in LANGUAGES:
        raise ValueError(_("Choose a supported interface language."))
    with tempfile.TemporaryDirectory(dir=SETTINGS_PATH.parent) as directory:
        pending = Path(directory) / SETTINGS_PATH.name
        pending.write_text(json.dumps({"language": language}) + "\n", encoding="utf-8")
        os.replace(pending, SETTINGS_PATH)
    read_language.cache_clear()


def _(message: str, *values: object) -> str:
    if get_language() == "tr":
        message = MESSAGES.get(message, message)
    return message.format(*values) if values else message
