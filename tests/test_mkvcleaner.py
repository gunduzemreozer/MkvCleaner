import contextlib
import copy
import errno
import io
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import main
import movie_lookup
import remux
import ui
from config import DEFAULT_CONFIG, load_config
from languages import mkvmerge_language_codes, normalize_language, track_language
from mkv import entered_path, identify
from selection import (
    CODEC_PRIORITY,
    TrackSelection,
    audio_codec,
    audio_rank,
    detect_original_language,
    estimate_sizes,
    print_operation_preview,
    recommend_default_audio,
    recommend_default_subtitle,
    recommend_tracks,
    select_default_audio,
    select_default_subtitle,
    select_original_language,
    select_tracks,
    subtitle_kind,
)
from subtitle_cache import CACHE_FOLDER
from subtitles import ExternalSubtitle, select_external_subtitles, yes_no
from tests import EnglishUiTestCase
from questions import run_questionnaire


def track(track_id, kind="audio", language="deu", codec="AC-3", **properties):
    return {
        "id": track_id, "type": kind, "codec": codec,
        "properties": {"language": language, **properties},
    }


class QuietTestCase(EnglishUiTestCase):
    def setUp(self):
        super().setUp()
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.stdout))
        self.enterContext(contextlib.redirect_stderr(self.stderr))


class LanguagePolicyTests(QuietTestCase):
    def test_iso_aliases_and_bcp47(self):
        for expected, inputs in (
            ("eng", ("eng", "en", "en-US", "en-Latn-US", "en-US-u-ca-gregory")),
            ("tur", ("tur", "tr", "tr-TR")),
            ("deu", ("deu", "ger", "de", "DE-at")),
            ("fra", ("fra", "fre", "fr-CA")),
            ("zho", ("zho", "chi", "zh-Hant-TW")),
            ("heb", ("he", "iw-IL", "heb")),
        ):
            for value in inputs:
                with self.subTest(value=value):
                    self.assertEqual(normalize_language(value), expected)
        for value in (None, 12, "und", "mul", "zxx", "x-private", "xx", "foo", "Not a language"):
            with self.subTest(value=value):
                self.assertIsNone(normalize_language(value))

    def test_extended_language_codes_come_from_installed_mkvmerge(self):
        mkvmerge_language_codes.cache_clear()
        self.addCleanup(mkvmerge_language_codes.cache_clear)
        listing = "English language name | ISO 639-3 code | ISO 639-2 code | ISO 639-1 code\nYue Chinese | yue | |\n"
        with (
            patch("languages.shutil.which", return_value="mkvmerge"),
            patch("languages.subprocess.run", return_value=Mock(stdout=listing)) as run,
        ):
            self.assertEqual(normalize_language("yue"), "yue")
            self.assertEqual(normalize_language("zh-yue-Hant-HK"), "yue")
        run.assert_called_once()

    def test_ietf_language_has_precedence(self):
        self.assertEqual(track_language(track(0, language="eng", language_ietf="de-DE")), "deu")

    def test_policy_for_each_original_language(self):
        languages = ("eng", "tur", "deu", "fra", "kor", "jpn", "spa")
        for kind, section in (("audio", "audio"), ("subtitles", "subtitles")):
            for original in languages:
                with self.subTest(kind=kind, original=original):
                    tracks = [track(i, kind, language) for i, language in enumerate(languages)]
                    tracks.extend([track(10, kind, original), track(11, kind, "tr-TR")])
                    selected = recommend_tracks(tracks, original, DEFAULT_CONFIG[section])
                    expected = [t["id"] for t in tracks if track_language(t) in {"tur", original}]
                    self.assertEqual(selected, expected)
                    self.assertEqual(0 in selected, original == "eng")

    def test_legacy_config_cannot_keep_english_automatically(self):
        for section in ("audio", "subtitles"):
            config = {**DEFAULT_CONFIG[section], "preferred_languages": ["eng", "tur"]}
            tracks = [track(1, language="en-US"), track(2, language="tr"), track(3, language="kor")]
            self.assertEqual(recommend_tracks(tracks, "kor", config), [2, 3])
            self.assertEqual(recommend_tracks(tracks, None, config), [2])
            self.assertEqual(recommend_tracks(tracks, "en-GB", config), [1, 2])

    def test_exact_original_flag_only_with_unambiguous_language(self):
        german = track(1, language="ger", flag_original=True)
        english = track(2, language="en", default_track=True)
        other_german = track(3, language="de-DE", flag_original=True)
        self.assertEqual(detect_original_language([german, english, other_german]), "deu")
        self.assertIsNone(detect_original_language([english]))
        self.assertIsNone(detect_original_language([german, track(4, language="tr", flag_original=True)]))
        self.assertIsNone(detect_original_language([german, track(5, language="und", flag_original=True)]))
        self.assertIsNone(detect_original_language([{"type": "audio", "id": 6}]))

    def test_original_language_prompt_can_override_or_leave_unknown(self):
        german = track(1, flag_original=True)
        with patch("builtins.input", side_effect=["not a code", "ko-KR"]):
            self.assertEqual(select_original_language([german]), "kor")
        with patch("builtins.input", return_value=""):
            self.assertEqual(select_original_language([german]), "deu")
            self.assertIsNone(select_original_language([track(2, default_track=True)]))

    def test_online_language_suggests_only_unambiguous_playable_match(self):
        tracks = [
            track(1, language="rus", default_track=True),
            track(11, language="eng"),
            track(12, language="fra", flag_commentary=True),
        ]
        with patch("builtins.input", return_value="") as prompt:
            self.assertEqual(select_original_language(tracks, ("eng", "fra")), "eng")
            prompt.assert_called_once_with("Original language [eng]: ")
        with patch("builtins.input", return_value=""):
            self.assertIsNone(select_original_language(tracks, ("eng", "rus")))
            self.assertIsNone(select_original_language(tracks, ("tur",)))
            conflict = [track(1, language="rus", flag_original=True), track(11, language="eng")]
            self.assertIsNone(select_original_language(conflict, ("eng",)))
        with patch("builtins.input", return_value="rus"):
            self.assertEqual(select_original_language(tracks, ("eng",)), "rus")


