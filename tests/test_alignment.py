import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from kuriaki.alignment import find_click_train, joined_trial_samples, light_offset, verify_pupil_frames


class AlignmentTest(unittest.TestCase):
    def test_rejects_timestamps_extending_past_end_of_avi(self):
        probe = type('ProbeOutput', (), {'stdout': b'{"streams":[{"nb_read_frames":"180"}]}'})
        with patch('kuriaki.alignment.subprocess.run', return_value=probe):
            verify_pupil_frames('ffprobe', Path('pupil.avi'), {0: 0.0, 179: 5.967})
            with self.assertRaisesRegex(ValueError, 'CSV references frame 180'):
                verify_pupil_frames('ffprobe', Path('pupil.avi'), {0: 0.0, 180: 6.0})

    def test_detects_seven_clicks_among_unrelated_noise(self):
        rng = np.random.default_rng(3)
        samples = rng.normal(0, .003, 16000 * 10)
        for offset in (.05, .187, .361, .599, .887, 1.151, 1.333):
            index = 16000 * 5 + round(16000 * offset)
            samples[index:index + 32] += .1
        samples[2200:2400] += .9
        zero, hits = find_click_train(samples, 192000)
        self.assertAlmostEqual(zero, 5.0, delta=.005)
        self.assertEqual(hits, 7)
        with self.assertRaises(ValueError):
            find_click_train(np.zeros(16000 * 10), 192000)

    def test_light_offset_and_trial_mapping_exclude_rest(self):
        offset, residual = light_offset([4.00, 5.03, 6.00], [14.00, 15.00, 16.00])
        self.assertAlmostEqual(offset, -10)
        self.assertAlmostEqual(residual, .03)
        with self.assertRaises(ValueError):
            light_offset([4, 5, 6], [14, 16, 17])
        trial = {'trial': '1', 'block': '1', 'trial_in_block': '1', 'role': 'deviant', 'wav': 'a.wav',
                 'onset_ns': 2_000_000_000, 'offset_ns': 2_100_000_000, 'stop_ns': 3_750_000_000}
        mapped = {1: 1_950_000_000, 2: 2_000_000_000, 3: 2_200_000_000, 4: 3_750_000_000}
        rows = list(joined_trial_samples(mapped, {frame: 4.1 for frame in mapped}, [trial]))
        self.assertEqual([row['frame'] for row in rows], [2, 3])
        self.assertEqual([row['phase'] for row in rows], ['tone', 'isi'])
        self.assertEqual([row['relative_s'] for row in rows], [0.0, .2])
