import codecs
from dataclasses import dataclass
from pathlib import Path

from languages import filename_language, normalize_language
from mkv import entered_path, identify

TEXT_SUFFIXES = {".srt", ".ass", ".ssa", ".vtt", ".webvtt"}
SUBTITLE_SUFFIXES = TEXT_SUFFIXES | {".sup", ".pgs"}
LANGUAGE_NAMES = {
    "tur": "Turkish", "eng": "English", "deu": "German", "fra": "French",
    "kor": "Korean", "jpn": "Japanese", "spa": "Spanish", "rus": "Russian",
}
SUBTITLE_MARKERS = {"forced", "sdh", "cc", "full", "normal"}


@dataclass(frozen=True)
class ExternalSubtitle:
    path: Path
    track: dict
    language: str
    name: str
    forced: bool
    delay: int
    size: int
    utf8: bytes | None = None

    def label(self, index: int) -> str:
        return f"ext{index + 1}"


def yes_no(prompt: str) -> bool:
    while True:
        value = input(prompt).strip().lower()
        if value in {"", "n", "no"}:
            return False
        if value in {"y", "yes"}:
            return True
        print("Please enter y or n.")


def suggested_language(path: Path, movie: Path) -> str | None:
    if path.stem.casefold() == movie.stem.casefold():
        return None
    parts = path.stem.lower().split(".")
    while len(parts) > 1 and parts[-1] in SUBTITLE_MARKERS:
        parts.pop()
    if len(parts) < 2:
        return None
    token = parts[-1]
    if token in {"turkish", "türkçe"}:
        return "tur"
    for code, name in LANGUAGE_NAMES.items():
        if token == name.lower():
            return code
    return filename_language(token)


def read_subtitle_text(path: Path) -> bytes:
    data = path.read_bytes()
    for markers, encoding in (
        ((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE), "utf-32"),
        ((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE), "utf-16"),
        ((codecs.BOM_UTF8,), "utf-8-sig"),
    ):
        if data.startswith(markers):
            return data.decode(encoding).encode("utf-8")
    try:
        text = data.decode("utf-8")
        if "\x00" not in text:
            return data
    except UnicodeDecodeError:
        pass

    print("UTF-8 could not be confirmed. Check the decoded text before accepting it.")
    while True:
        encoding = input("Subtitle encoding [cp1254] (or cancel): ").strip() or "cp1254"
        if encoding.lower() == "cancel":
            raise ValueError("Subtitle selection cancelled.")
        try:
            text = data.decode(encoding)
            if "\x00" in text:
                raise ValueError("Decoded subtitle contains NUL characters.")
        except (LookupError, ValueError) as error:
            print(f"Cannot decode subtitle: {error}")
            continue
        print("Decoded text sample:")
        non_ascii_lines = [line for line in text.splitlines() if not line.isascii()]
        print("\n".join((non_ascii_lines or text.splitlines())[:4])[:400])
        if yes_no("Use this encoding? [y/N]: "):
            return text.encode("utf-8")


def select_external_subtitles(movie: Path, config: dict) -> list[ExternalSubtitle]:
    selected = []
    if not config["ask_to_add_external_subtitles"] or not yes_no("Add external subtitle? [y/N]: "):
        return selected

    candidates = []
    if config["detect_external_subtitles"]:
        candidates = sorted(
            (path for path in movie.parent.iterdir()
             if path.suffix.lower() in SUBTITLE_SUFFIXES and path.is_file()),
            key=lambda path: path.name.casefold(),
        )
    for index, path in enumerate(candidates, 1):
        print(f"[{index}] {path.name}")

    while True:
        value = input("Subtitle number or path (Enter to finish): ").strip()
        if not value:
            return selected
        try:
            if value.isascii() and value.isdecimal():
                number = int(value)
                if not 1 <= number <= len(candidates):
                    raise ValueError("Choose a listed subtitle number.")
                path = candidates[number - 1]
            else:
                path = entered_path(value, movie.parent)
            if path.suffix.lower() not in SUBTITLE_SUFFIXES or not path.is_file():
                raise ValueError("Choose an existing SRT, ASS, SSA, SUP/PGS or WebVTT file.")
            path = path.absolute()
            utf8 = read_subtitle_text(path) if path.suffix.lower() in TEXT_SUFFIXES else None
            data = identify(path)
            tracks = data.get("tracks", [])
            if len(tracks) != 1 or tracks[0]["type"] != "subtitles":
                raise ValueError("The file must contain one supported subtitle track.")
        except (OSError, RuntimeError, ValueError) as error:
            print(f"Cannot add subtitle: {error}")
            continue

        suggested = suggested_language(path, movie) or config["external_subtitle_default_language"]
        while True:
            value = input(f"Subtitle language [{suggested}]: ").strip()
            language = normalize_language(value) if value else suggested
            if language:
                break
            print("Enter a language code such as tur, en or de-DE.")
        default_name = LANGUAGE_NAMES.get(language, language)
        name = input(f"Track name [{default_name}]: ").strip() or default_name
        forced = yes_no("Forced subtitle? [y/N]: ")
        while True:
            try:
                delay = int(input("Subtitle delay in milliseconds [0]: ").strip() or "0")
                break
            except ValueError:
                print("Enter a whole number of milliseconds.")
        selected.append(ExternalSubtitle(
            path, tracks[0], language, name, forced, delay,
            len(utf8) if utf8 is not None else path.stat().st_size,
            utf8,
        ))
        if not yes_no("Add another external subtitle? [y/N]: "):
            return selected
