import argparse
import os
import sys
from pathlib import Path

from config import load_config
from languages import track_language
from mkv import (
    entered_path,
    identify,
    format_size,
    format_bitrate,
    format_duration,
    format_fps,
    format_channels,
    format_flag,
    nonnegative_int,
)

from selection import (
    TrackSelection,
    recommend_tracks,
    select_original_language,
    select_tracks,
    select_default_audio,
    select_default_subtitle,
    subtitle_kind,
    print_operation_preview,
)

from remux import output_path, remux
from bluray import convert_from_menu
from movie_lookup import lookup_original_languages, select_movie, select_movie_filename
from subtitle_cache import CACHE_FOLDER, cache_files, remove_cache_files
from subtitle_sync import clean_movie_subtitle_cache, main as subtitle_main
from subtitles import ExternalSubtitle, prepared_turkish_subtitle, select_external_subtitles, yes_no
from questions import (
    BackAtFirstQuestion,
    clear_previous_questionnaire,
    has_previous_questionnaire,
    resume_previous_questionnaire,
    run_questionnaire,
)
from ui import _, get_language, set_language

BACK_TO_PATH = -1


def print_table(headers: list[str], rows: list[list]) -> None:
    if not rows:
        print(_("No tracks found."))
        return

    rows = [[str(value) for value in row] for row in rows]

    headers = [_(header) for header in headers]
    widths = [
        max(len(header), *(len(row[i]) for row in rows))
        for i, header in enumerate(headers)
    ]

    def format_row(row):
        return " | ".join(
            value.ljust(width)
            for value, width in zip(row, widths)
        )

    print(format_row(headers))
    print("-+-".join("-" * width for width in widths))

    for row in rows:
        print(format_row(row))


def print_video_tracks(tracks: list[dict]) -> None:
    print(_("\nVIDEO TRACKS\n"))

    rows = []

    for track in tracks:
        p = track.get("properties", {})

        rows.append([
            track["id"],
            track["codec"],
            p.get("pixel_dimensions", "N/A"),
            format_fps(p.get("default_duration")),
            format_bitrate(p.get("tag_bps")),
            format_size(p.get("tag_number_of_bytes")),
        ])

    print_table(
        ["ID", "Codec", "Resolution", "FPS", "Bitrate", "Size"],
        rows,
    )


def print_audio_tracks(tracks: list[dict]) -> None:
    print(_("\nAUDIO TRACKS\n"))

    rows = []

    for track in tracks:
        p = track.get("properties", {})

        rows.append([
            track["id"],
            track_language(track) or "und",
            track["codec"],
            format_channels(p.get("audio_channels")),
            format_bitrate(p.get("tag_bps")),
            format_size(p.get("tag_number_of_bytes")),
            _(format_flag(p.get("default_track"))),
            _(format_flag(p.get("flag_original"))),
            p.get("track_name", ""),
        ])

    print_table(
        [
            "ID", "Lang", "Codec", "Ch", "Bitrate",
            "Size", "Default", "Original", "Name",
        ],
        rows,
    )


def print_subtitle_tracks(tracks: list[dict]) -> None:
    print(_("\nSUBTITLE TRACKS\n"))

    rows = []

    for track in tracks:
        p = track.get("properties", {})

        rows.append([
            track["id"],
            track_language(track) or "und",
            track["codec"],
            format_size(p.get("tag_number_of_bytes")),
            _(format_flag(p.get("default_track"))),
            _(format_flag(p.get("forced_track"))),
            " / ".join(_(kind) for kind in subtitle_kind(track).split(" / ")),
            p.get("track_name", ""),
        ])

    print_table(
        [
            "ID", "Lang", "Codec", "Size",
            "Default", "Forced flag", "Kind", "Name",
        ],
        rows,
    )


def print_summary(tracks: list[dict]) -> None:
    print(_("\nTRACK SIZE SUMMARY\n"))

    rows = []

    for track_type in ("video", "audio", "subtitles"):
        selected = [
            t for t in tracks
            if t["type"] == track_type
        ]

        sizes = [
            nonnegative_int(t.get("properties", {}).get("tag_number_of_bytes"))
            for t in selected
        ]

        known_size = sum(size for size in sizes if size is not None)
        missing = sum(size is None for size in sizes)

        size_text = format_size(known_size) if missing < len(sizes) or not sizes else "N/A"

        if missing:
            size_text += _(" (+ {0} unknown)", missing)

        rows.append([
            _(track_type.capitalize()),
            len(selected),
            size_text,
        ])

    print_table(["Type", "Tracks", "Size"], rows)


