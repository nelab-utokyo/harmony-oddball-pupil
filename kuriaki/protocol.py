"""Fixed oddball protocol and voltage validation."""

import hashlib
import io
import math
import random
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np


RATE = 192_000
TONE_SAMPLES = 19_200
RAMP_SAMPLES = 960
ISI_SAMPLES = 316_800
ROLES = ('standard1', 'standard2', 'standard3', 'deviant')
SPL_TOLERANCE_DB = 0.5
CLICK_OFFSETS_S = (0.05, 0.187, 0.361, 0.599, 0.887, 1.151, 1.333)
CLICK_WIDTH_S = 0.002
CLICK_DURATION_S = 1.5
SPACINGS = (
    (0, 1, 2, 3, 0, 5, 0, 8, 7, 9, 11),
    (4, 0, 4, 3, 1, 4, 1, 9, 3, 11, 6),
    (0, 0, 2, 0, 2, 7, 10, 8, 9, 3, 5),
)


@dataclass(frozen=True)
class Segment:
    phase: str
    samples: int
    block: int | None = None
    trial_in_block: int | None = None
    role: int | None = None

    @property
    def trial(self) -> int | None:
        if self.block is None or self.trial_in_block is None:
            return None
        return (self.block - 1) * 100 + self.trial_in_block


@dataclass(frozen=True)
class Stimulus:
    name: str
    sha256: str
    samples: np.ndarray


def build_plan(seed: int) -> list[Segment]:
    rng = random.Random(seed)
    plan = [Segment('habituation', 300 * RATE)]
    for block in range(1, 6):
        gaps = list(rng.choice(SPACINGS))
        rng.shuffle(gaps)
        standards = [0] * 30 + [1] * 30 + [2] * 30
        rng.shuffle(standards)
        roles = []
        index = 0
        for gap_index, gap in enumerate(gaps):
            count = gap + 4
            roles.extend(standards[index:index + count])
            index += count
            if gap_index < 10:
                roles.append(3)

        plan.append(Segment('block_lead', 5 * RATE, block))
        for position, role in enumerate(roles, 1):
            plan.append(Segment('tone', TONE_SAMPLES, block, position, role))
            plan.append(Segment('isi', ISI_SAMPLES, block, position))
        plan.append(Segment('block_tail', 5 * RATE, block))
        if block < 5:
            plan.append(Segment('rest', 60 * RATE, block))
    return plan


def load_stimulus(path: Path) -> Stimulus:
    data = path.read_bytes()
    try:
        with wave.open(io.BytesIO(data), 'rb') as wav:
            if (wav.getcomptype(), wav.getnchannels(), wav.getsampwidth(),
                    wav.getframerate(), wav.getnframes()) != ('NONE', 1, 3, RATE, TONE_SAMPLES):
                raise ValueError(f'{path}: expected 100 ms, 192 kHz, mono PCM24 WAV')
            raw = wav.readframes(TONE_SAMPLES)
    except (wave.Error, EOFError) as error:
        raise ValueError(f'{path}: invalid PCM WAV: {error}') from error
    if len(raw) != 3 * TONE_SAMPLES:
        raise ValueError(f'{path}: truncated PCM data')
    bytes24 = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
    codes = bytes24[:, 0] | (bytes24[:, 1] << 8) | (bytes24[:, 2] << 16)
    samples = ((codes ^ 0x800000) - 0x800000).astype(np.float64) / 0x800000
    ramp = np.linspace(0, 1, RAMP_SAMPLES)
    samples[:RAMP_SAMPLES] *= ramp
    samples[-RAMP_SAMPLES:] *= ramp[::-1]
    if not np.any(samples):
        raise ValueError(f'{path}: silent stimulus')
    samples.setflags(write=False)
    return Stimulus(path.name, hashlib.sha256(data).hexdigest(), samples)


def number(value: object, name: str, *, minimum: float = 0, maximum: float = math.inf) -> float:
    if type(value) not in (float, int) or not math.isfinite(value) or not minimum < value <= maximum:
        raise ValueError(f'{name}: expected a finite number in ({minimum:g}, {maximum:g}]')
    return float(value)


def voltage_wave(stimulus: Stimulus, gain: object, ceiling: float) -> np.ndarray:
    voltage = stimulus.samples * number(gain, 'volts_per_full_scale')
    if np.max(np.abs(voltage)) > ceiling:
        raise ValueError(f'{stimulus.name}: output exceeds {ceiling:g} V peak')
    return voltage


def validate_calibration(profile: dict, stimuli: list[Stimulus], target: float, channel: str) -> list[np.ndarray]:
    target = number(target, 'target SPL')
    if not isinstance(profile, dict) or profile.get('target_spl_db') != target:
        raise ValueError('Calibration target SPL does not match the requested target')
    if profile.get('daq_channel') != channel:
        raise ValueError('Calibration DAQ output channel does not match')
    ceiling = number(profile.get('max_peak_v'), 'max_peak_v', maximum=10)
    entries = profile.get('stimuli')
    if not isinstance(entries, dict) or set(entries) != {stimulus.name for stimulus in stimuli}:
        raise ValueError('Calibration must cover exactly the four selected WAV files')
    output = []
    for stimulus in stimuli:
        row = entries[stimulus.name]
        if not isinstance(row, dict) or row.get('sha256') != stimulus.sha256:
            raise ValueError(f'{stimulus.name}: calibration WAV hash does not match')
        measured = number(row.get('measured_spl_db'), f'{stimulus.name} measured SPL')
        if abs(measured - target) > SPL_TOLERANCE_DB:
            raise ValueError(f'{stimulus.name}: measured SPL differs by more than {SPL_TOLERANCE_DB:g} dB')
        output.append(voltage_wave(stimulus, row.get('volts_per_full_scale'), ceiling))
    return output


def sync_wave(peak_v: float) -> np.ndarray:
    samples = np.zeros(round(CLICK_DURATION_S * RATE))
    width = round(CLICK_WIDTH_S * RATE)
    for time_s in CLICK_OFFSETS_S:
        start = round(time_s * RATE)
        samples[start:start + width // 2] = peak_v
        samples[start + width // 2:start + width] = -peak_v
    return samples
