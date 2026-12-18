import io
import os
import random
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from subtitle_cache import CACHE_FOLDER, cache_files, remove_cache_files
from subtitle_sync import (
    Cue,
    ReferenceEvidence,
    TranscriptSample,
    Window,
    align_timings,
    clean_movie_subtitle_cache,
    embedded_cache_paths,
    load_embedded_srt,
    read_srt,
    reference_audio_evidence,
    sample_windows,
    save_transcript_report,
    original_reference_ids,
    select_reference_tracks,
    verify_reference_audio,
)


from tests import EnglishUiTestCase


class SubtitleTimingTests(EnglishUiTestCase):
    def setUp(self):
        super().setUp()
        rng = random.Random(57)
        position = 10_000
        self.reference = []
        for _ in range(400):
            position += rng.randrange(200, 4500)
            end = position + rng.randrange(800, 4900)
            self.reference.append(Cue(position, end, "Each subtitle has enough words for the sample."))
            position = end
        self.windows = sample_windows(self.reference)
        self.assertEqual(len(self.windows), 10)

    def test_aligned_fixed_shift_and_pal_drift(self):
        for scale, delay, expected in (
            (1.0, 0, "Timing aligned"),
            (1.0, -2300, "Fixed delay correction"),
            (1.0, 1500, "Fixed delay correction"),
            (24 / 25, 3400, "Time scale correction"),
            (1001 / 960, -1200, "Time scale correction"),
        ):
            with self.subTest(scale=scale, delay=delay):
                candidate = [
                    Cue(round((cue.start - delay) / scale), round((cue.end - delay) / scale), "Türkçe")
                    for cue in self.reference
                ]
                result = align_timings(self.reference, candidate, self.windows)
                self.assertIsNotNone(result)
                self.assertEqual(result.verdict, expected)
                self.assertAlmostEqual(result.delay_ms, delay, delta=100)
                self.assertAlmostEqual(result.scale, scale)

    def test_different_cut_and_unrelated_timing_are_uncertain(self):
        cut = [
            Cue(cue.start + 18_000, cue.end + 18_000, "Türkçe") if index > 280 else cue
            for index, cue in enumerate(self.reference)
        ]
        scrambled = [
            Cue(cue.start + (index % 11) * 850, cue.end + (index % 11) * 850, "Türkçe")
            for index, cue in enumerate(self.reference)
        ]
        self.assertIsNone(align_timings(self.reference, cut, self.windows))
        self.assertIsNone(align_timings(self.reference, scrambled, self.windows))

    def test_subsecond_regional_shift_is_not_reported_as_verified(self):
        candidate = [Cue(cue.start + (900 if 130 <= index < 280 else 0),
                         cue.end + (900 if 130 <= index < 280 else 0), cue.text)
                     for index, cue in enumerate(self.reference)]
        self.assertIsNone(align_timings(self.reference, candidate, self.windows))