def print_command_guide() -> None:
    python = "py" if os.name == "nt" else "python3"
    print(_("\nCommand guide\n"))
    print_table(["Task", "Command"], [
        [_("Open the menu"), f"{python} main.py"],
        [_("Inspect an MKV"), f'{python} main.py --analyze-only "movie.mkv"'],
        [_("Find and sync a Turkish subtitle"), f'{python} subtitle_sync.py --find-turkish "movie.mkv"'],
        [_("Remux an MKV"), f'{python} main.py --remux "movie.mkv"'],
        [_("Check an existing subtitle"), f'{python} subtitle_sync.py "movie.mkv" "subtitle.srt"'],
        [_("Preview track choices"), f'{python} main.py "movie.mkv"'],
        [_("Look up the title and remux"), f'{python} main.py --remux --lookup-title "movie.mkv"'],
        [_("List subtitle candidates"), f'{python} subtitle_search.py "movie.mkv"'],
    ])
    print(_("\nReplace the sample file names with your own paths. See README.md for details."))
    print(_("Menu option 4 finds a Turkish subtitle and carries it into the remux workflow."))
    print(_("Menu option 8 cleans cached subtitles and saved transcript reports in one folder."))


def choose_interface_language() -> None:
    print("\n  1  English\n  2  Türkçe")
    choices = {"1": "en", "2": "tr"}
    while True:
        choice = input(_("Choose a language (Enter to go back): ")).strip()
        if not choice:
            return
        if choice in choices:
            set_language(choices[choice])
            print(_("Interface language saved."))
            return
        print(_("Choose 1 or 2."))


def remux_from_menu(movie: Path, *, find_turkish: bool = False) -> int:
    external_subtitle = None
    if find_turkish:
        subtitle_path = movie.with_suffix(".tr.srt")
        search = True
        if subtitle_path.is_file():
            print(_("Existing subtitle: {0}", subtitle_path.name))
            while True:
                choice = input(_("1=use existing, 2=search for another, 0=cancel, b=back: ")).strip().casefold()
                if choice in {"b", "back", "geri"}:
                    return BACK_TO_PATH
                if choice in {"", "0", "n", "no", "h", "hayır", "hayir"}:
                    print(_("Combined operation cancelled."))
                    return 0
                if choice in {"1", "y", "yes", "e", "evet"}:
                    search = False
                    break
                if choice == "2":
                    number = 1
                    while os.path.lexists(subtitle_path):
                        subtitle_path = movie.with_suffix(f".tr.{number}.srt")
                        number += 1
                    break
                print(_("Choose 1, 2, 0, or b."))
        if search:
            result = subtitle_main(["--semantic", "--interactive-candidates", "--find-turkish", "--output", str(subtitle_path), str(movie)])
            if result != 0:
                print(_("Remux was skipped because subtitle preparation did not finish successfully."))
                return result

        external_subtitle = prepared_turkish_subtitle(subtitle_path)
        print(_("Turkish subtitle ready for remux: {0}", subtitle_path.name))

    return main(["--remux", str(movie)], external_subtitle=external_subtitle, menu_lookup=True)


def yes_no_or_back(prompt: str) -> bool | None:
    while True:
        value = input(_("{0} [y/N, b=back]: ", prompt)).strip().lower()
        if value in {"", "n", "no", "h", "hayır", "hayir"}:
            return False
        if value in {"y", "yes", "e", "evet"}:
            return True
        if value in {"b", "back", "geri"}:
            return None
        print(_("Please enter y or n, or b to return to the movie path."))


def ask_title_lookup() -> bool:
    while True:
        value = input(_("Look up the film title and original language online? [y/N]: ")).strip().lower()
        if value in {"", "n", "no", "h", "hayır", "hayir"}:
            return False
        if value in {"y", "yes", "e", "evet"}:
            return True
        print(_("Please enter y or n."))