class SelectionTests(QuietTestCase):
    def test_codec_priority_and_tiebreakers(self):
        codecs = (
            ("TrueHD", "Atmos"), ("DTS-HD MA", "DTS:X"), ("TrueHD", ""), ("DTS-HD Master Audio", ""),
            ("PCM", ""), ("Dolby Digital Plus", "Atmos"), ("E-AC-3", ""), ("DTS-HD High Resolution", ""),
            ("DTS", ""), ("AC-3", ""), ("AAC", ""),
        )
        tracks = [
            track(index, codec=codec, track_name=name, audio_channels=6, tag_bps="1500000")
            for index, (codec, name) in enumerate(codecs)
        ]
        self.assertEqual([audio_codec(t) for t in tracks], list(CODEC_PRIORITY))
        self.assertEqual(sorted(reversed(tracks), key=audio_rank, reverse=True), tracks)
        self.assertEqual(audio_rank(track(0, codec="FLAC")), audio_rank(track(1, codec="PCM")))
        self.assertGreater(audio_rank(track(2, audio_channels=8)), audio_rank(track(3, audio_channels=6, tag_bps=10000)))
        self.assertGreater(audio_rank(track(4, tag_bps=20)), audio_rank(track(5, tag_bps=10)))
        self.assertEqual(audio_rank({"properties": {"audio_channels": "?", "tag_bps": None}}), (0, 0, 0))

    def test_default_audio_excludes_auxiliary_tracks_and_other_languages(self):
        tracks = [
            track(1, codec="Dolby TrueHD Atmos", language="tur"),
            track(2, codec="TrueHD", flag_commentary=True),
            track(3, codec="DTS-HD MA", track_name="German Audio Description"),
            track(4, codec="TrueHD", flag_visual_impaired=True),
            track(5, codec="AC-3"),
            track(6, codec="FLAC", enabled_track=False),
        ]
        self.assertEqual(recommend_default_audio(tracks, "deu", True), 5)
        self.assertIsNone(recommend_default_audio([track(7, codec="Unknown")], "deu", True))
        self.assertIsNone(recommend_default_audio(tracks, None, True))
        with patch("builtins.input", return_value="1"):
            self.assertEqual(select_default_audio(tracks, list(range(1, 7)), "deu", DEFAULT_CONFIG["audio"]), 1)
        with patch("builtins.input", side_effect=["", "7"]):
            self.assertEqual(select_default_audio([track(7, codec="Unknown")], [7], "deu", DEFAULT_CONFIG["audio"]), 7)

    def test_preferred_single_setting_does_not_remove_original_alternatives(self):
        config = {**DEFAULT_CONFIG["audio"], "keep_all_preferred_tracks": False}
        tracks = [
            track(1, codec="TrueHD"), track(2, codec="AC-3"),
            track(3, language="tur", codec="FLAC"), track(4, language="tur", codec="AAC"),
        ]
        self.assertEqual(recommend_tracks(tracks, "deu", config), [1, 2, 3])

    def test_validated_manual_selection_and_enter(self):
        tracks = [track(2), track(7, language="eng")]
        with patch("builtins.input", side_effect=["none", "1", "2, 7, 2"]):
            self.assertEqual(select_tracks(tracks, "audio", suggested_ids=[2]), [2, 7])
        self.assertIn("Invalid track IDs: [1]", self.stdout.getvalue())
        for text, expected in (("", [2]), ("all", [2, 7]), ("none", [])):
            with patch("builtins.input", return_value=text):
                self.assertEqual(select_tracks(tracks, "subtitle", True, [2]), expected)
        with patch("builtins.input", side_effect=["", "7"]):
            self.assertEqual(select_tracks(tracks, "audio", suggested_ids=[]), [7])
        with self.assertRaisesRegex(ValueError, "At least one audio"):
            select_tracks([], "audio")

    def test_subtitle_kind_and_default(self):
        retained = [
            track(2, "subtitles", "tur", "SRT", forced_track=True),
            track(3, "subtitles", "tur", "SRT", forced_track=False, track_name="Turkish (Forced)"),
            track(4, "subtitles", "tr", "SRT", flag_hearing_impaired=True),
            track(5, "subtitles", "tr", "SRT", track_name="Turkish Full"),
            track(6, "subtitles", "eng", "SRT"),
        ]
        self.assertEqual([subtitle_kind(t) for t in retained], ["Forced", "Forced (name)", "SDH", "Normal/full", "Normal/full"])
        ext = ExternalSubtitle(Path("test.tr.srt"), retained[4], "tur", "Turkish", False, 0, 100)
        self.assertEqual(recommend_default_subtitle(retained, [ext], "tur"), "5")
        self.assertEqual(recommend_default_subtitle(retained[:3], [ext], "tur"), "ext1")
        self.assertIsNone(recommend_default_subtitle(retained[:3], [], "tur"))
        self.assertIsNone(recommend_default_subtitle(retained[-1:], [], "tur"))
        self.assertIsNone(recommend_default_subtitle([{"id": 7}], [], None))
        for text, expected in (("", "5"), ("6", "6"), ("ext1", "ext1"), ("none", None)):
            with patch("builtins.input", return_value=text):
                self.assertEqual(select_default_subtitle(retained, [2, 3, 4, 5, 6], [ext], "tur"), expected)

    def test_size_estimates_include_external_and_unknown_metadata(self):
        removed = [track(2, tag_number_of_bytes="200"), track(3, tag_number_of_bytes="N/A"), {"id": 4}]
        self.assertEqual(estimate_sizes(1000, removed, 50), (850, 150, 2))
        self.assertEqual(estimate_sizes(1000, [], 50), (1050, -50, 0))
        print_operation_preview([track(1), *removed[:2]], TrackSelection([1], [], [], 1, None), 1000, Path("result.mkv"))
        self.assertIn("known metadata only", self.stdout.getvalue())
        self.assertIn("their savings are unknown", self.stdout.getvalue())


