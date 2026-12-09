"""Finite NI-DAQmx output and continuous DirectShow capture."""

import json
import math
import subprocess
import time
from pathlib import Path

import numpy as np

from .protocol import RATE, Segment


def output_chunks(segments, waveforms, chunk_samples):
    silence = np.zeros(chunk_samples, dtype=np.float64)
    for segment in segments:
        wave = None if segment.wav is None else waveforms[segment.wav]
        if wave is not None and len(wave) != segment.samples:
            raise ValueError(f'{segment.phase}: waveform length does not match the planned samples')
        for start in range(0, segment.samples, chunk_samples):
            count = min(chunk_samples, segment.samples - start)
            yield silence[:count] if wave is None else wave[start:start + count]


def boundaries(segments):
    offset = 0
    for segment in segments:
        yield offset, 'start', segment
        offset += segment.samples
        yield offset, 'end', segment


def play(channel, segments, waveforms, *, health, boundary):
    import nidaqmx
    from nidaqmx.constants import AcquisitionType, RegenerationMode, TaskMode
    from nidaqmx.stream_writers import AnalogSingleChannelWriter

    total = sum(segment.samples for segment in segments)
    chunk_samples = RATE // 20
    buffer_samples = min(total, 10 * chunk_samples)
    try:
        with nidaqmx.Task() as task:
            task.ao_channels.add_ao_voltage_chan(channel, min_val=-10, max_val=10)
            task.timing.cfg_samp_clk_timing(RATE, sample_mode=AcquisitionType.FINITE, samps_per_chan=total)
            task.out_stream.output_buf_size = buffer_samples
            task.out_stream.regen_mode = RegenerationMode.DONT_ALLOW_REGENERATION
            task.control(TaskMode.TASK_COMMIT)
            actual_rate = task.timing.samp_clk_rate
            if not math.isclose(actual_rate, RATE, rel_tol=0.001):
                raise RuntimeError(f'DAQ sample clock {actual_rate:g} Hz is too far from {RATE} Hz')
            writer = AnalogSingleChannelWriter(task.out_stream, auto_start=False)
            chunks = iter(output_chunks(segments, waveforms, chunk_samples))

            def put(chunk):
                health()
                if writer.write_many_sample(chunk, timeout=0.75) != len(chunk):
                    raise RuntimeError('Incomplete DAQ write')

            queued = 0
            pending = next(chunks, None)
            while pending is not None and queued + len(pending) <= buffer_samples:
                put(pending)
                queued += len(pending)
                pending = next(chunks, None)

            health()
            before = time.monotonic_ns()
            task.start()
            after = time.monotonic_ns()
            anchor = (before + after) // 2
            planned = iter(boundaries(segments))
            point = next(planned, None)

            def publish():
                nonlocal point
                generated = task.out_stream.total_samp_per_chan_generated
                while point is not None:
                    index, edge, segment = point
                    if generated < index or (edge == 'start' and generated == index):
                        break
                    stamp = anchor + round(index * 1_000_000_000 / actual_rate)
                    boundary(segment, edge, index, stamp, after - before, actual_rate)
                    point = next(planned, None)

            while pending is not None:
                put(pending)
                publish()
                pending = next(chunks, None)

            deadline = time.monotonic() + buffer_samples / actual_rate + 2
            while True:
                health()
                publish()
                if task.is_task_done():
                    publish()
                    if point is not None:
                        raise RuntimeError('DAQ ended before all samples were generated')
                    task.stop()
                    break
                if time.monotonic() > deadline:
                    raise RuntimeError('DAQ timed out waiting for the final samples')
                time.sleep(0.01)
    except BaseException as error:
        try:
            zero_output(channel)
        except Exception as cleanup_error:
            error.add_note(f'Could not reset DAQ output to zero: {cleanup_error}')
        raise
    zero_output(channel)


def zero_output(channel):
    import nidaqmx

    with nidaqmx.Task() as task:
        task.ao_channels.add_ao_voltage_chan(channel, min_val=-10, max_val=10)
        task.write(0.0, auto_start=True, timeout=0.75)