class SubtitleReferenceTests(EnglishUiTestCase):
    def test_expired_cleanup_preserves_recent_entries_and_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / CACHE_FOLDER
            cache.mkdir()
            old = cache / ("a" * 64 + ".srt")
            recent = cache / ("b" * 64 + ".srt")
            report = cache / ("spoilers-whisper-audio-1-" + "c" * 64 + ".txt")
            for path in (old, recent, report):
                path.touch()
            cutoff = recent.stat().st_mtime - 30
            for path in (old, report):
                os.utime(path, (cutoff - 60, cutoff - 60))
            self.assertEqual(remove_cache_files(root, cache_files(root, older_than=cutoff)), 1)
            self.assertFalse(old.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(report.exists())

    def test_remux_cleanup_removes_only_cache_entries_for_its_source(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / "movie.mkv"
            other = root / "other.mkv"
            movie.touch()
            other.touch()
            cache = root / CACHE_FOLDER
            cache.mkdir()
            ours = embedded_cache_paths(movie, 4, "movie-uid")
            theirs, _ = embedded_cache_paths(other, 4, "other-uid")
            for path in (*ours, theirs):
                path.touch()
            clean_movie_subtitle_cache(movie, [{"type": "subtitles", "id": 4}], "movie-uid")
            self.assertTrue(all(not path.exists() for path in ours))
            self.assertTrue(theirs.exists())
            clean_movie_subtitle_cache(other, [{"type": "subtitles", "id": 4}], "other-uid")
            self.assertFalse(cache.exists())

    def test_dialogue_has_to_match_in_text_and_time(self):
        reference = [
            Cue(1000, 3800, "Bring the weather report back to the control room"),
            Cue(4700, 8000, "I will tell the others that we are ready"),
            Cue(8500, 10_500, "The morning train leaves in twenty minutes"),
        ]
        window = Window(0, 15_000, 0)
        transcript = [
            Cue(1200, 3800, "Bring the weather report back to the control room"),
            Cue(4500, 8000, "I will tell the others we're ready."),
            Cue(8600, 10_700, "The morning train leaves in twenty minutes"),
        ]
        self.assertEqual(reference_audio_evidence(reference, transcript, window), ReferenceEvidence.MATCH)
        delayed = [Cue(cue.start + 3000, cue.end + 3000, cue.text) for cue in transcript]
        self.assertEqual(reference_audio_evidence(reference, delayed, window), ReferenceEvidence.TIMING_CONFLICT)
        wrong = [Cue(cue.start, cue.end, "No identical segment from the reference.") for cue in transcript]
        self.assertEqual(reference_audio_evidence(reference, wrong, window), ReferenceEvidence.INCONCLUSIVE)

    def test_retries_can_add_evidence_without_overriding_timing_conflicts(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        windows = [Window(i * 150_000, i * 150_000 + 30_000, min(i // 3, 2)) for i in range(10)]
        reference = [
            Cue(start, start + 2000, "This sample contains enough words to make a good point of comparison today.")
            for window in windows for start in (window.start, window.start + 31_000)
        ]
        transcribe = Mock(return_value=[])
        match, unknown, conflict = (
            ReferenceEvidence.MATCH, ReferenceEvidence.INCONCLUSIVE, ReferenceEvidence.TIMING_CONFLICT,
        )
        samples = []
        with patch("subtitle_sync.reference_audio_evidence", side_effect=[
            match, match, unknown, match, unknown, match, unknown, match, unknown, match, match, match,
        ]):
            self.assertTrue(verify_reference_audio(reference, windows, transcribe, samples))
        self.assertEqual(transcribe.call_count, 12)
        self.assertEqual([sample.retry for sample in samples], [False] * 10 + [True] * 2)
        transcribe.reset_mock()
        with patch("subtitle_sync.reference_audio_evidence", side_effect=[match] * 9 + [conflict]):
            self.assertFalse(verify_reference_audio(reference, windows, transcribe))
        self.assertEqual(transcribe.call_count, 10)

    def test_transcript_report_contains_both_sources_and_absolute_movie_times(self):
        with tempfile.TemporaryDirectory() as directory:
            movie = Path(directory) / "example.mkv"
            movie.write_bytes(b"synthetic movie")
            window = Window(3_612_000, 3_615_000, 1)
            reference = [
                Cue(3_611_000, 3_613_000, "English reference dialogue"),
                Cue(3_620_000, 3_622_000, "Outside the sample window"),
            ]
            samples = [
                TranscriptSample(
                    window, [Cue(3_612_200, 3_613_400, "Whisper recognized dialogue")],
                    ReferenceEvidence.INCONCLUSIVE, True,
                ),
            ]
            report = save_transcript_report(
                movie, 1, 3, "/opt/bin/whisper-cli", Path("model.bin"), reference, samples,
            )
            self.assertEqual(report.parent, movie.parent / ".mkvcleaner-subtitle-cache")
            self.assertTrue(report.name.startswith("spoilers-whisper-"))
            contents = report.read_text(encoding="utf-8")
            self.assertIn("SPOILERS:", contents)
            self.assertIn("Whisper executable: /opt/bin/whisper-cli", contents)
            self.assertIn("Sample 1 (retry) | 01:00:12.000 - 01:00:15.000", contents)
            self.assertIn("Evidence: inconclusive", contents)
            self.assertIn("[01:00:12.200 - 01:00:13.400] Whisper recognized dialogue", contents)
            self.assertIn("English reference dialogue", contents)
            self.assertNotIn("Outside the sample window", contents)

    def test_reference_cache_reuses_extraction_and_invalidates_on_source_or_track_change(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / "movie.mkv"
            movie.write_bytes(b"first file contents")
            cache = root / ".mkvcleaner-subtitle-cache"

            def extract(executable, source, track_id, output, language):
                output.write_text(f"1\n00:00:01,000 --> 00:00:02,000\nTrack {track_id}\n", encoding="utf-8")

            with patch("subtitle_sync.extract_embedded_srt", side_effect=extract) as mocked:
                for _ in range(2):
                    with tempfile.TemporaryDirectory(dir=root) as work:
                        self.assertEqual(
                            load_embedded_srt("mkvextract", movie, 3, Path(work), "English"),
                            [Cue(1000, 2000, "Track 3")],
                        )
                self.assertEqual(mocked.call_count, 1)
                self.assertEqual(len(list(cache.glob("*.srt"))), 1)
                with tempfile.TemporaryDirectory(dir=root) as work:
                    load_embedded_srt("mkvextract", movie, 5, Path(work), "Turkish")
                    movie.write_bytes(b"replacement file contents")
                    load_embedded_srt("mkvextract", movie, 3, Path(work), "English")
                self.assertEqual(mocked.call_count, 3)

    def test_segment_cache_promotes_legacy_entry_and_survives_a_remount(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            root = Path(directory)
            movie = root / "movie.mkv"
            movie.touch()
            cache = root / ".mkvcleaner-subtitle-cache"
            cache.mkdir()
            (cache / "original-mount.srt").write_text(
                "1\n00:00:01,000 --> 00:00:02,000\nTürkçe altyazı\n", encoding="utf-8",
            )
            args = ("mkvextract", movie, 5, root, "Turkish", "segment-uid")
            with (
                patch("subtitle_sync.track_cache_identity", return_value="original-mount") as legacy_identity,
                patch("subtitle_sync.extract_embedded_srt") as extract,
            ):
                expected = [Cue(1000, 2000, "Türkçe altyazı")]
                self.assertEqual(load_embedded_srt(*args), expected)
                legacy_identity.return_value = "different-mount"
                self.assertEqual(load_embedded_srt(*args), expected)
                extract.assert_not_called()
                movie.write_bytes(b"changed movie")
                extract.side_effect = RuntimeError("extraction required")
                with self.assertRaisesRegex(RuntimeError, "extraction required"):
                    load_embedded_srt(*args)

    def test_extraction_warning_is_cached_only_if_the_srt_is_readable(self):
        for return_code, text, error in (
            (1, "1\n00:00:01,000 --> 00:00:02,000\nEnglish subtitle\n", None),
            (1, "", ValueError),
            (1, None, FileNotFoundError),
            (2, "1\n00:00:01,000 --> 00:00:02,000\nEnglish subtitle\n", RuntimeError),
        ):
            with self.subTest(return_code=return_code, text=text), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                movie = root / "movie.mkv"
                movie.touch()
                if text is not None:
                    (root / "3.srt").write_text(text, encoding="utf-8")
                with patch("subtitle_sync.subprocess.Popen") as popen, redirect_stdout(io.StringIO()) as stdout:
                    process = popen.return_value.__enter__.return_value
                    process.stdout = ["#GUI#progress 100%\n"]
                    process.wait.return_value = return_code
                    if error is None:
                        for _ in range(2):
                            self.assertEqual(load_embedded_srt("mkvextract", movie, 3, root, "English"),
                                             [Cue(1000, 2000, "English subtitle")])
                        popen.assert_called_once()
                        self.assertIn("Using the cached English SRT.", stdout.getvalue())
                    else:
                        with self.assertRaises(error):
                            load_embedded_srt("mkvextract", movie, 3, root, "English")
                    if return_code == 1:
                        self.assertIn("Warning: MKVToolNix", stdout.getvalue())
                cached = list((root / ".mkvcleaner-subtitle-cache").glob("*.srt"))
                self.assertEqual(len(cached), 1 if error is None else 0)

    def test_srt_cp1254_and_utf8_bom(self):
        subtitle = "1\r\n00:01:02,300 --> 00:01:03,900\r\nTürkçe örnek: İğüşç\r\n"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "altyazı.srt")
            for encoding in ("utf-8-sig", "cp1254"):
                with self.subTest(encoding=encoding):
                    path.write_bytes(subtitle.encode(encoding))
                    self.assertEqual(
                        read_srt(path, encoding),
                        [Cue(62_300, 63_900, "Türkçe örnek: İğüşç")],
                    )

    def test_menu_srt_encoding_prompt_reads_cp1254_without_modifying_file(self):
        from subtitle_sync import main

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subtitle = root / "subtitle.srt"
            original = "1\n00:00:01,000 --> 00:00:02,000\nİğüşç\n".encode("cp1254")
            subtitle.write_bytes(original)
            with (patch("builtins.input", side_effect=["bad-encoding", "", "y"]),
                  patch("subtitle_sync.parse_srt", wraps=__import__("subtitle_sync").parse_srt) as parse,
                  patch("sys.stderr", new_callable=io.StringIO),
                  patch("sys.stdout", new_callable=io.StringIO) as stdout):
                self.assertEqual(main([str(root / "movie.mkv"), str(subtitle),
                                       "--model", str(root / "missing")], interactive_encoding=True), 1)
            parse.assert_called_once_with(original.decode("cp1254"))
            self.assertEqual(subtitle.read_bytes(), original)
            self.assertIn("Cannot decode subtitle", stdout.getvalue())

    def test_track_ids_and_audio_ordinal_are_distinct(self):
        tracks = [
            {"id": 17, "type": "audio", "codec": "AC-3", "properties": {"language": "rus"}},
            {"id": 25, "type": "audio", "codec": "TrueHD Atmos", "properties": {"language": "eng"}},
            {"id": 27, "type": "subtitles", "codec": "SubRip/SRT",
             "properties": {"language": "eng", "flag_hearing_impaired": True}},
            {"id": 29, "type": "subtitles", "codec": "SubRip/SRT",
             "properties": {"language": "eng", "track_name": "full"}},
        ]
        self.assertEqual(select_reference_tracks(tracks, None, None), (1, 25, 29))
        self.assertEqual(select_reference_tracks(tracks, None, 27), (1, 25, 27))
        self.assertEqual(select_reference_tracks(tracks[:2], None, None, allow_online_reference=True), (1, 25, None))
        with self.assertRaisesRegex(ValueError, "original-language dialogue track"):
            select_reference_tracks(tracks[:1], None, None, allow_online_reference=True)
        with self.assertRaisesRegex(ValueError, "original-language text SRT"):
            select_reference_tracks(tracks[:2], None, 27, allow_online_reference=True)

    def test_original_language_track_selection_uses_normalized_codes(self):
        tracks = [
            {"type": "audio", "id": 1, "codec": "AC-3", "properties": {"language": "ger"}},
            {"type": "audio", "id": 2, "codec": "TrueHD", "properties": {"language": "deu"}},
            {"type": "subtitles", "id": 3, "codec": "SubRip/SRT",
             "properties": {"language": "de", "track_name": "full"}},
            {"type": "subtitles", "id": 4, "codec": "SubRip/SRT",
             "properties": {"language": "deu", "flag_hearing_impaired": True}},
            {"type": "subtitles", "id": 5, "codec": "HDMV PGS",
             "properties": {"language": "deu", "flag_hearing_impaired": True}},
        ]
        self.assertEqual(select_reference_tracks(tracks, None, None, language="deu"), (1, 2, 3))
        self.assertEqual(original_reference_ids(tracks, "deu"), [3, 4])
        self.assertEqual(original_reference_ids(tracks, "deu", selected_id=99), [])

    def test_cjk_reference_has_usable_words_for_sample_selection(self):
        cues = [Cue(start, start + 2_000, "これは字幕の確認用テキストです")
                for start in range(0, 600_000, 20_000)]
        self.assertEqual(len(sample_windows(cues, "jpn")), 10)


if __name__ == "__main__":
    unittest.main()
