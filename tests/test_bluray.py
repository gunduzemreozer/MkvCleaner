import tempfile
import unittest
import struct
from pathlib import Path
from unittest.mock import patch

from bluray import (KeepWork, bluray_index, choose_output_tracks, choose_preview_track, codecs_match,
                    convert_playlist, list_playlists, playlist_duration, playlist_has_dolby_vision,
                    playlist_track_ids, playlist_tracks, prepare_turkish_subtitle, preserve_unverified_output,
                    preview_playlist, temporary_bluray_work, verify_dolby_vision)
from questions import run_questionnaire


class BluRayTests(unittest.TestCase):
    def test_more_specific_ac3_codec_is_accepted_but_other_codecs_rejected(self):
        source = {'type': 'audio', 'codec': 'AC-3'}
        self.assertTrue(codecs_match(source, {'codec': 'AC-3 Dolby Surround EX'}))
        self.assertFalse(codecs_match(source, {'codec': 'E-AC-3'}))

    def test_completed_file_survives_verification_failure_and_existing_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            output = folder / 'film.mkv'
            (folder / 'film.unverified-1.mkv').write_bytes(b'existing')
            with self.assertRaises(RuntimeError):
                with temporary_bluray_work(folder) as work:
                    partial = work / 'output.mkv'
                    partial.write_bytes(b'completed')
                    preserve_unverified_output(partial, output, ValueError('bad metadata'))
            self.assertEqual((folder / 'film.unverified-1.mkv').read_bytes(), b'existing')
            self.assertEqual((folder / 'film.unverified-2.mkv').read_bytes(), b'completed')
            self.assertFalse(output.exists())

    def test_failed_recovery_move_keeps_work_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            with self.assertRaises(KeepWork):
                with temporary_bluray_work(folder) as work:
                    partial = work / 'output.mkv'
                    partial.write_bytes(b'completed')
                    with patch('bluray.publish_output', side_effect=OSError('failure')):
                        preserve_unverified_output(partial, folder / 'film.mkv', ValueError('bad metadata'))
            self.assertEqual(partial.read_bytes(), b'completed')
    def test_dolby_vision_enhancement_entry_is_supported(self):
        main = bytes([3, 1, 0x10, 0x11, 1, 0x24])
        enhancement = bytes([9, 4, 0, 0x10, 0x15, 0, 0, 0, 0, 0, 5, 0x24, 0x61, 0x22, 0, 0])
        body = bytes(2) + bytes([1, 0, 0, 0, 0, 0, 0, 1]) + bytes(4) + main + enhancement
        item = b'00001M2TS' + bytes(23) + struct.pack('>H', len(body)) + body
        playlist = bytes(2) + struct.pack('>H', 1) + bytes(2) + struct.pack('>H', len(item)) + item
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '00001.mpls'
            path.write_bytes(b'MPLS0200' + struct.pack('>I', 20) + bytes(8) + struct.pack('>I', len(playlist)) + playlist)
            self.assertEqual(playlist_track_ids(path)['video'], {4113})
            self.assertTrue(playlist_has_dolby_vision(path))

    @patch('bluray.subprocess.run')
    @patch('bluray.shutil.which', return_value='/usr/bin/ffprobe')
    def test_dolby_vision_verification_rejects_missing_enhancement(self, _which, probe):
        from types import SimpleNamespace
        import json
        record = {'side_data_type': 'DOVI configuration record', 'dv_profile': 7, 'bl_present_flag': 1, 'el_present_flag': 1, 'rpu_present_flag': 1}
        probe.return_value = SimpleNamespace(returncode=0, stdout=json.dumps({'streams': [{'side_data_list': [record]}]}))
        verify_dolby_vision(Path('output.mkv'))
        expected = dict(record)
        record['dv_profile'] = 8
        probe.return_value.stdout = json.dumps({'streams': [{'side_data_list': [record]}]})
        with self.assertRaises(RuntimeError):
            verify_dolby_vision(Path('output.mkv'), expected)
        record['dv_profile'] = 7
        record['el_present_flag'] = 0
        probe.return_value.stdout = json.dumps({'streams': [{'side_data_list': [record]}]})
        with self.assertRaises(RuntimeError):
            verify_dolby_vision(Path('output.mkv'))

    def test_output_track_selection_can_return_to_previous_default(self):
        tracks = [{'id': 1, 'type': 'audio', 'codec': 'DTS-HD Master Audio',
                   'properties': {'language': 'eng', 'flag_original': True}},
                  {'id': 2, 'type': 'audio', 'codec': 'AC-3', 'properties': {'language': 'tur'}},
                  {'id': 3, 'type': 'subtitles', 'codec': 'HDMV PGS', 'properties': {'language': 'tur'}}]
        with tempfile.TemporaryDirectory() as directory, patch('builtins.input', side_effect=['n', '', '', '', '', 'b', '2', '', 'n']):
            choices = run_questionnaire(lambda: choose_output_tracks(tracks, Path(directory)))
        self.assertEqual(choices[2], 2)
        self.assertEqual(choices[6], '3')

    def test_final_confirmation_can_return_to_subtitle_choice(self):
        tracks = [{'id': 1, 'type': 'audio', 'codec': 'DTS-HD Master Audio',
                   'properties': {'language': 'eng', 'flag_original': True}},
                  {'id': 3, 'type': 'subtitles', 'codec': 'HDMV PGS', 'properties': {'language': 'tur'}}]
        with tempfile.TemporaryDirectory() as directory, patch('builtins.input', side_effect=['n', '', '', '', '', '', 'b', 'none', 'y']):
            choices = run_questionnaire(lambda: choose_output_tracks(tracks, Path(directory)))
        self.assertIsNone(choices[6])
        self.assertTrue(choices[7])

    @patch('bluray.playlist_has_dolby_vision', return_value=False)
    @patch('bluray.prepare_turkish_subtitle', return_value=None)
    @patch('bluray.yes_no', return_value=True)
    @patch('bluray.choose_output_tracks', return_value=([1], [], 1, 'eng', '', True, None, True))
    @patch('bluray.playlist_tracks')
    @patch('bluray.identify')
    @patch('bluray.list_playlists')
    @patch('bluray.shutil.which', return_value='/bin/mkvmerge')
    def test_failed_online_subtitle_does_not_start_video_mux(self, _which, listing, identify, resolve, _choose, _yes, prepare, _dv):
        tracks = [{'id': 0, 'type': 'video'}, {'id': 1, 'type': 'audio', 'properties': {'language': 'eng'}}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'film'
            root.mkdir()
            index = root / 'BDMV' / 'index.bdmv'
            listing.return_value = [(index.parent / 'PLAYLIST' / '00100.mpls', 10**12)]
            identify.return_value = {'container': {'properties': {'playlist': True}}, 'tracks': tracks}
            resolve.return_value = tracks
            with patch('builtins.input', side_effect=['1', '2']), patch('bluray.run_mkvmerge') as mux:
                convert_playlist(index)
            prepare.assert_called_once()
            mux.assert_not_called()
            self.assertFalse((root / 'film.mkv').exists())

    @patch('bluray.subtitle_main')
    @patch('bluray.run_mkvmerge')
    @patch('bluray.subprocess.run')
    @patch('bluray.shutil.which', return_value='/usr/bin/ffprobe')
    @patch('bluray.playlist_items', return_value=[('00001', 450000, 9000000)])
    def test_subtitle_preparation_uses_audio_only_and_no_fingerprint(self, _items, _which, probe, mux, subtitle_main):
        from types import SimpleNamespace
        import json
        probe.return_value = SimpleNamespace(returncode=0, stdout=json.dumps({'streams': [
            {'id': '0x1011', 'codec_type': 'video', 'start_time': '10.0'},
            {'id': '0x1100', 'codec_type': 'audio', 'start_time': '10.0'}]}))
        def write_audio(command, _time):
            Path(command[command.index('-o') + 1]).write_bytes(b'audio')
            return 0
        def write_subtitle(args):
            Path(args[args.index('--output') + 1]).write_text('subtitle')
            return 0
        mux.side_effect = write_audio
        subtitle_main.side_effect = write_subtitle
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            result = prepare_turkish_subtitle('mkvmerge', work / 'BDMV/PLAYLIST/00100.mpls',
                                              {'id': 1, 'properties': {'stream_id': 4352}}, 'eng', work, 'Film')
            self.assertTrue(result.is_file())
            self.assertIn('--no-video', mux.call_args.args[0])
            self.assertIn('--no-fingerprint', subtitle_main.call_args.args[0])
            self.assertIn('--require-verified-reference', subtitle_main.call_args.args[0])

    def test_playlist_stream_table_filters_only_authored_tracks(self):
        def entry(pid):
            return bytes([3, 1]) + struct.pack('>H', pid) + bytes([1, 0x90])
        streams = entry(4113) + entry(4352) + entry(4797)
        table_body = bytes(2) + bytes([1, 1, 1, 0, 0, 0, 0, 0]) + bytes(4) + streams
        table = struct.pack('>H', len(table_body)) + table_body
        item = b'00001M2TS' + bytes(23) + table
        playlist = bytes(2) + struct.pack('>H', 1) + bytes(2) + struct.pack('>H', len(item)) + item
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '00001.mpls'
            path.write_bytes(b'MPLS0200' + struct.pack('>I', 20) + bytes(8) + struct.pack('>I', len(playlist)) + playlist)
            self.assertEqual(playlist_track_ids(path), {'video': {4113}, 'audio': {4352}, 'subtitles': {4797}})
            tracks = [{'type': k, 'properties': {'stream_id': p}} for k, p in
                      [('video', 4113), ('audio', 4352), ('audio', 4353), ('subtitles', 4797)]]
            self.assertEqual(playlist_tracks(path, tracks), [tracks[0], tracks[1], tracks[3]])
            self.assertIsNone(playlist_tracks(path, tracks[:-1]))

    @patch('bluray.subprocess.run')
    @patch('bluray.playlist_items', return_value=[('00001', 450000, 9000000)])
    @patch('bluray.Path.is_dir', return_value=True)
    @patch('bluray.shutil.which', return_value='/usr/bin/ffprobe')
    def test_back_moves_from_subtitle_to_audio_and_audio_to_position(self, _which, _is_dir, _items, run):
        from types import SimpleNamespace
        run.side_effect = [SimpleNamespace(returncode=0, stdout='10.0'),
                           SimpleNamespace(returncode=0, stdout='10.0'),
                           SimpleNamespace(returncode=0)]
        tracks = [{'type': 'audio', 'properties': {'language': 'eng', 'stream_id': 4352}},
                  {'type': 'audio', 'properties': {'language': 'tur', 'stream_id': 4353}},
                  {'type': 'subtitles', 'properties': {'language': 'tur', 'stream_id': 4797}}]
        with tempfile.TemporaryDirectory() as directory:
            bdmv = Path(directory) / 'BDMV'
            (bdmv / 'STREAM').mkdir(parents=True)
            (bdmv / 'STREAM' / '00001.m2ts').touch()
            with patch('builtins.input', side_effect=['2', '1', 'b', 'b', '1', '2', '']):
                preview_playlist('mkvmerge', bdmv / 'PLAYLIST' / '00100.mpls', 190_000_000_000, tracks)
        command = run.call_args_list[-1].args[0]
        self.assertIn('--audio-track-id=4353', command)
        self.assertIn('--sub-track-id=4797', command)
        self.assertIn('--start-time=0.000', command)

    @patch('bluray.subprocess.run')
    @patch('bluray.playlist_items', return_value=[('00001', 450000, 9000000)])
    @patch('bluray.Path.is_dir', return_value=True)
    @patch('bluray.shutil.which', return_value='/usr/bin/ffprobe')
    def test_preview_opens_vlc_window(self, _which, _is_dir, _items, run):
        from types import SimpleNamespace
        run.side_effect = [SimpleNamespace(returncode=0, stdout='10.0'), SimpleNamespace(returncode=0)]
        with tempfile.TemporaryDirectory() as directory:
            bdmv = Path(directory) / 'BDMV'
            (bdmv / 'STREAM').mkdir(parents=True)
            (bdmv / 'STREAM' / '00001.m2ts').touch()
            tracks = [{'type': 'audio', 'properties': {'language': 'eng', 'stream_id': 4352, 'flag_original': True}},
                      {'type': 'subtitles', 'properties': {'language': 'tur', 'stream_id': 4797}}]
            with patch('builtins.input', side_effect=['2', '', '', '']):
                preview_playlist('mkvmerge', bdmv / 'PLAYLIST' / '00100.mpls', 190_000_000_000, tracks)
        command = run.call_args_list[1].args[0]
        self.assertEqual(command[:4], ['open', '-n', '-W', '-a'])
        self.assertIn('--start-time=95.000', command)
        self.assertIn('--audio-track-id=4352', command)
        self.assertIn('--sub-track-id=4797', command)

    @patch('bluray.subprocess.run')
    @patch('bluray.playlist_items', return_value=[('00001', 450000, 9000000)])
    @patch('bluray.Path.is_dir', return_value=False)
    @patch('bluray.shutil.which', side_effect=lambda name: None if name == 'vlc' else '/usr/bin/' + name)
    def test_preview_seeks_directly_and_picks_english(self, _which, _is_dir, _items, run):
        from types import SimpleNamespace
        run.side_effect = [SimpleNamespace(returncode=0, stdout='10.0'), SimpleNamespace(returncode=0)]
        tracks = [{'id': 1, 'type': 'audio', 'properties': {'language': 'rus', 'stream_id': 4353}},
                  {'id': 2, 'type': 'audio', 'properties': {'language': 'eng', 'stream_id': 4352, 'flag_original': True}}]
        with tempfile.TemporaryDirectory() as directory:
            bdmv = Path(directory) / 'BDMV'
            (bdmv / 'STREAM').mkdir(parents=True)
            (bdmv / 'STREAM' / '00001.m2ts').touch()
            with patch('builtins.input', side_effect=['2', '', '']):
                preview_playlist('mkvmerge', bdmv / 'PLAYLIST' / '00100.mpls', 190_000_000_000, tracks)
        command = run.call_args_list[1].args[0]
        self.assertEqual(command[command.index('-ss') + 1], '95.000')
        self.assertEqual(command[command.index('-ast') + 1], 'i:4352')
        self.assertEqual(command[command.index('-showmode') + 1], 'video')

    def test_subtitle_default_and_disable(self):
        subtitle = {'id': 7, 'type': 'subtitles', 'properties': {'language': 'tur', 'stream_id': 4797}}
        with patch('builtins.input', return_value=''):
            self.assertIs(choose_preview_track([subtitle], 'subtitles', subtitle), subtitle)
            self.assertIsNone(choose_preview_track([subtitle], 'subtitles', None))
        with patch('builtins.input', return_value='0'):
            self.assertIsNone(choose_preview_track([subtitle], 'subtitles', subtitle))

    def test_playlist_duration_and_truncation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '00001.mpls'
            header = b'MPLS0200' + struct.pack('>I', 20) + bytes(8)
            item = b'00001M2TS' + bytes(3) + struct.pack('>II', 45000, 135000)
            playlist = bytes(2) + struct.pack('>H', 1) + bytes(2) + struct.pack('>H', len(item)) + item
            path.write_bytes(header + struct.pack('>I', len(playlist)) + playlist)
            self.assertEqual(playlist_duration(path), 2_000_000_000)
            path.write_bytes(path.read_bytes()[:-1])
            with self.assertRaises(ValueError):
                playlist_duration(path)

    def test_accepts_disc_and_bdmv_folders_and_index(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / 'BDMV'
            folder.mkdir()
            index = folder / 'index.bdmv'
            index.touch()
            for path in (folder.parent, folder, index):
                self.assertEqual(bluray_index(path), index)
            with self.assertRaises(ValueError):
                bluray_index(folder.parent / 'missing')

    @patch('bluray.playlist_tracks', return_value=None)
    @patch('bluray.identify')
    @patch('bluray.list_playlists')
    @patch('bluray.shutil.which', return_value='/bin/mkvmerge')
    def test_can_inspect_and_return_without_creating_output(self, _which, listing, identify, _resolved):
        with tempfile.TemporaryDirectory() as directory:
            index = Path(directory) / 'BDMV' / 'index.bdmv'
            first = index.parent / 'PLAYLIST' / '00100.mpls'
            second = index.parent / 'PLAYLIST' / '00101.mpls'
            listing.return_value = [(first, 10**12), (second, 10**12)]
            identify.return_value = {'container': {'properties': {'playlist': True}},
                                     'tracks': [{'type': 'video', 'codec': 'HEVC'}]}
            with patch('builtins.input', side_effect=['1', '3', '2', '']):
                convert_playlist(index)
            self.assertEqual([call.args[0] for call in identify.call_args_list], [first, second])
            self.assertFalse(list(Path(directory).glob('*.mkv')))

    @patch('bluray.playlist_has_dolby_vision', return_value=False)
    @patch('bluray.yes_no', return_value=False)
    @patch('bluray.choose_output_tracks', return_value=([1], [], 1, 'eng', '', False, None, True))
    @patch('bluray.playlist_tracks', return_value=[{'id': 0, 'type': 'video'}, {'id': 1, 'type': 'audio'}])
    @patch('bluray.shutil.which', return_value='/bin/mkvmerge')
    @patch('bluray.identify')
    @patch('bluray.list_playlists')
    def test_existing_output_is_never_overwritten(self, listing, identify, _which, _resolved, _select, _confirm, _dv):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'film'
            root.mkdir()
            index = root / 'BDMV' / 'index.bdmv'
            listing.return_value = [(index.parent / 'PLAYLIST' / '00100.mpls', 10**12)]
            identify.return_value = {'container': {'properties': {'playlist': True}},
                                     'tracks': [{'id': 0, 'type': 'video'}, {'id': 1, 'type': 'audio'}]}
            output = root / 'film.mkv'
            output.write_bytes(b'existing')
            with patch('builtins.input', side_effect=['1', '2']):
                with self.assertRaises(FileExistsError):
                    convert_playlist(index)
            self.assertEqual(output.read_bytes(), b'existing')


if __name__ == '__main__':
    unittest.main()
