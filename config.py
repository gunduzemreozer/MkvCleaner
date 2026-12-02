import json
from pathlib import Path

from languages import normalize_language
from ui import _

CONFIG_PATH = Path(__file__).with_name("config.json")
DEFAULT_CONFIG = {
    "audio": {
        "preferred_languages": ["tur"],
        "keep_original_language": True,
        "keep_all_preferred_tracks": True,
        "prefer_best_quality": True,
        "default_language": "original",
    },
    "subtitles": {
        "preferred_languages": ["tur"],
        "keep_original_language": True,
        "default_language": "tur",
        "detect_external_subtitles": True,
        "ask_to_add_external_subtitles": True,
        "external_subtitle_default_language": "tur",
    },
}


def load_config(path: Path = CONFIG_PATH) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as error:
        raise ValueError(_("Cannot read config {0}: {1}", path, error)) from error

    if not isinstance(raw, dict):
        raise ValueError(_("{0} must contain a JSON object.", path))

    unknown_sections = raw.keys() - DEFAULT_CONFIG.keys()
    if unknown_sections:
        raise ValueError(_("Unknown config sections: {0}.", ', '.join(sorted(unknown_sections))))

    config = {}
    for section, defaults in DEFAULT_CONFIG.items():
        values = raw.get(section, {})
        if not isinstance(values, dict):
            raise ValueError(_("Config {0} must be an object.", section))
        unknown_keys = values.keys() - defaults.keys()
        if unknown_keys:
            raise ValueError(_("Unknown keys in config {0}: {1}.", section, ', '.join(sorted(unknown_keys))))
        config[section] = {
            key: validate_value(section, key, values.get(key, default))
            for key, default in defaults.items()
        }
    return config


def validate_value(section: str, key: str, value: object):
    label = f"Config {section}.{key}"
    if isinstance(DEFAULT_CONFIG[section][key], bool):
        if not isinstance(value, bool):
            raise ValueError(_("{0} must be true or false.", label))
        return value

    if key == "preferred_languages":
        if not isinstance(value, list):
            raise ValueError(_("{0} must be an array of language codes.", label))
        return list(dict.fromkeys(validate_language(label, language) for language in value))

    if key == "default_language" and isinstance(value, str):
        special = value.strip().lower()
        if special in {"original", "none"} and (section == "subtitles" or special == "original"):
            return special

    return validate_language(label, value)


def validate_language(label: str, value: object) -> str:
    language = normalize_language(value)
    if not language:
        raise ValueError(_("{0} contains an invalid language code: {1!r}.", label, value))
    return language
