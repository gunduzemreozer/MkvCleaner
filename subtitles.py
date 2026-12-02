import codecs
from dataclasses import dataclass
from pathlib import Path

from languages import filename_language, normalize_language
from mkv import entered_path, identify
from ui import _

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
        value = input(f"{prompt} [y/N]: ").strip().lower()
        if value in {"", "n", "no", "h", "hayır", "hayir"}:
            return False
        if value in {"y", "yes", "e", "evet"}:
            return True
        print(_("Please enter y or n."))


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

    print(_("UTF-8 could not be confirmed. Check the decoded text before accepting it."))
    while True:
        encoding = input(_("Subtitle encoding [cp1254] (or cancel): ")).strip() or "cp1254"
        if encoding.lower() == "cancel":
            raise ValueError(_("Subtitle selection cancelled."))
        try:
            text = data.decode(encoding)
            if "\x00" in text:
                raise ValueError(_("Decoded subtitle contains NUL characters."))
        except (LookupError, ValueError) as error:
            print(_("Cannot decode subtitle: {0}", error))
            continue
        print(_("Decoded text sample:"))
        non_ascii_lines = [line for line in text.splitlines() if not line.isascii()]
        print("\n".join((non_ascii_lines or text.splitlines())[:4])[:400])
        if yes_no(_("Use this encoding?")):
            return text.encode("utf-8")


def read_external_subtitle(path: Path) -> tuple[dict, bytes | None]:
    if path.suffix.lower() not in SUBTITLE_SUFFIXES or not path.is_file():
        raise ValueError(_("Choose an existing SRT, ASS, SSA, SUP/PGS or WebVTT file."))
    utf8 = read_subtitle_text(path) if path.suffix.lower() in TEXT_SUFFIXES else None
    tracks = identify(path).get("tracks", [])
    if len(tracks) != 1 or tracks[0]["type"] != "subtitles":
        raise ValueError(_("The file must contain one supported subtitle track."))
    return tracks[0], utf8


def prepared_turkish_subtitle(path: Path) -> ExternalSubtitle:
    track, utf8 = read_external_subtitle(path)
    size = len(utf8) if utf8 is not None else path.stat().st_size
    return ExternalSubtitle(path, track, "tur", LANGUAGE_NAMES["tur"], False, 0, size, utf8)


def select_external_subtitles(movie: Path, config: dict) -> list[ExternalSubtitle]:
    selected = []
    if not config["ask_to_add_external_subtitles"] or not yes_no(_("Add external subtitle?")):
        return selected

    candidates = []
    if config["detect_external_subtitles"]:
        candidates = sorted(
            (path for path in movie.parent.iterdir()
             if not path.name.startswith("._")
             and path.suffix.lower() in SUBTITLE_SUFFIXES and path.is_file()),
            key=lambda path: path.name.casefold(),
        )
    for index, path in enumerate(candidates, 1):
        print(f"[{index}] {path.name}")

    while True:
        value = input(_("Subtitle number or path (Enter to finish): ")).strip()
        if not value:
            return selected
        try:
            if value.isascii() and value.isdecimal():
                number = int(value)
                if not 1 <= number <= len(candidates):
                    raise ValueError(_("Choose a listed subtitle number."))
                path = candidates[number - 1]
            else:
                path = entered_path(value, movie.parent)
            path = path.absolute()
            track, utf8 = read_external_subtitle(path)
        except (OSError, RuntimeError, ValueError) as error:
            print(_("Cannot add subtitle: {0}", error))
            continue

        suggested = suggested_language(path, movie) or config["external_subtitle_default_language"]
        while True:
            value = input(_("Subtitle language [{0}]: ", suggested)).strip()
            language = normalize_language(value) if value else suggested
            if language:
                break
            print(_("Enter a language code such as tur, en or de-DE."))
        default_name = LANGUAGE_NAMES.get(language, language)
        name = input(_("Track name [{0}]: ", default_name)).strip() or default_name
        forced = yes_no(_("Forced subtitle?"))
        while True:
            try:
                delay = int(input(_("Subtitle delay in milliseconds [0]: ")).strip() or "0")
                break
            except ValueError:
                print(_("Enter a whole number of milliseconds."))
        selected.append(ExternalSubtitle(
            path, track, language, name, forced, delay,
            len(utf8) if utf8 is not None else path.stat().st_size,
            utf8,
        ))
        if not yes_no(_("Add another external subtitle?")):
            return selected
