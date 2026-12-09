import tempfile
import unittest
import wave
from collections import Counter
from pathlib import Path

import numpy as np

from kuriaki.protocol import build_plan, load_stimulus, validate_calibration


class ExperimentTest(unittest.TestCase):
    def test_matlab_block_structure_and_total_duration(self):
        plan = build_plan(92)
        self.assertEqual(plan, build_plan(92))
        self.assertNotEqual(plan, build_plan(93))
        self.assertEqual(sum(segment.samples for segment in plan), 281_280_000)
        self.assertEqual((plan[0].phase, plan[0].samples), ('habituation', 57_600_000))
        self.assertEqual(sum(segment.phase == 'rest' for segment in plan), 4)
        cursor = 0
        onsets = []
        for segment in plan:
            if segment.phase == 'tone':
                onsets.append((cursor, segment))
            cursor += segment.samples
        self.assertEqual(len(onsets), 500)
        self.assertEqual(onsets[0][0], 58_560_000)
        for block in range(1, 6):
            current = [(onset, seg) for onset, seg in onsets if seg.block == block]
            self.assertEqual(Counter(seg.role for _, seg in current), {0: 30, 1: 30, 2: 30, 3: 10})
            self.assertEqual({b[0] - a[0] for a, b in zip(current, current[1:])}, {336_000})
            self.assertEqual([seg.trial_in_block for _, seg in current], list(range(1, 101)))
            deviant = [seg.trial_in_block for _, seg in current if seg.role == 3]
            gaps = [deviant[0] - 1, *[b - a - 1 for a, b in zip(deviant, deviant[1:])], 100 - deviant[-1]]
            self.assertIn(sorted(n - 4 for n in gaps), [
                sorted([0, 1, 2, 3, 0, 5, 0, 8, 7, 9, 11]),
                sorted([4, 0, 4, 3, 1, 4, 1, 9, 3, 11, 6]),
                sorted([0, 0, 2, 0, 2, 7, 10, 8, 9, 3, 5]),
            ])

    def test_signed_pcm24_and_ramp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'source.wav'
            with wave.open(str(path), 'wb') as wav:
                wav.setparams((1, 3, 192000, 19200, 'NONE', ''))
                wav.writeframes(b'\x00\x00\x40\x00\x00\xc0' * 9600)
            stimulus = load_stimulus(path)
            self.assertEqual(len(stimulus.samples), 19200)
            self.assertEqual(stimulus.samples[[0, -1]].tolist(), [0.0, 0.0])
            self.assertEqual(stimulus.samples[960:962].tolist(), [0.5, -0.5])
            self.assertAlmostEqual(stimulus.samples[2], 1 / 959)
            self.assertAlmostEqual(stimulus.samples[-3], -1 / 959)

    def test_rejects_mismatched_calibration_and_voltage(self):
        with tempfile.TemporaryDirectory() as tmp:
            stimuli = []
            for n in range(4):
                path = Path(tmp) / f'{n}.wav'
                with wave.open(str(path), 'wb') as wav:
                    wav.setparams((1, 3, 192000, 19200, 'NONE', ''))
                    wav.writeframes(bytes((0, n, 64)) * 19200)
                stimuli.append(load_stimulus(path))
            profile = {'target_spl_db': 65, 'max_peak_v': 0.6, 'daq_channel': 'Dev1/ao0',
                       'stimuli': {s.name: {'sha256': s.sha256, 'measured_spl_db': 65.1,
                                            'volts_per_full_scale': 1} for s in stimuli}}
            self.assertEqual(len(validate_calibration(profile, stimuli, 65, 'Dev1/ao0')), 4)
            with self.assertRaises(ValueError):
                validate_calibration(profile, stimuli, 66, 'Dev1/ao0')
            profile['stimuli']['2.wav']['sha256'] = '0' * 64
            with self.assertRaises(ValueError):
                validate_calibration(profile, stimuli, 65, 'Dev1/ao0')
            profile['stimuli']['2.wav']['sha256'] = stimuli[2].sha256
            profile['stimuli']['2.wav']['volts_per_full_scale'] = 2
            with self.assertRaises(ValueError):
                validate_calibration(profile, stimuli, 65, 'Dev1/ao0')
            self.assertTrue(np.isfinite(stimuli[2].samples).all())
