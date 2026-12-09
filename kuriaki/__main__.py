"""Windows command-line entry point for the kuriaki experiment."""

import argparse
import json
import secrets
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from .alignment import align
from .hardware import play
from .protocol import (RATE, SPL_TOLERANCE_DB, TONE_SAMPLES, Segment, build_plan, load_stimulus,
                       number, validate_calibration, voltage_wave)
from .session import CameraSettings, run_session


def stimulus_args(parser):
    parser.add_argument('--stimulus-dir', type=Path, default=Path('stimuli'))
    parser.add_argument('--standard', nargs=3, required=True, metavar='WAV')
    parser.add_argument('--deviant', required=True, metavar='WAV')
    parser.add_argument('--target-spl-db', type=float, required=True)
    parser.add_argument('--daq-channel', default='Dev1/ao0')


def parser() -> argparse.ArgumentParser:
    main = argparse.ArgumentParser(prog='kuriaki')
    commands = main.add_subparsers(dest='command', required=True)
    check = commands.add_parser('check', help='validate four WAVs, calibration, and the plan without hardware')
    calibrate = commands.add_parser('calibrate', help='play bench calibration bursts and record measured SPL')
    run = commands.add_parser('run', help='record one complete experiment')
    preview = commands.add_parser('preview', help='record the sync and one presentation of each calibrated WAV')
    for command in (check, calibrate, run, preview):
        stimulus_args(command)
    for command in (check, run, preview):
        command.add_argument('--calibration', type=Path, required=True)
    for command in (check, run):
        command.add_argument('--seed', type=int)
    calibrate.add_argument('--max-peak-v', type=float, required=True)
    calibrate.add_argument('--output', type=Path, required=True)
    run.add_argument('--rat-id', required=True)
    preview.set_defaults(rat_id='preview', seed=None)
    for command, default_root in ((run, 'output'), (preview, 'output/previews')):
        command.add_argument('--output-root', type=Path, default=Path(default_root))
        command.add_argument('--video-device', default='Innomaker-U20CAM-1080PD&N-S1')
        command.add_argument('--audio-device', default='Microphone (USB Audio)')
        command.add_argument('--sync-peak-v', type=float, required=True)
    alignment = commands.add_parser('align', help='align external pupil data offline')
    alignment.add_argument('--session', type=Path, required=True)
    alignment.add_argument('--pupil-video', type=Path, required=True)
    alignment.add_argument('--pupil-times', type=Path, required=True)
    alignment.add_argument('--behavior-light-frames', nargs=3, type=int, required=True, metavar='FRAME')
    alignment.add_argument('--pupil-light-frames', nargs=3, type=int, required=True, metavar='FRAME')
    alignment.add_argument('--click-search-s', nargs=2, type=float, default=(0, 20), metavar='SECONDS')
    alignment.add_argument('--diameter', type=Path)
    alignment.add_argument('--output', type=Path)
    for command in (run, preview, alignment):
        command.add_argument('--ffmpeg', default='ffmpeg')
        command.add_argument('--ffprobe', default='ffprobe')
    return main


def selected_stimuli(args):
    inputs = [args.stimulus_dir / item for item in (*args.standard, args.deviant)]
    stimuli = [load_stimulus(path) for path in inputs]
    if len({item.name.casefold() for item in stimuli}) != 4 or len({item.sha256 for item in stimuli}) != 4:
        raise ValueError('Select four distinct stimulus WAVs')
    return stimuli


def calibrate(args, stimuli):
    target = number(args.target_spl_db, 'target SPL')
    ceiling = number(args.max_peak_v, 'max_peak_v', maximum=10)
    if args.output.exists():
        raise ValueError(f'{args.output}: calibration output already exists')
    profile = {'target_spl_db': target, 'max_peak_v': ceiling, 'daq_channel': args.daq_channel,
               'measured_utc': datetime.now(timezone.utc).isoformat(), 'stimuli': {}}
    print('Use a calibrated measurement microphone at the ear position. Measure RMS SPL during each 100 ms sound.')
    plan = [item for _ in range(3) for item in (Segment('calibration', TONE_SAMPLES, role=0),
                                              Segment('gap', RATE - TONE_SAMPLES))]
    for stimulus in stimuli:
        while True:
            try:
                gain = float(input(f'{stimulus.name} gain (V per full scale): '))
                audio = voltage_wave(stimulus, gain, ceiling)
            except ValueError as error:
                print(f'Invalid gain: {error}')
                continue
            play(args.daq_channel, plan, [audio], health=lambda: None, boundary=lambda *event: None)
            try:
                measured = number(float(input('Measured SPL (dB): ')), 'measured SPL')
            except ValueError as error:
                print(error)
                continue
            if abs(measured - target) <= SPL_TOLERANCE_DB:
                profile['stimuli'][stimulus.name] = {'sha256': stimulus.sha256, 'measured_spl_db': measured,
                                                    'volts_per_full_scale': gain}
                break
            suggested = gain * 10 ** (max(-6, min(6, target - measured)) / 20)
            print(f'Outside ±{SPL_TOLERANCE_DB:g} dB. Suggested next gain: {suggested:g} (check the voltage ceiling).')

    validate_calibration(profile, stimuli, target, args.daq_channel)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf8') as file:
        json.dump(profile, file, ensure_ascii=False, indent=2, allow_nan=False)
        file.write('\n')
    print(f'Calibration: {args.output}')


def main() -> int:
    args = parser().parse_args()
    try:
        if args.command == 'align':
            if min(*args.behavior_light_frames, *args.pupil_light_frames) < 0:
                raise ValueError('Light frame indices must be zero-based and nonnegative')
            align(args)
            return 0
        stimuli = selected_stimuli(args)
        if args.command == 'calibrate':
            calibrate(args, stimuli)
            return 0
        profile = json.loads(args.calibration.read_text(encoding='utf-8-sig'))
        output = validate_calibration(profile, stimuli, args.target_spl_db, args.daq_channel)
        seed = secrets.randbits(63) if args.seed is None else args.seed
        if args.command == 'check':
            plan = build_plan(seed)
            print(f'{sum(part.phase == "tone" for part in plan)} trials; seed={seed}; '
                  f'{sum(part.samples for part in plan) / RATE:g} s nominal at {RATE} Hz')
            return 0
        peak = number(args.sync_peak_v, 'sync_peak_v', maximum=profile['max_peak_v'])
        rat_id = args.rat_id.strip()
        if not rat_id:
            raise ValueError('A nonempty rat ID is required')
        if not sys.stdin.isatty():
            raise ValueError('Run from a Windows terminal to confirm the light pulses interactively')
        camera = CameraSettings(args.video_device, args.audio_device, args.ffmpeg, args.ffprobe, peak)
        run_session(args.output_root, rat_id, args.daq_channel, camera, seed,
                    [item.name for item in stimuli], output, profile, preview=args.command == 'preview')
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