def clean_cache_from_menu() -> None:
    value = input(_("Drag in a movie folder or an MKV (Enter to go back): ")).strip()
    if not value:
        return
    path = entered_path(value).absolute()
    if path.name == CACHE_FOLDER:
        folder = path.parent
    elif path.is_dir():
        folder = path
    elif path.suffix.casefold() == ".mkv" and path.is_file():
        folder = path.parent
    else:
        raise ValueError(_("Choose an existing movie folder or MKV file."))

    recursive = yes_no(_("Search subfolders too?")) if path.is_dir() and path.name != CACHE_FOLDER else False
    folders = [folder]
    if recursive:
        def scan_error(error: OSError) -> None:
            print(_("Could not scan folder: {0}", error.filename or error))

        for current, directories, _files in os.walk(folder, followlinks=False, onerror=scan_error):
            directories[:] = [
                name for name in directories
                if name != CACHE_FOLDER and not (Path(current) / name).is_symlink()
                and not (Path(current) / name).is_junction()
            ]
            current_folder = Path(current)
            if current_folder != folder:
                folders.append(current_folder)

    found = []
    for item in folders:
        try:
            found.append((item, cache_files(item, include_reports=True)))
        except OSError as error:
            print(_("Could not scan folder: {0}", error.filename or item / CACHE_FOLDER))
    found = [(item, files) for item, files in found if files]
    count = sum(len(files) for _, files in found)
    if not count:
        print(_("No generated subtitle cache files found in this folder."))
        return
    size = 0
    for item, files in found:
        folder_size = sum(file.lstat().st_size for file in files)
        size += folder_size
        print(_("Cache: {0} | {1} file(s) | {2}", item / CACHE_FOLDER, len(files), format_size(folder_size)))
    print(_("Total: {0} file(s) in {1} cache folder(s), {2}.", count, len(found), format_size(size)))
    if not yes_no(_("Remove the listed cache files?")):
        return
    removed = sum(remove_cache_files(item, files) for item, files in found)
    print(_("Removed {0} cached subtitle or transcript file(s).", removed))


def run_menu() -> int:
    while True:
        print(
            "\nMkvCleaner\n" + "\n".join((
                "  1  " + _("Inspect an MKV"),
                "  2  " + _("Find and sync a Turkish subtitle"),
                "  3  " + _("Remux and manage audio and subtitle tracks"),
                "  4  " + _("Find a Turkish subtitle and remux"),
                "  5  " + _("Check the timing of an existing Turkish subtitle"),
                "  6  " + _("Show the command guide"),
                "  7  Language / Dil (" + ("Türkçe" if get_language() == "tr" else "English") + ")",
                "  8  " + _("Clean the subtitle cache"),
                "  9  " + _("Create an MKV from a Blu-ray folder"),
                "  0  " + _("Exit"),
            ))
        )
        try:
            can_resume = has_previous_questionnaire()
            menu_prompt = _(
                "Choose an option [0-9, b=previous]: " if can_resume else "Choose an option [0-9]: "
            )
            choice = input(menu_prompt).strip().lower()
            if can_resume and choice in {"b", "back", "geri"}:
                resume_previous_questionnaire()
                continue
            if choice == "0":
                clear_previous_questionnaire()
                return 0
            if choice == "6":
                clear_previous_questionnaire()
                print_command_guide()
                continue
            if choice == "7":
                clear_previous_questionnaire()
                choose_interface_language()
                continue
            if choice == "8":
                clear_previous_questionnaire()
                clean_cache_from_menu()
                continue
            if choice == "9":
                clear_previous_questionnaire()
                convert_from_menu()
                continue
            if choice not in {"1", "2", "3", "4", "5"}:
                print(_("Choose a number from the menu."))
                continue
            clear_previous_questionnaire()

            while True:
                value = input(_("Drag in the MKV or enter its path (Enter to go back, b=previous): ")).strip()
                if value.casefold() in {"b", "back", "geri"}:
                    value = ""
                    break
                if not value:
                    break
                movie = entered_path(value).absolute()
                file_path = str(movie)

                if choice == "1":
                    result = main(["--analyze-only", file_path])
                elif choice == "2":
                    result = subtitle_main(["--find-turkish", file_path])
                elif choice in {"3", "4"}:
                    result = remux_from_menu(movie, find_turkish=choice == "4")
                    if result == BACK_TO_PATH:
                        continue
                else:
                    value = input(_("Drag in the Turkish SRT (Enter to use an embedded subtitle, b=previous): ")).strip()
                    if value.casefold() in {"b", "back", "geri"}:
                        continue
                    paths = ["--semantic", file_path]
                    if value:
                        paths.append(str(entered_path(value).absolute()))
                    result = subtitle_main(paths, interactive_encoding=bool(value))
                break
            else:
                continue
            if not value:
                continue
            if result == 130:
                return result
        except EOFError:
            return 0
        except KeyboardInterrupt:
            print(_("\nMenu closed."), file=sys.stderr)
            return 130
        except (OSError, RuntimeError, ValueError) as error:
            print(_("Error: {0}", error), file=sys.stderr)


