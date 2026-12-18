import unittest
from sync_decision import Observation, decide


def observations(shift):
    return [Observation(i, i*100000 + shift, i*100000 + 80,
                        i*100000 + 300, 200) for i in range(24)]


class DecisionTests(unittest.TestCase):
    def test_clean_copy_is_unchanged(self):
        self.assertEqual(decide(observations(0)).status, 'unchanged')

    def test_small_correction_is_not_applied(self):
        result = decide(observations(-300))
        self.assertNotEqual(result.status, 'correct')
        self.assertEqual(result.delay_ms, 0)

    def test_large_constant_correction(self):
        result = decide(observations(1500))
        self.assertEqual(result.status, 'correct')
        self.assertAlmostEqual(result.delay_ms, -1420, delta=1)

    def test_second_half_shift_rejected(self):
        rows = [Observation(i, i*100000 + (2000 if i >= 12 else 0),
                            i*100000+80, i*100000+300, 200) for i in range(24)]
        self.assertEqual(decide(rows).status, 'conflict')
