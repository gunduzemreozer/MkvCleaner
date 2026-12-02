import errno
import ntpath
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path

from languages import track_language
from mkv import format_size, identify, nonnegative_int
from selection import TrackSelection
from subtitles import yes_no
from ui import _


def output_path(source: Path, filename: str = "") -> Path:
    if not filename:
        return source.with_name(f"{source.stem}.cleaned.mkv")
    if filename in {".", ".."} or any(char in filename for char in "/\\:") or ntpath.isreserved(filename):
        raise ValueError(_("Enter a valid output file name without a directory or Windows reserved characters."))
    if filename.lower() == ".mkv":
        raise ValueError(_("The output file name needs a title before .mkv."))
    if not filename.lower().endswith(".mkv"):
        filename += ".mkv"
    return source.with_name(filename)


def retained_tracks(tracks: list[dict], selection: TrackSelection) -> list[dict]:
    return [
        track for track in tracks
        if (
            (track["type"] != "audio" or track["id"] in selection.audio_ids)
            and (track["type"] != "subtitles" or track["id"] in selection.subtitle_ids)
        )
    ]


def build_command(
    executable: str, source: Path, partial: Path, source_tracks: list[dict],
    selection: TrackSelection, external_paths: list[Path],
) -> list[str]:
    command = [executable, "--gui-mode", "--output-charset", "UTF-8", "-o", str(partial)]
    order = [f"0:{track['id']}" for track in retained_tracks(source_tracks, selection)]
    order.extend(f"{index}:{sub.track['id']}" for index, sub in enumerate(selection.external, 1))
    command.extend(["--track-order", ",".join(order)])

    command.extend(["--audio-tracks", ",".join(map(str, selection.audio_ids))])
    if selection.subtitle_ids:
        command.extend(["--subtitle-tracks", ",".join(map(str, selection.subtitle_ids))])
    else:
        command.append("--no-subtitles")

    for track_id in selection.audio_ids:
        command.extend(["--default-track-flag", f"{track_id}:{int(track_id == selection.default_audio)}"])
    for track_id in selection.subtitle_ids:
        command.extend(["--default-track-flag", f"{track_id}:{int(str(track_id) == selection.default_subtitle)}"])
    command.append(str(source))

    for index, (sub, path) in enumerate(zip(selection.external, external_paths, strict=True)):
        track_id = sub.track["id"]
        command.extend([
            "--subtitle-tracks", str(track_id),
            "--no-attachments",
            "--language", f"{track_id}:{sub.language}",
            "--track-name", f"{track_id}:{sub.name}",
            "--forced-display-flag", f"{track_id}:{int(sub.forced)}",
            "--default-track-flag", f"{track_id}:{int(sub.label(index) == selection.default_subtitle)}",
            "--sync", f"{track_id}:{sub.delay}",
        ])
        if sub.utf8 is not None:
            command.extend(["--sub-charset", f"{track_id}:UTF-8"])
        command.append(str(path))
    return command


