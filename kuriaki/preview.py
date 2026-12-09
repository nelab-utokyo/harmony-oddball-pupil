"""An optional FFplay window fed by the recorder over loopback."""

import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def live_camera_preview(ffplay: str | None, output: Path):
    if ffplay is None:
        yield None
        return

    log_path = output.with_suffix('.ffplay.log')
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as address:
            address.bind(('127.0.0.1', 0))
            port = address.getsockname()[1]
        url = f'udp://127.0.0.1:{port}'
        source = f'{url}?localaddr=127.0.0.1&fifo_size=1024&overrun_nonfatal=1'
        command = [ffplay, '-hide_banner', '-loglevel', 'warning', '-window_title', 'kuriaki - behavior camera',
                   '-an', '-fflags', 'nobuffer', '-flags', 'low_delay', '-framedrop',
                   '-probesize', '32768', '-analyzeduration', '200000', '-f', 'mpegts', source]
        with log_path.open('wb') as log:
            player = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=log, creationflags=subprocess.CREATE_NO_WINDOW)
    except OSError as error:
        print(f'Live preview could not start: {error}. Recording will continue.', file=sys.stderr, flush=True)
        yield None
        return

    try:
        yield url
    finally:
        try:
            if player.poll() is None:
                player.terminate()
                try:
                    player.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    player.kill()
                    player.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f'Live preview could not close: {error}. See {log_path}', file=sys.stderr, flush=True)
