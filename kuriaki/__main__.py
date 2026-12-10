"""Windows command-line entry point for the kuriaki experiment."""

import argparse
import csv
import json
import secrets
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from .alignment import align
from .config import load_config
from .hardware import play
from .protocol import (RATE, ROLES, STIMULUS_COUNT, TONE_SAMPLES, Segment, block_stimuli, build_plan,
                       load_stimulus, number, pilot_output, validate_calibration, voltage_wave)
from .session import CameraSettings, run_session


def parser() -> argparse.ArgumentParser:
    main = argparse.ArgumentParser(prog='kuriaki')
    commands = main.add_subparsers(dest='command', required=True)
    check = commands.add_parser('check', help='validate settings and the block selections without hardware')
    calibrate = commands.add_parser('calibrate', help='play bench calibration bursts and record measured SPL')
    run = commands.add_parser('run', help='record one complete experiment')
    preview = commands.add_parser('preview', help='record the sync and one presentation of each stimulus WAV')
    for command in (check, run, preview):
        command.add_argument('--pilot', action='store_true', help='use pilot voltages from YAML without SPL calibration')
    for command in (check, run):
        command.add_argument('--seed', type=int)
    run.add_argument('--rat-id', required=True)
    preview.set_defaults(rat_id='preview', seed=None)
    alignment = commands.add_parser('align', help='align external pupil data offline')
    alignment.add_argument('--session', type=Path, required=True)
    alignment.add_argument('--pupil-video', type=Path, required=True)
    alignment.add_argument('--pupil-times', type=Path, required=True)
    alignment.add_argument('--behavior-light-frames', nargs=3, type=int, required=True, metavar='FRAME')
    alignment.add_argument('--pupil-light-frames', nargs=3, type=int, required=True, metavar='FRAME')
    alignment.add_argument('--click-search-s', nargs=2, type=float, default=(0, 20), metavar='SECONDS')
    alignment.add_argument('--diameter', type=Path)
    alignment.add_argument('--output', type=Path)
    for command in (check, calibrate, run, preview, alignment):
        command.add_argument('--config', type=Path, default=Path('experiment.yaml'), help='experiment YAML settings')
    return main


def load_stimuli(directory):
    manifest = directory / 'stim_list.csv'
    with manifest.open(encoding='utf-8-sig', newline='') as file:
        reader = csv.DictReader(file)
        if not {'file', 'class'}.issubset(reader.fieldnames or []):
            raise ValueError(f'{manifest}: expected file and class columns')
        rows = list(reader)
    names = [row['file'] for row in rows]
    if (len(names) != STIMULUS_COUNT or any(not name or Path(name).name != name for name in names)
            or len({name.casefold() for name in names}) != STIMULUS_COUNT):
        raise ValueError(f'{manifest}: expected {STIMULUS_COUNT} distinct WAV filenames')
    stimulus_classes = {row['file']: row['class'] for row in rows}
    for name, category in stimulus_classes.items():
        if category not in ('con', 'dis', 'oct'):
            raise ValueError(f'{manifest}: {name} must have class con, dis or oct')
    stimuli = [load_stimulus(directory / name) for name in names]
    if len({item.sha256 for item in stimuli}) != STIMULUS_COUNT:
        raise ValueError(f'{manifest}: candidate WAV contents must be distinct')
    return stimuli, stimulus_classes


def calibrate(config, stimuli):
    target = number(config.calibrated.get('target_spl_db'), 'calibrated.target_spl_db')
    ceiling = number(config.calibrated.get('max_peak_v'), 'calibrated.max_peak_v', maximum=10)
    tolerance = number(config.calibrated.get('tolerance_db'), 'calibrated.tolerance_db')
    output_path = config.calibration_path
    if output_path.exists():
        raise ValueError(f'{output_path}: calibration output already exists')
    profile = {'target_spl_db': target, 'max_peak_v': ceiling, 'daq_channel': config.daq_channel,
               'measured_utc': datetime.now(timezone.utc).isoformat(), 'stimuli': {}}
    print('Use a calibrated measurement microphone at the ear position. Measure RMS SPL during each 100 ms sound.')
    for stimulus in stimuli:
        plan = [item for _ in range(3) for item in (Segment('calibration', TONE_SAMPLES, wav=stimulus.name),
                                                  Segment('gap', RATE - TONE_SAMPLES))]
        while True:
            try:
                gain = float(input(f'{stimulus.name} gain (V per full scale): '))
                audio = voltage_wave(stimulus, gain, ceiling)
            except ValueError as error:
                print(f'Invalid gain: {error}')
                continue
            play(config.daq_channel, plan, {stimulus.name: audio}, health=lambda: None, boundary=lambda *event: None)
            try:
                measured = number(float(input('Measured SPL (dB): ')), 'measured SPL')
            except ValueError as error:
                print(error)
                continue
            if abs(measured - target) <= tolerance:
                profile['stimuli'][stimulus.name] = {'sha256': stimulus.sha256, 'measured_spl_db': measured,
                                                    'volts_per_full_scale': gain}
                break
            suggested = gain * 10 ** (max(-6, min(6, target - measured)) / 20)
            print(f'Outside ±{tolerance:g} dB. Suggested next gain: {suggested:g} (check the voltage ceiling).')

    validate_calibration(profile, stimuli, target, config.daq_channel, tolerance)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open('x', encoding='utf8') as file:
        json.dump(profile, file, ensure_ascii=False, indent=2, allow_nan=False)
        file.write('\n')
    print(f'Calibration: {output_path}')