def main(
    argv: list[str] | None = None, *, external_subtitle: ExternalSubtitle | None = None,
    menu_lookup: bool = False,
) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        return run_menu()

    parser = argparse.ArgumentParser(
        description=_("MkvCleaner - MKV track analyzer and remux tool"),
        epilog=_("Run without arguments to open the interactive menu."),
    )

    parser.add_argument(
        "file",
        type=Path,
        nargs="?",
        help=_("Path to the MKV file"),
    )
    parser.add_argument("--version", action="version", version="MkvCleaner v0.4")

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--analyze-only",
        action="store_true",
        help=_("Analyze without interactive track selection"),
    )

    mode.add_argument(
        "--remux",
        action="store_true",
        help=_("Enable actual remux operation"),
    )
    naming = parser.add_mutually_exclusive_group()
    naming.add_argument("--lookup-title", action="store_true", help=_("Look up the film title and original language online"))
    naming.add_argument("--output-name", help=_("Name for the new MKV in the source folder"))

    args = parser.parse_args(argv)
    if args.analyze_only and (args.lookup_title or args.output_name is not None):
        parser.error(_("Output naming options require preview or remux mode."))
    try:
        if args.file is None:
            raw_path = input(_("MKV file path: ")).strip()
            if not raw_path:
                print(_("No file selected."))
                return 1
            file_path = entered_path(raw_path).absolute()
        else:
            file_path = args.file.expanduser().absolute()

        data = identify(file_path)
        tracks = data.get("tracks", [])
        container = data.get("container", {}).get("properties", {})

        print("\nMKVCLEANER v0.4")
        print("=" * 60)

        print(_("File     : {0}", file_path.name))
        print(_("Size     : {0}", format_size(file_path.stat().st_size)))
        print(_("Duration : {0}", format_duration(container.get("duration"))))

        print_video_tracks([
            t for t in tracks if t["type"] == "video"
        ])

        print_audio_tracks([
            t for t in tracks if t["type"] == "audio"
        ])

        print_subtitle_tracks([
            t for t in tracks if t["type"] == "subtitles"
        ])

        print_summary(tracks)

        print(_("\n* Channel layout inferred from channel count."))
        print(_("Analysis completed. No files were modified."))

        if args.analyze_only:
            return 0

        def interactive_operation() -> int:
            nonlocal remux_cancelled_by_user
            remux_cancelled_by_user = False
            config = load_config()
            audio_config = config["audio"]
            subtitle_config = config["subtitles"]
            audio_tracks = [t for t in tracks if t["type"] == "audio"]
            subtitle_tracks = [t for t in tracks if t["type"] == "subtitles"]
            if not audio_tracks:
                raise ValueError(_("At least one audio track is required."))
            lookup_title = ask_title_lookup() if menu_lookup else args.lookup_title
            movie = select_movie(file_path.stem) if lookup_title else None
            online_languages = lookup_original_languages(movie) if movie is not None else ()
            original = select_original_language(audio_tracks, online_languages)
            audio_ids = select_tracks(
                audio_tracks, "audio",
                suggested_ids=recommend_tracks(audio_tracks, original, audio_config),
            )
            subtitle_ids = select_tracks(
                subtitle_tracks, "subtitle", allow_empty=True,
                suggested_ids=recommend_tracks(subtitle_tracks, original, subtitle_config),
            )
            external = [external_subtitle] if external_subtitle else select_external_subtitles(file_path, subtitle_config)
            default_audio = select_default_audio(audio_tracks, audio_ids, original, audio_config)
            subtitle_default_language = subtitle_config["default_language"]
            if subtitle_default_language == "original":
                subtitle_default_language = original
            elif subtitle_default_language == "none":
                subtitle_default_language = None
            default_subtitle = select_default_subtitle(
                subtitle_tracks, subtitle_ids, external, subtitle_default_language,
            )
            selection = TrackSelection(audio_ids, subtitle_ids, external, default_audio, default_subtitle)
            filename = select_movie_filename(movie) if lookup_title else (args.output_name or "")
            output = output_path(file_path, filename)
            print_operation_preview(tracks, selection, file_path.stat().st_size, output)

            if args.remux:
                remux_result = remux(file_path, data, selection, output)
                if remux_result is not None:
                    clean_movie_subtitle_cache(file_path, subtitle_tracks, container.get("segment_uid"))
                else:
                    remux_cancelled_by_user = True
            else:
                print(_("\nPreview only. No files were created."))
            return 0

        remux_cancelled_by_user = False

        try:
            return run_questionnaire(
                interactive_operation,
                remember_if=lambda _result: menu_lookup and remux_cancelled_by_user,
            )
        except BackAtFirstQuestion:
            if menu_lookup:
                return BACK_TO_PATH
            raise ValueError(_("There is no previous question."))

    except KeyboardInterrupt:
        print(_("\nOperation cancelled."), file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError, EOFError) as error:
        print(_("Error: {0}", error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    # A PowerShell pipeline can give redirected Python output a legacy code page.
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
