import re
from dataclasses import dataclass
from pathlib import Path

from languages import normalize_language, track_language
from mkv import format_size, nonnegative_int
from subtitles import ExternalSubtitle
from ui import _


@dataclass
class TrackSelection:
    audio_ids: list[int]
    subtitle_ids: list[int]
    external: list[ExternalSubtitle]
    default_audio: int
    default_subtitle: str | None


# Ranked high to low. This order expresses a playback preference.
CODEC_PRIORITY = (
    "truehd_atmos", "dts_x", "truehd", "dts_hd_ma", "flac_pcm", "eac3_atmos",
    "eac3", "dts_hd_hr", "dts", "ac3", "aac",
)


def audio_codec(track: dict) -> str | None:
    props = track.get("properties", {})
    codec = " ".join(filter(None, (track.get("codec"), props.get("codec_id"),
                                   props.get("codec_name")))).lower()
    name = f"{codec} {props.get('track_name', '')}".lower()
    compact_codec = re.sub(r"[^a-z0-9]", "", codec)
    if "truehd" in compact_codec:
        return "truehd_atmos" if "atmos" in name else "truehd"
    if "dts" in compact_codec:
        if re.search(r"\bdts[\s:._-]*x\b", name):
            return "dts_x"
        if re.search(r"dts[\s._-]*hd[\s._-]*(?:ma\b|master audio)", name):
            return "dts_hd_ma"
        if re.search(r"dts[\s._-]*hd[\s._-]*(?:hr[a]?\b|high resolution)", name):
            return "dts_hd_hr"
        if "dts (hd" in codec:
            if "master audio" in codec or " lossless" in codec:
                return "dts_hd_ma"
            if "high resolution" in codec:
                return "dts_hd_hr"
        return "dts"
    if "flac" in compact_codec or "pcm" in compact_codec:
        return "flac_pcm"
    if "eac3" in compact_codec or "dolbydigitalplus" in compact_codec:
        return "eac3_atmos" if "atmos" in name else "eac3"
    if "ac3" in compact_codec or "dolbydigital" in compact_codec:
        return "ac3"
    if "aac" in compact_codec:
        return "aac"
    return None


def audio_rank(track: dict) -> tuple[int, int, int]:
    props = track.get("properties", {})
    codec = audio_codec(track)
    priority = len(CODEC_PRIORITY) - CODEC_PRIORITY.index(codec) if codec in CODEC_PRIORITY else 0
    return (
        priority,
        nonnegative_int(props.get("audio_channels")) or 0,
        nonnegative_int(props.get("tag_bps")) or 0,
    )


def special_audio(track: dict) -> bool:
    props = track.get("properties", {})
    name = re.sub(r"[-_]", " ", (props.get("track_name") or "").casefold())
    return bool(
        props.get("flag_commentary")
        or props.get("flag_visual_impaired")
        or re.search(r"\b(commentary|commentaries|kommentar|audiodescription|audio description|"
                     r"descriptive audio|described video|visually impaired|sesli betimleme|ad)\b", name)
    )


def detect_original_language(audio_tracks: list[dict]) -> str | None:
    flagged = {
        track_language(track) for track in audio_tracks
        if track.get("properties", {}).get("flag_original") is True and not special_audio(track)
    }
    return next(iter(flagged)) if len(flagged) == 1 else None


def select_original_language(
    audio_tracks: list[dict], online_languages: tuple[str, ...] = (),
) -> str | None:
    flagged = detect_original_language(audio_tracks)
    available = {code for track in audio_tracks if (code := track_language(track))}
    playable = {
        code for track in audio_tracks
        if not special_audio(track) and track.get("properties", {}).get("enabled_track") is not False
        and (code := track_language(track))
    }
    matches = playable.intersection(online_languages)

    suggested = flagged
    if flagged and online_languages and flagged not in online_languages:
        print(_("Original audio flag ({0}) and Wikidata ({1}) disagree.", flagged, ', '.join(online_languages)))
        suggested = None
    elif flagged:
        print(_("Original audio language indicated by track metadata: {0}", flagged))
    elif len(matches) == 1:
        suggested = next(iter(matches))
        print(_("Wikidata original language matching the audio tracks: {0}", suggested))
    elif len(matches) > 1:
        print(_("Multiple Wikidata original languages have audio tracks: ") + ", ".join(sorted(matches)))
    elif online_languages:
        print(_("No playable audio track matches the original languages listed by Wikidata."))

    if suggested:
        prompt = _("Original language [{0}]: ", suggested)
    else:
        print(_("Choose the original language for the track recommendations."))
        if available:
            print(_("Available audio languages: ") + ", ".join(sorted(available)))
        prompt = _("Original language code (Enter to leave unknown): ")
    while True:
        value = input(prompt).strip()
        if not value:
            return suggested
        language = normalize_language(value)
        if language:
            return language
        print(_("Enter a language code such as tur, en or de-DE."))


