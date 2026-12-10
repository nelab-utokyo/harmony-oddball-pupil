import json
import tempfile
import unittest
import wave
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import numpy as np
import yaml

from kuriaki.__main__ import load_stimuli, main
from kuriaki.config import load_config
from kuriaki.protocol import Timing, build_plan, load_stimulus, validate_calibration


STIMULUS_CLASSES = {'con_M3.wav': 'con', 'con_M6.wav': 'con', 'con_P4.wav': 'con', 'con_P5.wav': 'con',
                    'dis_M2.wav': 'dis', 'dis_m3.wav': 'dis', 'dis_m6.wav': 'dis', 'oct_P8.wav': 'oct'}
MATLAB_TIMING = Timing(5, 57_600_000, 316_800, 960_000, 960_000, 11_520_000)


class ExperimentTest(unittest.TestCase):
    def test_pilot_runs_without_calibration_at_specified_peak(self):
        directory = Path('stimuli').resolve()
        stimuli, classes = load_stimuli(directory)
        self.assertEqual(classes, STIMULUS_CLASSES)
        setup = yaml.safe_load(Path('experiment.yaml').read_text(encoding='utf8'))
        setup['stimulus_dir'] = str(directory)
        setup['pilot'] = {'peak_v': 0.05, 'sync_peak_v': None}
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'experiment.yaml'
            config.write_text(yaml.safe_dump(setup), encoding='utf8')
            args = ['kuriaki', 'preview', '--pilot', '--config', str(config)]
            with patch('sys.argv', args), patch('sys.stdin.isatty', return_value=True), \
                    patch('kuriaki.__main__.run_session') as session:
                self.assertEqual(main(), 0)
        _, _, _, camera, _, waveforms, levels = session.call_args.args
        self.assertTrue(session.call_args.kwargs['pilot'])
        self.assertEqual(camera.sync_peak_v, 0.05)
        self.assertEqual(set(waveforms), {stimulus.name for stimulus in stimuli})
        self.assertAlmostEqual(max(float(np.max(np.abs(wave))) for wave in waveforms.values()), 0.05)
        for stimulus in stimuli:
            voltage = waveforms[stimulus.name]
            np.testing.assert_allclose(voltage, stimulus.samples * levels['volts_per_full_scale'])
            self.assertEqual(levels['stimuli'][stimulus.name]['sha256'], stimulus.sha256)

    def test_pilot_yaml_multiplier_scales_stimulus_waveforms(self):
        setup = yaml.safe_load(Path('experiment.yaml').read_text(encoding='utf8'))
        setup['stimulus_dir'] = str(Path('stimuli').resolve())
        setup['pilot'] = {'peak_v': 0.05, 'amplitude_multiplier': 2.0, 'sync_peak_v': None}
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'experiment.yaml'
            config.write_text(yaml.safe_dump(setup), encoding='utf8')
            args = ['kuriaki', 'preview', '--pilot', '--config', str(config)]
            with patch('sys.argv', args), patch('sys.stdin.isatty', return_value=True), \
                    patch('kuriaki.__main__.run_session') as session:
                self.assertEqual(main(), 0)
        _, _, _, camera, _, waveforms, levels = session.call_args.args
        self.assertAlmostEqual(max(float(np.max(np.abs(wave))) for wave in waveforms.values()), 0.1)
        self.assertEqual(camera.sync_peak_v, 0.05)
        self.assertEqual(levels['amplitude_multiplier'], 2.0)
        self.assertEqual(levels['max_peak_v'], 0.1)

    def test_invalid_pilot_settings_stop_before_hardware(self):
        setup = yaml.safe_load(Path('experiment.yaml').read_text(encoding='utf8'))
        setup['stimulus_dir'] = str(Path('stimuli').resolve())
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'invalid.yaml'
            for peak, click, multiplier in ((0, None, 1), (11, None, 1), (0.05, 0.1, 1),
                                            (0.05, None, 0), (0.05, None, float('inf')), (5, None, 3)):
                setup['pilot'] = {'peak_v': peak, 'sync_peak_v': click, 'amplitude_multiplier': multiplier}
                config.write_text(yaml.safe_dump(setup), encoding='utf8')
                args = ['kuriaki', 'preview', '--pilot', '--config', str(config)]
                with self.subTest(peak=peak, click=click, multiplier=multiplier), patch('sys.argv', args), \
                        patch('kuriaki.__main__.run_session') as session, redirect_stderr(StringIO()):
                    self.assertEqual(main(), 1)
                    session.assert_not_called()

    def test_yaml_timing_reaches_the_plan(self):
        setup = yaml.safe_load(Path('experiment.yaml').read_text(encoding='utf8'))
        setup['timing'].update(blocks=2, habituation_s=3, block_lead_s=0)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'custom.yaml'
            path.write_text(yaml.safe_dump(setup), encoding='utf8')
            config = load_config(path)
            plan = build_plan(92, STIMULUS_CLASSES, config.timing)
        self.assertEqual(plan[0].samples, 576_000)
        self.assertEqual(plan[1].phase, 'tone')
        self.assertEqual(sum(segment.phase == 'tone' for segment in plan), 200)

    def test_calibrated_check_requires_valid_sync_click_voltage(self):
        setup = yaml.safe_load(Path('experiment.yaml').read_text(encoding='utf8'))
        setup['stimulus_dir'] = str(Path('stimuli').resolve())
        setup['calibrated'].update(target_spl_db=65, max_peak_v=0.5)
        stimuli, _ = load_stimuli(Path('stimuli'))
        profile = {'target_spl_db': 65, 'max_peak_v': 0.5, 'daq_channel': 'Dev1/ao0', 'stimuli': {
            item.name: {'sha256': item.sha256, 'measured_spl_db': 65, 'volts_per_full_scale': 0.1}
            for item in stimuli
        }}
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / 'settings.yaml'
            config_path.write_text(yaml.safe_dump(setup), encoding='utf8')
            (config_path.parent / 'calibration.json').write_text(json.dumps(profile), encoding='utf8')
            args = ['kuriaki', 'check', '--config', str(config_path)]
            with patch('sys.argv', args), redirect_stdout(StringIO()), redirect_stderr(StringIO()) as stderr:
                self.assertEqual(main(), 1)
                self.assertIn('calibrated.sync_peak_v', stderr.getvalue())

    def test_matlab_block_structure_and_total_duration(self):
        timing = MATLAB_TIMING
        plan = build_plan(92, STIMULUS_CLASSES, timing)
        self.assertEqual(plan, build_plan(92, STIMULUS_CLASSES, timing))
        self.assertNotEqual(plan, build_plan(93, STIMULUS_CLASSES, timing))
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
            actual_wavs = Counter(seg.wav for _, seg in current)
            self.assertEqual(sorted(actual_wavs.values()), [10, 30, 30, 30])
            self.assertLessEqual(set(actual_wavs), set(STIMULUS_CLASSES))
            self.assertTrue(all(len({seg.wav for _, seg in current if seg.role == role}) == 1 for role in range(4)))
            self.assertEqual({b[0] - a[0] for a, b in zip(current, current[1:])}, {336_000})
            self.assertEqual([seg.trial_in_block for _, seg in current], list(range(1, 101)))
            deviant = [seg.trial_in_block for _, seg in current if seg.role == 3]
            gaps = [deviant[0] - 1, *[b - a - 1 for a, b in zip(deviant, deviant[1:])], 100 - deviant[-1]]
            self.assertIn(sorted(n - 4 for n in gaps), [
                sorted([0, 1, 2, 3, 0, 5, 0, 8, 7, 9, 11]),
                sorted([4, 0, 4, 3, 1, 4, 1, 9, 3, 11, 6]),
                sorted([0, 0, 2, 0, 2, 7, 10, 8, 9, 3, 5]),
            ])

    def test_blocks_can_draw_different_or_repeated_combinations(self):
        timing = MATLAB_TIMING
        observed = set()
        observed_pairs = set()
        consonant_trios = set()
        for seed in range(64):
            plan = build_plan(seed, STIMULUS_CLASSES, timing)
            combinations = {(
                frozenset(seg.wav for seg in plan if seg.block == block and seg.role in (0, 1, 2)),
                next(seg.wav for seg in plan if seg.block == block and seg.role == 3),
            ) for block in range(1, 6)}
            for standards, deviant in combinations:
                self.assertEqual(len(standards), 3)
                standard_classes = {STIMULUS_CLASSES[wav] for wav in standards}
                self.assertEqual(len(standard_classes), 1)
                pair = (standard_classes.pop(), STIMULUS_CLASSES[deviant])
                self.assertIn(pair, {('con', 'dis'), ('dis', 'con')})
                observed_pairs.add(pair)
                if pair[0] == 'con':
                    consonant_trios.add(standards)
            observed.add(len(combinations))
        self.assertEqual(observed_pairs, {('con', 'dis'), ('dis', 'con')})
        self.assertEqual(len(consonant_trios), 4)
        self.assertIn(5, observed)
        self.assertIn(4, observed)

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
            self.assertEqual(len(validate_calibration(profile, stimuli, 65, 'Dev1/ao0', 0.5)), 4)
            with self.assertRaises(ValueError):
                validate_calibration(profile, stimuli, 66, 'Dev1/ao0', 0.5)
            profile['stimuli']['2.wav']['sha256'] = '0' * 64
            with self.assertRaises(ValueError):
                validate_calibration(profile, stimuli, 65, 'Dev1/ao0', 0.5)
            profile['stimuli']['2.wav']['sha256'] = stimuli[2].sha256
            profile['stimuli']['2.wav']['volts_per_full_scale'] = 2
            with self.assertRaises(ValueError):
                validate_calibration(profile, stimuli, 65, 'Dev1/ao0', 0.5)
            self.assertTrue(np.isfinite(stimuli[2].samples).all())
