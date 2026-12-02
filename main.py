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
from movie_lookup import lookup_original_languages, select_movie, select_movie_filename
from subtitle_sync import main as subtitle_main
from subtitles import ExternalSubtitle, prepared_turkish_subtitle, select_external_subtitles, yes_no
from ui import _, get_language, set_language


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
        if subtitle_path.is_file():
            if not yes_no(_("Use existing {0} without rechecking timing?", subtitle_path.name)):
                print(_("Combined operation cancelled."))
                return 0
        else:
            result = subtitle_main(["--find-turkish", "--output", str(subtitle_path), str(movie)])
            if result != 0:
                print(_("Remux was skipped because subtitle preparation did not finish successfully."))
                return result

        external_subtitle = prepared_turkish_subtitle(subtitle_path)
        print(_("Turkish subtitle ready for remux: {0}", subtitle_path.name))

    flags = ["--remux"]
    if yes_no(_("Look up the film title and original language online?")):
        flags.append("--lookup-title")
    return main([*flags, str(movie)], external_subtitle=external_subtitle)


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
                "  0  " + _("Exit"),
            ))
        )
        try:
            choice = input(_("Choose an option [0-7]: ")).strip()
            if choice == "0":
                return 0
            if choice == "6":
                print_command_guide()
                continue
            if choice == "7":
                choose_interface_language()
                continue
            if choice not in {"1", "2", "3", "4", "5"}:
                print(_("Choose a number from the menu."))
                continue

            value = input(_("Drag in the MKV or enter its path (Enter to go back): ")).strip()
            if not value:
                continue
            movie = entered_path(value).absolute()
            file_path = str(movie)

            if choice == "1":
                result = main(["--analyze-only", file_path])
            elif choice == "2":
                result = subtitle_main(["--find-turkish", file_path])
            elif choice in {"3", "4"}:
                result = remux_from_menu(movie, find_turkish=choice == "4")
            else:
                value = input(_("Drag in the Turkish SRT (Enter to use an embedded subtitle): ")).strip()
                paths = [file_path]
                if value:
                    paths.append(str(entered_path(value).absolute()))
                result = subtitle_main(paths)
            if result == 130:
                return result
        except EOFError:
            return 0
        except KeyboardInterrupt:
            print(_("\nMenu closed."), file=sys.stderr)
            return 130
        except (OSError, RuntimeError, ValueError) as error:
            print(_("Error: {0}", error), file=sys.stderr)


def main(argv: list[str] | None = None, *, external_subtitle: ExternalSubtitle | None = None) -> int:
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

        config = load_config()
        audio_config = config["audio"]
        subtitle_config = config["subtitles"]
        audio_tracks = [t for t in tracks if t["type"] == "audio"]
        subtitle_tracks = [t for t in tracks if t["type"] == "subtitles"]
        if not audio_tracks:
            raise ValueError(_("At least one audio track is required."))
        movie = select_movie(file_path.stem) if args.lookup_title else None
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
        if args.lookup_title:
            filename = select_movie_filename(movie)
        else:
            filename = args.output_name or ""
        output = output_path(file_path, filename)
        print_operation_preview(tracks, selection, file_path.stat().st_size, output)

        if args.remux:
            remux(file_path, data, selection, output)
        else:
            print(_("\nPreview only. No files were created."))

        return 0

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
