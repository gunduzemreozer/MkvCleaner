"""Compare short decoded video and selected audio samples after a Blu-ray remux."""
import collections
import fractions
import json
import math
import re
import shutil
import statistics
import subprocess
import tempfile
from pathlib import Path


def _run(args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=180, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr[-1000:] or 'Media analysis failed')
    return result.stdout


def _video_frames(ffmpeg, path):
    output = _run([ffmpeg, '-v', 'error', '-i', str(path), '-map', '0:v:0',
                   '-fps_mode', 'passthrough', '-f', 'framemd5', '-'])
    match = re.search(r'^#tb 0: (\d+/\d+)', output, re.MULTILINE)
    if not match:
        raise RuntimeError('Video timestamps unavailable')
    timebase = fractions.Fraction(match.group(1))
    frames = []
    for line in output.splitlines():
        if line and not line.startswith('#'):
            parts = line.split(',')
            frames.append((parts[-1].strip(), float(int(parts[2]) * timebase)))
    return frames


def _audio_packets(ffprobe, path):
    output = _run([ffprobe, '-v', 'error', '-select_streams', 'a:0', '-show_packets',
                   '-show_data_hash', 'sha256', '-show_entries', 'packet=pts_time,data_hash',
                   '-of', 'json', str(path)])
    return [(p['data_hash'], float(p['pts_time'])) for p in json.loads(output)['packets']
            if 'data_hash' in p and 'pts_time' in p]


def _matching_offset(source, output, minimum):
    source_counts = collections.Counter(item[0] for item in source)
    output_counts = collections.Counter(item[0] for item in output)
    by_hash = {h: t for h, t in source if source_counts[h] == 1}
    offsets = [t - by_hash[h] for h, t in output if output_counts[h] == 1 and h in by_hash]
    if len(offsets) < minimum:
        raise RuntimeError('Insufficient matching samples to verify this track')
    median = statistics.median(offsets)
    if sum(abs(offset - median) <= .04 for offset in offsets) < .95 * len(offsets):
        raise RuntimeError('Sample timestamps are inconsistent')
    return median


def compare_samples(ffmpeg, ffprobe, source, output):
    video = _matching_offset(_video_frames(ffmpeg, source), _video_frames(ffmpeg, output), 10)
    audio = _matching_offset(_audio_packets(ffprobe, source), _audio_packets(ffprobe, output), 50)
    return audio - video


def verify_samples(playlist, output, selected_audio, output_audio_index):
    ffmpeg, ffprobe = shutil.which('ffmpeg'), shutil.which('ffprobe')
    if not ffmpeg or not ffprobe:
        raise RuntimeError('ffmpeg and ffprobe are required')
    from bluray import playlist_items
    items = playlist_items(playlist)
    if len(items) != 1:
        raise RuntimeError('Sample checking currently supports one playlist segment')
    clip, first, last = items[0]
    duration = (last - first) / 45000
    if duration < 20:
        raise RuntimeError('Title is too short for three samples')
    source = playlist.parent.parent / 'STREAM' / (clip + '.m2ts')
    pid = selected_audio.get('properties', {}).get('stream_id')
    if not isinstance(pid, int):
        raise RuntimeError('Source audio stream ID unavailable')
    probe = json.loads(_run([ffprobe, '-v', 'error', '-show_entries', 'format=start_time:stream=index,id,codec_name,codec_type', '-of', 'json', str(source)]))
    stream_start = float(probe['format']['start_time'])
    if not math.isfinite(stream_start):
        raise RuntimeError('Source start time unavailable')
    source_codec = selected_audio.get('codec', '').lower()
    candidates = [s for s in probe['streams'] if s.get('codec_type') == 'audio' and int(s.get('id', '0'), 0) == pid]
    if 'truehd' in source_codec:
        candidates = [s for s in candidates if s.get('codec_name') == 'truehd']
    elif 'ac-3' in source_codec:
        candidates = [s for s in candidates if s.get('codec_name') == 'ac3']
    if len(candidates) != 1:
        raise RuntimeError('Source audio stream could not be identified uniquely')
    audio_index = candidates[0]['index']
    offsets = []
    with tempfile.TemporaryDirectory(prefix='mkvcleaner-samples-') as directory:
        for number, fraction in enumerate((.05, .5, .95), 1):
            position = min(duration - 7, duration * fraction)
            source_position = max(0, first / 45000 - stream_start + position)
            files = [Path(directory) / f'{number}-source.mkv', Path(directory) / f'{number}-output.mkv']
            for path, seek, file, audio in ((source, source_position, files[0], f'0:{audio_index}'),
                                            (output, position, files[1], f'0:a:{output_audio_index}')):
                _run([ffmpeg, '-nostdin', '-y', '-v', 'error', '-ss', str(seek), '-i', str(path),
                      '-t', '5', '-map', '0:v:0', '-map', audio, '-c', 'copy', str(file)])
            offsets.append(compare_samples(ffmpeg, ffprobe, *files))
            if abs(offsets[-1]) > .1:
                raise RuntimeError(f'Audio timing differs by {offsets[-1]:.3f} seconds in sample {number}')
    return offsets
