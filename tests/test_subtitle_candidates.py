import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from subtitle_search import SubtitleCandidate
from subtitle_sync import Alignment, Cue, choose_candidate, save_best_subtitle, semantic_sync, turkish_character_warning
from sync_decision import Decision
from tests import EnglishUiTestCase


def candidate(number):
    return SubtitleCandidate(number, f"release {number}", False, False, 10)


def payload(text):
    return f"1\n00:00:01,000 --> 00:00:03,000\n{text}\n".encode()


BROKEN = 'Üç kisiyle bu is tamamdir. Çözüme bak. ' * 30


class InteractiveCandidatesTests(EnglishUiTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(redirect_stdout(io.StringIO()))
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.directory / 'film.tr.srt'
        self.candidates = [candidate(1), candidate(2)]
        self.reference = [Cue(1000, 3000, 'The complete sentence')]
        self.client = Mock()

    def test_missing_turkish_letters_warn_but_normal_and_short_do_not(self):
        broken = [Cue(0, 1000, 'Üç kisiyle bu is tamamdir. Çözüme bak. ' * 30)]
        healthy = [Cue(0, 1000, 'Üç kişiyle bu iş tamamdır. Çözüme bak. ' * 30)]
        self.assertTrue(turkish_character_warning(broken))
        self.assertTrue(turkish_character_warning([Cue(0, 1000, 'Bu bir soygun ve ben bunu biliyorum. ' * 30)]))
        self.assertFalse(turkish_character_warning(healthy))
        self.assertFalse(turkish_character_warning([Cue(0, 1, 'Merhaba')]))

    def test_skip_then_accept_semantic(self):
        self.client.download.side_effect = [(payload(BROKEN), 4), (payload('ikinci'), 3)]
        with patch('ai_lab.bridge.analyze', return_value=Decision('unchanged')), patch('builtins.input', side_effect=['2']) as prompt:
            result = semantic_sync(Path('movie.mkv'), 0, 10000, self.reference, None, self.client,
                                   self.candidates, self.output, interactive_candidates=True)
        self.assertEqual(result, 0)
        self.assertIn('ikinci', self.output.read_text())
        self.assertEqual(self.client.download.call_count, 2)
        self.assertEqual(prompt.call_count, 1)

    def test_skip_last_download_does_not_save(self):
        self.client.download.return_value = (payload(BROKEN), 0)
        with patch('ai_lab.bridge.analyze', return_value=Decision('unchanged')), patch('builtins.input', return_value='2'):
            self.assertEqual(semantic_sync(Path('movie.mkv'), 0, 10000, self.reference, None, self.client,
                                           self.candidates, self.output, interactive_candidates=True), 2)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.client.download.call_count, 1)

    def test_skip_then_accept_legacy(self):
        self.client.download.side_effect = [(payload(BROKEN), 2), (payload('ikinci'), 1)]
        with patch('subtitle_sync.align_timings', return_value=Alignment(1, 0, 5, 5, .8)), patch('builtins.input', side_effect=['2']):
            self.assertEqual(save_best_subtitle(self.client, self.candidates, self.output, self.reference, [], 10000,
                                                interactive_candidates=True), 0)
        self.assertIn('ikinci', self.output.read_text())

    def test_cancel_leaves_no_output(self):
        self.client.download.return_value = (payload(BROKEN), 1)
        with patch('ai_lab.bridge.analyze', return_value=Decision('correct', 1, -500)), patch('builtins.input', return_value='0'):
            self.assertEqual(semantic_sync(Path('movie.mkv'), 0, 10000, self.reference, None, self.client,
                                           self.candidates, self.output, interactive_candidates=True), 2)
        self.assertFalse(self.output.exists())

    def test_enter_on_warning_tries_next_without_error_message(self):
        output = io.StringIO()
        with redirect_stdout(output), patch('builtins.input', return_value=''):
            self.assertEqual(choose_candidate([Cue(0, 1000, BROKEN)], 3), '2')
        self.assertNotIn('Choose 1, 2, or 0.', output.getvalue())

    def test_clean_candidate_is_accepted_without_prompt_or_warning(self):
        output = io.StringIO()
        with redirect_stdout(output), patch('builtins.input') as prompt:
            self.assertEqual(choose_candidate([Cue(0, 1000, 'Şu güzel işi yap.')], 3), '1')
        prompt.assert_not_called()
        self.assertEqual(output.getvalue(), '')