class Recorder:
    def __init__(self, args, output: Path):
        self.args = args
        self.path = output
        self.log_path = self.path.with_suffix('.ffmpeg.log')
        self.progress_path = self.path.with_suffix('.ffmpeg.progress')
        self.last_size = 0
        self.last_frame = 0
        self.last_progress = time.monotonic()
        self.last_file_progress = self.last_progress
        self.next_progress_check = 0.0

    def __enter__(self):
        with self.log_path.open('wb') as stderr, self.progress_path.open('wb') as progress:
            self.process = subprocess.Popen(
                self.args, stdin=subprocess.PIPE, stdout=progress, stderr=stderr,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        try:
            started = time.monotonic()
            while time.monotonic() - started < 5 or not (self.last_size and self.last_frame):
                self.require_running()
                time.sleep(0.05)
        except BaseException as error:
            self.__exit__(type(error), error, error.__traceback__)
            raise
        return self

    def require_running(self):
        code = self.process.poll()
        if code is not None:
            raise RuntimeError(f'Behavior recorder stopped (exit {code}). See {self.log_path}')
        now = time.monotonic()
        if now < self.next_progress_check:
            return
        self.next_progress_check = now + 0.25
        with self.progress_path.open('rb') as progress:
            end = progress.seek(0, 2)
            progress.seek(max(0, end - 4096))
            rows = progress.read().split(b'\n')[:-1]
        frames = [int(row[6:]) for row in rows if row.startswith(b'frame=') and row[6:].strip().isdigit()]
        if frames and frames[-1] > self.last_frame:
            self.last_frame = frames[-1]
            self.last_progress = now
        if now - self.last_progress > 10:
            raise RuntimeError(f'Behavior video frames stopped. See {self.log_path}')
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            size = 0
        if size > self.last_size:
            self.last_file_progress = now
        self.last_size = size
        if now - self.last_file_progress > 10:
            raise RuntimeError(f'Behavior MKV stopped growing. See {self.log_path}')

    def __exit__(self, typ, error, traceback):
        process = self.process
        try:
            if process.poll() is None:
                try:
                    process.stdin.write(b'q\n')
                    process.stdin.flush()
                except BrokenPipeError:
                    pass
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
                    raise RuntimeError(f'FFmpeg did not finalize the behavior video. See {self.log_path}')
            if process.returncode != 0:
                raise RuntimeError(f'FFmpeg exited with {process.returncode}. See {self.log_path}')
        except Exception as cleanup_error:
            if error is None:
                raise
            error.add_note(str(cleanup_error))
        finally:
            process.stdin.close()


def verify_recording(ffprobe: str, path: Path) -> dict:
    try:
        result = subprocess.run([ffprobe, '-v', 'error', '-show_entries',
                                 'stream=codec_type,width,height,r_frame_rate:stream_tags=DURATION:format=duration',
                                 '-of', 'json', str(path)], capture_output=True, check=True, timeout=30)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f'FFprobe could not open the finalized behavior recording: {path}') from error
    report = json.loads(result.stdout)
    streams = {stream['codec_type']: stream for stream in report.get('streams', [])}
    if not {'video', 'audio'} <= streams.keys():
        raise RuntimeError(f'Expected video and audio in the behavior recording: {path}')
    video = streams['video']
    if (video.get('width'), video.get('height'), video.get('r_frame_rate')) != (1920, 1080, '30/1'):
        raise RuntimeError(f'Behavior recording is not 1920x1080 at 30 fps: {path}')
    if float(report.get('format', {}).get('duration', 0)) <= 0:
        raise RuntimeError(f'Behavior recording duration is invalid: {path}')
    try:
        stream_ends = []
        for name in ('video', 'audio'):
            hours, minutes, seconds = streams[name]['tags']['DURATION'].split(':')
            stream_ends.append(int(hours) * 3600 + int(minutes) * 60 + float(seconds))
    except (KeyError, ValueError) as error:
        raise RuntimeError(f'Could not verify both stream end timestamps: {path}') from error
    if not all(math.isfinite(value) and value > 0 for value in stream_ends):
        raise RuntimeError(f'Behavior recording contains an empty stream: {path}')
    if abs(stream_ends[0] - stream_ends[1]) > 2:
        raise RuntimeError(f'One behavior stream ended more than 2 seconds earlier than the other: {path}')
    return report


def wait_for_light_confirmation(health):
    import msvcrt

    print('Perform three light ON/OFF pulses visible to both cameras, then press Enter. Esc cancels.', flush=True)
    while True:
        health()
        if msvcrt.kbhit():
            key = msvcrt.getwch()
            if key == '\r':
                return
            if key in {'\x1b', '\x03'}:
                raise KeyboardInterrupt
        time.sleep(0.05)
