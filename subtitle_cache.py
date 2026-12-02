import re
import stat
from pathlib import Path

CACHE_FOLDER = ".mkvcleaner-subtitle-cache"
RETENTION_DAYS = 7
_SUBTITLE = re.compile(r"[0-9a-f]{64}\.srt")
_REPORT = re.compile(r"spoilers-whisper-audio-[0-9]+-[0-9a-f]{64}\.txt")


def cache_files(
    folder: Path, *, older_than: float | None = None, include_reports: bool = False,
) -> list[Path]:
    cache = folder / CACHE_FOLDER
    if cache.is_symlink() or cache.is_junction():
        return []
    try:
        paths = list(cache.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []

    eligible = []
    for path in paths:
        if not (_SUBTITLE.fullmatch(path.name) or (include_reports and _REPORT.fullmatch(path.name))):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode) and (older_than is None or info.st_mtime < older_than):
            eligible.append(path)
    return eligible


def remove_cache_files(folder: Path, files: list[Path]) -> int:
    cache = folder / CACHE_FOLDER
    if cache.is_symlink() or cache.is_junction():
        return 0
    removed = 0
    for path in files:
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        removed += 1
    try:
        cache.rmdir()
    except OSError:
        # Reports, staging directories or files added by another run may still be present.
        pass
    return removed
