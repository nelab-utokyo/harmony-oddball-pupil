import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from kuriaki.hardware import Recorder, output_chunks, verify_recording
from kuriaki.protocol import Segment
from kuriaki.session import CameraSettings, run_session


class RecordingTest(unittest.TestCase):
    def test_detects_stalled_video_when_audio_still_adds_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = Recorder(['ffmpeg', str(Path(tmp) / 'video.mkv')])
            recorder.process = FakeProcess()
            recorder.progress_path.write_bytes(b'frame=4\nprogress=continue\n')
            recorder.path.write_bytes(b'acquired')
            recorder.require_running()
            recorder.path.write_bytes(b'acquired plus more audio')
            recorder.last_progress -= 11
            recorder.next_progress_check = 0
            with self.assertRaisesRegex(RuntimeError, 'video frames stopped'):
                recorder.require_running()

    def test_probe_rejects_mkv_missing_behavior_video(self):
        response = type('ProbeOutput', (), {'stdout': b'{"streams":[{"codec_type":"audio"}]}'})
        with patch('kuriaki.hardware.subprocess.run', return_value=response):
            with self.assertRaisesRegex(RuntimeError, 'video and audio'):
                verify_recording('ffprobe', Path('missing_video.mkv'))

    def test_probe_flags_microphone_cutout_in_a_readable_mkv(self):
        report = {'streams': [
            {'codec_type': 'video', 'width': 1920, 'height': 1080, 'r_frame_rate': '30/1',
             'tags': {'DURATION': '00:00:12.5'}},
            {'codec_type': 'audio', 'tags': {'DURATION': '00:00:02.5'}},
        ], 'format': {'duration': '12.5'}}
        response = type('ProbeOutput', (), {'stdout': json.dumps(report).encode()})
        with patch('kuriaki.hardware.subprocess.run', return_value=response):
            with self.assertRaisesRegex(RuntimeError, 'ended more than'):
                verify_recording('ffprobe', Path('early_audio_end.mkv'))

    def test_output_chunks_do_not_round_trial_edges_or_repeat_sound(self):
        segments = [Segment('silence', 5), Segment('tone', 4, 1, 1, 0), Segment('isi', 3)]
        chunks = list(output_chunks(segments, [np.arange(1, 5, dtype=float)], 3))
        self.assertEqual([len(chunk) for chunk in chunks], [3, 2, 3, 1, 3])
        self.assertEqual(np.concatenate(chunks).tolist(), [0, 0, 0, 0, 0, 1, 2, 3, 4, 0, 0, 0])

    def test_success_and_device_failure_keep_recording_and_confirmed_events(self):
        for failed, preview in ((False, False), (True, False), (False, True)):
            with self.subTest(failed=failed, preview=preview), tempfile.TemporaryDirectory() as tmp:
                def capture(args):
                    return FakeRecorder(args[-1])

                def play(channel, plan, waves, *, health, boundary):
                    sample = 0
                    for segment in plan:
                        health()
                        boundary(segment, 'start', sample, 1000 + sample, 12, 192000)
                        if failed and segment.phase == 'tone':
                            raise RuntimeError('DAQ disconnected')
                        sample += segment.samples
                        boundary(segment, 'end', sample, 1000 + sample, 12, 192000)

                camera = CameraSettings('camera', 'mic', 'ffmpeg.exe', 'ffprobe.exe', .1)
                with patch('kuriaki.session.Recorder', side_effect=capture), patch('kuriaki.session.play', play), \
                        patch('kuriaki.session.wait_for_light_confirmation'), \
                        patch('kuriaki.session.verify_recording', return_value={}):
                    args = (Path(tmp), 'RAT01', 'Dev1/ao0', camera, 123,
                            ['a.wav', 'b.wav', 'c.wav', 'd.wav'], [np.zeros(19200)] * 4, {})
                    if failed:
                        with self.assertRaisesRegex(RuntimeError, 'DAQ disconnected'):
                            run_session(*args)
                    else:
                        run_session(*args, preview=preview)
                session = next(Path(tmp).iterdir())
                meta = json.loads((session / 'session.json').read_text(encoding='utf8'))
                self.assertEqual(meta['status'], 'failed' if failed else 'completed')
                self.assertEqual(meta['mode'], 'preview' if preview else 'experiment')
                self.assertTrue((session / meta['behavior_video']).exists())
                with (session / 'events.csv').open(newline='', encoding='utf8') as file:
                    rows = list(csv.DictReader(file))
                tone_ends = [row for row in rows if row['phase'] == 'tone' and row['event'] == 'end']
                self.assertEqual(len(tone_ends), 0 if failed else 4 if preview else 500)
                self.assertTrue((session / 'trial_plan.csv').is_file())


class FakeRecorder:
    def __init__(self, path):
        self.path = Path(path)

    def __enter__(self):
        self.path.write_bytes(b'video')
        return self

    def __exit__(self, *args):
        pass

    def require_running(self):
        pass


class FakeProcess:
    def poll(self):
        return None
