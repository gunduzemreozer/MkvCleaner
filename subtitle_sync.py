"""Check subtitle timing or find and save a Turkish SRT."""

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from enum import Enum, auto
from hashlib import sha256
from pathlib import Path
from statistics import median
from typing import Callable

from languages import track_language
from mkv import identify
from selection import audio_rank, special_audio, subtitle_kind
from subtitle_cache import CACHE_FOLDER, RETENTION_DAYS, cache_files, remove_cache_files
from subtitle_search import OpenSubtitles, SubtitleCandidate, download_text, file_search_parameters, imdb_number
from ui import _

# 100 ms bins are finer than the tolerance used to classify a timing correction.
BIN_MS = 100
INITIAL_TURKISH_CANDIDATES = 3
FRAME_SCALES = (1.0, 1000 / 1001, 1001 / 1000, 24 / 25, 25 / 24, 960 / 1001, 1001 / 960)
DEFAULT_MODEL = Path.home() / "Library" / "Caches" / "MkvCleaner" / "ggml-base.en-q5_1.bin"
SRT_TIME = r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{3})"
SRT_RANGE = re.compile(rf"^{SRT_TIME}\s+-->\s+{SRT_TIME}(?:\s.*)?$")
WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)?", re.UNICODE)


@dataclass(frozen=True)
class Cue:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Window:
    start: int
    end: int
    section: int


class ReferenceEvidence(Enum):
    MATCH = auto()
    INCONCLUSIVE = auto()
    TIMING_CONFLICT = auto()


@dataclass(frozen=True)
class TranscriptSample:
    window: Window
    transcript: list[Cue]
    evidence: ReferenceEvidence
    retry: bool


@dataclass(frozen=True)
class Alignment:
    scale: float  # corrected_time = input_time * scale + delay_ms
    delay_ms: int
    supported: int
    total: int
    score: float

    @property
    def verdict(self) -> str:
        if self.scale != 1:
            return "Time scale correction"
        if abs(self.delay_ms) >= 300:
            return "Fixed delay correction"
        return "Timing aligned"


def read_srt(path: Path, encoding: str = "utf-8-sig") -> list[Cue]:
    try:
        text = path.read_text(encoding=encoding)
    except (LookupError, UnicodeDecodeError):
        raise ValueError(_("Could not decode SRT. Specify its encoding, for example --encoding cp1254.")) from None

    return parse_srt(text)


def parse_srt(text: str) -> list[Cue]:
    cues = []
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n[ \t]*\n", text.strip()):
        lines = block.splitlines()
        for index, line in enumerate(lines):
            if match := SRT_RANGE.fullmatch(line.strip()):
                hours, minutes, seconds, milliseconds, *end = map(int, match.groups())
                start_ms = ((hours * 60 + minutes) * 60 + seconds) * 1000 + milliseconds
                end_ms = ((end[0] * 60 + end[1]) * 60 + end[2]) * 1000 + end[3]
                payload = "\n".join(lines[index + 1:]).strip()
                if start_ms < end_ms and payload:
                    cues.append(Cue(start_ms, end_ms, payload))
                break
    if not cues:
        raise ValueError(_("SRT contains no readable timed cues."))
    return sorted(cues, key=lambda cue: cue.start)


def words(text: str) -> list[str]:
    text = re.sub(r"<[^>]*>|\{[^}]*\}|\[[^\]]*\]", "", text)
    return WORD.findall(text.casefold().replace("’", "'"))


def window_word_count(cues: list[Cue], start: int, end: int) -> int:
    return sum(len(words(cue.text)) for cue in cues if start <= cue.start and cue.end <= end)


