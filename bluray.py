"""Inspect unencrypted Blu-ray playlists and export them using MKVToolNix."""
import os
import math
import json
import shutil
import subprocess
import struct
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from config import load_config
from mkv import entered_path, format_duration, format_size, identify
from languages import track_language
from remux import publish_output, run_mkvmerge
from selection import (detect_original_language, special_audio, select_original_language,
                       select_tracks, recommend_tracks, select_default_audio,
                       select_default_subtitle, describe_track)
from subtitles import ExternalSubtitle, prepared_turkish_subtitle, yes_no
from movie_lookup import select_movie, lookup_original_languages, select_movie_filename
from remux import output_path
from subtitle_sync import main as subtitle_main
from questions import BackAtFirstQuestion, run_questionnaire
from ui import _


def bluray_index(path: Path) -> Path:
    path = path.expanduser().absolute()
    if path.is_dir():
        if path.name.casefold() != 'bdmv':
            path = path / 'BDMV'
        path = path / 'index.bdmv'
    if not path.is_file() or path.name.casefold() != 'index.bdmv' or path.parent.name.casefold() != 'bdmv':
        raise ValueError(_('Choose a Blu-ray folder, its BDMV folder, or BDMV/index.bdmv.'))
    return path


def playlist_items(path: Path) -> list[tuple[str, int, int]]:
    """Read clip names and play-item times in 45 kHz ticks."""
    data = path.read_bytes()
    if len(data) < 20 or data[:4] != b'MPLS':
        raise ValueError('Invalid MPLS header')
    offset = struct.unpack_from('>I', data, 8)[0]
    if offset + 10 > len(data):
        raise ValueError('Invalid MPLS playlist offset')
    length = struct.unpack_from('>I', data, offset)[0]
    end = offset + 4 + length
    if end > len(data):
        raise ValueError('Truncated MPLS playlist')
    count = struct.unpack_from('>H', data, offset + 6)[0]
    offset += 10
    items = []
    for _ in range(count):
        if offset + 22 > end:
            raise ValueError('Truncated MPLS play item')
        size = struct.unpack_from('>H', data, offset)[0]
        if size < 20 or offset + 2 + size > end:
            raise ValueError('Invalid MPLS play item')
        start, finish = struct.unpack_from('>II', data, offset + 14)
        if finish < start:
            raise ValueError('Invalid MPLS duration')
        clip = data[offset + 2:offset + 7].decode('ascii')
        if len(clip) != 5 or not clip.isdigit():
            raise ValueError('Invalid MPLS clip')
        items.append((clip, start, finish))
        offset += 2 + size
    return items


def playlist_duration(path: Path) -> int:
    return sum(end - start for _clip, start, end in playlist_items(path)) * 1_000_000_000 // 45_000


def playlist_track_ids(path: Path) -> dict[str, set[int]] | None:
    """Read primary stream PIDs for a single-clip, single-angle playlist.

    More complex playlists are deliberately left unresolved: their per-item
    stream tables can change and cannot safely be represented by one PID set.
    """
    data = path.read_bytes()
    try:
        base = struct.unpack_from('>I', data, 8)[0]
        if data[:4] != b'MPLS' or struct.unpack_from('>H', data, base + 6)[0] != 1:
            return None
        item = base + 10
        size = struct.unpack_from('>H', data, item)[0]
        end = item + 2 + size
        start = item + 2
        if end > len(data) or size < 48 or data[start + 10] & 0x10:
            return None
        stn = start + 32
        table_end = stn + 2 + struct.unpack_from('>H', data, stn)[0]
        if table_end > end or stn + 16 > table_end:
            return None
        video, audio, subtitle, ig, secondary_audio, secondary_video, pip, enhancement = data[stn + 4:stn + 12]
        if secondary_audio or secondary_video or pip or enhancement > 1:
            return None
        position = stn + 16
        result = {'video': set(), 'audio': set(), 'subtitles': set()}
        for kind, count in [('video', video), ('audio', audio), ('subtitles', subtitle)]:
            for _ in range(count):
                if position + 4 > table_end:
                    return None
                entry_length = data[position]
                if entry_length < 3 or data[position + 1] != 1 or position + 1 + entry_length >= table_end:
                    return None
                pid = struct.unpack_from('>H', data, position + 2)[0]
                position += 1 + entry_length
                attributes_length = data[position]
                if not attributes_length or position + 1 + attributes_length > table_end:
                    return None
                position += 1 + attributes_length
                result[kind].add(pid)
        for _ in range(ig + enhancement):
            if position + 2 > table_end:
                return None
            entry_length = data[position]
            if not entry_length or position + 1 + entry_length >= table_end:
                return None
            entry_type = data[position + 1]
            position += 1 + entry_length
            attributes_length = data[position]
            if not attributes_length or position + 1 + attributes_length > table_end:
                return None
            if enhancement and _ == ig and (entry_type != 4 or data[position + 1] != 0x24):
                return None
            position += 1 + attributes_length
        return result
    except (IndexError, struct.error):
        return None