def verify_output(source_data: dict, output_data: dict, selection: TrackSelection) -> None:
    def require(condition: bool, message: str) -> None:
        if not condition:
            raise RuntimeError(_("Output verification failed: {0}.", message))

    output_container = output_data.get("container", {})
    require(output_container.get("type") == "Matroska", _("expected a Matroska container"))

    expected = retained_tracks(source_data.get("tracks", []), selection)
    actual = output_data.get("tracks", [])
    for track_type in ("video", "audio", "subtitles"):
        additional = len(selection.external) if track_type == "subtitles" else 0
        require(
            sum(track["type"] == track_type for track in actual)
            == sum(track["type"] == track_type for track in expected) + additional,
            _("{0} track count differs", track_type),
        )
    require(len(actual) == len(expected) + len(selection.external), _("total track count differs"))

    source_container = source_data.get("container", {}).get("properties", {})
    makemkv = "makemkv" in (source_container.get("writing_application") or "").casefold()

    for before, after in zip(expected, actual):
        label = _("source {0} ID {1}", _(before['type']), before['id'])
        require(after["type"] == before["type"], _("{0} has the wrong track type", label))
        require(after.get("codec") == before.get("codec"), _("{0} codec differs", label))

        props = before.get("properties", {})
        result = after.get("properties", {})
        for key in ("codec_id", "track_name"):
            if props.get(key) is not None:
                require(result.get(key) == props[key], _("{0} {1} differs", label, key))
        if props.get("uid") is not None:
            require(
                result.get("uid") is not None and (makemkv or result["uid"] == props["uid"]),
                _("{0} UID differs or is missing", label),
            )

        if before["type"] == "video":
            for key in ("pixel_dimensions", "display_dimensions", "codec_private_data"):
                if props.get(key) is not None:
                    require(result.get(key) == props[key], _("{0} {1} differs", label, key))
            for key in ("tag_number_of_frames", "tag_number_of_bytes"):
                value = nonnegative_int(props.get(key))
                if value is not None:
                    require(nonnegative_int(result.get(key)) == value, _("{0} {1} differs", label, key))
        elif before["type"] in ("audio", "subtitles"):
            require(track_language(after) == track_language(before), _("{0} language differs", label))
            if before["type"] == "audio":
                default = before["id"] == selection.default_audio
                if props.get("audio_channels") is not None:
                    require(result.get("audio_channels") == props["audio_channels"], _("{0} channel count differs", label))
            else:
                default = str(before["id"]) == selection.default_subtitle
                require(
                    result.get("forced_track", False) == props.get("forced_track", False),
                    _("{0} forced flag differs", label),
                )
            require(result.get("default_track") is default, _("{0} default flag differs", label))

    for index, (sub, track) in enumerate(zip(selection.external, actual[len(expected):], strict=True)):
        label = _("external subtitle {0}", sub.label(index))
        props = track.get("properties", {})
        require(track["type"] == "subtitles", _("{0} has the wrong track type", label))
        require(track.get("codec") == sub.track.get("codec"), _("{0} codec differs", label))
        require(track_language(track) == sub.language, _("{0} language differs", label))
        require(props.get("track_name") == sub.name, _("{0} name differs", label))
        require(props.get("forced_track", False) == sub.forced, _("{0} forced flag differs", label))
        default = sub.label(index) == selection.default_subtitle
        require(props.get("default_track") is default, _("{0} default flag differs", label))

    source_chapters = [chapter.get("num_entries") for chapter in source_data.get("chapters", [])]
    output_chapters = [chapter.get("num_entries") for chapter in output_data.get("chapters", [])]
    require(source_chapters == output_chapters, _("chapter counts differ"))

    def attachments(data: dict) -> Counter:
        keys = ("file_name", "content_type", "size", "description")
        return Counter(tuple(entry.get(key) for key in keys) for entry in data.get("attachments", []))

    require(attachments(source_data) == attachments(output_data), _("attachments differ"))
    if makemkv:
        print(_("Verification note: mkvmerge can regenerate Track UIDs for MakeMKV sources."))


def run_mkvmerge(command: list[str], start_time: float) -> int:
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    try:
        for line in process.stdout:
            line = line.strip()
            match = re.fullmatch(r"#GUI#progress (\d+)%", line)
            if match:
                progress = int(match.group(1))
                elapsed = time.monotonic() - start_time
                remaining = elapsed * (100 - progress) / progress if progress else 0
                filled = progress * 30 // 100
                bar = "#" * filled + "-" * (30 - filled)
                print(
                    _(
                        "\r[{0}] {1:3}% | Elapsed: {2:.1f} min | ETA: {3:.1f} min",
                        bar, progress, elapsed / 60, remaining / 60,
                    ),
                    end="",
                    flush=True,
                )
            elif line.startswith("#GUI#error "):
                print(_("\nError: {0}", line.removeprefix('#GUI#error ')))
            elif line.startswith("#GUI#warning "):
                print(_("\nWarning: {0}", line.removeprefix('#GUI#warning ')))
            elif line and not line.startswith("#GUI#"):
                print(f"\n{line}")
        return process.wait()
    except BaseException:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        raise
    finally:
        process.stdout.close()
        print()


