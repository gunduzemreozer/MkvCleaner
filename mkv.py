import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from ui import _


def identify(file_path: Path) -> dict:
    executable = shutil.which("mkvmerge")

    if executable is None:
        raise RuntimeError(_("mkvmerge was not found in PATH."))

    file_path = file_path.absolute()
    if not file_path.is_file():
        raise FileNotFoundError(_("File not found: {0}", file_path))

    result = subprocess.run(
        [executable, "-J", str(file_path)],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )

    if result.returncode not in (0, 1):
        raise RuntimeError(
            result.stderr or result.stdout or _("MKV analysis failed.")
        )

    data = json.loads(result.stdout)

    if data.get("errors"):
        raise RuntimeError("\n".join(data["errors"]))

    container = data.get("container", {})
    if container.get("supported") is False or container.get("recognized") is False:
        raise RuntimeError(_("Unsupported file format: {0}", file_path))
    for warning in data.get("warnings", []):
        print(_("Identification warning: {0}", warning))

    return data


def entered_path(value: str, directory: Path | None = None) -> Path:
    candidates = [value]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        candidates.append(value[1:-1])
    if os.name != "nt":
        try:
            words = shlex.split(value)
        except ValueError:
            words = []
        if len(words) == 1:
            candidates.append(words[0])

    for candidate in candidates:
        path = Path(candidate).expanduser()
        if path.is_file():
            return path
        if directory is not None and (directory / path).is_file():
            return directory / path
    return Path(candidates[-1]).expanduser()


def nonnegative_int(value: object) -> int | None:
    if type(value) not in (int, str):
        return None
    try:
        result = int(value)
    except ValueError:
        return None
    return result if result >= 0 else None


def format_size(value: int | str | None) -> str:
    size = nonnegative_int(value)
    if size is None:
        return "N/A"

    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.2f} {unit}"

        size /= 1024

    return "N/A"


def format_bitrate(value: int | str | None) -> str:
    bitrate = nonnegative_int(value)
    if bitrate is None:
        return "N/A"

    if bitrate >= 1_000_000:
        return f"{bitrate / 1_000_000:.2f} Mbps"

    return f"{bitrate / 1_000:.0f} kbps"


def format_duration(value: int | None) -> str:
    if value is None:
        return "N/A"

    seconds = int(value / 1_000_000_000)

    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    return f"{hours:02}:{minutes:02}:{seconds:02}"


def format_fps(value: int | None) -> str:
    if not value:
        return "N/A"

    return f"{1_000_000_000 / value:.3f}"


def format_channels(value: int | None) -> str:
    if value is None:
        return "N/A"

    return {
        1: "1.0",
        2: "2.0",
        6: "5.1*",
        8: "7.1*",
    }.get(value, str(value))


def format_flag(value: bool | None) -> str:
    if value is None:
        return "-"

    return "Yes" if value else "No"