def playlist_has_dolby_vision(path: Path) -> bool:
    data = path.read_bytes()
    base = struct.unpack_from('>I', data, 8)[0]
    stn = base + 10 + 2 + 32
    return data[stn + 11] == 1


def verify_dolby_vision(output: Path, expected: dict | None = None) -> dict:
    executable = shutil.which('ffprobe')
    if not executable:
        raise RuntimeError(_('ffprobe is required to verify Dolby Vision.'))
    result = subprocess.run([executable, '-v', 'error', '-select_streams', 'v:0',
                             '-show_entries', 'stream_side_data', '-of', 'json', str(output)],
                            capture_output=True, text=True, check=False)
    try:
        if result.returncode:
            raise ValueError()
        streams = json.loads(result.stdout)['streams']
        records = streams[0].get('side_data_list', [])
        record = next((item for item in records if item.get('side_data_type') == 'DOVI configuration record'), None)
        if record is None or type(record.get('dv_profile')) is not int or any(record.get(key) != 1 for key in ('bl_present_flag', 'el_present_flag', 'rpu_present_flag')):
            raise ValueError()
        if expected is not None and any(record.get(key) != expected.get(key) for key in (
            'dv_profile', 'bl_present_flag', 'el_present_flag', 'rpu_present_flag', 'dv_bl_signal_compatibility_id',
        )):
            raise RuntimeError(_('Output verification failed: Dolby Vision profile or layer metadata differs from the source sample.'))
        return record
    except (KeyError, ValueError, TypeError, IndexError):
        raise RuntimeError(_('Output verification failed: Dolby Vision metadata is missing.'))


def inspect_source_dolby_vision(executable: str, playlist: Path, work: Path) -> dict:
    print(_('Checking Dolby Vision in a short source sample...'), flush=True)
    sample = work / 'dv-sample.mkv'
    result = subprocess.run([executable, '--quiet', '--split', 'parts:00:00:00-00:00:05',
                             '-o', str(sample), '--no-audio', '--no-subtitles', str(playlist)],
                            capture_output=True, text=True, check=False)
    files = list(work.glob('dv-sample*.mkv'))
    if result.returncode not in (0, 1) or len(files) != 1 or not files[0].stat().st_size:
        raise RuntimeError(_('Could not inspect Dolby Vision in the source sample.'))
    try:
        return verify_dolby_vision(files[0])
    finally:
        files[0].unlink(missing_ok=True)


def print_dolby_vision_report(source: dict, output: dict) -> None:
    print(_('\nDolby Vision verification'))
    print(_('Source sample profile: {0} | Output profile: {1}', source.get('dv_profile', '?'), output.get('dv_profile', '?')))
    print(_('Base layer: {0} | Enhancement layer: {1} | Dynamic metadata: {2}',
            _('present') if output.get('bl_present_flag') == 1 else _('missing'),
            _('present') if output.get('el_present_flag') == 1 else _('missing'),
            _('present') if output.get('rpu_present_flag') == 1 else _('missing')))
    print(_('Configuration metadata matches the source sample; this does not verify every frame or playback.'))


def codecs_match(source: dict, output: dict) -> bool:
    before, after = source.get('codec'), output.get('codec')
    return before == after or (source.get('type') == 'audio' and before == 'AC-3' and after == 'AC-3 Dolby Surround EX')


class KeepWork(RuntimeError):
    """The completed file could not be moved; preserve its work directory."""