def main() -> int:
    args = parser().parse_args()
    try:
        config = load_config(args.config)
        if args.command == 'align':
            if min(*args.behavior_light_frames, *args.pupil_light_frames) < 0:
                raise ValueError('Light frame indices must be zero-based and nonnegative')
            align(args, ffmpeg=config.camera['ffmpeg'], ffprobe=config.camera['ffprobe'])
            return 0
        stimuli, stimulus_classes = load_stimuli(config.stimulus_dir)
        if args.command == 'calibrate':
            calibrate(config, stimuli)
            return 0
        if args.pilot:
            output, levels = pilot_output(stimuli, config.pilot.get('peak_v'), config.daq_channel,
                                          amplitude_multiplier=config.pilot.get('amplitude_multiplier', 1.0))
            sync_peak = config.pilot.get('sync_peak_v')
            sync_peak = levels['base_peak_v'] if sync_peak is None else sync_peak
            sync_peak = number(sync_peak, 'pilot.sync_peak_v', maximum=levels['base_peak_v'])
        else:
            target = number(config.calibrated.get('target_spl_db'), 'calibrated.target_spl_db')
            tolerance = number(config.calibrated.get('tolerance_db'), 'calibrated.tolerance_db')
            ceiling = number(config.calibrated.get('max_peak_v'), 'calibrated.max_peak_v', maximum=10)
            levels = json.loads(config.calibration_path.read_text(encoding='utf-8-sig'))
            output = validate_calibration(levels, stimuli, target, config.daq_channel, tolerance)
            if levels['max_peak_v'] != ceiling:
                raise ValueError('Calibration voltage ceiling does not match calibrated.max_peak_v in YAML')
            sync_peak = number(config.calibrated.get('sync_peak_v'), 'calibrated.sync_peak_v', maximum=ceiling)
        seed = secrets.randbits(63) if args.seed is None else args.seed
        if args.command == 'check':
            plan = build_plan(seed, stimulus_classes, config.timing)
            if args.pilot:
                print(f'Pilot stimulus output: {levels["max_peak_v"]:g} V peak '
                      f'(amplitude multiplier {levels["amplitude_multiplier"]:g}); no SPL calibration')
            print(f'{sum(part.phase == "tone" for part in plan)} trials; seed={seed}; '
                  f'{sum(part.samples for part in plan) / RATE:g} s nominal at {RATE} Hz')
            for block, selection in block_stimuli(plan).items():
                standards = ', '.join(selection[role] for role in ROLES[:3])
                print(f'Block {block}: standards={standards}; deviant={selection["deviant"]}')
            return 0
        rat_id = args.rat_id.strip()
        if not rat_id:
            raise ValueError('A nonempty rat ID is required')
        if not sys.stdin.isatty():
            raise ValueError('Run from a Windows terminal to confirm the light pulses interactively')
        camera = CameraSettings(**config.camera, sync_peak_v=sync_peak)
        preview = args.command == 'preview'
        root = config.output_root / 'pilots' if args.pilot else config.output_root
        if preview:
            root = root / 'previews'
        run_session(root, rat_id, config.daq_channel, camera, seed, output, levels,
                    stimulus_classes=stimulus_classes, timing=config.timing, preview=preview, pilot=args.pilot)
        return 0
    except KeyboardInterrupt:
        print('Stopped.', file=sys.stderr)
        return 130
    except subprocess.CalledProcessError as error:
        message = error.stderr.decode(errors='replace').strip() if isinstance(error.stderr, bytes) else error.stderr
        print(f'Error: {message or error}', file=sys.stderr)
    except Exception as error:
        print(f'Error: {error}', file=sys.stderr)
        for note in getattr(error, '__notes__', []):
            print(note, file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