def publish_output(partial: Path, output: Path) -> None:
    # Windows rename and POSIX hard-link creation both fail if the destination exists.
    if os.name == "nt":
        partial.rename(output)
        return
    try:
        os.link(partial, output)
        return
    except OSError as error:
        if error.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP):
            raise

    # Filesystems such as exFAT support ordinary renames but not hard links.
    # Reserve the name exclusively before replacing our own empty file.
    with output.open("xb") as reservation:
        reserved = os.fstat(reservation.fileno())
        try:
            os.replace(partial, output)
        except BaseException:
            try:
                if os.path.samestat(reserved, output.lstat()):
                    output.unlink()
            except FileNotFoundError:
                pass
            raise


def remux(
    source: Path, source_data: dict, selection: TrackSelection, output: Path | None = None,
) -> Path | None:
    executable = shutil.which("mkvmerge")
    if executable is None:
        raise RuntimeError(_("mkvmerge was not found in PATH."))

    source = source.absolute()
    source_size = source.stat().st_size
    output = output.absolute() if output is not None else output_path(source)
    if output.parent != source.parent:
        raise ValueError(_("Output must be in the source folder."))
    if os.path.lexists(output):
        raise FileExistsError(_("Output file already exists: {0}", output))
    if not os.access(output.parent, os.W_OK | os.X_OK):
        raise PermissionError(_("Cannot write to output directory: {0}", output.parent))

    free_space = shutil.disk_usage(output.parent).free
    external_size = sum(sub.size for sub in selection.external)
    conversion_size = sum(len(sub.utf8) for sub in selection.external if sub.utf8 is not None)
    required_space = source_size + external_size + conversion_size + 256 * 1024**2
    if free_space < required_space:
        raise RuntimeError(
            _(
                "Insufficient disk space. Required: {0} | Available: {1}",
                format_size(required_space), format_size(free_space),
            )
        )

    print(_("\nREMUX CONFIRMATION"))
    print(_("Source     : {0}", source))
    print(_("Output     : {0}", output))
    print(_("Free space : {0}", format_size(free_space)))
    if not yes_no(_("Start remux?")):
        print(_("Operation cancelled."))
        return None

    start_time = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=".mkvcleaner-", dir=output.parent) as directory:
        work = Path(directory)
        partial = work / "output.partial.mkv"
        external_paths = []
        for index, sub in enumerate(selection.external, 1):
            path = sub.path
            if sub.utf8 is not None:
                path = work / f"subtitle-{index}{sub.path.suffix.lower()}"
                path.write_bytes(sub.utf8)
            external_paths.append(path)

        command = build_command(executable, source, partial, source_data["tracks"], selection, external_paths)
        print(_("\nREMUX IN PROGRESS"))
        return_code = run_mkvmerge(command, start_time)
        if return_code not in (0, 1):
            raise RuntimeError(_("Remux failed with exit code {0}.", return_code))
        if return_code == 1:
            print(_("mkvmerge reported warnings. Review its messages and check playback."))
        if not partial.is_file() or partial.stat().st_size == 0:
            raise RuntimeError(_("mkvmerge did not create a non-empty output file."))
        verify_output(source_data, identify(partial), selection)
        output_size = partial.stat().st_size
        publish_output(partial, output)

    saved_size = source_size - output_size
    print(_("\nREMUX RESULT"))
    print(_("Original size : {0}", format_size(source_size)))
    print(_("Output size   : {0}", format_size(output_size)))
    size_label = _("Saved space" if saved_size >= 0 else "Size increase")
    print(f"{size_label:<14}: {format_size(abs(saved_size))}")
    if source_size:
        print(_("Saving        : {0:.2%}", saved_size / source_size))
    print(_("Elapsed time  : {0:.2f} min", (time.monotonic() - start_time) / 60))
    print(_("Output        : {0}", output))
    print(_("Status        : {0}", _("Completed with warnings" if return_code == 1 else "Completed")))
    print(_("Verification  : Metadata checks passed"))
    print(_("Original file : Preserved"))
    return output