@contextmanager
def temporary_bluray_work(folder: Path):
    work = Path(tempfile.mkdtemp(prefix='.mkvcleaner-bluray-', dir=folder))
    keep = False
    try:
        yield work
    except KeepWork:
        keep = True
        raise
    finally:
        if not keep:
            shutil.rmtree(work)


def preserve_unverified_output(partial: Path, output: Path, error: Exception) -> None:
    for number in range(1, 10001):
        recovery = output.with_name(f'{output.stem}.unverified-{number}{output.suffix}')
        try:
            publish_output(partial, recovery)
            raise RuntimeError(_('Output verification failed: {0}\nCompleted file saved for inspection: {1}', error, recovery)) from error
        except FileExistsError:
            continue
        except OSError as move_error:
            raise KeepWork(_('Could not move the completed file ({0}); it remains at: {1}', move_error, partial)) from error
    raise KeepWork(_('Could not reserve a recovery name; completed file remains at: {0}', partial)) from error


def playlist_tracks(path: Path, tracks: list[dict]) -> list[dict] | None:
    ids = playlist_track_ids(path)
    if ids is None:
        return None
    found = {kind: set() for kind in ids}
    result = []
    for track in tracks:
        kind = track.get('type')
        pid = track.get('properties', {}).get('stream_id')
        if kind in ids and pid in ids[kind]:
            found[kind].add(pid)
            result.append(track)
    return result if found == ids else None


def list_playlists(index: Path) -> list[tuple[Path, int]]:
    playlists = []
    for path in sorted((index.parent / 'PLAYLIST').glob('*.mpls')):
        try:
            duration = playlist_duration(path)
        except (OSError, ValueError, struct.error):
            continue
        if duration:
            playlists.append((path, duration))
    return sorted(playlists, key=lambda entry: (-entry[1], entry[0].name))


