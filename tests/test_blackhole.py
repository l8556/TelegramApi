# -*- coding: utf-8 -*-
"""
"Black hole" integration checks: the client sends to a local server that never answers.

They reproduce the hang of a send through a frozen NAT connection without the internet and without Telegram.
Every send runs in a daemon thread joined with a time limit, so a hang fails the test instead of freezing pytest.

The whole file takes about half a minute. To skip it: set TELEGRAM_SKIP_BLACKHOLE=1, or run pytest -k "not black_hole".
"""
import os
import re
import socket
import threading
import time

import pytest

from conftest import TOKEN, CHAT_ID
from telegram import Telegram

pytestmark = pytest.mark.skipif(
    os.environ.get('TELEGRAM_SKIP_BLACKHOLE') == '1',
    reason='black hole checks are disabled by TELEGRAM_SKIP_BLACKHOLE=1'
)

JOIN_TIMEOUT = 60  # How long a send may run before it counts as hung, in seconds
FAST_ENOUGH = 30  # Upper bound for a send with timeout=(2, 5) and 2 attempts: at most about 2 * 7 s
FILE_SIZE = 3 * 1024 * 1024


class SilentServer:
    """
    Accepts connections and reads everything the client sends, but never answers.
    """

    def __init__(self):
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._clients = []
        self.received = 0
        self.connections = 0
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.bind(('127.0.0.1', 0))
        self._server.listen(5)
        self._server.settimeout(0.2)
        self.port = self._server.getsockname()[1]
        self._thread = threading.Thread(target=self._accept, name='silent-server', daemon=True)
        self._thread.start()

    def close(self):
        self._stop.set()
        self._thread.join(5)
        self._server.close()

        with self._lock:
            clients = list(self._clients)

        for client in clients:
            client.close()

    def _accept(self):
        while not self._stop.is_set():
            try:
                client, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                return

            client.settimeout(0.2)
            with self._lock:
                self._clients.append(client)
                self.connections += 1

            threading.Thread(target=self._read, args=(client,), name='silent-server-reader', daemon=True).start()

    def _read(self, client):
        while not self._stop.is_set():
            try:
                chunk = client.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return

            if not chunk:
                return

            with self._lock:
                self.received += len(chunk)


@pytest.fixture(autouse=True)
def no_env_proxy(monkeypatch):
    """
    Keeps requests from sending the loopback traffic through a proxy from the environment.
    """
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')


@pytest.fixture
def black_hole():
    """
    Port of a server that listens but never accepts: connections complete in the backlog and then nothing happens.
    """
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        yield server.getsockname()[1]
    finally:
        server.close()


@pytest.fixture
def silent_server():
    server = SilentServer()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def big_file(tmp_path):
    path = tmp_path / 'report_full.zip'
    path.write_bytes(os.urandom(FILE_SIZE))
    return str(path)


def make_telegram(host, **kwargs):
    params = dict(token=TOKEN, chat_id=CHAT_ID, timeout=(2, 5), max_request_attempts=2, interval=0)
    params.update(kwargs)
    tg = Telegram(**params)
    tg.requests.tg_host = host
    return tg


def record_post_results(tg):
    """
    Wraps tg.requests.post and returns the list its results are appended to.
    """
    results = []
    post = tg.requests.post

    def _post(*args, **kwargs):
        result = post(*args, **kwargs)
        results.append(result)
        return result

    tg.requests.post = _post
    return results


def run_with_limit(func, limit=JOIN_TIMEOUT):
    """
    Runs func in a daemon thread and waits for it at most limit seconds.

    :return: (finished, elapsed seconds, exception raised by func or None)
    """
    outcome = {}

    def _target():
        try:
            func()
        except BaseException as e:
            outcome['error'] = e

    start = time.monotonic()
    thread = threading.Thread(target=_target, name='telegram-black-hole-send', daemon=True)
    thread.start()
    thread.join(limit)
    return not thread.is_alive(), time.monotonic() - start, outcome.get('error')


def check_returned_fast(finished, elapsed, error, results):
    assert finished, f"the send still hangs after {JOIN_TIMEOUT} s"
    assert error is None, f"the send raised {error!r}"
    assert results == [False]
    assert elapsed < FAST_ENOUGH, f"the send took {elapsed:.1f} s"


def check_output(capsys, attempts):
    """
    The last line is 'failed' when the request did not leave in full, and 'was not confirmed' when it fitted
    into the socket buffers of the server that never reads it: which one depends on the size and the platform.
    """
    out = capsys.readouterr().out
    assert TOKEN not in ''.join(out.split()), 'the bot token leaked to the output'
    assert re.search(
        rf"Telegram send (failed|was not confirmed) after {attempts} attempts", ' '.join(out.split())
    ), out


def test_media_group_http_black_hole_returns(black_hole, big_file, capsys):
    tg = make_telegram(f"http://127.0.0.1:{black_hole}")
    results = record_post_results(tg)

    finished, elapsed, error = run_with_limit(lambda: tg.send_media_group([big_file]))

    check_returned_fast(finished, elapsed, error, results)
    check_output(capsys, attempts=2)


def test_media_group_https_black_hole_returns(black_hole, big_file, capsys):
    """
    The TLS handshake never gets an answer: it must be cut by the connect timeout.
    """
    tg = make_telegram(f"https://127.0.0.1:{black_hole}")
    results = record_post_results(tg)

    finished, elapsed, error = run_with_limit(lambda: tg.send_media_group([big_file]))

    check_returned_fast(finished, elapsed, error, results)
    check_output(capsys, attempts=2)


def test_media_group_read_timeout_black_hole_capped_by_max_send_time(silent_server, big_file):
    """
    The upload goes through and the answer never comes. Without max_send_time 3 attempts with read timeout 30 s
    would take 90 s; the 8 s deadline must stop the call at about 8 s.
    """
    tg = make_telegram(
        f"http://127.0.0.1:{silent_server.port}", timeout=(2, 30), max_send_time=8, max_request_attempts=3
    )
    results = record_post_results(tg)

    finished, elapsed, error = run_with_limit(lambda: tg.send_media_group([big_file]))

    assert finished, f"the send still hangs after {JOIN_TIMEOUT} s"
    assert error is None, f"the send raised {error!r}"
    assert results == [False]
    assert 6 <= elapsed <= 13, f"the send took {elapsed:.1f} s instead of about 8 s"
    assert silent_server.connections >= 1
    assert silent_server.received >= FILE_SIZE, 'the upload did not reach the server: the read timeout was not tested'


def test_document_http_black_hole_returns(black_hole, big_file, capsys):
    tg = make_telegram(f"http://127.0.0.1:{black_hole}")
    results = record_post_results(tg)

    finished, elapsed, error = run_with_limit(lambda: tg.send_document(big_file, caption='black hole check'))

    check_returned_fast(finished, elapsed, error, results)
    check_output(capsys, attempts=2)


def test_message_http_black_hole_returns(black_hole, capsys):
    tg = make_telegram(f"http://127.0.0.1:{black_hole}")
    results = record_post_results(tg)

    finished, elapsed, error = run_with_limit(lambda: tg.send_message('black hole check'))

    check_returned_fast(finished, elapsed, error, results)
    check_output(capsys, attempts=2)
