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
from subtitles import select_external_subtitles


def print_table(headers: list[str], rows: list[list]) -> None:
    if not rows:
        print("No tracks found.")
        return

    rows = [[str(value) for value in row] for row in rows]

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
    print("\nVIDEO TRACKS\n")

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
    print("\nAUDIO TRACKS\n")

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
            format_flag(p.get("default_track")),
            format_flag(p.get("flag_original")),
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
    print("\nSUBTITLE TRACKS\n")

    rows = []

    for track in tracks:
        p = track.get("properties", {})

        rows.append([
            track["id"],
            track_language(track) or "und",
            track["codec"],
            format_size(p.get("tag_number_of_bytes")),
            format_flag(p.get("default_track")),
            format_flag(p.get("forced_track")),
            subtitle_kind(track),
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
    print("\nTRACK SIZE SUMMARY\n")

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
            size_text += f" (+ {missing} unknown)"

        rows.append([
            track_type.capitalize(),
            len(selected),
            size_text,
        ])

    print_table(["Type", "Tracks", "Size"], rows)


def print_command_guide() -> None:
    python = "py" if os.name == "nt" else "python3"
    print("\nKomut kılavuzu\n")
    print_table(["İşlem", "Komut"], [
        ["Menüyü aç", f"{python} main.py"],
        ["MKV'yi incele", f'{python} main.py --analyze-only "film.mkv"'],
        ["Türkçe altyazı bul ve hazırla", f'{python} subtitle_sync.py --find-turkish "film.mkv"'],
        ["Remux yap", f'{python} main.py --remux "film.mkv"'],
        ["Elindeki altyazıyı kontrol et", f'{python} subtitle_sync.py "film.mkv" "altyazı.srt"'],
        ["Remux seçimlerini önizle", f'{python} main.py "film.mkv"'],
        ["Çevrimiçi film adıyla remux", f'{python} main.py --remux --lookup-title "film.mkv"'],
        ["Altyazı adaylarını listele", f'{python} subtitle_search.py "film.mkv"'],
    ])
    print("\nDosya adlarının yerine kendi dosya yollarını yaz. Ayrıntılar README.md dosyasında.")


def run_menu() -> int:
    while True:
        print(
            "\nMkvCleaner\n"
            "  1  MKV'yi incele\n"
            "  2  Türkçe altyazı bul ve senkronunu doğrula\n"
            "  3  Remux yap, ses ve altyazı kanallarını düzenle\n"
            "  4  Elindeki Türkçe altyazının senkronunu kontrol et\n"
            "  5  Komut kılavuzunu göster\n"
            "  0  Çık"
        )
        try:
            choice = input("Seçimin [0-5]: ").strip()
            if choice == "0":
                return 0
            if choice == "5":
                print_command_guide()
                continue
            if choice not in {"1", "2", "3", "4"}:
                print("Lütfen menüden bir numara seç.")
                continue

            value = input("MKV dosyasını sürükle veya yolunu yaz (Enter ile geri dön): ").strip()
            if not value:
                continue
            file_path = str(entered_path(value).absolute())

            if choice == "1":
                result = main(["--analyze-only", file_path])
            elif choice == "2":
                result = subtitle_main(["--find-turkish", file_path])
            elif choice == "3":
                answer = input("Film adını ve orijinal dili internetten sorgula? [e/H]: ").strip().casefold()
                flags = ["--remux", "--lookup-title"] if answer in {"e", "evet", "y", "yes"} else ["--remux"]
                result = main([*flags, file_path])
            else:
                value = input("Harici Türkçe SRT'yi sürükle (gömülü altyazı için Enter): ").strip()
                paths = [file_path]
                if value:
                    paths.append(str(entered_path(value).absolute()))
                result = subtitle_main(paths)
            if result == 130:
                return result
        except EOFError:
            return 0
        except KeyboardInterrupt:
            print("\nMenü kapatıldı.", file=sys.stderr)
            return 130
        except (OSError, RuntimeError, ValueError) as error:
            print(f"Hata: {error}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        return run_menu()

    parser = argparse.ArgumentParser(
        description="MkvCleaner - MKV track analyzer and remux tool",
        epilog="Run without arguments to open the interactive menu.",
    )

    parser.add_argument(
        "file",
        type=Path,
        nargs="?",
        help="Path to the MKV file",
    )
    parser.add_argument("--version", action="version", version="MkvCleaner v0.4")

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--analyze-only",
        action="store_true",
        help="Analyze without interactive track selection",
    )

    mode.add_argument(
        "--remux",
        action="store_true",
        help="Enable actual remux operation",
    )
    naming = parser.add_mutually_exclusive_group()
    naming.add_argument("--lookup-title", action="store_true", help="Look up the film title and original language online")
    naming.add_argument("--output-name", help="Name for the new MKV in the source folder")

    args = parser.parse_args(argv)
    if args.analyze_only and (args.lookup_title or args.output_name is not None):
        parser.error("Output naming options require preview or remux mode.")
    try:
        if args.file is None:
            raw_path = input("MKV file path: ").strip()
            if not raw_path:
                print("No file selected.")
                return 1
            file_path = entered_path(raw_path).absolute()
        else:
            file_path = args.file.expanduser().absolute()

        data = identify(file_path)
        tracks = data.get("tracks", [])
        container = data.get("container", {}).get("properties", {})

        print("\nMKVCLEANER v0.4")
        print("=" * 60)

        print(f"File     : {file_path.name}")
        print(f"Size     : {format_size(file_path.stat().st_size)}")
        print(f"Duration : {format_duration(container.get('duration'))}")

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

        print("\n* Channel layout inferred from channel count.")
        print("Analysis completed. No files were modified.")

        if args.analyze_only:
            return 0

        config = load_config()
        audio_config = config["audio"]
        subtitle_config = config["subtitles"]
        audio_tracks = [t for t in tracks if t["type"] == "audio"]
        subtitle_tracks = [t for t in tracks if t["type"] == "subtitles"]
        if not audio_tracks:
            raise ValueError("At least one audio track is required.")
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
        external = select_external_subtitles(file_path, subtitle_config)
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
            print("\nPreview only. No files were created.")

        return 0

    except KeyboardInterrupt:
        print("\nOperation cancelled.", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError, EOFError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    # A PowerShell pipeline can give redirected Python output a legacy code page.
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