def print_columns(items: list[str], indent: int = 4) -> None:
    if not items:
        return
    width = max(len(item) for item in items) + 3
    terminal_width = shutil.get_terminal_size(fallback=(80, 24)).columns
    columns = min(4, len(items), max(1, (terminal_width - indent + 3) // width))
    rows = (len(items) + columns - 1) // columns
    for row in range(rows):
        cells = [items[index] for col in range(columns) if (index := col * rows + row) < len(items)]
        print(' ' * indent + ''.join(cell.ljust(width) for cell in cells[:-1]) + cells[-1])


def print_playlist_details(path: Path, data: dict, resolved_tracks: list[dict] | None = None) -> None:
    props = data.get('container', {}).get('properties', {})
    print(_('Playlist: {0} | duration: {1} | chapters: {2}', path.name,
            format_duration(props.get('playlist_duration')),
            sum(c.get('num_entries', 0) for c in data.get('chapters', []))))
    files = props.get('playlist_file', [])
    print(_('Video segments: {0}', ', '.join(Path(f).name for f in files) or '?'))
    if resolved_tracks is None:
        print(_('Playlist-specific tracks could not be determined; showing all detected tracks.'))
        resolved_tracks = data.get('tracks', [])
    else:
        print(_('Tracks listed for this playlist:'))
    for kind in ('video', 'audio', 'subtitles'):
        tracks = [t for t in resolved_tracks if t.get('type') == kind]
        languages = Counter(t.get('properties', {}).get('language', 'und') for t in tracks)
        codes = [f'{language} ({count})' for language, count in sorted(languages.items())]
        codecs = ', '.join(sorted({t.get('codec', '?') for t in tracks}))
        print('  {0}: {1} | {2}'.format(_(kind), len(tracks), codecs))
        if kind != 'video' and codes:
            print(_('    Languages:'))
            print_columns(codes, indent=6)


class PreviewBack(Exception):
    pass


def choose_preview_track(tracks: list[dict], kind: str, default: dict | None) -> dict | None:
    if not tracks:
        print(_('No {0} tracks are available for preview.', _(kind)))
        return None
    print(_('Choose {0} for the preview:', _(kind)))
    if kind == 'subtitles':
        print(_('  0. No subtitles'))
    entries = []
    for number, track in enumerate(tracks, 1):
        language = track_language(track) or 'und'
        language = {'tur': _('Turkish'), 'eng': _('English'), 'jpn': _('Japanese'),
                    'fra': _('French'), 'deu': _('German'), 'spa': _('Spanish'),
                    'ita': _('Italian'), 'rus': _('Russian'), 'und': _('Unknown')}.get(language, language)
        props = track.get('properties', {})
        label = _(' (default)') if track is default else ''
        forced = _(' (forced)') if props.get('forced_track') else ''
        name = props.get('track_name')
        name_part = f" | {name}" if name else ''
        entries.append(f"{number:2}. {language} | {track.get('codec', '?')}{name_part}{forced}{label}")
    print_columns(entries, indent=2)
    default_number = next((i for i, track in enumerate(tracks, 1) if track is default), 0)
    while True:
        prompt = _('Track number [default {0}, b=back]: ', default_number) if default_number or kind == 'subtitles' else _('Track number [b=back]: ')
        value = input(prompt).strip()
        if value.casefold() in {'b', 'back', 'geri'}:
            raise PreviewBack()
        if not value:
            if default_number:
                return tracks[default_number - 1]
            if kind == 'subtitles':
                return None
            print(_('Choose an audio track.'))
            continue
        if kind == 'subtitles' and value == '0':
            return None
        if value.isdigit() and 1 <= int(value) <= len(tracks):
            return tracks[int(value) - 1]
        print(_('Choose a listed track number.'))


def preview_playlist(executable: str, selected: Path, duration: int, tracks: list[dict]) -> None:
    while _preview_once(executable, selected, duration, tracks) == 'back':
        pass


def prepare_turkish_subtitle(executable: str, playlist: Path, source_audio: dict,
                             original: str, work: Path, movie_name: str) -> Path | None:
    """Reuse subtitle verification with an audio-only temporary Matroska file."""
    items = playlist_items(playlist)
    if len(items) != 1:
        raise RuntimeError(_('Subtitle verification requires a single video segment.'))
    clip, in_time, _end = items[0]
    probe = shutil.which('ffprobe')
    if not probe:
        raise RuntimeError(_('Fast preview needs ffprobe.'))
    stream = playlist.parent.parent / 'STREAM' / f'{clip}.m2ts'
    result = subprocess.run([probe, '-v', 'error', '-show_entries', 'stream=id,codec_type,start_time',
                             '-of', 'json', str(stream)], capture_output=True, text=True, check=False)
    try:
        if result.returncode:
            raise ValueError()
        info = json.loads(result.stdout)['streams']
        audio_pid = source_audio['properties']['stream_id']
        video_start = next(float(t['start_time']) for t in info if t.get('codec_type') == 'video')
        audio_start = next(float(t['start_time']) for t in info if t.get('codec_type') == 'audio' and int(t['id'], 0) == audio_pid)
        playlist_start = in_time / 45_000
        if not all(math.isfinite(value) and abs(value - playlist_start) <= 0.25 for value in (video_start, audio_start)):
            raise ValueError()
    except (KeyError, ValueError, TypeError, StopIteration):
        raise RuntimeError(_('Audio and video start times could not be verified; subtitle search was not started.'))
    audio_file = work / (movie_name + '.mkv')
    subtitle = work / 'turkish.srt'
    print(_('Preparing a temporary audio-only file for subtitle verification.'))
    command = [executable, '--gui-mode', '-o', str(audio_file), '--no-video',
               '--audio-tracks', str(source_audio['id']), '--no-subtitles', '--no-chapters', str(playlist)]
    code = run_mkvmerge(command, time.monotonic())
    if code not in (0, 1) or not audio_file.is_file() or not audio_file.stat().st_size:
        raise RuntimeError(_('Could not prepare temporary audio (exit code {0}).', code))
    if code == 1:
        print(_('mkvmerge reported warnings. Review its messages and check playback.'))
    result = subtitle_main(['--find-turkish', '--no-fingerprint', '--require-verified-reference', '--original-language', original,
                            '--output', str(subtitle), str(audio_file)])
    if result == 130:
        raise KeyboardInterrupt
    return subtitle if result == 0 and subtitle.is_file() else None


def choose_output_tracks(resolved: list[dict], folder: Path) -> tuple:
    config = load_config()
    audio = [t for t in resolved if t['type'] == 'audio']
    subtitles = [t for t in resolved if t['type'] == 'subtitles']
    if not audio:
        raise ValueError(_('At least one audio track is required.'))
    movie = select_movie(folder.name) if yes_no(_('Look up the film title and original language online?')) else None
    online = lookup_original_languages(movie) if movie is not None else ()
    original = select_original_language(audio, online)
    print(_('\nAvailable audio tracks:'))
    for track in audio:
        print(describe_track(track))
    audio_ids = select_tracks(audio, 'audio', suggested_ids=recommend_tracks(audio, original, config['audio']))
    print(_('\nAvailable subtitle tracks:'))
    for track in subtitles:
        print(describe_track(track))
    subtitle_ids = select_tracks(subtitles, 'subtitle', allow_empty=True,
                                 suggested_ids=recommend_tracks(subtitles, original, config['subtitles']))
    default_audio = select_default_audio(audio, audio_ids, original, config['audio'])
    turkish_subs = [t for t in subtitles if t['id'] in subtitle_ids and track_language(t) == 'tur']
    if turkish_subs:
        print(_('Selected embedded Turkish subtitles will be kept without a timing check.'))
    find_online = not turkish_subs and yes_no(_('Search online for a verified Turkish SRT before creating the MKV?'))
    if find_online and not original:
        raise ValueError(_('Original language is required for subtitle verification.'))
    external = [ExternalSubtitle(path=Path('online.tr.srt'), track={'id': 0, 'type': 'subtitles'},
                                 language='tur', name='Turkish', forced=False, delay=0, size=0)] if find_online else []
    default_language = config['subtitles']['default_language']
    subtitle_language = original if default_language == 'original' else (None if default_language == 'none' else default_language)
    default_subtitle = select_default_subtitle(subtitles, subtitle_ids, external, subtitle_language)
    filename = select_movie_filename(movie) if movie is not None else ''
    target = folder / (folder.name + '.mkv')
    output = output_path(target, filename) if filename else target
    print(_('Selected audio IDs: {0} | subtitle IDs: {1}', ', '.join(map(str, audio_ids)), ', '.join(map(str, subtitle_ids)) or '-'))
    print(_('Output: {0}\nFree space: {1}', output, format_size(shutil.disk_usage(folder).free)))
    if find_online:
        print(_('A verified online Turkish SRT will be sought before creating the MKV.'))
    confirmed = yes_no(_('Start preparation and create the MKV?'))
    return audio_ids, subtitle_ids, default_audio, original, filename, find_online, default_subtitle, confirmed


def _preview_once(executable: str, selected: Path, duration: int, tracks: list[dict]) -> str | None:
    vlc_app = Path('/Applications/VLC.app') if os.name != 'nt' else None
    vlc = shutil.which('vlc')
    ffplay = shutil.which('ffplay')
    if not (vlc or ffplay or (vlc_app and vlc_app.is_dir())):
        print(_('Preview needs VLC or ffplay.'))
        return
    print(_('Preview: 1 = beginning, 2 = middle, 3 = near the end.'))
    choice = input(_('Choose a preview (Enter or b to go back): ')).strip()
    if not choice or choice.casefold() in {'b', 'back', 'geri'}:
        return
    fractions = {'1': 0.0, '2': 0.5, '3': 0.9}
    if choice not in fractions:
        raise ValueError(_('Choose 1, 2 or 3.'))
    probe = shutil.which('ffprobe')
    if not probe:
        raise RuntimeError(_('Fast preview needs ffprobe.'))
    target = int(duration / 1_000_000_000 * fractions[choice] * 45_000)
    position = 0
    selected_item = None
    for clip, start, end in playlist_items(selected):
        length = end - start
        if position <= target < position + length:
            selected_item = (clip, start, end, target - position)
            break
        position += length
    if selected_item is None:
        raise RuntimeError(_('Could not locate the preview position in this playlist.'))
    clip, start, end, offset = selected_item
    stream = selected.parent.parent / 'STREAM' / (clip + '.m2ts')
    if not stream.is_file():
        raise RuntimeError(_('Preview video segment not found: {0}', stream))
    probe_result = subprocess.run([probe, '-v', 'error', '-show_entries', 'format=start_time',
                                   '-of', 'default=noprint_wrappers=1:nokey=1', str(stream)],
                                  capture_output=True, text=True, check=False)
    try:
        if probe_result.returncode:
            raise ValueError()
        stream_start = float(probe_result.stdout.strip())
        if not math.isfinite(stream_start):
            raise ValueError()
    except ValueError:
        raise RuntimeError(_('Could not determine the preview video timing.'))
    seek = max(0.0, (start + offset) / 45_000 - stream_start)
    length = min(20.0, (end - start - offset) / 45_000)
    audio = [t for t in tracks if t.get('type') == 'audio' and isinstance(t.get('properties', {}).get('stream_id'), int)]
    subtitles = [t for t in tracks if t.get('type') == 'subtitles' and isinstance(t.get('properties', {}).get('stream_id'), int)]
    original = detect_original_language(audio)
    preferred = next((t for t in audio if original and track_language(t) == original and not special_audio(t)), None)
    turkish = [t for t in subtitles if track_language(t) == 'tur']
    default_subtitle = next((t for t in turkish if not t.get('properties', {}).get('forced_track')), None)
    if default_subtitle is None and turkish:
        default_subtitle = turkish[0]
    if audio and preferred is None:
        print(_('Original audio language is unknown; choose the audio track.'))
    while True:
        try:
            preferred = choose_preview_track(audio, 'audio', preferred)
        except PreviewBack:
            return 'back'
        try:
            subtitle = choose_preview_track(subtitles, 'subtitles', default_subtitle)
            break
        except PreviewBack:
            continue
    print(_('Opening a short preview directly from the source. Close the player to return.'))
    if vlc_app and vlc_app.is_dir():
        print(_('Opening the video in a separate VLC window.'))
        args = ['--play-and-exit', '--no-video-title-show',
                f'--start-time={seek:.3f}', f'--stop-time={seek + length:.3f}',
                '--no-sub-autodetect-file']
        args += [f"--audio-track-id={preferred['properties']['stream_id']}"] if preferred else ['--no-audio']
        args += [f"--sub-track-id={subtitle['properties']['stream_id']}"] if subtitle else ['--no-spu']
        args.append(str(stream))
        result = subprocess.run(['open', '-n', '-W', '-a', str(vlc_app), '--args', *args], check=False)
        if result.returncode:
            raise RuntimeError(_('The preview player failed (exit code {0}).', result.returncode))
        return
    if vlc:
        print(_('Opening the video in a separate VLC window.'))
        command = [vlc, '--play-and-exit', f'--start-time={seek:.3f}', f'--stop-time={seek + length:.3f}']
        command += [f"--audio-track-id={preferred['properties']['stream_id']}"] if preferred else ['--no-audio']
        command += [f"--sub-track-id={subtitle['properties']['stream_id']}"] if subtitle else ['--no-spu']
        result = subprocess.run([*command, str(stream)], check=False)
        if result.returncode:
            raise RuntimeError(_('The preview player failed (exit code {0}).', result.returncode))
        return
    if preferred:
        print(_('Preview audio: {0}', track_language(preferred) or 'und'))
    print(_('Opening the video in a separate ffplay window.'))
    command = [ffplay, '-autoexit', '-showmode', 'video', '-window_title', 'MkvCleaner preview',
               '-x', '960', '-y', '540', '-ss', f'{seek:.3f}', '-t', f'{length:.3f}']
    stream_id = preferred.get('properties', {}).get('stream_id') if preferred else None
    if isinstance(stream_id, int):
        command += ['-ast', f'i:{stream_id}']
    elif preferred is None:
        command += ['-an']
    if subtitle:
        command += ['-sst', f"i:{subtitle['properties']['stream_id']}"]
    else:
        command += ['-sn']
    command.append(str(stream))
    result = subprocess.run(command, check=False)
    if result.returncode:
        raise RuntimeError(_('The preview player failed (exit code {0}).', result.returncode))


def convert_playlist(index: Path) -> None:
    executable = shutil.which('mkvmerge')
    if not executable:
        raise RuntimeError(_('mkvmerge was not found in PATH.'))
    playlists = list_playlists(index)
    if not playlists:
        raise RuntimeError(_('No readable Blu-ray playlists found.'))
    selected = None
    while selected is None:
        print(_('\nAvailable titles (longest first; duration alone does not identify the film):'))
        for number, (path, duration) in enumerate(playlists, 1):
            label = _('possible film') if duration >= 40 * 60 * 1_000_000_000 else _('short content')
            print(f'{number:2}. {format_duration(duration)} | {label} | {path.name}')
        choice = input(_('Title number (Enter or b to go back): ')).strip()
        if not choice or choice.casefold() in {'b', 'back', 'geri'}:
            return
        if not choice.isdigit() or not 1 <= int(choice) <= len(playlists):
            print(_('Choose a listed title number.'))
            continue
        selected, duration = playlists[int(choice) - 1]
        source = identify(selected)
        props = source.get('container', {}).get('properties', {})
        tracks = source.get('tracks', [])
        if not props.get('playlist') or not any(track.get('type') == 'video' for track in tracks):
            raise RuntimeError(_('The selected playlist has no readable video.'))
        resolved = playlist_tracks(selected, tracks)
        preview_tracks = resolved if resolved is not None else tracks
        while True:
            print_playlist_details(selected, source, resolved)
            print(_('1 = preview, 2 = create MKV, 3 or b = choose another title, Enter = cancel'))
            action = input(_('Your choice: ')).strip()
            if not action:
                return
            if action == '1':
                preview_playlist(executable, selected, props.get('playlist_duration') or duration, preview_tracks)
            elif action == '2':
                if resolved is None:
                    raise RuntimeError(_('This playlist is too complex to verify its tracks safely; MKV creation was not started.'))
                try:
                    choices = run_questionnaire(lambda: choose_output_tracks(resolved, index.parent.parent))
                except BackAtFirstQuestion:
                    continue
                break
            elif action in {'3', 'b', 'back', 'geri'}:
                selected = None
                break
            else:
                print(_('Choose 1, 2 or 3.'))
    folder = index.parent.parent
    audio_ids, subtitle_ids, default_audio, original, filename, find_online, default_subtitle, confirmed = choices
    if not confirmed:
        print(_('Operation cancelled.'))
        return
    dolby_vision = playlist_has_dolby_vision(selected)
    if dolby_vision and not shutil.which('ffprobe'):
        raise RuntimeError(_('ffprobe is required to verify Dolby Vision.'))
    source_audio = [t for t in resolved if t['type'] == 'audio']
    reference = next((t for t in source_audio if original and track_language(t) == original and not special_audio(t)), None)
    if find_online and reference is None:
        raise ValueError(_('No original-language audio track is available for subtitle verification.'))
    target = folder / (folder.name + '.mkv')
    output = output_path(target, filename) if filename else target
    if os.path.lexists(output):
        raise FileExistsError(_('Output file already exists: {0}', output))
    size = props.get('playlist_size') or 0
    free = shutil.disk_usage(folder).free
    if size and free < size + 256 * 1024**2:
        raise RuntimeError(_('Insufficient disk space. Required: {0} | Available: {1}', format_size(size + 256 * 1024**2), format_size(free)))
    with temporary_bluray_work(folder) as work:
        source_dv = inspect_source_dolby_vision(executable, selected, work) if dolby_vision else None
        external = []
        if find_online:
            subtitle = prepare_turkish_subtitle(executable, selected, reference, original, work, folder.name)
            if subtitle is None:
                print(_('No verified Turkish SRT was prepared; MKV creation was not started.'))
                return
            external = [prepared_turkish_subtitle(subtitle)]
        selected_tracks = [t for t in resolved if t['type'] == 'video' or
                           (t['type'] == 'audio' and t['id'] in audio_ids) or
                           (t['type'] == 'subtitles' and t['id'] in subtitle_ids)]
        free = shutil.disk_usage(folder).free
        if size and free < size + 256 * 1024**2:
            raise RuntimeError(_('Insufficient disk space. Required: {0} | Available: {1}', format_size(size + 256 * 1024**2), format_size(free)))
        print(_('Selected playlist: {0} | duration: {1} | source size: {2}', selected.name,
                format_duration(props.get('playlist_duration')), format_size(size)))
        print(_('Selected audio IDs: {0} | subtitle IDs: {1}', ', '.join(map(str, audio_ids)), ', '.join(map(str, subtitle_ids)) or '-'))
        if external:
            print(_('Verified online Turkish SRT will be included.'))
        print(_('Output: {0}\nFree space: {1}', output, format_size(free)))
        partial = work / 'output.mkv'
        command = [executable, '--gui-mode', '-o', str(partial)]
        for kind, option, no_tracks in [('video', '--video-tracks', '--no-video'),
                                        ('audio', '--audio-tracks', '--no-audio'),
                                        ('subtitles', '--subtitle-tracks', '--no-subtitles')]:
            ids = [str(t['id']) for t in selected_tracks if t['type'] == kind]
            command.extend([option, ','.join(ids)] if ids else [no_tracks])
        for track in selected_tracks:
            if track['type'] == 'audio':
                command.extend(['--default-track-flag', f"{track['id']}:{int(track['id'] == default_audio)}"])
            elif track['type'] == 'subtitles':
                command.extend(['--default-track-flag', f"{track['id']}:{int(str(track['id']) == default_subtitle)}"])
        command.append(str(selected))
        if external:
            command.extend(['--language', '0:tur', '--track-name', '0:Turkish',
                            '--default-track-flag', f"0:{int(default_subtitle == 'ext1')}", str(external[0].path)])
        code = run_mkvmerge(command, time.monotonic())
        if code not in (0, 1) or not partial.is_file() or not partial.stat().st_size:
            raise RuntimeError(_('mkvmerge failed with exit code {0}.', code))
        try:
            result = identify(partial)
            actual = result.get('tracks', [])
            expected = [t for t in tracks if t.get('type') not in ('video', 'audio', 'subtitles') or t in selected_tracks]
            expected_types = [t.get('type') for t in expected] + (['subtitles'] if external else [])
            if result.get('container', {}).get('type') != 'Matroska' or expected_types != [t.get('type') for t in actual]:
                raise RuntimeError(_('Output verification failed: track types or count differ.'))
            for before, after in zip(expected, actual):
                if not codecs_match(before, after) or (before.get('type') in ('audio', 'subtitles') and track_language(before) != track_language(after)):
                    raise RuntimeError(_('Output verification failed: track codec or language differs.'))
                if before.get('type') == 'audio' and after.get('properties', {}).get('default_track') != (before['id'] == default_audio):
                    raise RuntimeError(_('Output verification failed: default audio differs.'))
                if before.get('type') == 'subtitles' and after.get('properties', {}).get('default_track') != (str(before['id']) == default_subtitle):
                    raise RuntimeError(_('Output verification failed: default subtitle differs.'))
            if external and (track_language(actual[-1]) != 'tur' or actual[-1].get('properties', {}).get('default_track') != (default_subtitle == 'ext1')):
                raise RuntimeError(_('Output verification failed: online subtitle differs.'))
            if [c.get('num_entries') for c in source.get('chapters', [])] != [c.get('num_entries') for c in result.get('chapters', [])]:
                raise RuntimeError(_('Output verification failed: chapter counts differ.'))
            if dolby_vision:
                output_dv = verify_dolby_vision(partial, source_dv)
                print_dolby_vision_report(source_dv, output_dv)
            publish_output(partial, output)
        except (OSError, RuntimeError, ValueError) as error:
            preserve_unverified_output(partial, output, error)
    if code == 1:
        print(_('mkvmerge reported warnings. Review its messages and check playback.'))
    print(_('MKV created: {0}', output))
    if yes_no(_('Compare three video and audio samples with the Blu-ray source?')):
        from bluray_sample_check import verify_samples
        selected_audio = [track for track in selected_tracks if track.get('type') == 'audio']
        preferred = next((track for track in selected_audio if track['id'] == default_audio), None)
        if preferred is None:
            print(_('Sample verification could not identify the selected audio track.'))
        else:
            try:
                print(_('Checking three samples; this may take several minutes.'))
                offsets = verify_samples(selected, output, preferred, selected_audio.index(preferred))
                print(_('Three video and audio samples matched; audio offsets: {0}',
                        ', '.join(f'{offset * 1000:.0f} ms' for offset in offsets)))
                print(_('Subtitle content and Dolby Vision enhancement data were not checked by this sample test.'))
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                print(_('Sample verification could not be completed: {0}', error))
    print(_('Use menu option 1 to inspect it or option 3 to choose tracks.'))



def convert_from_menu() -> None:
    value = input(_('Drag in the Blu-ray folder (Enter or b to go back): ')).strip()
    if not value or value.casefold() in {'b', 'back', 'geri'}:
        return
    index = bluray_index(entered_path(value))
    print(_('Reading Blu-ray playlists with mkvmerge. Encrypted sources are not supported.'))
    convert_playlist(index)
