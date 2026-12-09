"""Acquire one recording and its complete trial/event provenance."""

import csv
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .hardware import Recorder, boundaries, play, verify_recording, wait_for_light_confirmation
from .protocol import CLICK_DURATION_S, ISI_SAMPLES, RATE, ROLES, TONE_SAMPLES, Segment, build_plan, sync_wave


EVENT_FIELDS = ('event', 'phase', 'clock', 'sample', 'mono_ns', 'start_span_ns', 'sample_rate_hz',
                'block', 'trial', 'trial_in_block', 'role', 'wav')
PLAN_FIELDS = ('block', 'trial', 'trial_in_block', 'role', 'wav', 'onset_sample', 'offset_sample')


@dataclass(frozen=True)
class CameraSettings:
    video_device: str
    audio_device: str
    ffmpeg: str
    ffprobe: str
    sync_peak_v: float

    def command(self, output: Path) -> list[str]:
        return [self.ffmpeg, '-hide_banner', '-nostats', '-stats_period', '0.5', '-progress', 'pipe:1',
                '-n', '-f', 'dshow', '-rtbufsize', '256M',
                '-vcodec', 'mjpeg', '-video_size', '1920x1080', '-framerate', '30',
                '-i', f'video={self.video_device}:audio={self.audio_device}',
                '-map', '0:v:0', '-map', '0:a:0', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', str(output)]


def save_json(path: Path, data: dict) -> None:
    temporary = path.with_suffix(f'.{uuid4().hex}.tmp')
    try:
        with temporary.open('x', encoding='utf8') as file:
            json.dump(data, file, indent=2, ensure_ascii=False, allow_nan=False)
            file.write('\n')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_plan(path: Path, plan: list[Segment], names: list[str]) -> None:
    with path.open('x', encoding='utf8', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=PLAN_FIELDS)
        writer.writeheader()
        for index, edge, segment in boundaries(plan):
            if edge == 'start' and segment.phase == 'tone':
                writer.writerow({'block': segment.block, 'trial': segment.trial,
                                 'trial_in_block': segment.trial_in_block, 'role': ROLES[segment.role],
                                 'wav': names[segment.role], 'onset_sample': index,
                                 'offset_sample': index + segment.samples})


def run_session(root, rat_id, channel, camera, seed, names, waveforms, calibration, *, preview=False) -> Path:
    created = datetime.now(timezone.utc)
    session_id = f'{created:%Y%m%dT%H%M%S_%fZ}'
    directory = root / session_id
    directory.mkdir(parents=True, exist_ok=False)
    output = directory / f'{session_id}_behavior.mkv'
    command = camera.command(output)
    plan = build_plan(seed)
    if preview:
        plan = [segment for index in range(1, 5) for segment in (
            Segment('tone', TONE_SAMPLES, 1, index, index - 1), Segment('isi', ISI_SAMPLES, 1, index),
        )]
    metadata = {'session_id': session_id, 'rat_id': rat_id, 'created_utc': created.isoformat(),
                'status': 'preparing', 'mode': 'preview' if preview else 'experiment',
                'seed': None if preview else seed, 'requested_sample_rate_hz': RATE,
                'planned_samples': sum(segment.samples for segment in plan), 'daq_channel': channel,
                'stimuli': dict(zip(ROLES, names, strict=True)), 'sync_peak_v': camera.sync_peak_v,
                'behavior_video': output.name, 'ffmpeg_command': command,
                'events': 'events.csv', 'trial_plan': 'trial_plan.csv', 'calibration': 'calibration.json'}
    save_json(directory / 'session.json', metadata)
    print(f'Session: {directory}', flush=True)

    try:
        write_plan(directory / 'trial_plan.csv', plan, names)
        save_json(directory / 'calibration.json', calibration)
        with (directory / 'events.csv').open('x', newline='', encoding='utf8') as file:
            writer = csv.DictWriter(file, fieldnames=EVENT_FIELDS)
            writer.writeheader()

            def record(**row):
                writer.writerow(row)
                file.flush()

            def host(event):
                record(event=event, phase='session', clock='host', mono_ns=time.monotonic_ns())

            def boundary(segment, edge, index, stamp, span, actual_rate):
                role = segment.role if segment.phase == 'tone' else None
                clock = 'sync' if segment.phase == 'sync' else 'experiment'
                metadata[f'{clock}_sample_rate_hz'] = actual_rate
                record(event=edge, phase=segment.phase, clock=clock, sample=index, mono_ns=stamp,
                       start_span_ns=span, sample_rate_hz=actual_rate, block=segment.block,
                       trial=segment.trial, trial_in_block=segment.trial_in_block,
                       role=None if role is None else ROLES[role], wav=None if role is None else names[role])
                if edge == 'start' and segment.phase in {'habituation', 'block_lead', 'rest'}:
                    print(f'{segment.phase} {segment.block or ""}'.strip(), flush=True)

            try:
                host('recording_requested')
                with Recorder(command) as recording:
                    host('recording_ready')
                    sync = Segment('sync', round(RATE * CLICK_DURATION_S), role=0)
                    play(channel, [sync], [sync_wave(camera.sync_peak_v)],
                         health=recording.require_running, boundary=boundary)
                    wait_for_light_confirmation(recording.require_running)
                    host('light_confirmed')
                    play(channel, plan, waveforms, health=recording.require_running, boundary=boundary)
                metadata['recording_probe'] = verify_recording(camera.ffprobe, output)
                host('recording_finalized')
            except KeyboardInterrupt:
                host('session_stopped')
                raise
            except Exception:
                host('session_failed')
                raise
    except BaseException as error:
        metadata['status'] = 'stopped' if isinstance(error, KeyboardInterrupt) else 'failed'
        metadata['error'] = str(error) or type(error).__name__
        if getattr(error, '__notes__', None):
            metadata['cleanup_errors'] = error.__notes__
        try:
            save_json(directory / 'session.json', metadata)
        except OSError as write_error:
            error.add_note(f'Could not finalize session metadata: {write_error}')
        raise

    metadata['status'] = 'completed'
    save_json(directory / 'session.json', metadata)
    return directory