class ExternalSubtitleTests(QuietTestCase):
    def test_appledouble_metadata_sidecar_is_not_listed_as_subtitle(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            movie = folder / "1917.mkv"
            real_subtitle = folder / "1917.en.srt"
            metadata_sidecar = folder / "._1917.en.srt"
            movie.touch()
            real_subtitle.touch()
            metadata_sidecar.touch()

            with patch("subtitles.identify", return_value={"tracks": [track(0, "subtitles", codec="SubRip/SRT")]}):
                with patch("builtins.input", side_effect=["y", "1", "", "", "n", "", "n"]):
                    selected = select_external_subtitles(movie, DEFAULT_CONFIG["subtitles"])

            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0].path, real_subtitle)
            self.assertNotIn(metadata_sidecar.name, self.stdout.getvalue())

    def test_external_subtitles_can_be_skipped_without_discovery(self):
        config = DEFAULT_CONFIG["subtitles"]
        with patch("builtins.input", return_value="") as prompt:
            self.assertEqual(select_external_subtitles(Path("missing/movie.mkv"), config), [])
            prompt.assert_called_once_with("Add external subtitle? [y/N]: ")
        with patch("builtins.input", side_effect=AssertionError("Should not prompt")):
            self.assertEqual(select_external_subtitles(
                Path("missing/movie.mkv"), {**config, "ask_to_add_external_subtitles": False},
            ), [])

    def test_multiple_subtitles_and_checked_legacy_encoding(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            movie = folder / "Film İğüş Ж [1].mkv"
            turkish = folder / "Film İğüş Ж [1].tr.srt"
            pgs = folder / "Внешний файл.eng.sup"
            native = "1\n00:00:00,000 --> 00:00:01,000\nİğüşöç\n"
            untouched = native.encode("cp1254")
            turkish.write_bytes(untouched)
            pgs.write_bytes(b"PGS test data")
            records = [
                {"tracks": [track(7, "subtitles", codec="SubRip/SRT")]},
                {"tracks": [track(7, "subtitles", codec="HDMV PGS")]},
            ]
            responses = [
                "y", "99", "1", "not-an-encoding", "cp1254", "y", "", "", "", "x", "150",
                "y", f'"{pgs}"', "", "Signs", "y", "-50", "",
            ]
            with patch("subtitles.identify", side_effect=records) as probe:
                with patch("builtins.input", side_effect=responses):
                    selected = select_external_subtitles(movie, DEFAULT_CONFIG["subtitles"])
            self.assertEqual([entry.language for entry in selected], ["tur", "eng"])
            self.assertEqual([entry.name for entry in selected], ["Turkish", "Signs"])
            self.assertEqual([entry.delay for entry in selected], [150, -50])
            self.assertEqual([entry.forced for entry in selected], [False, True])
            self.assertEqual(selected[0].utf8, native.encode("utf-8"))
            self.assertIsNone(selected[1].utf8)
            self.assertEqual(turkish.read_bytes(), untouched)
            self.assertEqual(probe.call_count, 2)
            self.assertIn("İğüşöç", self.stdout.getvalue())

    def test_unicode_quoted_and_drag_drop_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "Bir film Ж [&].srt")
            path.touch()
            self.assertEqual(entered_path(f'"{path}"'), path)
            self.assertEqual(entered_path(path.name, Path(directory)), path)
            if os.name != "nt":
                self.assertEqual(entered_path(shlex.quote(str(path))), path)
                escaped = str(path).replace(" ", "\\ ").replace("[", "\\[").replace("]", "\\]").replace("&", "\\&")
                self.assertEqual(entered_path(escaped), path)