def recommend_tracks(tracks: list[dict], original: str | None, config: dict) -> list[int]:
    original = normalize_language(original)
    preferred = set(config["preferred_languages"])
    if original != "eng":
        preferred.discard("eng")

    selected = []
    preferred_audio = {}
    for track in tracks:
        language = track_language(track)
        if original and language == original and config["keep_original_language"]:
            selected.append(track["id"])
        elif language in preferred:
            if config.get("keep_all_preferred_tracks", True):
                selected.append(track["id"])
            else:
                preferred_audio.setdefault(language, []).append(track)

    for candidates in preferred_audio.values():
        main_tracks = [track for track in candidates if not special_audio(track)] or candidates
        track = max(main_tracks, key=audio_rank) if config["prefer_best_quality"] else main_tracks[0]
        selected.append(track["id"])
    return sorted(selected)


def select_tracks(
    tracks: list[dict],
    track_type: str,
    allow_empty: bool = False,
    suggested_ids: list[int] | None = None,
) -> list[int]:
    if not tracks:
        if not allow_empty:
            raise ValueError(_("At least one audio track is required."))
        return []

    valid_ids = {track["id"] for track in tracks}

    print(_("\n{0} TRACK SELECTION", _(track_type.upper())))
    print("=" * 60)
    print(_("Available IDs:"), ", ".join(map(str, sorted(valid_ids))))
    print(_("Enter track IDs to KEEP, separated by commas, or 'all'."))
    if allow_empty:
        print(_("Type 'none' to remove all tracks."))

    suggestion = ""
    if suggested_ids or (suggested_ids is not None and allow_empty):
        suggestion = ", ".join(map(str, suggested_ids)) or "none"
        removed = ", ".join(map(str, sorted(valid_ids - set(suggested_ids)))) or "none"
        print(_("Suggested to remove: {0}", removed))
    elif suggested_ids == []:
        print(_("No audio tracks match the language policy. Select at least one."))

    prompt = _("Keep [{0}]: ", suggestion) if suggestion else _("Keep: ")
    while True:
        value = input(prompt).strip().lower()
        if not value and suggestion:
            return suggested_ids
        if value == "all":
            return sorted(valid_ids)
        if value == "none" and allow_empty:
            return []

        try:
            selected = {int(item.strip()) for item in value.split(",")}
        except ValueError:
            print(_("Invalid input. Example: 11,12"))
            continue

        invalid_ids = selected - valid_ids
        if invalid_ids:
            print(_("Invalid track IDs: {0}", sorted(invalid_ids)))
            continue
        return sorted(selected)


def recommend_default_audio(tracks: list[dict], language: str | None, best_quality: bool) -> int | None:
    available = [
        track for track in tracks
        if language and track_language(track) == language and not special_audio(track)
        and track.get("properties", {}).get("enabled_track") is not False
    ]
    if not available:
        return None
    if not best_quality:
        return available[0]["id"]
    best = max(available, key=audio_rank)
    return best["id"] if audio_codec(best) else None


def select_default_audio(
    tracks: list[dict], selected_ids: list[int], original: str | None, config: dict,
) -> int:
    retained = [track for track in tracks if track["id"] in selected_ids]
    language = config["default_language"]
    suggested = recommend_default_audio(
        retained, original if language == "original" else language, config["prefer_best_quality"],
    )
    print(_("\nDEFAULT AUDIO TRACK"))
    for track in retained:
        print(describe_track(track))
    if suggested is None:
        print(_("No default audio recommendation. Select a retained audio track ID."))

    prompt = _("Default audio ID [{0}]: ", suggested) if suggested is not None else _("Default audio ID: ")
    while True:
        value = input(prompt).strip()
        if not value and suggested is not None:
            return suggested
        try:
            track_id = int(value)
            if track_id in selected_ids:
                return track_id
        except ValueError:
            pass
        print(_("Please select a retained audio track ID."))


def subtitle_kind(track: dict) -> str:
    props = track.get("properties", {})
    name = re.sub(r"[_-]", " ", (props.get("track_name") or "").casefold())
    kinds = []
    if props.get("forced_track"):
        kinds.append("Forced")
    elif re.search(r"\bforced\b", name):
        kinds.append("Forced (name)")
    if props.get("flag_hearing_impaired") or re.search(
        r"\b(sdh|cc|closed captions?|hearing impaired|hi)\b", name,
    ):
        kinds.append("SDH")
    return " / ".join(kinds) or "Normal/full"