def sample_windows(cues: list[Cue]) -> list[Window]:
    start, end = cues[0].start, max(cue.end for cue in cues)
    span = end - start
    clip = min(30_000, span // 10)
    if clip < 5_000:
        return []

    windows = []
    for number in range(10):
        left, right = start + span * number // 10, start + span * (number + 1) // 10
        last_start = right - clip
        starts = (left, (left + last_start) // 2, last_start)
        count, best = max(
            ((window_word_count(cues, point, point + clip), point) for point in starts),
            key=lambda item: item[0],
        )
        if count >= 12:
            windows.append(Window(best, best + clip, min(number // 3, 2)))
    return windows


def enough_windows(checked: list[Window], passed: list[Window]) -> bool:
    return (
        len(checked) >= 5 and len(passed) * 4 >= len(checked) * 3
        and all(sum(window.section == section for window in passed) >= 1 for section in range(3))
    )


def timed_words(cues: list[Cue]) -> tuple[list[str], list[float]]:
    tokens = []
    times = []
    for cue in cues:
        cue_words = words(cue.text)
        tokens.extend(cue_words)
        times.extend(
            cue.start + (index + 0.5) * (cue.end - cue.start) / len(cue_words)
            for index in range(len(cue_words))
        )
    return tokens, times


def overlapping_cues(cues: list[Cue], window: Window) -> list[Cue]:
    return [cue for cue in cues if cue.start < window.end and cue.end > window.start]


def reference_audio_evidence(
    reference: list[Cue], transcript: list[Cue], window: Window,
) -> ReferenceEvidence:
    # Include complete cues even where a sample boundary cuts through one.
    relevant = overlapping_cues(reference, window)
    reference_words, reference_times = timed_words(relevant)
    spoken_words, spoken_times = timed_words(transcript)
    if min(len(reference_words), len(spoken_words)) < 12:
        return ReferenceEvidence.INCONCLUSIVE

    matcher = SequenceMatcher(None, reference_words, spoken_words, autojunk=False)
    errors = [
        spoken_times[block.b + index] - reference_times[block.a + index]
        for block in matcher.get_matching_blocks() if block.size >= 3
        for index in range(block.size)
    ]
    if len(errors) < max(10, 0.43 * max(len(reference_words), len(spoken_words))):
        return ReferenceEvidence.INCONCLUSIVE
    center = median(errors)
    if abs(center) <= 1250 and sum(abs(error) <= 2000 for error in errors) >= 0.75 * len(errors):
        return ReferenceEvidence.MATCH
    if abs(center) > 2000 and sum(abs(error - center) <= 1000 for error in errors) >= 0.75 * len(errors):
        return ReferenceEvidence.TIMING_CONFLICT
    return ReferenceEvidence.INCONCLUSIVE


def retry_window(reference: list[Cue], window: Window, used: list[Window]) -> Window | None:
    duration = window.end - window.start
    reference_start = reference[0].start
    reference_end = max(cue.end for cue in reference)
    nearby = [
        Window(window.start + step * duration, window.end + step * duration, window.section)
        for step in (-3, -2, -1, 1, 2, 3)
    ]
    ranked = [
        (window_word_count(reference, other.start, other.end), other)
        for other in nearby
        if reference_start <= other.start and other.end <= reference_end
        and all(other.end <= previous.start or other.start >= previous.end for previous in used)
    ]
    if not ranked:
        return None
    count, other = max(ranked, key=lambda item: item[0])
    return other if count >= 12 else None


def verify_reference_audio(
    reference: list[Cue], windows: list[Window], transcribe: Callable[[Window], list[Cue]],
    samples: list[TranscriptSample] | None = None,
) -> bool:
    def check(window: Window, retry: bool = False) -> ReferenceEvidence:
        transcript = transcribe(window)
        evidence = reference_audio_evidence(reference, transcript, window)
        if samples is not None:
            samples.append(TranscriptSample(window, transcript, evidence, retry))
        return evidence

    passed = []
    inconclusive = []
    conflicts = 0
    for number, window in enumerate(windows, 1):
        print(_("Checking audio sample {0}/{1}...", number, len(windows)), flush=True)
        evidence = check(window)
        if evidence == ReferenceEvidence.MATCH:
            passed.append(window)
        elif evidence == ReferenceEvidence.TIMING_CONFLICT:
            conflicts += 1
        else:
            inconclusive.append(window)

    if not conflicts and not enough_windows(windows, passed):
        used = list(windows)
        for window in inconclusive:
            other = retry_window(reference, window, used)
            if other is None:
                continue
            print(_("Checking another audio sample near an inconclusive one..."), flush=True)
            used.append(other)
            evidence = check(other, retry=True)
            if evidence == ReferenceEvidence.MATCH:
                passed.append(window)
            if evidence == ReferenceEvidence.TIMING_CONFLICT:
                conflicts += 1
                break
            if enough_windows(windows, passed):
                break

    print(_("English reference verified in {0}/{1} sampled regions.", len(passed), len(windows)))
    if conflicts:
        print(_("English timing conflicts in {0} sample(s) with matching dialogue.", conflicts))
    return not conflicts and enough_windows(windows, passed)


def timing_bits(cues: list[Cue], scale: float, limit: int) -> int:
    # Use byte buckets to build the mask in linear space, then score shifts with big-int popcounts.
    bits = bytearray((limit + 7) // 8)
    for cue in cues:
        start = round(cue.start * scale / BIN_MS)
        end = min(limit, round(cue.end * scale / BIN_MS))
        for tick in range(start, end):
            bits[tick // 8] |= 1 << (tick % 8)
    return int.from_bytes(bits, "little")


def shifted(bits: int, bins: int) -> int:
    return bits << bins if bins >= 0 else bits >> -bins


def timing_score(reference: int, candidate: int, count: int, ref_count: int) -> float:
    # Normalize against coincidental overlap in dialogue-heavy windows.
    cand_count = candidate.bit_count()
    variance = ref_count * (count - ref_count) * cand_count * (count - cand_count)
    if variance <= 0:
        return 0.0
    return ((reference & candidate).bit_count() * count - ref_count * cand_count) / math.sqrt(variance)


def align_timings(reference: list[Cue], candidate: list[Cue], windows: list[Window]) -> Alignment | None:
    if not enough_windows(windows, windows):
        return None
    reference_end = max(cue.end for cue in reference)
    length = (reference_end + 5000) // BIN_MS
    reference_mask = timing_bits(reference, 1.0, length)
    full_mask = (1 << length) - 1
    ref_count = reference_mask.bit_count()
    max_shift = 45_000 // BIN_MS

    ranked = []
    for scale in FRAME_SCALES:
        mask = timing_bits(candidate, scale, length + max_shift)
        scores = [
            (timing_score(reference_mask, shifted(mask, delay) & full_mask, length, ref_count), delay)
            for delay in range(-max_shift, max_shift + 1)
        ]
        best_score, best_delay = max(scores)
        if best_score >= 0.23:
            ranked.append((best_score, scale, best_delay, mask, scores))

    if not ranked:
        return None
    score, scale, delay, mask, _ = max(ranked, key=lambda row: row[0])
    # Competing peaks far enough away to produce a visibly different recommendation are ambiguous.
    for _, other_scale, _, _, other_scores in ranked:
        drift = (other_scale - scale) * reference_end / BIN_MS
        for other_score, other_delay in other_scores:
            if (
                max(abs(other_delay - delay), abs(other_delay - delay + drift)) > 15
                and other_score > score - 0.04
            ):
                return None

    corrected = shifted(mask, delay)
    supported = []
    for window in windows:
        start = window.start // BIN_MS
        count = (window.end - window.start) // BIN_MS
        window_mask = (1 << count) - 1
        ref_window = (reference_mask >> start) & window_mask
        ref_bins = ref_window.bit_count()
        base_score = timing_score(ref_window, (corrected >> start) & window_mask, count, ref_bins)
        nearby = max(
            timing_score(ref_window, (shifted(corrected, delta) >> start) & window_mask, count, ref_bins)
            for delta in range(-25, 26)
        )
        if base_score >= 0.20 and nearby - base_score <= 0.15:
            supported.append(window)

    if not enough_windows(windows, supported):
        return None
    return Alignment(scale, delay * BIN_MS, len(supported), len(windows), score)


def tool(name: str) -> str:
    executable = shutil.which(name)
    if executable is None:
        raise RuntimeError(_("Required tool was not found: {0}", name))
    return executable


def run_quiet(command: list[str], label: str, timeout: int | None = None) -> None:
    # Suppress transcript text and tool diagnostics that can include dialogue.
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(_("{0} failed with exit code {1}.", label, result.returncode))


def extract_embedded_srt(mkvextract: str, movie: Path, track_id: int, output: Path, language: str) -> None:
    start = time.monotonic()
    interactive = sys.stdout.isatty()
    command = [mkvextract, "--gui-mode", str(movie), "tracks", f"{track_id}:{output}"]
    language = _(language)
    print(_("Extracting the embedded {0} SRT...   0% | Elapsed: 0.0 min", language),
          end="" if interactive else "\n", flush=True)
    with subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding="utf-8", errors="replace",
    ) as process:
        progress = 0
        try:
            for line in process.stdout:
                match = re.fullmatch(r"#GUI#progress (\d{1,3})%", line.strip())
                if match and progress < int(match[1]) <= 100:
                    progress = int(match[1])
                    elapsed = (time.monotonic() - start) / 60
                    print(
                        _(
                            "{0}Extracting the embedded {1} SRT... {2:3d}% | Elapsed: {3:.1f} min",
                            '\r' if interactive else '', language, progress, elapsed,
                        ),
                        end="" if interactive else "\n", flush=True,
                    )
            return_code = process.wait()
        except BaseException:
            process.kill()
            raise
        finally:
            if interactive:
                print()
    if return_code == 1:
        print(_("Warning: MKVToolNix reported a warning while extracting the {0} SRT.", language), flush=True)
    elif return_code != 0:
        raise RuntimeError(_("{0} SRT extraction failed with exit code {1}.", language, return_code))


def track_cache_identity(movie: Path, track_id: int | str) -> str:
    source = movie.stat()
    identity = (str(movie.resolve()), track_id, source.st_dev, source.st_ino,
                source.st_size, source.st_mtime_ns, source.st_ctime_ns)
    return sha256(repr(identity).encode("utf-8", errors="surrogatepass")).hexdigest()


def embedded_cache_paths(movie: Path, track_id: int, segment_uid: str | None) -> tuple[Path, Path]:
    cache = movie.parent / CACHE_FOLDER
    legacy = cache / f"{track_cache_identity(movie, track_id)}.srt"
    cached = legacy
    if segment_uid:
        # SMB can assign a different device or inode after remounting the same file.
        source = movie.stat()
        identity = (segment_uid, track_id, source.st_size, source.st_mtime_ns)
        cached = cache / f"{sha256(repr(identity).encode('utf-8')).hexdigest()}.srt"
    return cached, legacy


def clean_movie_subtitle_cache(movie: Path, tracks: list[dict], segment_uid: str | None) -> None:
    try:
        existing = cache_files(movie.parent)
        if not existing:
            return
        movie_files = {
            path for track in tracks if track["type"] == "subtitles"
            for path in embedded_cache_paths(movie, track["id"], segment_uid)
        }
        removed = remove_cache_files(movie.parent, [path for path in existing if path in movie_files])
        if removed:
            print(_("Removed {0} cached subtitle file(s) for the remuxed movie.", removed))
    except OSError:
        print(_("Could not clean the subtitle cache in the movie folder."))


def load_embedded_srt(
    mkvextract: str, movie: Path, track_id: int, directory: Path, language: str,
    segment_uid: str | None = None,
) -> list[Cue]:
    cached, legacy = embedded_cache_paths(movie, track_id, segment_uid)
    cache = cached.parent

    for source_srt in dict.fromkeys((cached, legacy)):
        try:
            cues = read_srt(source_srt)
        except (OSError, ValueError):
            continue
        print(_("Using the cached {0} SRT.", _(language)), flush=True)
        if source_srt == cached:
            return cues
        break
    else:
        source_srt = directory / f"{track_id}.srt"
        extract_embedded_srt(mkvextract, movie, track_id, source_srt, language)
        cues = read_srt(source_srt)
    if legacy.stem != track_cache_identity(movie, track_id):
        raise ValueError(_("The MKV changed while its {0} subtitle was being extracted.", _(language)))

    try:
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache, prefix=".pending-") as staging:
            pending = Path(staging) / cached.name
            shutil.copyfile(source_srt, pending)
            os.replace(pending, cached)
    except OSError:
        print(_("Could not save the {0} SRT cache in the movie folder.", _(language)))
    else:
        print(_("Saved the {0} SRT for future checks in {1}.", _(language), cache.name), flush=True)
    return cues


def movie_timestamp(milliseconds: int) -> str:
    seconds, milliseconds = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{milliseconds:03}"


def save_transcript_report(
    movie: Path, audio_id: int, reference_id: int | str, whisper: str, model: Path,
    reference: list[Cue], samples: list[TranscriptSample],
) -> Path:
    cache = movie.parent / CACHE_FOLDER
    cache.mkdir(parents=True, exist_ok=True)
    report = cache / f"spoilers-whisper-audio-{audio_id}-{track_cache_identity(movie, reference_id)}.txt"
    lines = [
        "SPOILERS: this report contains dialogue from different parts of the movie.",
        f"Movie: {movie.name}",
        f"Whisper executable: {whisper}",
        f"Whisper model: {model.name}",
        f"Audio track ID: {audio_id}",
        (f"English SRT track ID: {reference_id}" if isinstance(reference_id, int)
         else f"English SRT reference: {reference_id}"),
    ]
    for number, sample in enumerate(samples, 1):
        window = sample.window
        label = " (retry)" if sample.retry else ""
        lines.extend((
            "",
            f"Sample {number}{label} | {movie_timestamp(window.start)} - {movie_timestamp(window.end)}",
            f"Evidence: {sample.evidence.name.replace('_', ' ').lower()}",
        ))
        for title, cues in (
            ("Whisper transcript", sample.transcript),
            ("English SRT reference", overlapping_cues(reference, window)),
        ):
            lines.append(f"{title}:")
            if not cues:
                lines.append("  (no lines)")
            for cue in cues:
                lines.append(f"  [{movie_timestamp(cue.start)} - {movie_timestamp(cue.end)}] {cue.text.strip()}")
    with tempfile.TemporaryDirectory(dir=cache, prefix=".pending-") as staging:
        pending = Path(staging) / "whisper-report.txt"
        pending.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(pending, report)
    return report


def transcribe_window(
    ffmpeg: str, whisper: str, model: Path, movie: Path, audio_index: int,
    window: Window, directory: Path,
) -> list[Cue]:
    audio_path = directory / "sample.wav"
    prefix = directory / "speech"
    transcript_path = prefix.with_suffix(".json")
    transcript_path.unlink(missing_ok=True)
    run_quiet([
        ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-ss", f"{window.start / 1000:.3f}",
        "-i", str(movie), "-t", f"{(window.end - window.start) / 1000:.3f}",
        "-map", f"0:a:{audio_index}", "-vn", "-sn", "-dn", "-ar", "16000",
        "-ac", "1", "-c:a", "pcm_s16le", str(audio_path),
    ], "Audio sampling", timeout=120)
    run_quiet([
        whisper, "-m", str(model), "-l", "en", "-f", str(audio_path),
        "-oj", "-of", str(prefix), "-ml", "72", "-sow", "-np",
    ], "Whisper transcription", timeout=180)
    try:
        data = json.loads(transcript_path.read_text(encoding="utf-8"))
        return [
            Cue(window.start + segment["offsets"]["from"], window.start + segment["offsets"]["to"],
                segment["text"])
            for segment in data["transcription"] if segment["offsets"]["to"] > segment["offsets"]["from"]
        ]
    except (OSError, ValueError, KeyError, TypeError):
        raise RuntimeError(_("Whisper did not produce readable timestamped output.")) from None


def is_srt_track(track: dict) -> bool:
    return track["type"] == "subtitles" and (
        track.get("properties", {}).get("codec_id") == "S_TEXT/UTF8" or track.get("codec") == "SubRip/SRT"
    )


def select_reference_tracks(
    tracks: list[dict], audio_id: int | None, reference_id: int | None,
    *, allow_online_reference: bool = False,
) -> tuple[int, int, int | None]:
    audio = [track for track in tracks if track["type"] == "audio"]
    eligible_audio = [
        (index, track) for index, track in enumerate(audio)
        if track_language(track) == "eng" and not special_audio(track)
        and track.get("properties", {}).get("enabled_track") is not False
        and (audio_id is None or audio_id == track["id"])
    ]
    references = [
        track for track in tracks
        if is_srt_track(track) and track_language(track) == "eng"
        and subtitle_kind(track) == "Normal/full"
        and track.get("properties", {}).get("enabled_track") is not False
        and (reference_id is None or reference_id == track["id"])
    ]
    if not eligible_audio:
        raise ValueError(_("No enabled English dialogue track matched the selection in the MKV."))
    if not references and (reference_id is not None or not allow_online_reference):
        raise ValueError(_("No enabled full English SRT matched the selection in the MKV."))

    audio_index, track = max(eligible_audio, key=lambda pair: audio_rank(pair[1]))
    return audio_index, track["id"], references[0]["id"] if references else None


def select_turkish_track(tracks: list[dict]) -> int:
    candidates = []
    for track in tracks:
        if not is_srt_track(track) or track_language(track) != "tur":
            continue
        props = track.get("properties", {})
        kind = subtitle_kind(track)
        if props.get("enabled_track") is False or kind.startswith("Forced"):
            continue
        candidates.append((kind == "Normal/full", bool(props.get("default_track")), track["id"]))
    if not candidates:
        raise ValueError(_("No enabled, non-forced Turkish SRT in the MKV. Supply an external Turkish SRT path."))
    return max(candidates, key=lambda candidate: candidate[:2])[2]


def find_subtitles(
    client: OpenSubtitles, movie: Path, imdb_id: str | None, *, needs_reference: bool,
) -> tuple[list[SubtitleCandidate], list[SubtitleCandidate]]:
    search = file_search_parameters(movie, imdb_id)
    print(_("Searching OpenSubtitles for Turkish SRTs using the film identity and a file fingerprint."), flush=True)
    candidates = client.search(**search, language="tr")
    references = []
    if candidates and needs_reference:
        print(_("No embedded full English SRT. Searching OpenSubtitles for an English reference."), flush=True)
        references = client.search(**search, language="en")[:2]
    return candidates, references


def verify_online_reference(
    client: OpenSubtitles, candidates: list[SubtitleCandidate], duration_ms: int,
    transcribe: Callable[[Window], list[Cue]], samples: list[TranscriptSample] | None,
) -> tuple[str, list[Cue], list[Window]] | None:
    client.login()
    for number, candidate in enumerate(candidates, 1):
        print(_("Checking English candidate {0}/{1}: {2}", number, len(candidates), candidate.release or candidate.file_id),
              flush=True)
        payload, remaining = client.download(candidate)
        if remaining == 0:
            print(_("No OpenSubtitles downloads remain for a Turkish candidate."))
            return None
        try:
            reference = parse_srt(download_text(payload))
            if max(cue.end for cue in reference) > duration_ms + 15_000:
                raise ValueError(_("English subtitles extend well past the movie."))
            windows = sample_windows(reference)
            if not enough_windows(windows, windows):
                raise ValueError(_("Too few dialogue windows across the movie."))
        except ValueError as error:
            print(_("  Skipped: {0}", error))
        else:
            if samples is not None:
                samples.clear()
            if verify_reference_audio(reference, windows, transcribe, samples):
                print(_("Verified English reference from OpenSubtitles: {0}", candidate.file_id))
                return f"opensubtitles-file-{candidate.file_id}", reference, windows
        if remaining == 1:
            print(_("One download remains. Keeping it available for a Turkish subtitle."))
            break
    return None


def shifted_srt(cues: list[Cue], alignment: Alignment) -> str:
    blocks = []
    for cue in cues:
        start = max(0, round(cue.start * alignment.scale + alignment.delay_ms))
        end = round(cue.end * alignment.scale + alignment.delay_ms)
        if end <= start:
            continue
        interval = f"{movie_timestamp(start)} --> {movie_timestamp(end)}".replace(".", ",")
        blocks.append(f"{len(blocks) + 1}\n{interval}\n{cue.text}\n")
    if not blocks:
        raise ValueError(_("The timing correction left no readable subtitle cues."))
    return "\n".join(blocks)


def save_best_subtitle(
    client: OpenSubtitles, candidates: list[SubtitleCandidate], output: Path,
    reference: list[Cue], windows: list[Window], duration_ms: int,
    *, try_all: bool = False,
) -> int:
    if os.path.lexists(output):
        raise FileExistsError(_("Subtitle output already exists: {0}", output))
    ranked = []
    for number, candidate in enumerate(candidates, 1):
        release = candidate.release or f"OpenSubtitles file {candidate.file_id}"
        print(_("Checking Turkish candidate {0}/{1}: {2}", number, len(candidates), release), flush=True)
        payload, remaining = client.download(candidate)
        try:
            text = download_text(payload)
            cues = parse_srt(text)
            if max(cue.end for cue in cues) > duration_ms * 1.12 + 60_000:
                raise ValueError(_("The subtitle extends well past the movie."))
            alignment = align_timings(reference, cues, windows)
        except ValueError as error:
            print(_("  Skipped: {0}", error))
        else:
            if alignment is None:
                print(_("  No consistent timing match."))
            else:
                print(_("  Timing matches in {0}/{1} windows.", alignment.supported, alignment.total))
                ranked.append((alignment, candidate, text, cues))
                ranked.sort(key=lambda item: (
                    item[0].supported, item[0].score, item[1].exact_hash,
                    item[1].community_rating, item[1].downloads,
                ), reverse=True)
        if remaining == 0:
            print(_("OpenSubtitles reports no remaining downloads for now."))
            break
        if not try_all and number >= INITIAL_TURKISH_CANDIDATES and ranked and number < len(candidates):
            best = ranked[0][0]
            runner_up = ranked[1][0] if len(ranked) > 1 else None
            close = (runner_up is not None and runner_up.supported == best.supported
                     and best.score - runner_up.score < 0.04)
            if (best.supported * 10 >= best.total * 9 and best.scale == 1.0
                    and abs(best.delay_ms) <= 300 and not close):
                print(_("Strong timing match after {0} candidates. Stopping the search.", number))
                break

    if not ranked:
        print(_("Result: Uncertain (no downloaded Turkish candidate passed the timing check)."))
        return 2

    alignment, candidate, text, cues = ranked[0]
    print(_("Selected: {0}", candidate.release or candidate.file_id))
    if alignment.scale != 1 or abs(alignment.delay_ms) > 300:
        text = shifted_srt(cues, alignment)
        print(_("Applied time scale {0:.6f} and delay {1:+d} ms.", alignment.scale, alignment.delay_ms))
    else:
        print(_("Kept the original timing (estimated difference {0:+d} ms).", alignment.delay_ms))

    with output.open("x", encoding="utf-8", newline="\n") as subtitle:
        try:
            subtitle.write(text)
            subtitle.flush()
        except BaseException:
            subtitle.close()
            output.unlink(missing_ok=True)
            raise
    print(_("Saved Turkish SRT: {0}", output))
    return 0


def check_subtitle(args: argparse.Namespace) -> int:
    movie = args.movie.expanduser().absolute()
    model = args.model.expanduser().absolute()
    output = None
    client = None
    candidate = None
    if args.find_turkish:
        client = OpenSubtitles()
        output = args.output.expanduser().absolute() if args.output else movie.with_suffix(".tr.srt")
        if output.suffix.casefold() != ".srt":
            raise ValueError(_("The subtitle output must have the .srt extension."))
        if not output.parent.is_dir():
            raise FileNotFoundError(_("Subtitle output folder does not exist: {0}", output.parent))
        if os.path.lexists(output):
            raise FileExistsError(_("Subtitle output already exists: {0}", output))
    elif args.subtitle is not None:
        source_srt = args.subtitle.expanduser().absolute()
        if source_srt.suffix.casefold() != ".srt":
            raise ValueError(_("Choose a Turkish SRT file."))
        candidate = read_srt(source_srt, args.encoding)
    if not model.is_file():
        raise FileNotFoundError(_("Whisper model not found. Supply a downloaded model with --model."))
    ffmpeg, whisper = tool("ffmpeg"), tool(args.whisper)
    info = identify(movie)
    try:
        cutoff = time.time() - RETENTION_DAYS * 86400
        removed = remove_cache_files(movie.parent, cache_files(movie.parent, older_than=cutoff))
        if removed:
            print(_("Removed {0} expired cached subtitle file(s).", removed))
    except OSError:
        print(_("Could not clean the subtitle cache in the movie folder."))
    container = info.get("container", {}).get("properties", {})
    duration = container.get("duration")
    segment_uid = container.get("segment_uid")
    if not isinstance(duration, int) or duration <= 0:
        raise ValueError(_("Could not read the movie duration."))
    duration_ms = duration // 1_000_000
    if candidate is not None and max(cue.end for cue in candidate) > duration_ms * 1.12 + 60_000:
        print(_("Result: Uncertain (Turkish subtitle extends well past the movie)."))
        return 2

    tracks = info.get("tracks", [])
    turkish_id = select_turkish_track(tracks) if client is None and candidate is None else None
    audio_index, audio_id, reference_id = select_reference_tracks(
        tracks, args.audio_id, args.reference_id, allow_online_reference=client is not None,
    )
    if client is not None:
        candidates, english_candidates = find_subtitles(
            client, movie, args.imdb_id, needs_reference=reference_id is None,
        )
        if not candidates:
            print(_("Result: No Turkish subtitle candidates selected or found."))
            return 2
        if reference_id is None and not english_candidates:
            print(_("Result: No English SRT candidates found for the reference check."))
            return 2
        print(_("Found {0} Turkish candidate(s) to check.", len(candidates)), flush=True)
    print(_("Checking English audio ID {0}.", audio_id), flush=True)
    samples: list[TranscriptSample] | None = [] if args.save_transcripts else None
    if samples is not None:
        print(_("Spoiler warning: the saved transcript report will contain movie dialogue."), flush=True)
    with tempfile.TemporaryDirectory(prefix="mkvcleaner-sync-") as work:
        directory = Path(work)
        mkvextract = tool("mkvextract") if turkish_id is not None or reference_id is not None else None
        if turkish_id is not None:
            print(_("Checking embedded Turkish subtitle ID {0}.", turkish_id), flush=True)
            candidate = load_embedded_srt(mkvextract, movie, turkish_id, directory, "Turkish", segment_uid)
            if max(cue.end for cue in candidate) > duration_ms * 1.12 + 60_000:
                print(_("Result: Uncertain (Turkish subtitle extends well past the movie)."))
                return 2
        print(f"Whisper: {Path(whisper).name}, model: {model.name}", flush=True)

        def transcribe(window: Window) -> list[Cue]:
            return transcribe_window(ffmpeg, whisper, model, movie, audio_index, window, directory)

        if reference_id is None:
            downloaded = verify_online_reference(client, english_candidates, duration_ms, transcribe, samples)
            if downloaded is None:
                print(_("Result: No verified English reference available for the Turkish subtitle check."))
                return 2
            report_reference, reference, windows = downloaded
            verified = True
        else:
            print(_("Checking full English subtitle ID {0}.", reference_id), flush=True)
            reference = load_embedded_srt(mkvextract, movie, reference_id, directory, "English", segment_uid)
            if max(cue.end for cue in reference) > duration_ms + 15_000:
                print(_("Result: Uncertain (English subtitles extend well past the movie)."))
                return 2
            windows = sample_windows(reference)
            if not enough_windows(windows, windows):
                print(_("Result: Uncertain (too few dialogue windows across the movie)."))
                return 2
            report_reference = reference_id
            verified = verify_reference_audio(reference, windows, transcribe, samples)

    if samples is not None:
        try:
            report = save_transcript_report(movie, audio_id, report_reference, whisper, model, reference, samples)
        except OSError:
            print(_("Could not save the Whisper transcript report in the movie folder."))
        else:
            print(_("Whisper transcript report (contains spoilers): {0}", report))

    if client is not None:
        if not verified:
            print(_("Result: Uncertain (English subtitle could not be verified against the film audio)."))
            return 2
        if reference_id is not None:
            client.login()
        return save_best_subtitle(client, candidates, output, reference, windows, duration_ms, try_all=args.try_all)

    alignment = align_timings(reference, candidate, windows)
    if not verified:
        if alignment is not None:
            print(
                _(
                    "Provisional Turkish timing versus English SRT: {0} ({1}/{2} windows).",
                    _(alignment.verdict), alignment.supported, alignment.total,
                )
            )
        else:
            print(_("Provisional Turkish timing: no consistent match with the English SRT."))
        print(_("Result: Uncertain (English subtitle could not be verified against the film audio)."))
        return 2

    if alignment is None:
        print(_("Result: Uncertain (no consistent Turkish timing match across the movie)."))
        return 2

    print(_("Turkish timing supported in {0}/{1} sample windows.", alignment.supported, alignment.total))
    print(_("Result: {0}", _(alignment.verdict)))
    if alignment.verdict != "Timing aligned":
        print(_("Suggested delay: {0:+d} ms (positive is later)", alignment.delay_ms))
        if alignment.scale != 1:
            print(_("Time scale: {0:.6f}; apply scale before delay.", alignment.scale))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=_("Check or find a Turkish SRT without showing film dialogue."))
    parser.add_argument("movie", type=Path)
    parser.add_argument("subtitle", type=Path, nargs="?", help=_("External Turkish SRT path (defaults to an embedded Turkish SRT)"))
    parser.add_argument("--find-turkish", action="store_true", help=_("Search OpenSubtitles and save the best timed Turkish SRT"))
    parser.add_argument("--try-all", action="store_true",
                        help=_("Try all eligible Turkish results on the first page, within the download quota"))
    parser.add_argument("--imdb-id", help=_("Use an IMDb ID instead of looking up the film (--find-turkish)"))
    parser.add_argument("--output", type=Path, help=_("Save the selected SRT here instead of next to the MKV (--find-turkish)"))
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL,
                        help=_("Path to an English or multilingual whisper.cpp model"))
    parser.add_argument("--whisper", default="whisper-cli", help=_("Name or path of the whisper.cpp CLI"))
    parser.add_argument("--encoding", default="utf-8-sig", help=_("Encoding of an external Turkish SRT"))
    parser.add_argument("--audio-id", type=int, help=_("English audio track ID from MkvCleaner analysis"))
    parser.add_argument("--reference-id", type=int, help=_("English full SRT track ID from MkvCleaner analysis"))
    parser.add_argument("--save-transcripts", action="store_true",
                        help=_("Save sampled audio and SRT dialogue as text (contains spoilers)"))
    args = parser.parse_args(argv)
    if args.find_turkish and args.subtitle is not None:
        parser.error(_("A Turkish SRT path cannot be combined with --find-turkish."))
    if (args.imdb_id or args.output or args.try_all) and not args.find_turkish:
        parser.error(_("--imdb-id, --output and --try-all require --find-turkish."))
    try:
        if args.imdb_id:
            args.imdb_id = imdb_number(args.imdb_id)
        return check_subtitle(args)
    except (OSError, RuntimeError, ValueError, EOFError, subprocess.TimeoutExpired) as error:
        print(_("Error: {0}", error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(_("Subtitle check cancelled."), file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
