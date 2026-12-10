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
STIMULUS_COUNT = 8
TONE_SAMPLES = 19_200
RAMP_SAMPLES = 960
ROLES = ('standard1', 'standard2', 'standard3', 'deviant')
CLICK_OFFSETS_S = (0.05, 0.187, 0.361, 0.599, 0.887, 1.151, 1.333)
CLICK_WIDTH_S = 0.002
CLICK_DURATION_S = 1.5
SPACINGS = (
    (0, 1, 2, 3, 0, 5, 0, 8, 7, 9, 11),
    (4, 0, 4, 3, 1, 4, 1, 9, 3, 11, 6),
    (0, 0, 2, 0, 2, 7, 10, 8, 9, 3, 5),
)


@dataclass(frozen=True)
class Timing:
    blocks: int
    habituation_samples: int
    isi_samples: int
    lead_samples: int
    tail_samples: int
    inter_block_samples: int


@dataclass(frozen=True)
class Segment:
    phase: str
    samples: int
    block: int | None = None
    trial_in_block: int | None = None
    role: int | None = None
    wav: str | None = None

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


def build_plan(seed: int, stimulus_classes: dict[str, str], timing: Timing) -> list[Segment]:
    if (len(stimulus_classes) != STIMULUS_COUNT
            or len({name.casefold() for name in stimulus_classes}) != STIMULUS_COUNT):
        raise ValueError(f'Expected {STIMULUS_COUNT} distinct stimulus WAVs')
    class_pairs = (('con', 'dis'), ('dis', 'con'))
    candidates = {category: sorted(name for name, value in stimulus_classes.items() if value == category)
                  for category in class_pairs[0]}
    standard_count = len(ROLES) - 1
    if any(len(pool) < standard_count for pool in candidates.values()):
        raise ValueError(f'Expected at least {standard_count} WAVs in each of the con and dis classes')
    rng = random.Random(seed)
    plan = [Segment('habituation', timing.habituation_samples)] if timing.habituation_samples else []
    for block in range(1, timing.blocks + 1):
        standard_class, deviant_class = rng.choice(class_pairs)
        block_wavs = rng.sample(candidates[standard_class], standard_count)
        block_wavs.append(rng.choice(candidates[deviant_class]))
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

        if timing.lead_samples:
            plan.append(Segment('block_lead', timing.lead_samples, block))
        for position, role in enumerate(roles, 1):
            plan.append(Segment('tone', TONE_SAMPLES, block, position, role, block_wavs[role]))
            plan.append(Segment('isi', timing.isi_samples, block, position))
        if timing.tail_samples:
            plan.append(Segment('block_tail', timing.tail_samples, block))
        if block < timing.blocks and timing.inter_block_samples:
            plan.append(Segment('rest', timing.inter_block_samples, block))
    return plan


def block_stimuli(plan: list[Segment]) -> dict[int, dict[str, str]]:
    blocks = {}
    for segment in plan:
        if segment.phase == 'tone' and segment.role is not None:
            blocks.setdefault(segment.block, {})[ROLES[segment.role]] = segment.wav
    return blocks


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


def validate_calibration(profile: dict, stimuli: list[Stimulus], target: float, channel: str,
                         tolerance_db: float) -> dict[str, np.ndarray]:
    target = number(target, 'target SPL')
    if not isinstance(profile, dict) or profile.get('target_spl_db') != target:
        raise ValueError('Calibration target SPL does not match the requested target')
    if profile.get('daq_channel') != channel:
        raise ValueError('Calibration DAQ output channel does not match')
    ceiling = number(profile.get('max_peak_v'), 'max_peak_v', maximum=10)
    entries = profile.get('stimuli')
    if not isinstance(entries, dict) or set(entries) != {stimulus.name for stimulus in stimuli}:
        raise ValueError('Calibration must cover exactly the stimulus candidate WAVs')
    output = {}
    for stimulus in stimuli:
        row = entries[stimulus.name]
        if not isinstance(row, dict) or row.get('sha256') != stimulus.sha256:
            raise ValueError(f'{stimulus.name}: calibration WAV hash does not match')
        measured = number(row.get('measured_spl_db'), f'{stimulus.name} measured SPL')
        if abs(measured - target) > tolerance_db:
            raise ValueError(f'{stimulus.name}: measured SPL differs by more than {tolerance_db:g} dB')
        output[stimulus.name] = voltage_wave(stimulus, row.get('volts_per_full_scale'), ceiling)
    return output


def pilot_output(stimuli: list[Stimulus], peak_v: object, channel: str, *,
                 amplitude_multiplier: object) -> tuple[dict[str, np.ndarray], dict]:
    peak_v = number(peak_v, 'pilot.peak_v', maximum=10)
    multiplier = number(amplitude_multiplier, 'pilot.amplitude_multiplier')
    output_peak_v = number(peak_v * multiplier, 'pilot.peak_v * pilot.amplitude_multiplier', maximum=10)
    source_peak = max(float(np.max(np.abs(stimulus.samples))) for stimulus in stimuli)
    output = {stimulus.name: (stimulus.samples / source_peak) * output_peak_v for stimulus in stimuli}
    levels = {'base_peak_v': peak_v, 'amplitude_multiplier': multiplier, 'max_peak_v': output_peak_v,
              'daq_channel': channel, 'volts_per_full_scale': output_peak_v / source_peak,
              'stimuli': {stimulus.name: {'sha256': stimulus.sha256,
                                        'peak_v': float(np.max(np.abs(output[stimulus.name])))}
                          for stimulus in stimuli}}
    return output, levels


def sync_wave(peak_v: float) -> np.ndarray:
    samples = np.zeros(round(CLICK_DURATION_S * RATE))
    width = round(CLICK_WIDTH_S * RATE)
    for time_s in CLICK_OFFSETS_S:
        start = round(time_s * RATE)
        samples[start:start + width // 2] = peak_v
        samples[start + width // 2:start + width] = -peak_v
    return samples