class ConfigAndCliTests(QuietTestCase):
    def test_questionnaire_back_reasks_the_previous_question(self):
        def workflow():
            first = input("First question [default]: ") or "default"
            second = input("Second question [default]: ") or "default"
            return first, second

        with patch("builtins.input", side_effect=["first", "b", "revised", "second revised"]):
            self.assertEqual(
                run_questionnaire(workflow),
                ("revised", "second revised"),
            )

    def test_missing_and_partial_config(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory, "config.json")
            self.assertEqual(load_config(config), DEFAULT_CONFIG)
            self.assertEqual(load_config(), DEFAULT_CONFIG)
            config.write_text(json.dumps({"audio": {"preferred_languages": ["tr", "tur", "ger"]}}), encoding="utf-8")
            self.assertEqual(load_config(config)["audio"]["preferred_languages"], ["tur", "deu"])
            self.assertEqual(load_config(config)["subtitles"], DEFAULT_CONFIG["subtitles"])

    def test_config_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "config.json")
            for contents, error in (
                ("[", "Cannot read config"),
                ("[]", "must contain a JSON object"),
                ('{"unexpected": {}}', "Unknown config sections"),
                ('{"audio": false}', "audio must be an object"),
                ('{"audio": {"prefer_best_quality": 1}}', "must be true or false"),
                ('{"audio": {"preferred_languages": "tur"}}', "must be an array"),
                ('{"audio": {"preferred_languages": ["foo"]}}', "invalid language code"),
                ('{"subtitles": {"default_language": "bad input"}}', "invalid language code"),
            ):
                with self.subTest(contents=contents):
                    path.write_text(contents, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, error):
                        load_config(path)

    def test_analyze_only_uses_no_interactive_track_questions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "Türkçe Кириллица.mkv")
            path.touch()
            data = {"tracks": [{"type": "audio", "id": 5, "codec": "AC-3"}]}
            with patch("sys.argv", ["main.py", "--analyze-only", str(path)]):
                with patch("main.identify", return_value=data) as probe:
                    with patch("builtins.input", side_effect=AssertionError("Unexpected input")):
                        self.assertEqual(main.main(), 0)
            probe.assert_called_once_with(path)
            self.assertIn("MKVCLEANER v0.4", self.stdout.getvalue())

    def test_menu_shows_guide_and_dispatches_analysis_and_subtitle_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            movie = Path(directory, "Türkçe фильм.mkv")
            subtitle = movie.with_suffix(".tr.srt")
            movie.touch()
            subtitle.touch()
            inputs = ["6", "1", f'"{movie}"', "2", str(movie), "5", str(movie), f'"{subtitle}"', "0"]
            with (
                patch("sys.argv", ["main.py"]),
                patch("builtins.input", side_effect=inputs),
                patch("main.identify", return_value={}) as probe,
                patch("main.subtitle_main", side_effect=[2, 0]) as sync,
            ):
                self.assertEqual(main.main(), 0)
            probe.assert_called_once_with(movie)
            self.assertEqual([call.args[0] for call in sync.call_args_list], [
                ["--find-turkish", str(movie)], ["--semantic", str(movie), str(subtitle)],
            ])
            self.assertIn("Command guide", self.stdout.getvalue())
            self.assertIn("subtitle_search.py", self.stdout.getvalue())

    def test_menu_persists_turkish_interface_without_changing_subtitle_policy(self):
        self.assertEqual(ui.get_language(), "en")
        with patch("builtins.input", side_effect=["7", "2", "0"]):
            self.assertEqual(main.main([]), 0)
        self.assertIn("Language / Dil (English)", self.stdout.getvalue())
        self.assertIn("Arayüz dili kaydedildi.", self.stdout.getvalue())
        self.assertIn("Language / Dil (Türkçe)", self.stdout.getvalue())
        ui.read_language.cache_clear()
        self.assertEqual(ui.get_language(), "tr")
        self.assertEqual(load_config()["subtitles"]["preferred_languages"], ["tur"])
        with patch("builtins.input", return_value="e"):
            self.assertTrue(yes_no("?"))
        with patch("main.identify", side_effect=RuntimeError(ui._("MKV analysis failed."))):
            self.assertEqual(main.main(["--analyze-only", "movie.mkv"]), 1)
        self.assertIn("Hata: MKV analizi başarısız oldu.", self.stderr.getvalue())

    def test_confirmation_uses_the_same_keys_in_both_interface_languages(self):
        for language, prompt in (("en", "Start remux?"), ("tr", "Remux başlatılsın mı?")):
            with self.subTest(language=language):
                ui.set_language(language)
                for response, expected in (("y", True), ("e", True), ("n", False), ("h", False), ("", False)):
                    with patch("builtins.input", return_value=response) as entered:
                        self.assertIs(yes_no(ui._("Start remux?")), expected)
                    entered.assert_called_once_with(f"{prompt} [y/N]: ")

    def test_cache_menu_removes_only_generated_files_after_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / CACHE_FOLDER
            cache.mkdir()
            cached = cache / ("a" * 64 + ".srt")
            report = cache / ("spoilers-whisper-audio-1-" + "b" * 64 + ".txt")
            unrelated = cache / "notes.txt"
            sidecar = root / "Movie.tr.srt"
            for path in (cached, report, unrelated, sidecar):
                path.touch()
            with patch("builtins.input", side_effect=["8", str(root), "n", "n", "8", str(cache), "y", "0"]):
                self.assertEqual(main.main([]), 0)
            self.assertFalse(cached.exists())
            self.assertFalse(report.exists())
            self.assertTrue(unrelated.exists())
            self.assertTrue(sidecar.exists())
            self.assertIn("Removed 2 cached subtitle or transcript file(s).", self.stdout.getvalue())

    def test_recursive_cache_cleanup_lists_and_cleans_nested_folders(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("one", "nested/two"):
                cache = root / name / CACHE_FOLDER
                cache.mkdir(parents=True)
                (cache / ("a" * 64 + ".srt")).write_bytes(b"example")
            sidecar = root / "one" / "film.tr.srt"
            sidecar.touch()
            with patch("builtins.input", side_effect=["8", str(root), "y", "n", "8", str(root), "y", "y", "0"]):
                self.assertEqual(main.main([]), 0)
            self.assertFalse((root / "one" / CACHE_FOLDER).exists())
            self.assertFalse((root / "nested/two" / CACHE_FOLDER).exists())
            self.assertTrue(sidecar.exists())
            self.assertIn("Total: 2 file(s) in 2 cache folder(s)", self.stdout.getvalue())

    def test_cache_scan_reports_inaccessible_folder_and_continues(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "film" / CACHE_FOLDER
            cache.mkdir(parents=True)
            (cache / ("a" * 64 + ".srt")).touch()

            def walk(_folder, *, followlinks, onerror):
                onerror(PermissionError(1, "Operation not permitted", str(root / ".Spotlight-V100")))
                yield str(root / "film"), [], []

            with (
                patch("main.os.walk", side_effect=walk),
                patch("builtins.input", side_effect=["8", str(root), "y", "n", "0"]),
            ):
                self.assertEqual(main.main([]), 0)
            self.assertIn("Could not scan folder:", self.stdout.getvalue())
            self.assertIn("Total: 1 file(s) in 1 cache folder(s)", self.stdout.getvalue())

    def test_menu_remux_reuses_preview_and_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            movie = Path(directory, "Bir film.mkv")
            movie.touch()
            data = {"tracks": [track(1, flag_original=True)]}
            with (
                patch("builtins.input", side_effect=["3", str(movie), "n", "", "", "", "", "", "n", "0"]) as prompt,
                patch("main.identify", return_value=data),
                patch("main.select_movie") as lookup,
                patch("remux.shutil.which", return_value="mkvmerge"),
            ):
                self.assertEqual(main.main([]), 0)
            lookup.assert_not_called()
            self.assertIn("Start remux? [y/N] [b=previous]: ", [call.args[0] for call in prompt.call_args_list])
            self.assertFalse(movie.with_suffix(".cleaned.mkv").exists())

    def test_main_menu_back_resumes_a_remux_canceled_with_enter(self):
        with tempfile.TemporaryDirectory() as directory:
            movie = Path(directory, "Bir film.mkv")
            movie.touch()
            data = {"tracks": [track(1, flag_original=True)]}
            output = movie.with_suffix(".cleaned.mkv")
            answers = ["3", str(movie), "n", "", "", "", "", "", "b", "y", "0"]

            def fake_remux(*_args):
                return output if yes_no("Start remux?") else None

            with (
                patch("sys.argv", ["main.py"]),
                patch("builtins.input", side_effect=answers) as prompt,
                patch("main.identify", return_value=data),
                patch("main.remux", side_effect=fake_remux) as run_remux,
                patch("main.clean_movie_subtitle_cache"),
            ):
                self.assertEqual(main.main(), 0)
            self.assertEqual(run_remux.call_count, 2)
            menu_prompts = [call.args[0] for call in prompt.call_args_list if "Choose an option" in call.args[0]]
            self.assertEqual(menu_prompts[-1], "Choose an option [0-9]: ")

    def test_combined_menu_passes_the_prepared_turkish_subtitle_to_remux(self):
        with tempfile.TemporaryDirectory() as directory:
            movie = Path(directory, "Bir film.mkv")
            movie.touch()
            subtitle = movie.with_suffix(".tr.srt")
            payload = "1\n00:00:00,000 --> 00:00:01,000\nTürkçe\n".encode()
            data = {"tracks": [track(1, language="eng", flag_original=True)]}
            subtitle_track = track(0, "subtitles", "und", "SRT")

            def find_subtitle(arguments):
                self.assertEqual(arguments, ["--semantic", "--interactive-candidates", "--find-turkish", "--output", str(subtitle), str(movie)])
                subtitle.write_bytes(payload)
                return 0

            inputs = ["4", f'"{movie}"', "n", "", "", "", "", "", "0"]
            with (
                patch("builtins.input", side_effect=inputs) as prompt,
                patch("main.subtitle_main", side_effect=find_subtitle) as sync,
                patch("main.identify", return_value=data),
                patch("subtitles.identify", return_value={"tracks": [subtitle_track]}),
                patch("main.remux") as run_remux,
            ):
                self.assertEqual(main.main([]), 0)
            sync.assert_called_once()
            expected = ExternalSubtitle(subtitle, subtitle_track, "tur", "Turkish", False, 0, len(payload), payload)
            run_remux.assert_called_once_with(
                movie, data, TrackSelection([1], [], [expected], 1, "ext1"), remux.output_path(movie),
            )
            self.assertNotIn("Add external subtitle? [y/N]: ", [call.args[0] for call in prompt.call_args_list])

    def test_combined_menu_skips_remux_after_uncertain_timing(self):
        with (
            patch("builtins.input", side_effect=["4", "Movie.mkv", "n", "0"]),
            patch("main.subtitle_main", return_value=2) as sync,
            patch("main.remux") as run_remux,
        ):
            self.assertEqual(main.main([]), 0)
        sync.assert_called_once()
        run_remux.assert_not_called()
        self.assertIn("Remux was skipped", self.stdout.getvalue())

    def test_combined_menu_asks_before_reusing_an_existing_subtitle(self):
        with tempfile.TemporaryDirectory() as directory:
            movie = Path(directory, "Movie.mkv")
            movie.with_suffix(".tr.srt").write_bytes(b"previous subtitle")
            with (
                patch("builtins.input", side_effect=["4", str(movie), "n", "n", "0"]),
                patch("main.subtitle_main") as sync,
                patch("main.remux") as run_remux,
            ):
                self.assertEqual(main.main([]), 0)
            sync.assert_not_called()
            run_remux.assert_not_called()
            self.assertIn("Combined operation cancelled.", self.stdout.getvalue())

    def test_combined_search_preserves_existing_subtitles_and_uses_new_one(self):
        with tempfile.TemporaryDirectory() as directory:
            movie = Path(directory, "Movie.mkv")
            existing = movie.with_suffix(".tr.srt")
            existing.write_text("old", encoding="utf-8")
            movie.with_suffix(".tr.1.srt").write_text("older", encoding="utf-8")
            target = movie.with_suffix(".tr.2.srt")
            with (patch("builtins.input", return_value="2"),
                  patch("main.subtitle_main", return_value=0) as sync,
                  patch("main.prepared_turkish_subtitle", return_value="prepared") as prepare,
                  patch("main.main", return_value=0) as remux_main):
                self.assertEqual(main.remux_from_menu(movie, find_turkish=True), 0)
            self.assertEqual(existing.read_text(), "old")
            self.assertEqual(movie.with_suffix(".tr.1.srt").read_text(), "older")
            self.assertIn(str(target), sync.call_args.args[0])
            prepare.assert_called_once_with(target)
            self.assertEqual(remux_main.call_args.kwargs["external_subtitle"], "prepared")

    def test_cli_preview_and_explicit_remux(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "Neşeli фильм.mkv")
            path.touch()
            data = {"tracks": [
                track(1, flag_original=True), track(2, language="tur"), track(3, language="eng"),
                track(4, "subtitles", "eng", "SRT"), track(5, "subtitles", "tur", "SRT"),
            ]}
            for flags in ([], ["--remux"]):
                with self.subTest(flags=flags):
                    with patch("sys.argv", ["main.py", *flags, str(path)]):
                        with patch("main.identify", return_value=data), patch("main.remux") as mux:
                            with patch("builtins.input", side_effect=["", "", "", "", "", ""]):
                                self.assertEqual(main.main(), 0)
                    if flags:
                        mux.assert_called_once_with(
                            path, data, TrackSelection([1, 2], [5], [], 1, "5"), remux.output_path(path),
                        )
                    else:
                        mux.assert_not_called()
            self.assertIn("Output file path", self.stdout.getvalue())

    def test_cli_rejects_incompatible_flags(self):
        with patch("sys.argv", ["main.py", "--analyze-only", "--remux", "movie.mkv"]):
            with self.assertRaises(SystemExit) as exit_result:
                main.main()
        self.assertEqual(exit_result.exception.code, 2)

    def test_cli_uses_online_filename_in_preview_and_remux(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "3_Аватар Пламя и пепел.2025.mkv")
            path.touch()
            data = {"tracks": [
                track(1, language="rus", default_track=True),
                track(11, language="eng", codec="TrueHD Atmos"),
                track(12, language="eng"),
                track(13, "subtitles", "rus", "SRT"),
                track(20, "subtitles", "eng", "SRT"),
            ]}
            movie = movie_lookup.MovieMatch("Q29580929", "Avatar: Fire and Ash", 2025, "")
            output = path.with_name("Avatar - Fire and Ash (2025).mkv")
            with patch("sys.argv", ["main.py", "--remux", "--lookup-title", str(path)]):
                with patch("main.identify", return_value=data), patch("main.remux") as mux:
                    with patch("main.select_movie", return_value=movie) as lookup:
                        with patch("main.lookup_original_languages", return_value=("eng",)) as languages:
                            with patch("builtins.input", side_effect=[""] * 7) as prompt:
                                self.assertEqual(main.main(), 0)
            lookup.assert_called_once_with(path.stem)
            languages.assert_called_once_with(movie)
            self.assertEqual(prompt.call_args_list[0].args, ("Original language [eng] [b=previous]: ",))
            mux.assert_called_once_with(path, data, TrackSelection([11, 12], [20], [], 11, None), output)
            self.assertIn(str(output), self.stdout.getvalue())
            self.assertFalse(output.exists())

    def test_identification_uses_unicode_argument_and_accepts_warning(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "Türkçe Кириллица [1].mkv")
            path.touch()
            data = {"warnings": ["test warning"], "tracks": []}
            result = subprocess.CompletedProcess([], 1, json.dumps(data), "")
            with patch("mkv.shutil.which", return_value="mkvmerge"):
                with patch("mkv.subprocess.run", return_value=result) as run:
                    self.assertEqual(identify(path), data)
            self.assertEqual(run.call_args.args[0], ["mkvmerge", "-J", str(path)])
            self.assertFalse(run.call_args.kwargs.get("shell", False))
            self.assertIn("test warning", self.stdout.getvalue())


class MovieLookupTests(QuietTestCase):
    def test_extracts_russian_title_and_year_without_release_tags(self):
        self.assertEqual(
            movie_lookup.filename_search_terms(
                "3_Аватар Пламя и пепел.2025.UHD.Blu-Ray.Remux.2160p.[by arxivariys]",
            ),
            ("Аватар Пламя и пепел", 2025),
        )
        self.assertEqual(movie_lookup.filename_search_terms("1917"), ("1917", None))
        self.assertEqual(movie_lookup.filename_search_terms("Blade.Runner.2049.2017.2160p"), (
            "Blade Runner 2049", 2017,
        ))

    def test_lookup_filters_soundtracks_and_wrong_years(self):
        def entity(kind, year, title):
            def claim(value):
                return {"mainsnak": {"datavalue": {"value": value}}}
            return {
                "claims": {
                    "P31": [claim({"id": kind})], "P577": [claim({"time": f"+{year}-01-01T00:00:00Z"})],
                    "P1476": [claim({"language": "en", "text": title})],
                    "P364": [claim({"id": "Q1860"})],
                },
            }

        responses = [
            {"query": {"pages": [
                {"index": i, "pageprops": {"wikibase_item": f"Q{i}"}} for i in (1, 2, 3)
            ]}},
            {"entities": {
                "Q1": entity("Q482994", 2025, "Avatar: Fire and Ash (Soundtrack)"),
                "Q2": entity("Q11424", 2009, "Avatar"),
                "Q3": entity("Q11424", 2025, "Avatar: Fire and Ash"),
            }},
        ]
        with patch("movie_lookup.wikimedia_request", side_effect=responses) as request:
            matches = movie_lookup.find_movies("Аватар Пламя и пепел", 2025)
        self.assertEqual([match.filename for match in matches], ["Avatar - Fire and Ash (2025).mkv"])
        self.assertEqual(matches[0].original_language_ids, ("Q1860",))
        self.assertEqual(request.call_args_list[0].args, ("ru.wikipedia.org",))
        self.assertEqual(request.call_args_list[1].kwargs["ids"], "Q1|Q2|Q3")

    def test_suggestion_can_be_edited_and_network_failure_allows_manual_entry(self):
        match = movie_lookup.MovieMatch("Q29580929", "Avatar: Fire and Ash", 2025, "Film")
        with patch("movie_lookup.find_movies", return_value=[match]):
            with patch("builtins.input", side_effect=["", "", "1", "Avatar 3 Fire and Ash"]):
                selected = movie_lookup.select_movie("Аватар.2025")
                self.assertEqual(selected, match)
                self.assertEqual(
                    movie_lookup.select_movie_filename(selected), "Avatar 3 Fire and Ash",
                )
        with patch("movie_lookup.find_movies", side_effect=OSError):
            with patch("builtins.input", side_effect=["", "", "Manual title"]):
                selected = movie_lookup.select_movie("Аватар.2025")
                self.assertIsNone(selected)
                self.assertEqual(movie_lookup.select_movie_filename(selected), "Manual title")
        with patch("movie_lookup.find_movies") as lookup:
            with patch("builtins.input", return_value="skip"):
                self.assertIsNone(movie_lookup.select_movie("Аватар.2025"))
            lookup.assert_not_called()

    def test_online_languages_use_iso_claims_and_display_uncoded_languages(self):
        movie = movie_lookup.MovieMatch("Q29580929", "Avatar: Fire and Ash", 2025, "", ("Q1860", "Q2"))
        response = {"entities": {
            "Q1860": {
                "labels": {"en": {"value": "English"}},
                "claims": {"P218": [{"mainsnak": {"datavalue": {"value": "en"}}}]},
            },
            "Q2": {"labels": {"en": {"value": "Na'vi"}}},
        }}
        with patch("movie_lookup.wikimedia_request", return_value=response):
            self.assertEqual(movie_lookup.lookup_original_languages(movie), ("eng",))
        self.assertIn("English (eng), Na'vi", self.stdout.getvalue())
        with patch("movie_lookup.wikimedia_request", side_effect=OSError):
            self.assertEqual(movie_lookup.lookup_original_languages(movie), ())


class RemuxTests(QuietTestCase):
    def setUp(self):
        super().setUp()
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.folder / "Film İ [Ж].mkv"
        self.source.write_bytes(b"source")
        self.output = remux.output_path(self.source)
        self.selection = TrackSelection([1, 2], [5], [], 2, None)
        self.source_data = {
            "tracks": [
                track(0, "video", "und", "HEVC", uid=47, pixel_dimensions="3840x2160",
                      tag_number_of_frames="42", tag_number_of_bytes="42", codec_private_data="1234"),
                track(1, default_track=True, uid=48),
                track(2, language="tr", uid=49),
                track(3, language="eng"),
                track(5, "subtitles", "tur", "SubRip/SRT", forced_track=True, uid=50),
                track(6, "subtitles", "eng", "SubRip/SRT"),
            ],
            "chapters": [{"num_entries": 12}],
            "attachments": [{"id": 1, "file_name": "font.ttf", "size": 11}],
        }
        self.verified = copy.deepcopy(self.source_data)
        self.verified["container"] = {"type": "Matroska"}
        self.verified["tracks"] = [self.verified["tracks"][i] for i in (0, 1, 2, 4)]
        for index, entry in enumerate(self.verified["tracks"]):
            entry["id"] = 10 + index
            entry["properties"]["default_track"] = index == 2
        self.verified["attachments"][0]["id"] = 7

    def test_command_has_input_specific_flags_and_independent_ids(self):
        externals = [
            ExternalSubtitle(self.folder / "A İ.srt", track(5, "subtitles", codec="SubRip/SRT"),
                             "tur", "Türkçe", False, 250, 8, b"sub"),
            ExternalSubtitle(self.folder / "B Ж.sup", track(5, "subtitles", codec="HDMV PGS"),
                             "eng", "Forced", True, -100, 12),
        ]
        selection = TrackSelection([1, 2], [5], externals, 2, "ext1")
        command = remux.build_command("mkvmerge", self.source, self.output, self.source_data["tracks"],
                                      selection, [item.path for item in externals])
        source_end = command.index(str(self.source))
        ext1_end = command.index(str(externals[0].path))
        self.assertIn("0:0,0:1,0:2,0:5,1:5,2:5", command)
        self.assertIn("--gui-mode", command[:source_end])
        self.assertNotIn("--ui-language", command)
        self.assertIn("1:0", command[:source_end])
        self.assertIn("2:1", command[:source_end])
        self.assertIn("5:0", command[:source_end])
        self.assertNotIn("--forced-display-flag", command[:source_end])
        self.assertEqual(command[source_end + 1:ext1_end], [
            "--subtitle-tracks", "5", "--no-attachments", "--language", "5:tur", "--track-name", "5:Türkçe",
            "--forced-display-flag", "5:0", "--default-track-flag", "5:1", "--sync", "5:250", "--sub-charset", "5:UTF-8",
        ])
        self.assertEqual(command[ext1_end + 1:], [
            "--subtitle-tracks", "5", "--no-attachments", "--language", "5:eng", "--track-name", "5:Forced",
            "--forced-display-flag", "5:1", "--default-track-flag", "5:0", "--sync", "5:-100", str(externals[1].path),
        ])

    def test_metadata_verification_accepts_changed_ids_and_checks_flags(self):
        remux.verify_output(self.source_data, self.verified, self.selection)
        for index, field, value in (
            (0, "uid", 71), (0, "pixel_dimensions", "1280x720"),
            (0, "tag_number_of_frames", "28"), (0, "tag_number_of_bytes", "50"), (0, "codec_private_data", "abc"),
            (1, "language", "eng"), (1, "default_track", True), (3, "forced_track", False),
        ):
            with self.subTest(field=field):
                incorrect = copy.deepcopy(self.verified)
                incorrect["tracks"][index]["properties"][field] = value
                with self.assertRaisesRegex(RuntimeError, "verification failed"):
                    remux.verify_output(self.source_data, incorrect, self.selection)
        for key in ("chapters", "attachments"):
            incorrect = {**self.verified, key: []}
            with self.assertRaisesRegex(RuntimeError, "verification failed"):
                remux.verify_output(self.source_data, incorrect, self.selection)

    def test_progress_and_errors_use_mkvmerge_gui_messages(self):
        process = Mock(
            stdout=io.StringIO("#GUI#progress 50%\n#GUI#warning Uyarı\n#GUI#error Çıkış\n"),
        )
        process.wait.return_value = 2
        with patch("remux.subprocess.Popen", return_value=process):
            self.assertEqual(remux.run_mkvmerge(["mkvmerge"], 0), 2)
        output = self.stdout.getvalue()
        self.assertIn("50% | Elapsed:", output)
        self.assertIn("Warning: Uyarı", output)
        self.assertIn("Error: Çıkış", output)
        self.assertNotIn("#GUI#", output)

    def test_external_metadata_verification(self):
        ext = ExternalSubtitle(Path("sidecar.srt"), track(0, "subtitles", codec="SubRip/SRT"),
                               "tur", "Türkçe", True, 20, 20)
        self.selection.external.append(ext)
        self.selection.default_subtitle = "ext1"
        added = track(75, "subtitles", "tr-TR", "SubRip/SRT",
                      forced_track=True, default_track=True, track_name="Türkçe")
        self.verified["tracks"].append(added)
        remux.verify_output(self.source_data, self.verified, self.selection)
        added["properties"]["default_track"] = False
        with self.assertRaisesRegex(RuntimeError, "external subtitle ext1 default flag differs"):
            remux.verify_output(self.source_data, self.verified, self.selection)

    def test_existing_output_and_race_never_overwrite(self):
        self.output.write_bytes(b"keep me")
        partial = self.folder / "candidate.partial.mkv"
        partial.write_bytes(b"new result")
        with patch("remux.shutil.which", return_value="mkvmerge"), patch("remux.run_mkvmerge") as mux:
            with self.assertRaises(FileExistsError):
                remux.remux(self.source, self.source_data, self.selection)
        mux.assert_not_called()
        with self.assertRaises(FileExistsError):
            remux.publish_output(partial, self.output)
        self.assertEqual(self.output.read_bytes(), b"keep me")
        self.assertEqual(self.source.read_bytes(), b"source")

    @unittest.skipIf(os.name == "nt", "Hard-link fallback is used on POSIX")
    def test_publish_without_hard_links_reserves_destination_and_cleans_up_on_failure(self):
        partial = self.folder / "candidate.partial.mkv"
        partial.write_bytes(b"new result")
        with patch("remux.os.link", side_effect=OSError(errno.ENOTSUP, "Hard links unsupported")):
            self.output.write_bytes(b"keep me")
            with self.assertRaises(FileExistsError):
                remux.publish_output(partial, self.output)
            self.assertEqual(self.output.read_bytes(), b"keep me")
            self.output.unlink()

            with patch("remux.os.replace", side_effect=OSError(errno.EIO, "Rename failed")):
                with self.assertRaisesRegex(OSError, "Rename failed"):
                    remux.publish_output(partial, self.output)
            self.assertFalse(self.output.exists())
            self.assertEqual(partial.read_bytes(), b"new result")

            remux.publish_output(partial, self.output)
            self.assertEqual(self.output.read_bytes(), b"new result")
            self.assertFalse(partial.exists())

    def test_custom_output_name_validates_windows_paths_and_protects_source(self):
        self.assertEqual(
            remux.output_path(self.source, "Avatar 3 Fire and Ash"),
            self.folder / "Avatar 3 Fire and Ash.mkv",
        )
        for value in ("..", ".mkv", "C:relative", "../escape", "folder\\movie", "NUL.mkv", "bad:name"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                remux.output_path(self.source, value)
        with patch("remux.shutil.which", return_value="mkvmerge"):
            with self.assertRaises(FileExistsError):
                remux.remux(self.source, self.source_data, self.selection, self.source)
            with self.assertRaisesRegex(ValueError, "source folder"):
                remux.remux(self.source, self.source_data, self.selection, self.folder.parent / "movie.mkv")
        self.assertEqual(self.source.read_bytes(), b"source")

    def test_cancelled_confirmation_does_not_write(self):
        with patch("remux.shutil.which", return_value="mkvmerge"), patch("remux.yes_no", return_value=False):
            with patch("remux.run_mkvmerge") as mux:
                self.assertIsNone(remux.remux(self.source, self.source_data, self.selection))
        mux.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [self.source])

    def test_success_warning_and_failures_manage_temporary_output(self):
        def simulate_mux(command, start_time):
            partial = Path(command[command.index("-o") + 1])
            self.assertTrue(partial.name.endswith(".partial.mkv"))
            self.assertFalse(self.output.exists())
            partial.write_bytes(b"cleaned")
            return return_code

        for return_code, data, error in (
            (2, self.verified, "exit code 2"),
            (0, {**self.verified, "tracks": []}, "Output verification failed"),
            (1, self.verified, None),
        ):
            with self.subTest(return_code=return_code, error=error):
                with patch("remux.shutil.which", return_value="mkvmerge"), patch("remux.yes_no", return_value=True):
                    with patch("remux.run_mkvmerge", side_effect=simulate_mux), patch("remux.identify", return_value=data) as probe:
                        if error:
                            with self.assertRaisesRegex(RuntimeError, error):
                                remux.remux(self.source, self.source_data, self.selection)
                            self.assertEqual(list(self.folder.iterdir()), [self.source])
                        else:
                            self.assertEqual(remux.remux(self.source, self.source_data, self.selection), self.output)
                            self.assertEqual(self.output.read_bytes(), b"cleaned")
                        self.assertEqual(probe.call_count, int(return_code != 2))
                self.assertEqual(list(self.folder.glob(".mkvcleaner-*")), [])
                self.assertEqual(self.source.read_bytes(), b"source")
        self.assertIn("Completed with warnings", self.stdout.getvalue())

    def test_converted_subtitle_uses_a_temporary_file_without_changing_source(self):
        subtitle = self.folder / "Türkçe.srt"
        original = "İğüşöç".encode("cp1254")
        converted = "İğüşöç".encode("utf-8")
        subtitle.write_bytes(original)
        self.selection.external.append(ExternalSubtitle(
            subtitle, track(0, "subtitles", codec="SubRip/SRT"),
            "tur", "Turkish", False, 0, len(converted), converted,
        ))
        self.verified["tracks"].append(track(
            82, "subtitles", "tur", "SubRip/SRT", default_track=False, track_name="Turkish",
        ))

        def simulate_mux(command, start_time):
            partial = Path(command[command.index("-o") + 1])
            temporary_subtitle = Path(command[-1])
            self.assertEqual(temporary_subtitle.parent, partial.parent)
            self.assertEqual(temporary_subtitle.read_bytes(), converted)
            self.assertEqual(subtitle.read_bytes(), original)
            partial.write_bytes(b"cleaned")
            return 0

        output = remux.output_path(self.source, "Avatar - Fire and Ash (2025)")
        with patch("remux.shutil.which", return_value="mkvmerge"), patch("remux.yes_no", return_value=True):
            with patch("remux.run_mkvmerge", side_effect=simulate_mux), patch("remux.identify", return_value=self.verified):
                self.assertEqual(remux.remux(self.source, self.source_data, self.selection, output), output)
        self.assertEqual(subtitle.read_bytes(), original)
        self.assertEqual(set(self.folder.iterdir()), {self.source, output, subtitle})

    def test_interrupt_cleans_partial_and_preserves_input(self):
        def interrupt(command, start_time):
            Path(command[command.index("-o") + 1]).write_bytes(b"partial")
            raise KeyboardInterrupt

        with patch("remux.shutil.which", return_value="mkvmerge"), patch("remux.yes_no", return_value=True):
            with patch("remux.run_mkvmerge", side_effect=interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    remux.remux(self.source, self.source_data, self.selection)
        self.assertEqual(list(self.folder.iterdir()), [self.source])


if __name__ == "__main__":
    unittest.main()
