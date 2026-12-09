"""Offline click, light, and trial alignment for independently recorded pupil data."""

import csv
import json
import math
import subprocess
from bisect import bisect_right
from pathlib import Path

import numpy as np

from .protocol import CLICK_OFFSETS_S, RATE
from .session import save_json


AUDIO_RATE = 16_000
NS = 1_000_000_000


def find_click_train(audio: np.ndarray, daq_rate: float) -> tuple[float, int]:
    # RMS at 1 ms resolution. Compare all seven unequal offsets so an isolated
    # loud transient cannot substitute for the train.
    stride = AUDIO_RATE // 1000
    rms = np.sqrt(np.mean(audio[:len(audio) // stride * stride].reshape(-1, stride) ** 2, axis=1))
    offsets = [round(value * RATE / daq_rate * 1000) for value in CLICK_OFFSETS_S]
    size = len(rms) - offsets[-1] - 4
    if size <= 0:
        raise ValueError('Behavior audio is too short to contain a sync click train')
    baseline = np.median(rms)
    noise = max(1e-6, baseline + 8 * np.median(np.abs(rms - baseline)))
    pulses = np.stack([
        np.maximum.reduce([rms[offset + delta:offset + delta + size] for delta in range(4)])
        for offset in offsets
    ])
    hits = np.sum(pulses > 2 * noise, axis=0)
    # The median caps the influence of unusually loud individual clicks.
    score = np.where(hits >= 6, np.median(pulses, axis=0), 0)
    best = int(np.argmax(score))
    if score[best] <= 0:
        raise ValueError('Sync click train was not detected in the behavior microphone audio')
    others = score.copy()
    others[max(0, best - 35):best + 36] = 0
    if np.max(others) >= 0.9 * score[best]:
        raise ValueError('Ambiguous sync click trains. Narrow the microphone search interval.')
    # Refine the winning window using the first loud sample group at each pulse.
    onsets = []
    for offset in offsets:
        center = best + offset
        start = max(0, center - 3)
        peak = np.max(rms[start:center + 5])
        if peak > 2 * noise:
            index = int(np.flatnonzero(rms[start:center + 5] >= max(2 * noise, peak * 0.25))[0])
            onsets.append(start + index - offset)
    return float(np.median(onsets)) / 1000, int(hits[best])


def light_offset(behavior: list[float], pupil: list[float]) -> tuple[float, float]:
    for values in (behavior, pupil):
        if len(values) != 3 or not all(math.isfinite(value) for value in values):
            raise ValueError('Three valid light onset times are required for each camera')
        if any(a >= b for a, b in zip(values, values[1:])):
            raise ValueError('Light onset times must be strictly increasing')
    differences = np.array(behavior) - np.array(pupil)
    offset = float(np.median(differences))
    residual = float(np.max(np.abs(differences - offset)))
    if residual > 2 / 30:
        raise ValueError(f'Light flash timestamps disagree by up to {residual:.3f} s. Check the marked frames.')
    return offset, residual


def read_audio(ffmpeg: str, path: Path, stop: float) -> np.ndarray:
    result = subprocess.run([ffmpeg, '-v', 'error', '-copyts', '-i', str(path), '-map', '0:a:0',
                             '-af', f'aresample={AUDIO_RATE}:async=1:first_pts=0', '-t', str(stop),
                             '-ac', '1', '-f', 'f32le', 'pipe:1'],
                            check=True, capture_output=True, timeout=60)
    return np.frombuffer(result.stdout, dtype='<f4')


def video_frame_times(ffprobe: str, path: Path, last_frame: int) -> dict[int, float]:
    # Only the early synchronization frames need decoding.
    result = subprocess.run([ffprobe, '-v', 'error', '-select_streams', 'v:0', '-read_intervals',
                             f'%+#{last_frame + 31}', '-show_entries', 'frame=best_effort_timestamp_time',
                             '-of', 'json', str(path)], check=True, capture_output=True, timeout=120)
    frames = json.loads(result.stdout).get('frames', [])
    if len(frames) <= last_frame:
        raise ValueError(f'{path}: cannot read the requested light frame')
    return {index: float(frame['best_effort_timestamp_time']) for index, frame in enumerate(frames)
            if 'best_effort_timestamp_time' in frame}


def verify_pupil_frames(ffprobe: str, path: Path, timestamps: dict[int, float]) -> None:
    result = subprocess.run([ffprobe, '-v', 'error', '-select_streams', 'v:0', '-count_frames',
                             '-show_entries', 'stream=nb_read_frames', '-of', 'json', str(path)],
                            capture_output=True, check=True)
    streams = json.loads(result.stdout).get('streams', [])
    count = streams[0].get('nb_read_frames', 'N/A') if streams else 'N/A'
    if not str(count).isdigit():
        raise ValueError(f'{path}: cannot count pupil AVI frames')
    last_frame = max(timestamps)
    if last_frame >= int(count):
        raise ValueError(f'{path}: only {count} pupil frames, but the CSV references frame {last_frame}')


def frame_csv(path: Path, column: str, *, allow_missing: bool = False) -> dict[int, float]:
    values = {}
    with path.open(encoding='utf-8-sig', newline='') as file:
        reader = csv.DictReader(file)
        if not {'frame', column} <= set(reader.fieldnames or []):
            raise ValueError(f'{path}: expected frame,{column} columns')
        for row in reader:
            index = int(row['frame'])
            if index < 0 or index in values:
                raise ValueError(f'{path}: frame indices must be nonnegative and unique')
            raw = row[column].strip()
            value = float(raw) if raw or not allow_missing else math.nan
            if math.isinf(value) or (not allow_missing and not math.isfinite(value)):
                raise ValueError(f'{path}: non-finite {column} at frame {index}')
            values[index] = value
    if not values:
        raise ValueError(f'{path}: no frames')
    return dict(sorted(values.items()))


def completed_trials(events: list[dict]) -> list[dict]:
    onsets = {row['trial']: row for row in events if row['phase'] == 'tone' and row['event'] == 'start'}
    offsets = {row['trial']: int(row['mono_ns']) for row in events
               if row['phase'] == 'tone' and row['event'] == 'end'}
    stops = {row['trial']: int(row['mono_ns']) for row in events
             if row['phase'] == 'isi' and row['event'] == 'end'}
    return [{'trial': key, 'block': row['block'], 'trial_in_block': row['trial_in_block'],
             'role': row['role'], 'wav': row['wav'], 'onset_ns': int(row['mono_ns']),
             'offset_ns': offsets[key], 'stop_ns': stops[key]}
            for key, row in onsets.items() if key in offsets and key in stops]


def joined_trial_samples(mapped: dict[int, int], diameters: dict[int, float], trials: list[dict]):
    onsets = [trial['onset_ns'] for trial in trials]
    for frame, diameter in diameters.items():
        mono_ns = mapped[frame]
        index = bisect_right(onsets, mono_ns) - 1
        if index < 0 or mono_ns >= trials[index]['stop_ns']:
            continue
        trial = trials[index]
        yield {'frame': frame, 'mono_ns': mono_ns, 'diameter': diameter if math.isfinite(diameter) else '',
               'relative_s': (mono_ns - trial['onset_ns']) / NS,
               'phase': 'tone' if mono_ns < trial['offset_ns'] else 'isi',
               **{key: trial[key] for key in ('trial', 'block', 'trial_in_block', 'role', 'wav')}}


def align(args, *, ffmpeg: str, ffprobe: str) -> None:
    session = args.session
    metadata = json.loads((session / 'session.json').read_text(encoding='utf8'))
    video = session / metadata['behavior_video']
    with (session / 'events.csv').open(encoding='utf8', newline='') as file:
        events = list(csv.DictReader(file))
    sync_events = [row for row in events if row['event'] == 'start' and row['phase'] == 'sync']
    if len(sync_events) != 1:
        raise ValueError('The session needs exactly one recorded sync start')
    sync = sync_events[0]
    if not any(row['event'] == 'end' and row['phase'] == 'sync' for row in events):
        raise ValueError('The synchronization output did not finish')
    rate = float(sync['sample_rate_hz'])
    start, stop = args.click_search_s
    if not 0 <= start < stop <= 120:
        raise ValueError('Click search interval must be within the first 120 seconds')
    audio = read_audio(ffmpeg, video, stop)
    click_s, hits = find_click_train(audio[round(start * AUDIO_RATE):], rate)
    click_s += round(start * AUDIO_RATE) / AUDIO_RATE
    behavior_frames = video_frame_times(ffprobe, video, max(args.behavior_light_frames))
    pupil = frame_csv(args.pupil_times, 'time_s')
    pupil_stamps = list(pupil.values())
    if any(a >= b for a, b in zip(pupil_stamps, pupil_stamps[1:])):
        raise ValueError('Pupil frame times must be strictly increasing')
    if any(frame not in pupil for frame in args.pupil_light_frames):
        raise ValueError('Each pupil light frame must exist in the pupil time CSV')
    verify_pupil_frames(ffprobe, args.pupil_video, pupil)
    try:
        offset, residual = light_offset([behavior_frames[frame] for frame in args.behavior_light_frames],
                                        [pupil[frame] for frame in args.pupil_light_frames])
    except KeyError as error:
        raise ValueError(f'Behavior video is missing a timestamp for light frame {error}') from error
    sync_ns = int(sync['mono_ns'])
    mapped = {frame: sync_ns + round((stamp + offset - click_s) * NS) for frame, stamp in pupil.items()}
    trials = completed_trials(events)
    diameters = frame_csv(args.diameter, 'diameter', allow_missing=True) if args.diameter else {}
    if diameters.keys() - mapped.keys():
        raise ValueError('A diameter frame has no corresponding pupil timestamp')
    destination = args.output or session / 'alignment'
    destination.mkdir(parents=True, exist_ok=False)
    with (destination / 'pupil_frame_map.csv').open('x', encoding='utf8', newline='') as file:
        writer = csv.writer(file)
        writer.writerow(('frame', 'pupil_time_s', 'behavior_time_s', 'mono_ns'))
        writer.writerows((frame, stamp, stamp + offset, mapped[frame]) for frame, stamp in pupil.items())
    if args.diameter:
        with (destination / 'pupil_trial_samples.csv').open('x', encoding='utf8', newline='') as file:
            writer = csv.DictWriter(file, fieldnames=('frame', 'mono_ns', 'diameter', 'relative_s', 'phase',
                                                       'trial', 'block', 'trial_in_block', 'role', 'wav'))
            writer.writeheader()
            writer.writerows(joined_trial_samples(mapped, diameters, trials))
    save_json(destination / 'alignment.json', {
        'session_id': metadata['session_id'], 'pupil_video': str(args.pupil_video.resolve()),
        'pupil_times': str(args.pupil_times.resolve()), 'behavior_click_zero_s': click_s, 'click_hits': hits,
        'pupil_to_behavior_offset_s': offset, 'max_light_residual_s': residual,
        'behavior_light_frames': args.behavior_light_frames, 'pupil_light_frames': args.pupil_light_frames,
        'sync_mono_ns': sync_ns, 'complete_trials': len(trials),
    })
    print(f'Alignment: {destination}', flush=True)
