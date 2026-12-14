"""E2E: the real app under uvicorn on 127.0.0.1 with a temp DATA dir, driven by Playwright.

Every request that is not to the test server's origin is aborted (and fails the test), and any
JS dialog (alert/confirm) fails the test too, so injected script cannot go unnoticed.
"""
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@pytest.fixture(scope='session')
def server(tmp_path_factory):
    data = tmp_path_factory.mktemp('data')
    port = _free_port()
    env = {**os.environ, 'DATA': str(data),
           # nothing listens on the discard port: printing must fail, never reach a printer
           'PRINTER_URI': 'ipp://127.0.0.1:9/printers/none'}
    proc = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'main:app', '--app-dir', str(ROOT / 'app'),
                             '--host', '127.0.0.1', '--port', str(port), '--log-level', 'warning'], env=env)
    url = f'http://127.0.0.1:{port}'
    for _ in range(100):
        try:
            urllib.request.urlopen(url + '/data.json', timeout=1)
            break
        except OSError:
            if proc.poll() is not None:
                raise RuntimeError('uvicorn exited')
            time.sleep(0.1)
    else:
        proc.kill()
        raise RuntimeError('uvicorn did not start')
    yield type('Server', (), {'url': url, 'data': data})
    proc.terminate()
    proc.wait(10)


@pytest.fixture(autouse=True)
def clean_data(server):
    for p in server.data.iterdir():
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    for d in ('img', 'out'):
        (server.data / d).mkdir()
    yield


@pytest.fixture(autouse=True)
def guard(page, server):
    """Allow only the test server's own origin (not other local ports such as CUPS),
    and fail on any JS dialog."""
    blocked, dialogs = [], []
    origin = urlparse(server.url)

    def route(r):
        u = urlparse(r.request.url)
        if (u.scheme, u.netloc) == (origin.scheme, origin.netloc):
            r.continue_()
        else:
            blocked.append(r.request.url)
            r.abort()
    page.context.route('**/*', route)
    page.on('dialog', lambda d: (dialogs.append(d.message), d.dismiss()))
    yield
    assert dialogs == [], f'unexpected JS dialog(s): {dialogs}'
    assert blocked == [], f'non-local request(s): {blocked}'
