import argparse
import io
import os
import random
import struct
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from movie_lookup import MovieMatch
from subtitle_search import OpenSubtitles, SubtitleCandidate, download_text, imdb_number, main, moviehash, read_api_key
from subtitle_sync import (
    Alignment, Cue, check_subtitle, main as sync_main, movie_timestamp, read_srt, sample_windows, save_best_subtitle,
)
from tests import EnglishUiTestCase


def subtitle_payload(cues: list[Cue], shift: int = 0) -> bytes:
    blocks = []
    for number, cue in enumerate(cues, 1):
        start, end = [movie_timestamp(value + shift).replace(".", ",") for value in (cue.start, cue.end)]
        blocks.append(f"{number}\n{start} --> {end}\n{cue.text}\n")
    return "\n".join(blocks).encode("utf-8")


class OpenSubtitlesTests(EnglishUiTestCase):
    def make_client(self) -> OpenSubtitles:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key_file = directory / ".env.local"
        key_file.write_text("OPENSUBTITLES_API_KEY=test-key\n", encoding="utf-8")
        return OpenSubtitles(key_file)

    def test_dotenv_key_is_loaded_without_executing_other_content(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key_file = directory / ".env.local"
        key_file.write_text(
            'UNRELATED=$(arbitrary command)\nexport OPENSUBTITLES_API_KEY="local-key" # comment\n',
            encoding="utf-8-sig",
        )
        with patch.dict(os.environ, {"OPENSUBTITLES_API_KEY": "shell-key"}, clear=True):
            self.assertEqual(read_api_key(key_file), "local-key")
            self.assertEqual(read_api_key(directory / ".env.missing"), "shell-key")
            key_file.write_text("OPENSUBTITLES_API_KEY=invalid key\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Invalid OPENSUBTITLES_API_KEY entry"):
                read_api_key(key_file)

    def test_read_only_search_uses_api_key_and_retries_a_short_rate_limit_once(self):
        client = self.make_client()
        headers = Message()
        headers["Retry-After"] = "2"
        headers["ratelimit-limit"] = "5"
        headers["ratelimit-remaining"] = "4"
        error = HTTPError("https://api.opensubtitles.com", 429, "limit", headers, io.BytesIO())
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=None)
        response.headers = headers
        response.read.return_value = b'{"data":[]}'
        with (
            patch.object(client.opener, "open", side_effect=[error, response]) as fetch,
            patch("subtitle_search.time.monotonic", return_value=100.0),
            patch("subtitle_search.time.sleep") as wait,
        ):
            self.assertEqual(client.search(fingerprint=None, imdb_id="tt15398776", language="en"), [])
        wait.assert_called_once_with(2)
        self.assertEqual(fetch.call_count, 2)
        request = fetch.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Api-key"), "test-key")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertNotIn("test-key", request.full_url)
        self.assertEqual((client.rate_remaining, client.rate_limit), (4, 5))

    def test_api_rejection_message_omits_response_body(self):
        client = self.make_client()
        http_error = HTTPError(
            "https://api.opensubtitles.com", 403, "forbidden", Message(), io.BytesIO(b"private token"),
        )
        with patch.object(client.opener, "open", side_effect=http_error):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403") as result:
                client.search(fingerprint=None, imdb_id="tt15398776")
        self.assertNotIn("private token", str(result.exception))

    def test_standalone_search_requests_both_languages_without_download_or_login(self):
        client = Mock()
        client.search.return_value = [SubtitleCandidate(12, "Example BluRay", False, False, 4)]
        client.rate_remaining, client.rate_limit = 4, 5
        with (
            patch("subtitle_search.OpenSubtitles", return_value=client),
            patch("sys.argv", ["subtitle_search.py", "tt15398776"]),
            redirect_stdout(io.StringIO()) as log,
        ):
            self.assertEqual(main(), 0)
        self.assertEqual([call.kwargs["language"] for call in client.search.call_args_list], ["tr", "en"])
        self.assertIn("tr: 1", log.getvalue())
        self.assertIn("en: 1", log.getvalue())
        client.download.assert_not_called()
        client.login.assert_not_called()

    def test_moviehash_reads_first_and_last_chunks(self):
        with tempfile.TemporaryDirectory() as directory:
            movie = Path(directory) / "example.mkv"
            movie.write_bytes(struct.pack("<Q", 3) * 8192 + bytes(8192) + struct.pack("<Q", 7) * 8192)
            self.assertEqual(moviehash(movie), f"{movie.stat().st_size + 10 * 8192:016x}")
            movie.write_bytes(b"too small")
            self.assertIsNone(moviehash(movie))

    def test_file_search_resolves_an_exact_title_and_ranks_using_the_file(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        movie = directory / "Oppenheimer.2023.UHD.BluRay.Remux.mkv"
        movie.write_bytes(bytes(128 * 1024))
        match = MovieMatch("Q1", "Oppenheimer", 2023, "film", imdb_id="tt15398776")
        client = Mock(rate_remaining=None, rate_limit=None)
        client.search.return_value = [SubtitleCandidate(12, "Example BluRay", True, False, 4)]
        with (
            patch("subtitle_search.OpenSubtitles", return_value=client),
            patch("subtitle_search.find_movies", return_value=[match]) as lookup,
            patch("sys.argv", ["subtitle_search.py", str(movie)]),
            patch("builtins.input") as prompt,
            redirect_stdout(io.StringIO()) as log,
        ):
            self.assertEqual(main(), 0)
        lookup.assert_called_once_with("Oppenheimer", 2023)
        prompt.assert_not_called()
        self.assertEqual([call.kwargs["language"] for call in client.search.call_args_list], ["tr", "en"])
        self.assertEqual(client.search.call_args.kwargs["imdb_id"], "tt15398776")
        self.assertEqual(client.search.call_args.kwargs["fingerprint"], "0000000000020000")
        self.assertEqual(client.search.call_args.kwargs["local_release"], movie.name)
        self.assertIn("File fingerprint match", log.getvalue())
        client.download.assert_not_called()

    def test_file_search_asks_for_a_film_when_matches_are_ambiguous(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        movie = directory / "Example.mkv"
        movie.touch()
        matches = [
            MovieMatch("Q1", "Example", 2000, "film", imdb_id="tt123"),
            MovieMatch("Q2", "Example", 2010, "film", imdb_id="tt456"),
        ]
        client = Mock(rate_remaining=None, rate_limit=None)
        client.search.return_value = []
        with (
            patch("subtitle_search.OpenSubtitles", return_value=client),
            patch("subtitle_search.find_movies", return_value=matches),
            patch("sys.argv", ["subtitle_search.py", str(movie), "--language", "tr"]),
            patch("sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="2"),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(), 0)
        self.assertEqual(client.search.call_args.kwargs["imdb_id"], "tt456")

    def test_file_search_falls_back_to_title_when_wikimedia_is_unavailable(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        movie = directory / "Example.2023.mkv"
        movie.touch()
        client = Mock(rate_remaining=None, rate_limit=None)
        client.search.return_value = []
        with (
            patch("subtitle_search.OpenSubtitles", return_value=client),
            patch("subtitle_search.find_movies", side_effect=OSError),
            patch("sys.argv", ["subtitle_search.py", str(movie), "--language", "tr"]),
            redirect_stdout(io.StringIO()) as log,
        ):
            self.assertEqual(main(), 0)
        client.search.assert_called_once_with(
            fingerprint=None, imdb_id=None, title="Example", year=2023, local_release=movie.name, language="tr",
        )
        self.assertIn("No IMDb ID confirmed", log.getvalue())

    def test_turkish_search_ranks_hash_then_release_and_filters_ineligible_subtitles(self):
        def entry(file_id, release, **attributes):
            return {"attributes": {"language": "tr", "release": release,
                                   "files": [{"file_id": file_id}], **attributes}}

        client = self.make_client()
        with patch.object(client, "request", return_value={"data": [
            entry(1, "Oppenheimer WEB-DL", download_count=1000),
            entry(2, "Oppenheimer BluRay", download_count=50),
            entry(3, "Oppenheimer WEBRip", moviehash_match=True),
            entry(4, "Oppenheimer BluRay", ai_translated=True),
            entry(5, "Oppenheimer BluRay", foreign_parts_only=True),
            entry(6, "Oppenheimer BluRay", hearing_impaired=True, download_count=1000),
            entry(7, "Oppenheimer.2023.1080p.HD-TS-C1NEM4", download_count=48566),
        ]}) as request:
            for local_release in (
                "Oppenheimer.2023.BluRay.Remux.mkv",
                "Oppenheimer.2023.2160p.UHD.BDREMUX.HDR.DV.HEVC.HYBRID-Нечипорук.mkv",
            ):
                with self.subTest(local_release=local_release):
                    candidates = client.search(
                        fingerprint="abc", imdb_id="tt15398776", local_release=local_release,
                    )
                    self.assertEqual([candidate.file_id for candidate in candidates], [3, 2, 6, 7, 1])
        params = request.call_args.kwargs["params"]
        self.assertEqual(params["languages"], "tr")
        self.assertEqual(params["imdb_id"], "15398776")
        self.assertEqual(params["moviehash"], "abc")
        self.assertNotIn("query", params)
        self.assertEqual(imdb_number("tt0000123"), "123")

    def test_download_accepts_a_single_srt_in_a_zip_without_extracting_paths(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("../Örnek.srt", "Birinci satır\nİkinci satır")
            archive.writestr("notes.txt", "unrelated")
        self.assertEqual(download_text(data.getvalue()), "Birinci satır\nİkinci satır")
        with zipfile.ZipFile(data, "a") as archive:
            archive.writestr("extra.srt", "ambiguous")
        with self.assertRaises(ValueError):
            download_text(data.getvalue())

    def test_search_uses_community_ratings_with_at_least_three_votes(self):
        client = self.make_client()
        data = [{"attributes": {
            "language": "tr", "release": "Example BluRay", "files": [{"file_id": file_id}],
            "ratings": rating, "votes": votes, "download_count": downloads,
        }} for file_id, rating, votes, downloads in [(1, 10, 1, 20), (2, 8.5, 4, 5), (3, 0, 0, 50)]]
        with patch.object(client, "request", return_value={"data": data}):
            candidates = client.search(fingerprint=None, imdb_id="tt15398776")
        self.assertEqual([candidate.file_id for candidate in candidates], [2, 3, 1])
        self.assertEqual((candidates[0].rating, candidates[0].votes), (8.5, 4))


class SubtitleFinderTests(EnglishUiTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(redirect_stdout(io.StringIO()))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.folder / "Oppenheimer.tr.srt"
        rng = random.Random(147)
        start = 10_000
        self.reference = []
        for _ in range(160):
            start += rng.randrange(200, 4500)
            end = start + rng.randrange(900, 4200)
            self.reference.append(Cue(start, end, "A test line has enough words to sample dialogue."))
            start = end

        self.windows = sample_windows(self.reference)
        self.duration = start + 5_000
        self.candidate = SubtitleCandidate(1, "Oppenheimer BluRay", True, False, 10)
        self.cues = [Cue(cue.start, cue.end, "Türkçe örnek\nİkinci satır") for cue in self.reference]
        self.client = Mock(spec=OpenSubtitles)

    def test_finder_skips_bad_candidate_and_saves_shifted_srt(self):
        wrong_cut = [
            Cue(cue.start + 18_000, cue.end + 18_000, cue.text) if index >= 80 else cue
            for index, cue in enumerate(self.cues)
        ]
        self.client.download.side_effect = [(subtitle_payload(wrong_cut), 2), (subtitle_payload(self.cues, 2300), 0)]
        second = SubtitleCandidate(2, "Oppenheimer WEB", False, False, 25)
        self.assertEqual(save_best_subtitle(
            self.client, [self.candidate, second], self.output, self.reference, self.windows, self.duration,
        ), 0)
        self.assertEqual(read_srt(self.output), self.cues)
        self.assertEqual(self.client.download.call_count, 2)

    def test_close_timing_keeps_original_and_existing_output_is_preserved(self):
        payload = subtitle_payload(self.cues, 300)
        self.client.download.return_value = (payload, 0)
        args = (self.client, [self.candidate], self.output, self.reference, self.windows, self.duration)
        self.assertEqual(save_best_subtitle(*args), 0)
        self.assertEqual(self.output.read_bytes(), payload)
        with self.assertRaises(FileExistsError):
            save_best_subtitle(*args)
        self.assertEqual(self.output.read_bytes(), payload)

    def test_finder_expands_after_three_only_when_needed_or_requested(self):
        strong = Alignment(1.0, 100, 9, 10, 0.60)
        close = Alignment(1.0, 100, 9, 10, 0.58)
        weak = Alignment(1.0, 100, 8, 10, 0.50)
        candidates = [SubtitleCandidate(file_id, "Example BluRay", False, False, 10) for file_id in range(1, 5)]
        for label, second, third, try_all, count in (
            ("clear", weak, strong, False, 3),
            ("close", close, strong, False, 4),
            ("weak", None, weak, False, 4),
            ("all", weak, strong, True, 4),
        ):
            with self.subTest(label=label):
                client = Mock(spec=OpenSubtitles)
                client.download.return_value = (subtitle_payload(self.cues), 1)
                with patch("subtitle_sync.align_timings", side_effect=[None, second, third, strong]):
                    self.assertEqual(save_best_subtitle(
                        client, candidates, self.folder / f"{label}.srt", self.reference, self.windows,
                        self.duration, try_all=try_all,
                    ), 0)
                self.assertEqual(client.download.call_count, count)

    def test_finder_respects_quota_even_when_trying_all(self):
        client = self.client
        client.download.return_value = (subtitle_payload(self.cues), 0)
        self.assertEqual(save_best_subtitle(
            client, [self.candidate, SubtitleCandidate(2, "Example BluRay", False, False, 5)], self.output,
            self.reference, self.windows, self.duration, try_all=True,
        ), 0)
        client.download.assert_called_once_with(self.candidate)

    def test_failed_audio_reference_does_not_download_or_write(self):
        source = self.folder / "Oppenheimer (2023).mkv"
        source.write_bytes(b"mock MKV")
        model = self.folder / "model.bin"
        model.touch()
        args = argparse.Namespace(
            movie=source, model=model, find_turkish=True, output=self.output, imdb_id="15398776",
            whisper="whisper-cli", audio_id=None, reference_id=None, original_language="eng",
            save_transcripts=False, try_all=False,
        )
        data = {"container": {"properties": {"duration": self.duration * 1_000_000}}}
        with (
            patch("subtitle_sync.OpenSubtitles", return_value=self.client),
            patch("subtitle_sync.tool", side_effect=lambda name: name),
            patch("subtitle_sync.identify", return_value=data),
            patch("subtitle_sync.select_reference_tracks", return_value=(0, 1, 3)),
            patch("subtitle_sync.find_subtitles", return_value=([self.candidate], [])),
            patch("subtitle_sync.load_embedded_srt", return_value=self.reference),
            patch("subtitle_sync.verify_reference_audio", return_value=False),
            patch("subtitle_sync.find_online_references", return_value=[]),
            patch("builtins.input", return_value=""),
        ):
            self.assertEqual(check_subtitle(args), 2)
        self.client.download.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_failed_embedded_reference_falls_back_to_original_language_online_reference(self):
        source = self.folder / "Example.2020.mkv"
        source.write_bytes(b"mock MKV")
        model = self.folder / "ggml-base.bin"
        model.touch()
        russian = [Cue(cue.start, cue.end, "Это достаточно длинная строка для проверки субтитров")
                   for cue in self.reference]
        online_candidate = SubtitleCandidate(22, "Example.2020.BluRay", False, False, 9)
        args = argparse.Namespace(
            movie=source, model=model, find_turkish=True, output=self.output, imdb_id="tt1234567",
            whisper="whisper-cli", audio_id=None, reference_id=3, original_language="rus",
            save_transcripts=False, try_all=False,
        )
        data = {
            "container": {"properties": {"duration": self.duration * 1_000_000}},
            "tracks": [{"type": "audio", "id": 8, "properties": {"language": "rus"}}],
        }
        with (
            patch("subtitle_sync.OpenSubtitles", return_value=self.client),
            patch("subtitle_sync.tool", side_effect=lambda name: name),
            patch("subtitle_sync.identify", return_value=data),
            patch("subtitle_sync.select_reference_tracks", return_value=(0, 8, 3)),
            patch("subtitle_sync.find_subtitles", return_value=([self.candidate], [])),
            patch("subtitle_sync.file_search_parameters", return_value={"imdb_id": "tt1234567"}),
            patch("subtitle_sync.load_embedded_srt", return_value=self.reference),
            patch("subtitle_sync.verify_reference_audio", return_value=False),
            patch("subtitle_sync.find_online_references", return_value=[online_candidate]) as search,
            patch("subtitle_sync.verify_online_reference",
                  return_value=("opensubtitles-file-22", russian, self.windows, True)) as verify,
            patch("subtitle_sync.save_best_subtitle", return_value=0) as save,
        ):
            self.assertEqual(check_subtitle(args), 0)
        search.assert_called_once_with(self.client, {"imdb_id": "tt1234567"}, "rus")
        self.assertEqual(verify.call_args.kwargs["language"], "rus")
        save.assert_called_once_with(self.client, [self.candidate], self.output, russian, self.windows,
                                     self.duration, try_all=False)

    def test_failed_full_srt_tries_embedded_sdh_before_online_search(self):
        source = self.folder / "Example.2020.mkv"
        source.write_bytes(b"mock MKV")
        model = self.folder / "ggml-base.en-q5_1.bin"
        model.touch()
        args = argparse.Namespace(
            movie=source, model=model, find_turkish=True, output=self.output, imdb_id="tt1234567",
            whisper="whisper-cli", audio_id=None, reference_id=None, original_language="eng",
            save_transcripts=False, try_all=False,
        )
        data = {
            "container": {"properties": {"duration": self.duration * 1_000_000}},
            "tracks": [
                {"type": "audio", "id": 8, "properties": {"language": "eng"}},
                {"type": "subtitles", "id": 21, "codec": "SubRip/SRT",
                 "properties": {"language": "eng", "track_name": "full"}},
                {"type": "subtitles", "id": 22, "codec": "SubRip/SRT",
                 "properties": {"language": "eng", "flag_hearing_impaired": True}},
            ],
        }
        with (
            patch("subtitle_sync.OpenSubtitles", return_value=self.client),
            patch("subtitle_sync.tool", side_effect=lambda name: name),
            patch("subtitle_sync.identify", return_value=data),
            patch("subtitle_sync.select_reference_tracks", return_value=(0, 8, 21)),
            patch("subtitle_sync.find_subtitles", return_value=([self.candidate], [])),
            patch("subtitle_sync.file_search_parameters", return_value={"imdb_id": "tt1234567"}),
            patch("subtitle_sync.load_embedded_srt", side_effect=[self.reference, self.cues]) as extract,
            patch("subtitle_sync.verify_reference_audio", side_effect=[False, True]) as verify,
            patch("subtitle_sync.find_online_references") as online,
            patch("subtitle_sync.save_best_subtitle", return_value=0) as save,
        ):
            self.assertEqual(check_subtitle(args), 0)
        self.assertEqual([call.args[2] for call in extract.call_args_list], [21, 22])
        self.assertEqual([call.args[0] for call in verify.call_args_list], [self.reference, self.cues])
        online.assert_not_called()
        save.assert_called_once_with(self.client, [self.candidate], self.output, self.cues, self.windows,
                                     self.duration, try_all=False)

    def test_find_turkish_resolves_downloads_and_saves_from_mkv_path_alone(self):
        source = self.folder / "Oppenheimer.2023.UHD.BDREMUX.mkv"
        movie_data = bytes(128 * 1024)
        source.write_bytes(movie_data)
        model = self.folder / "model.bin"
        model.touch()
        match = MovieMatch("Q1", "Oppenheimer", 2023, "film", imdb_id="tt15398776")
        self.client.search.return_value = [self.candidate]
        self.client.download.return_value = (subtitle_payload(self.cues, 2300), 0)
        data = {
            "container": {"properties": {"duration": self.duration * 1_000_000}},
            "tracks": [
                {"type": "audio", "id": 1, "properties": {"language": "eng"}},
                {"type": "subtitles", "id": 3, "codec": "SubRip/SRT", "properties": {"language": "eng"}},
            ],
        }
        with (
            patch("sys.argv", ["subtitle_sync.py", "--find-turkish", str(source), "--model", str(model),
                                "--original-language", "eng"]),
            patch("subtitle_search.find_movies", return_value=[match]) as lookup,
            patch("subtitle_sync.OpenSubtitles", return_value=self.client),
            patch("subtitle_sync.tool", side_effect=lambda name: name),
            patch("subtitle_sync.identify", return_value=data),
            patch("subtitle_sync.load_embedded_srt", return_value=self.reference),
            patch("subtitle_sync.verify_reference_audio", return_value=True),
            patch("builtins.input") as prompt,
        ):
            self.assertEqual(sync_main(), 0)
        lookup.assert_called_once_with("Oppenheimer", 2023)
        prompt.assert_not_called()
        self.client.search.assert_called_once_with(
            fingerprint="0000000000020000", imdb_id="tt15398776", title="Oppenheimer", year=2023,
            local_release=source.name, language="tr",
        )
        self.client.download.assert_called_once_with(self.candidate)
        self.assertEqual(read_srt(source.with_suffix(".tr.srt")), self.cues)
        self.assertEqual(source.read_bytes(), movie_data)

    def test_find_turkish_verifies_downloaded_english_reference_when_mkv_has_only_pgs(self):
        source = self.folder / "Oppenheimer.2023.UHD.BDREMUX.mkv"
        source.touch()
        model = self.folder / "model.bin"
        model.touch()
        data = {
            "container": {"properties": {"duration": self.duration * 1_000_000}},
            "tracks": [
                {"type": "audio", "id": 1, "properties": {"language": "eng"}},
                {"type": "subtitles", "id": 3, "codec": "HDMV PGS", "properties": {"language": "eng"}},
            ],
        }
        first = SubtitleCandidate(2, "First English BluRay", False, False, 50)
        second = SubtitleCandidate(3, "Second English BluRay", False, False, 30)
        self.client.search.side_effect = [[first, second], [self.candidate]]
        self.client.download.side_effect = [
            (subtitle_payload(self.reference, 5000), 3),
            (subtitle_payload(self.reference), 2),
            (subtitle_payload(self.cues, 2300), 1),
        ]
        with (
            patch("sys.argv", ["subtitle_sync.py", "--find-turkish", str(source), "--model", str(model),
                              "--imdb-id", "tt15398776", "--original-language", "eng", "--save-transcripts"]),
            patch("subtitle_sync.OpenSubtitles", return_value=self.client),
            patch("subtitle_sync.tool", side_effect=lambda name: name),
            patch("subtitle_sync.identify", return_value=data),
            patch("subtitle_sync.load_embedded_srt") as extract,
            patch("subtitle_sync.verify_reference_audio", side_effect=[False, True]) as verify,
        ):
            self.assertEqual(sync_main(), 0)
        extract.assert_not_called()
        self.assertEqual(verify.call_args.args[0], self.reference)
        self.assertEqual([call.kwargs["language"] for call in self.client.search.call_args_list], ["en", "tr"])
        self.assertEqual([call.args[0] for call in self.client.download.call_args_list], [first, second, self.candidate])
        self.client.login.assert_called_once_with()
        self.assertEqual(read_srt(source.with_suffix(".tr.srt")), self.cues)
        report, = (self.folder / ".mkvcleaner-subtitle-cache").glob("spoilers-*.txt")
        self.assertIn("eng SRT reference: opensubtitles-file-3", report.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