def recommend_default_subtitle(
    retained: list[dict], external: list[ExternalSubtitle], language: str | None,
) -> str | None:
    if not language:
        return None
    candidates = [
        str(track["id"]) for track in retained
        if track_language(track) == language and subtitle_kind(track) == "Normal/full"
        and track.get("properties", {}).get("enabled_track") is not False
    ] + [
        sub.label(index) for index, sub in enumerate(external)
        if sub.language == language and not sub.forced
        and subtitle_kind({"properties": {"track_name": sub.name}}) == "Normal/full"
    ]
    return candidates[0] if candidates else None


def select_default_subtitle(
    tracks: list[dict], selected_ids: list[int], external: list[ExternalSubtitle],
    language: str | None,
) -> str | None:
    retained = [track for track in tracks if track["id"] in selected_ids]
    if not retained and not external:
        return None

    suggested = recommend_default_subtitle(retained, external, language)
    valid = {str(track["id"]) for track in retained}
    print(_("\nDEFAULT SUBTITLE TRACK"))
    for track in retained:
        print(describe_track(track))
    for index, sub in enumerate(external):
        label = sub.label(index)
        valid.add(label)
        print(f"[{label}] {sub.language} - {sub.name} - {sub.path.name}")
    while True:
        value = input(_("Default subtitle ID [{0}] (or 'none'): ", suggested or 'none')).strip().lower()
        if not value:
            return suggested
        if value == "none":
            return None
        if value in valid:
            return value
        print(_("Please select a retained or external subtitle ID, or 'none'."))


def describe_track(track: dict) -> str:
    props = track.get("properties", {})
    kind = f" - {subtitle_kind(track)}" if track["type"] == "subtitles" else ""
    name = f" - {props['track_name']}" if props.get("track_name") else ""
    return (
        f"[{track['id']}] {track_language(track) or 'und'} - {track.get('codec', 'Unknown codec')}"
        f"{kind}{name} - {format_size(props.get('tag_number_of_bytes'))}"
    )


def estimate_sizes(file_size: int, removed: list[dict], external_size: int) -> tuple[int, int, int]:
    sizes = [
        nonnegative_int(track.get("properties", {}).get("tag_number_of_bytes"))
        for track in removed
    ]
    known_removed = sum(size for size in sizes if size is not None)
    output = max(0, file_size - known_removed + external_size)
    return output, file_size - output, sizes.count(None)


def print_operation_preview(
    tracks: list[dict], selection: TrackSelection, file_size: int, output: Path,
) -> None:
    print(_("\nOPERATION PREVIEW"))
    print("=" * 60)
    removed = []
    for track_type, label, ids in (
        ("audio", "audio", selection.audio_ids),
        ("subtitles", "subtitle", selection.subtitle_ids),
    ):
        retained, excluded = [], []
        for track in tracks:
            if track["type"] == track_type:
                group = retained if track["id"] in ids else excluded
                group.append(track)
        for action, group in (("Retained", retained), ("Removed", excluded)):
            print(_("{0} {1} tracks ({2}):", _(action), _(label), len(group)))
            for track in group:
                print(f"  {describe_track(track)}")
        removed.extend(excluded)

    print(_("Added external subtitles ({0}):", len(selection.external)))
    for index, sub in enumerate(selection.external):
        print(_(
            "  [{0}] {1} - {2} - {3} - forced: {4} - delay: {5} ms - {6}",
            sub.label(index), sub.path, sub.language, sub.name, _("yes" if sub.forced else "no"), sub.delay,
            format_size(sub.size),
        ))

    estimated, saving, unknown = estimate_sizes(file_size, removed, sum(sub.size for sub in selection.external))
    print(_("\nOriginal file size      : {0}", format_size(file_size)))
    percentage = f"{saving / file_size:.2%}" if file_size else "N/A"
    signed_saving = f"{'-' if saving < 0 else ''}{format_size(abs(saving))}"
    for label, value in (
        ("Estimated output size", format_size(estimated)),
        ("Estimated disk saving", signed_saving),
        ("Saving percentage", percentage),
    ):
        if unknown:
            value = _("Unknown ({0} using known metadata only)", value)
        print(f"{_(label):<23}: {value}")
    print(_("Estimates use track metadata and may differ from the final file size."))
    if unknown:
        print(_("Unknown sizes          : {0} removed track(s); their savings are unknown.", unknown))
    print(_("Default audio track    : {0}", selection.default_audio))
    print(_("Default subtitle track : {0}", selection.default_subtitle or _("None")))
    print(_("Video tracks           : {0} retained", sum(track['type'] == 'video' for track in tracks)))
    print(_("Video encoding         : None"))
    print(_("Chapters               : Preserved"))
    print(_("Attachments            : Preserved"))
    print(_("Output file path       : {0}", output))
