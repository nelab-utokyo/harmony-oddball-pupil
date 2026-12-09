"""Load recorded experiment parameters from a single YAML file."""

import math
from dataclasses import dataclass
from pathlib import Path

import yaml

from .protocol import RATE, Timing, number


@dataclass(frozen=True)
class Settings:
    stimulus_dir: Path
    output_root: Path
    daq_channel: str
    camera: dict
    timing: Timing
    pilot: dict
    calibrated: dict
    calibration_path: Path


def load_config(path: Path) -> Settings:
    data = yaml.safe_load(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'{path}: expected a YAML mapping')

    def section(key):
        result = data.get(key)
        if not isinstance(result, dict):
            raise ValueError(f'{path}: expected a {key} mapping')
        return result

    def field(mapping, key):
        text = mapping.get(key)
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f'{path}: {key} must be nonempty text')
        return text

    timing = section('timing')
    blocks = timing.get('blocks')
    if type(blocks) is not int or blocks < 1:
        raise ValueError(f'{path}: timing.blocks must be a positive integer')

    def samples(key):
        seconds = number(timing.get(key), f'timing.{key}', minimum=0 if key == 'isi_s' else -1)
        exact = seconds * RATE
        nearest = round(exact)
        if seconds < 0 or not math.isclose(exact, nearest, rel_tol=0, abs_tol=1e-6):
            raise ValueError(f'{path}: timing.{key} must be a nonnegative whole number of DAQ samples')
        if key == 'isi_s' and not nearest:
            raise ValueError(f'{path}: timing.isi_s must contain at least one sample')
        return nearest

    camera = section('camera')
    live_preview = camera.get('live_preview')
    if type(live_preview) is not bool:
        raise ValueError(f'{path}: camera.live_preview must be true or false')
    camera_settings = {key: field(camera, key) for key in ('video_device', 'audio_device', 'ffmpeg', 'ffprobe')}
    camera_settings['ffplay'] = field(camera, 'ffplay') if live_preview else None
    calibrated = section('calibrated')
    return Settings(
        stimulus_dir=path.parent / field(data, 'stimulus_dir'),
        output_root=path.parent / field(data, 'output_root'),
        daq_channel=field(data, 'daq_channel'),
        camera=camera_settings,
        timing=Timing(blocks, samples('habituation_s'), samples('isi_s'), samples('block_lead_s'),
                      samples('block_tail_s'), samples('inter_block_s')),
        pilot=section('pilot'), calibrated=calibrated,
        calibration_path=path.parent / field(calibrated, 'file'),
    )
