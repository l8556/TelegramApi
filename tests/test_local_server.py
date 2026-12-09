# -*- coding: utf-8 -*-
"""
Integration checks against a real HTTP server on 127.0.0.1.

The whole stack runs: Telegram(...) -> TelegramRequests.post -> requests -> urllib3 -> socket. The server records
every request (path, headers, raw body, read time) and answers from a script of responses, 200 {"ok":true} by
default. Nothing leaves the machine.

The log lines of the package are printed by telegram.utils.log.log (TelegramRequests._log gives them to it)
without wrapping, so the checks compare whole lines of the captured output.

The file takes about 10 s: the 429 check waits retry_after + 2 s and the slow upload check about 5 s.
The strict xfail checks document known defects: they fail while the defect is there.
"""
import http.client
import io
import json
import os
import re
import socket
import socketserver
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
import requests
import rich

import telegram.Send.tools.telegram_request as request_module
from conftest import TOKEN, CHAT_ID
from telegram import Telegram
from telegram.Send.Document import Document
from telegram.Send.Message import Message

BIG_FILE_SIZE = 3 * 1024 * 1024
MAX_BLOCK = 64 * 1024  # Largest send() call allowed for a streamed body
OK = (200, 'application/json', b'{"ok":true,"result":[]}')
SLOW_RATE = 600 * 1024  # Bytes per second the slow server reads: 3 MB take about 5 s
SLOW_RCVBUF = 16 * 1024
ANSI_CODE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
MESSAGE_PATH = f'/bot{TOKEN}/sendMessage'
MEDIA_GROUP_PATH = f'/bot{TOKEN}/sendMediaGroup'


class LocalServer(socketserver.ThreadingTCPServer):
    """
    HTTP server on 127.0.0.1 in a daemon thread. Records every request and answers from self.responses.

    A response is (status, content type, body) or (status, content type, body, [(header, value), ...]).
    http.server writes header values as latin-1, so a value with '\\xff' goes out as the raw byte 0xFF.

    :param rate: If set, the body is read at this many bytes per second, in blocks of at most 16 KB.
    :param rcvbuf: If set, SO_RCVBUF of the listening socket, inherited by accepted connections.
    """
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, rate=None, rcvbuf=None):
        self.rate = rate
        self.rcvbuf = rcvbuf
        self.lock = threading.Lock()
        self.requests = []
        self.responses = []
        socketserver.ThreadingTCPServer.__init__(self, ('127.0.0.1', 0), _Handler)
        self.port = self.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self.serve_forever, kwargs={'poll_interval': 0.05}, name='local-telegram', daemon=True
        )
        self._thread.start()

    def server_bind(self):
        if self.rcvbuf:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.rcvbuf)
        socketserver.ThreadingTCPServer.server_bind(self)

    def close(self):
        self.shutdown()
        self.server_close()
        self._thread.join(5)

    def handle_error(self, request, client_address):
        """
        Leaves out the traceback of an answer that could not be written because the client had closed
        the connection (an upload stopped by the time limit). The handler thread may get there after the test
        has ended, and a traceback printed then becomes a warning of another test. Other errors are printed.
        """
        if not isinstance(sys.exc_info()[1], ConnectionError):
            socketserver.ThreadingTCPServer.handle_error(self, request, client_address)

    def next_response(self):
        with self.lock:
            response = self.responses.pop(0) if self.responses else OK

        status, content_type, payload, *headers = response
        return status, content_type, payload, headers[0] if headers else ()

    def record(self, request):
        with self.lock:
            self.requests.append(request)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_POST(self):
        started = time.monotonic()
        body = self._read_body(started)
        finished = time.monotonic()

        # Recorded before the answer: when post() returns, the test already sees the request.
        self.server.record(SimpleNamespace(
            method=self.command,
            path=self.path,
            headers=dict(self.headers.items()),
            body=body,
            started=started,
            finished=finished,
        ))

        status, content_type, payload, headers = self.server.next_response()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(payload)

    def _read_body(self, started):
        if 'chunked' in self.headers.get('Transfer-Encoding', '').lower():
            return self._read_chunked()

        left = int(self.headers.get('Content-Length') or 0)
        rate = self.server.rate
        parts, received = [], 0

        while left > 0:
            block = self.rfile.read1(min(left, 16384))
            if not block:
                break

            parts.append(block)
            left -= len(block)
            received += len(block)

            if rate:
                delay = started + received / rate - time.monotonic()
                if delay > 0:
                    time.sleep(delay)

        return b''.join(parts)

    def _read_chunked(self):
        parts = []

        while True:
            size = int(self.rfile.readline().split(b';')[0].strip() or b'0', 16)
            if size == 0:
                while self.rfile.readline() not in (b'\r\n', b'\n', b''):
                    pass
                return b''.join(parts)

            parts.append(self.rfile.read(size))
            self.rfile.readline()

    def log_message(self, format, *args):
        pass


@pytest.fixture(autouse=True)
def no_env_proxy(monkeypatch):
    """
    Keeps requests from sending the loopback traffic through a proxy from the environment or the registry.
    """
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')


@pytest.fixture
def server():
    srv = LocalServer()
    try:
        yield srv
    finally:
        srv.close()


@pytest.fixture
def slow_server():
    srv = LocalServer(rate=SLOW_RATE, rcvbuf=SLOW_RCVBUF)
    try:
        yield srv
    finally:
        srv.close()


@pytest.fixture
def big_file(tmp_path):
    path = tmp_path / 'report_full.zip'
    path.write_bytes(os.urandom(BIG_FILE_SIZE))
    return str(path)


@pytest.fixture
def send_calls(monkeypatch):
    """
    Records every http.client.HTTPConnection.send() of the test thread: size, kind and duration of the call.
    urllib3 sends the request line and headers with one call and then the body with one call per block.
    """
    calls = []
    original = http.client.HTTPConnection.send
    test_thread = threading.get_ident()

    def _send(self, data):
        started = time.monotonic()
        try:
            return original(self, data)
        finally:
            if threading.get_ident() == test_thread:
                calls.append(SimpleNamespace(
                    size=len(data),
                    headers=bytes(data[:5]) == b'POST ',
                    started=started,
                    finished=time.monotonic(),
                ))

    monkeypatch.setattr(http.client.HTTPConnection, 'send', _send)
    return calls


@pytest.fixture
def post_calls(monkeypatch):
    """
    Wraps requests.post: records the url and allow_redirects of every call and then makes the real request.
    allow_redirects is recorded as requests would see it: True when the caller does not pass it.
    """
    calls = []
    original = requests.post

    def _post(url, allow_redirects=True, **kwargs):
        calls.append(SimpleNamespace(url=url, allow_redirects=allow_redirects))
        return original(url, allow_redirects=allow_redirects, **kwargs)

    monkeypatch.setattr(requests, 'post', _post)
    return calls


@pytest.fixture
def default_tmp(tmp_path, monkeypatch):
    """
    The default tmp_dir of Message is gettempdir(), evaluated at import. Points it to tmp_path/default_tmp, so a file
    that the code writes there stays inside the test directory.
    """
    path = tmp_path / 'default_tmp'
    path.mkdir()
    monkeypatch.setattr(Message.__init__, '__defaults__', (str(path),))
    return path


@pytest.fixture
def made_docs(monkeypatch):
    """
    Records the path returned by every Message.make_doc call.
    """
    paths = []
    original = Message.make_doc

    def _make_doc(self, *args, **kwargs):
        path = original(self, *args, **kwargs)
        paths.append(path)
        return path

    monkeypatch.setattr(Message, 'make_doc', _make_doc)
    return paths


def make_telegram(server, tmp_path, **kwargs):
    params = dict(
        token=TOKEN, chat_id=CHAT_ID, tmp_dir=str(tmp_path),
        timeout=(5, 10), max_request_attempts=2, interval=0, max_send_time=60
    )
    params.update(kwargs)
    tg = Telegram(**params)
    tg.requests.tg_host = server.url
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


def write_files(tmp_path):
    """
    Three non-empty files of a media group: a big random zip, a csv with a Cyrillic name and a binary log.
    """
    contents = {
        'report_full.zip': os.urandom(BIG_FILE_SIZE),
        'отчёт_конвертации.csv': 'файл;статус\r\nдокумент.docx;ok\r\n'.encode('utf-8'),
        'x2t.log': b'\x00\xff\r\n--not-a-boundary--\r\n' * 10,
    }
    paths = []

    for name, content in contents.items():
        path = tmp_path / name
        path.write_bytes(content)
        paths.append(str(path))

    return paths, contents


def check_body_framing(request):
    """
    The body was sent with Content-Length, not chunked, and arrived complete.
    """
    assert 'Transfer-Encoding' not in request.headers
    assert 'Content-Length' in request.headers
    assert int(request.headers['Content-Length']) == len(request.body)


def parse_multipart(request):
    """
    Parses a multipart/form-data body exactly as it was sent.

    :return: {field name: SimpleNamespace(filename, data)}, in the order of the body.
    """
    match = re.fullmatch(r'multipart/form-data; boundary=([0-9A-Za-z]+)', request.headers['Content-Type'])
    assert match, request.headers['Content-Type']
    delimiter = b'--' + match.group(1).encode('ascii')
    body = request.body

    assert body.startswith(delimiter + b'\r\n')
    assert body.endswith(b'\r\n' + delimiter + b'--\r\n')

    fields = {}
    for part in body[len(delimiter) + 2:-(len(delimiter) + 6)].split(b'\r\n' + delimiter + b'\r\n'):
        head, separator, data = part.partition(b'\r\n\r\n')
        assert separator, part[:200]
        head = head.decode('utf-8')
        name = re.search(r'; name="([^"]*)"', head)
        filename = re.search(r'; filename="([^"]*)"', head)
        assert name, head
        assert name.group(1) not in fields, f"field {name.group(1)!r} is sent twice"
        fields[name.group(1)] = SimpleNamespace(filename=filename.group(1) if filename else None, data=data)

    return fields


def log_lines(text):
    """
    Lines of the captured output, without ANSI style codes in case the console decides to use colors.
    """
    return ANSI_CODE.sub('', text).splitlines()


def write_file(path, content=b'a;b\r\n'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return str(path)


def test_media_group_body_reaches_server_complete(server, tmp_path):
    paths, contents = write_files(tmp_path)
    caption = 'Отчёт конвертации *x2t* [7.6]'
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_media_group(paths, caption=caption)

    assert results == [True]
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.method == 'POST'
    assert request.path == f'/bot{TOKEN}/sendMediaGroup'
    check_body_framing(request)

    fields = parse_multipart(request)
    assert list(fields) == ['chat_id', 'media'] + list(contents)
    assert fields['chat_id'].filename is None
    assert fields['chat_id'].data == CHAT_ID.encode('ascii')

    media = json.loads(fields['media'].data.decode('utf-8'))
    assert [item['media'] for item in media] == [f'attach://{name}' for name in contents]
    assert all(item['type'] == 'document' for item in media)
    assert 'caption' not in media[0] and 'caption' not in media[1]
    assert media[-1]['caption'] == caption
    assert media[-1]['parse_mode'] == 'Markdown'

    for name, content in contents.items():
        assert fields[name].filename == name
        assert fields[name].data == content, f"{name} arrived damaged"

    for path in paths:
        os.remove(path)  # On Windows a file that is still open cannot be removed


def test_media_group_long_caption_sends_full_caption_file(server, tmp_path, default_tmp):
    """
    A caption over 1000 characters: the media group gets full_caption.txt and the caption is cut to 1000.
    MediaGroup creates Message without tmp_dir, so full_caption.txt goes to default_tmp (see the xfail checks below).
    """
    path = write_file(tmp_path / 'report.csv')
    caption = 'Длинная подпись [/b] ' * 100
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_media_group([path], caption=caption)

    assert results == [True]
    assert len(server.requests) == 1
    fields = parse_multipart(server.requests[0])
    assert fields['full_caption.txt'].filename == 'full_caption.txt'
    assert fields['full_caption.txt'].data == caption.encode('utf-8')
    media = json.loads(fields['media'].data.decode('utf-8'))
    assert [item['media'] for item in media] == ['attach://report.csv', 'attach://full_caption.txt']
    assert media[-1]['caption'] == caption[:1000]
    os.remove(path)  # On Windows a file that is still open cannot be removed


def test_document_body_reaches_server_complete(server, tmp_path):
    path = tmp_path / 'отчёт.zip'
    content = os.urandom(300 * 1024)
    path.write_bytes(content)
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_document(str(path), caption='Отчёт *готов*')

    assert results == [True]
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.path == f'/bot{TOKEN}/sendDocument'
    check_body_framing(request)

    fields = parse_multipart(request)
    assert list(fields) == ['chat_id', 'caption', 'parse_mode', 'document']
    assert fields['chat_id'].data == CHAT_ID.encode('ascii')
    assert fields['caption'].data == 'Отчёт *готов*'.encode('utf-8')
    assert fields['parse_mode'].data == b'Markdown'
    assert fields['document'].filename == 'отчёт.zip'
    assert fields['document'].data == content
    os.remove(str(path))  # On Windows a file that is still open cannot be removed


def test_message_is_sent_as_urlencoded_form(server, tmp_path):
    text = 'Конвертация: 5 & 6 = 11 + 50% [/b] *done*\nвторая строка'
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_message(text, parse_mode='HTML')

    assert results == [True]
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.path == f'/bot{TOKEN}/sendMessage'
    assert request.headers['Content-Type'] == 'application/x-www-form-urlencoded'
    check_body_framing(request)
    assert parse_qs(request.body.decode('ascii'), keep_blank_values=True, strict_parsing=True) == {
        'chat_id': [CHAT_ID], 'text': [text], 'parse_mode': ['HTML']
    }


def test_long_message_is_sent_as_document(server, tmp_path):
    text = 'строка отчёта\n' * 400  # 5600 characters: longer than Config.MAX_MESSAGE_LENGTH
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_message(text)

    assert results == [True]
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.path == f'/bot{TOKEN}/sendDocument'
    check_body_framing(request)
    fields = parse_multipart(request)
    assert list(fields) == ['chat_id', 'caption', 'parse_mode', 'document']
    assert fields['document'].filename == 'message.txt'
    # The line ends are checked by test_long_message_document_keeps_line_ends
    assert fields['document'].data.replace(b'\r\n', b'\n') == text.encode('utf-8')
    assert fields['caption'].data == text[:1000].encode('utf-8')
    assert not (tmp_path / 'message.txt').exists(), 'the temporary message.txt was not deleted'


@pytest.mark.xfail(
    os.linesep != '\n', raises=AssertionError, strict=True,
    reason="Message.make_doc writes in text mode without newline='': on Windows every LF of the message becomes "
           "CRLF in message.txt, so the document differs from the message (and from its caption)"
)
def test_long_message_document_keeps_line_ends(server, tmp_path):
    text = 'строка отчёта\n' * 400
    tg = make_telegram(server, tmp_path)

    tg.send_message(text)

    assert len(server.requests) == 1
    assert parse_multipart(server.requests[0])['document'].data == text.encode('utf-8')


def test_post_returns_true_and_false_directly(server, tmp_path, capsys):
    """
    TelegramRequests.post itself: True on 200 with and without files, False on a 400 without a retry.
    """
    path = tmp_path / 'report.csv'
    path.write_bytes(b'a;b\r\n1;2\r\n')
    tg = make_telegram(server, tmp_path)

    with open(str(path), 'rb') as file:
        assert tg.requests.post('sendDocument', data={'chat_id': CHAT_ID}, files={'document': file}) is True

    assert tg.requests.post('sendMessage', data={'chat_id': CHAT_ID, 'text': 'ok'}) is True

    server.responses.append(
        (400, 'application/json', b'{"ok":false,"error_code":400,"description":"Bad Request: chat not found"}')
    )
    assert tg.requests.post('sendMessage', data={'chat_id': CHAT_ID, 'text': 'rejected'}) is False

    assert [request.path.rsplit('/', 1)[-1] for request in server.requests] == [
        'sendDocument', 'sendMessage', 'sendMessage'
    ]
    assert parse_multipart(server.requests[0])['document'].data == b'a;b\r\n1;2\r\n'
    assert log_lines(capsys.readouterr().out) == [
        "|WARNING| Telegram rejected 'sendMessage': HTTP 400: Bad Request: chat not found"
    ]


def test_502_html_then_200_resends_identical_body(server, tmp_path, capsys):
    paths, contents = write_files(tmp_path)
    html = (
        '<html><head><title>502 Bad Gateway</title></head><body><center><h1>502 Bad Gateway</h1></center>'
        '<hr><center>nginx [/b] [red] [bold]</center></body></html>'
    )
    server.responses.append((502, 'text/html', html.encode('utf-8')))
    tg = make_telegram(server, tmp_path, max_request_attempts=3)
    results = record_post_results(tg)

    tg.send_media_group(paths, caption='retry')

    assert results == [True]
    assert len(server.requests) == 2
    first, second = server.requests
    check_body_framing(first)
    check_body_framing(second)
    assert first.body == second.body, 'the retry sent a different body'

    fields = parse_multipart(second)
    for name, content in contents.items():
        assert fields[name].data == content, f"{name} arrived damaged on the retry"

    out = capsys.readouterr().out
    assert log_lines(out) == [
        f"|WARNING| Attempt 1/3 to send 'sendMediaGroup' with files: {', '.join(contents)} failed: HTTP 502: {html}"
    ], 'the HTML body is not shown literally'
    assert TOKEN not in out


def test_429_retry_after_then_200(server, tmp_path, capsys):
    server.responses.append((
        429, 'application/json',
        b'{"ok":false,"error_code":429,"description":"Too Many Requests: retry after 0",'
        b'"parameters":{"retry_after":0}}'
    ))
    path = tmp_path / 'report.csv'
    path.write_bytes(b'a;b\r\n')
    tg = make_telegram(server, tmp_path, max_request_attempts=3)
    results = record_post_results(tg)

    started = time.monotonic()
    tg.send_document(str(path), caption='429')
    elapsed = time.monotonic() - started

    assert results == [True]
    assert len(server.requests) == 2
    first, second = server.requests
    assert first.body == second.body
    assert second.started - first.finished >= 1.9, 'the pause after 429 is shorter than retry_after + 2'
    assert elapsed < 10
    assert log_lines(capsys.readouterr().out) == [
        "|WARNING| Attempt 1/3 to send 'sendDocument' with files: report.csv failed: "
        "HTTP 429: Too Many Requests: retry after 0"
    ]


def test_media_group_body_is_streamed_in_blocks(server, big_file, tmp_path, send_calls):
    """
    The multipart body goes to the socket in many small send() calls, so the connect timeout (the socket timeout
    during the upload) limits every block, i.e. the time without progress, and not the whole upload.

    For comparison, requests.post(files=...) sends the whole body with one send() call: one sendall of 3 MB that
    must finish within the socket timeout. That is why TelegramRequests.post builds the body itself.
    The file is read from disk as the blocks are sent, so the body is not held in memory either.
    """
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_media_group([big_file])

    assert results == [True]
    body_calls = [call.size for call in send_calls if not call.headers]
    content_length = int(server.requests[0].headers['Content-Length'])
    assert content_length > BIG_FILE_SIZE
    assert sum(body_calls) == content_length
    assert len(body_calls) > 1, 'the body was sent with one call'
    assert max(body_calls) <= MAX_BLOCK, f"a send() call carried {max(body_calls)} bytes"

    del send_calls[:]
    with open(big_file, 'rb') as file:
        response = requests.post(f"{server.url}/plain", files={'f': file}, timeout=(5, 10))

    assert response.status_code == 200
    plain_calls = [call.size for call in send_calls if not call.headers]
    assert len(plain_calls) == 1
    assert plain_calls[0] >= BIG_FILE_SIZE


def test_slow_but_steady_upload_is_not_cut_by_connect_timeout(slow_server, big_file, tmp_path, send_calls):
    """
    The server reads the 3 MB body at about 600 KB/s (about 5 s) with a 16 KB receive buffer, while the connect
    timeout is 1 s. The upload keeps making progress, so it must succeed with a single attempt. What limits
    the whole upload is max_send_time, 60 s here: see test_document_upload_is_stopped_when_max_send_time_has_passed.

    On Linux a single sendall of the whole body (requests.post(files=...)) is expected to fail here after 1 s: since
    Python 3.5 the socket timeout limits the whole sendall, and the kernel buffers are much smaller than 3 MB.
    On Windows loopback a large send() is accepted by the kernel at once, so this test passes there even without
    block streaming (measured: requests.post(files=...) with timeout=(1, 10) gets 200 after about 5 s);
    test_media_group_body_is_streamed_in_blocks covers that case. With block streaming the send() calls of the
    client follow the server (measured on Windows: about 193 calls spread over 5 s, each under 30 ms).
    """
    tg = make_telegram(slow_server, tmp_path, timeout=(1, 10), max_request_attempts=1)
    results = record_post_results(tg)

    started = time.monotonic()
    tg.send_media_group([big_file])
    elapsed = time.monotonic() - started

    assert results == [True]
    assert len(slow_server.requests) == 1
    request = slow_server.requests[0]
    check_body_framing(request)
    server_read = request.finished - request.started
    assert server_read >= 3, f"the server read the body in {server_read:.1f} s: it did not throttle the upload"

    body_calls = [call for call in send_calls if not call.headers]
    client_upload = body_calls[-1].finished - body_calls[0].started
    longest_call = max(call.finished - call.started for call in body_calls)
    print(
        f"\nslow upload: total {elapsed:.2f} s, server read {server_read:.2f} s, client send() calls "
        f"{client_upload:.2f} s, {len(body_calls)} calls, longest call {longest_call:.3f} s"
    )
    assert longest_call < 1


class TickingClock:
    """
    Stands in for the time module inside the transport: every monotonic() call is one second later than
    the one before, and sleep() does not wait. post() asks for the time before every block of an upload,
    so its time limit passes after about that many blocks, and the test waits for nothing.
    """

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self) -> float:
        self.now += 1
        return self.now

    def sleep(self, seconds) -> None:
        self.sleeps.append(seconds)


def wait_for(condition, timeout=5):
    """
    Waits for what a server thread does after the client has closed the connection.
    """
    limit = time.monotonic() + timeout

    while not condition() and time.monotonic() < limit:
        time.sleep(0.01)

    return condition()


def test_document_upload_is_stopped_when_max_send_time_has_passed(server, big_file, tmp_path, monkeypatch, capsys):
    """
    The whole stack with a file that Document.send opens: the body reads it from disk block by block and hands
    out no block after the time limit. On the clock of the test that is after fewer than 50 of its 193 blocks.
    The connection is closed with a part of the body sent, the result is False and no other attempt is made.
    """
    monkeypatch.setattr(request_module, 'time', TickingClock())
    tg = make_telegram(server, tmp_path, max_send_time=50, max_request_attempts=3)
    results = record_post_results(tg)

    tg.send_document(big_file)

    assert results == [False]
    assert wait_for(lambda: len(server.requests) == 1)
    request = server.requests[0]
    assert 'Transfer-Encoding' not in request.headers
    size = int(request.headers['Content-Length'])
    assert size > BIG_FILE_SIZE

    lines = log_lines(capsys.readouterr().out)
    assert len(lines) == 2, lines
    stopped = re.fullmatch(
        r"\|WARNING\| Attempt 1/3 to send 'sendDocument' with files: report_full\.zip failed: (the upload was "
        r"stopped by the time limit \(max_send_time is 50 s\) at ([\d,]+) of ([\d,]+) bytes)",
        lines[0]
    )
    assert stopped, lines
    uploaded = int(stopped.group(2).replace(',', ''))
    assert int(stopped.group(3).replace(',', '')) == size
    assert 40 * 16384 <= uploaded <= 50 * 16384 and uploaded % 16384 == 0
    assert len(request.body) == uploaded, 'the server did not get exactly the blocks that were handed out'
    assert re.fullmatch(
        r'\|WARNING\| Telegram send failed after 1 attempts / \d+ s: ' + re.escape(stopped.group(1)), lines[1]
    ), lines
    assert len(server.requests) == 1
    os.remove(big_file)  # On Windows a file that is still open cannot be removed


@pytest.fixture
def cp1251_stdout(monkeypatch):
    """
    Returns a function that replaces stdout with one that cannot encode every character, like Windows output
    redirected to a file or a pipe (cp1251), and clears the global console of rich, so a test can check that the
    package never creates it (_log makes a console of its own for every line).
    Call it in the test body: pytest sets its own capture stdout again when the test call starts.
    monkeypatch restores the real stdout and console afterwards.
    """
    def _use():
        stdout = io.TextIOWrapper(io.BytesIO(), encoding='cp1251', newline='')
        monkeypatch.setattr(sys, 'stdout', stdout)
        monkeypatch.setattr(rich, '_console', None)
        return stdout

    return _use


def read_stdout(stdout):
    stdout.flush()
    return log_lines(stdout.buffer.getvalue().decode(stdout.encoding))


def as_shown_in_cp1251(text):
    """
    The text as _log prints it to a cp1251 stdout: characters that cp1251 has not got are backslash-escaped.
    """
    return text.encode('cp1251', 'backslashreplace').decode('cp1251')


UNENCODABLE_BODIES = pytest.mark.parametrize('html', [
    '<html>502 网关错误</html>',
    '<html>502 :x: Bad Gateway</html>',  # ASCII, but rich would print the :x: code as an emoji cp1251 has not got
], ids=['cjk', 'emoji-code'])


@UNENCODABLE_BODIES
def test_unencodable_log_text_does_not_break_media_group(server, tmp_path, cp1251_stdout, html):
    """
    Both attempts get a 502 with a body that the cp1251 stdout cannot show. The send goes on, every line is printed
    with such characters escaped (the Cyrillic file name is cp1251 and stays as is), and the chunk warning of
    MediaGroup that comes after them is printed too.
    """
    server.responses.extend([(502, 'text/html; charset=utf-8', html.encode('utf-8'))] * 2)
    path = write_file(tmp_path / 'отчёт.csv')
    tg = make_telegram(server, tmp_path, max_request_attempts=2)
    stdout = cp1251_stdout()

    tg.send_media_group([path])

    assert len(server.requests) == 2
    shown = as_shown_in_cp1251(f"HTTP 502: {html}")
    lines = read_stdout(stdout)
    assert len(lines) == 4, lines
    assert lines[:2] == [
        f"|WARNING| Attempt {number}/2 to send 'sendMediaGroup' with files: отчёт.csv failed: {shown}"
        for number in (1, 2)
    ]
    assert lines[2].startswith('|WARNING| Telegram send failed after 2 attempts / ')
    assert lines[2].endswith(f" s: {shown}")
    assert lines[3] == '|WARNING| Media group chunk 1/1 was not sent'
    assert rich._console is None, 'the log went through the global console of rich'
    os.remove(path)  # On Windows a file that is still open cannot be removed


@UNENCODABLE_BODIES
def test_unencodable_log_text_does_not_make_post_raise(server, tmp_path, cp1251_stdout, html):
    """
    After a line with characters that stdout cannot encode, the "|INFO| ... via proxy" line of the next attempt is
    printed and the retry gets its 200.
    """
    server.responses.append((502, 'text/html; charset=utf-8', html.encode('utf-8')))
    tg = make_telegram(server, tmp_path, max_request_attempts=2)
    tg.requests.proxies = {'https': 'http://127.0.0.1:9'}  # Not used for the http url: only turns on the INFO print
    stdout = cp1251_stdout()

    assert tg.requests.post('sendMessage', data={'chat_id': CHAT_ID, 'text': 'retry'}) is True

    assert len(server.requests) == 2
    shown = as_shown_in_cp1251(f"HTTP 502: {html}")
    assert read_stdout(stdout) == [
        '|INFO| The message to Telegram will be sent via proxy',
        f"|WARNING| Attempt 1/2 to send 'sendMessage' failed: {shown}",
        '|INFO| The message to Telegram will be sent via proxy',
    ]
    assert rich._console is None, 'the log went through the global console of rich'


def test_out_msg_with_unencodable_text_still_sends_the_message(server, tmp_path, cp1251_stdout):
    """
    out_msg=True echoes the message before sending it. A message that stdout cannot encode is echoed escaped and
    is still sent unchanged.
    """
    text = 'Отчёт 网关 :x: [bold]готов[/bold]'
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)
    stdout = cp1251_stdout()

    tg.send_message(text, out_msg=True)

    assert results == [True]
    assert read_stdout(stdout) == [as_shown_in_cp1251(text)]
    assert len(server.requests) == 1
    assert parse_qs(server.requests[0].body.decode('ascii'), strict_parsing=True)['text'] == [text]


def test_out_msg_echoes_the_message_as_is(server, tmp_path, capsys):
    """
    The echo is the message itself: no rich markup, no emoji codes, a trailing backslash is not doubled.
    """
    text = 'Отчёт [bold]x2t[/bold] :x: [/b] готов: C:\\reports\\'
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_message(text, out_msg=True)

    assert results == [True]
    assert log_lines(capsys.readouterr().out) == [text]
    assert parse_qs(server.requests[0].body.decode('ascii'), strict_parsing=True)['text'] == [text]


@pytest.mark.parametrize('body', [
    '<html>502 :x: Bad Gateway :warning:</html>',
    '<html>[bold red]502[/] Bad Gateway [/b] [link=http://127.0.0.1]nginx[/link]</html>',
    'Bad Gateway: no such folder C:\\nginx\\',
], ids=['emoji-codes', 'markup', 'trailing-backslash'])
def test_502_body_is_shown_literally(server, tmp_path, capsys, body):
    """
    The body of an error response is printed as is: :x: does not become an emoji, [bold] is not markup, an unmatched
    [/b] does not break the print, and a trailing backslash is not doubled.
    """
    server.responses.append((502, 'text/html', body.encode('utf-8')))
    tg = make_telegram(server, tmp_path)

    assert tg.requests.post('sendMessage', data={'chat_id': CHAT_ID, 'text': 'retry'}) is True

    out = capsys.readouterr().out
    assert log_lines(out) == [f"|WARNING| Attempt 1/2 to send 'sendMessage' failed: HTTP 502: {body}"]
    assert '\u274c' not in out and '\u26a0' not in out


def test_message_text_that_cannot_be_encoded_is_not_sent(server, tmp_path, capsys):
    """
    A lone surrogate cannot be encoded to UTF-8. post() finds it while it prepares the body, before it connects:
    nothing reaches the server, there is no retry, and the log says what could not be prepared.
    """
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_message('отчёт \ud800 готов')

    assert results == [False]
    assert server.requests == []
    lines = log_lines(capsys.readouterr().out)
    assert len(lines) == 1, lines
    assert lines[0].startswith("|WARNING| Unable to prepare 'sendMessage': UnicodeEncodeError: ")
    assert 'surrogates not allowed' in lines[0]


def test_document_caption_that_cannot_be_encoded_is_not_sent(server, tmp_path, capsys):
    path = write_file(tmp_path / 'report.csv')
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_document(path, caption='отчёт \udcff')

    assert results == [False]
    assert server.requests == []
    lines = log_lines(capsys.readouterr().out)
    assert len(lines) == 1, lines
    assert lines[0].startswith(
        "|WARNING| Unable to prepare 'sendDocument' with files: report.csv: UnicodeEncodeError: "
    )
    assert 'surrogates not allowed' in lines[0]
    os.remove(path)  # On Windows a file that is still open cannot be removed


@pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
def test_redirect_is_not_followed(server, tmp_path, post_calls, capsys, status):
    """
    The Bot API never redirects. A 3xx with a valid Location on the same server is rejected like a 4xx: one request,
    False, no retry. A followed redirect would reach the server as a request to /followed (after a 307 or 308 with
    the whole upload again).
    """
    path = write_file(tmp_path / 'report.csv')
    moved = (status, 'text/html', b'<html>Moved</html>', [('Location', f'{server.url}/followed')])
    server.responses.extend([moved] * 2)
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_message('report')
    tg.send_media_group([path])

    assert results == [False, False]
    assert [request.path for request in server.requests] == [MESSAGE_PATH, MEDIA_GROUP_PATH]
    assert [call.allow_redirects for call in post_calls] == [False, False]
    assert log_lines(capsys.readouterr().out) == [
        f"|WARNING| Telegram rejected 'sendMessage': HTTP {status}: <html>Moved</html>",
        f"|WARNING| Telegram rejected 'sendMediaGroup' with files: report.csv: HTTP {status}: <html>Moved</html>",
        '|WARNING| Media group chunk 1/1 was not sent',
    ]
    os.remove(path)  # On Windows a file that is still open cannot be removed


BROKEN_LOCATIONS = pytest.mark.parametrize('location', [
    'http://[oops/',  # urllib cannot parse it: ValueError 'Invalid IPv6 URL'
    '/\xff\xfe',  # The raw bytes FF FE: requests decodes a Location as UTF-8 and gets UnicodeDecodeError
], ids=['bad-ipv6-host', 'non-utf8-bytes'])


def redirect_to(location):
    return 302, 'text/html', b'<html>Found</html>', [('Location', location)]


@BROKEN_LOCATIONS
def test_server_sends_broken_location_byte_for_byte(server, location):
    """
    Checks the test server: the Location header reaches the client exactly as given.
    """
    server.responses.append(redirect_to(location))

    with socket.create_connection(('127.0.0.1', server.port), timeout=5) as connection:
        connection.sendall(b'POST /raw HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\n\r\n')
        answer = b''
        while True:
            block = connection.recv(65536)
            if not block:
                break
            answer += block

    assert answer.startswith(b'HTTP/1.1 302 ')
    assert b'\r\nLocation: ' + location.encode('latin-1') + b'\r\n' in answer


@BROKEN_LOCATIONS
def test_redirect_with_broken_location_does_not_raise(server, tmp_path, post_calls, capsys, location):
    """
    requests reads the Location even with allow_redirects=False (it prepares Response.next) and raises ValueError
    on these. send_message and send_media_group must still finish without raising, post() must return False, and
    the Location must never be requested.
    """
    path = write_file(tmp_path / 'report.csv')
    server.responses.extend([redirect_to(location)] * 4)
    tg = make_telegram(server, tmp_path)  # max_request_attempts=2
    results = record_post_results(tg)

    tg.send_message('report')
    tg.send_media_group([path])

    assert results == [False, False]
    paths = [request.path for request in server.requests]
    assert set(paths) == {MESSAGE_PATH, MEDIA_GROUP_PATH}, f"a redirect was followed: {paths}"
    assert paths == sorted(paths, key=[MESSAGE_PATH, MEDIA_GROUP_PATH].index)
    assert paths.count(MESSAGE_PATH) <= 2 and paths.count(MEDIA_GROUP_PATH) <= 2
    assert len(post_calls) == len(paths)
    assert all(call.allow_redirects is False for call in post_calls)
    out = capsys.readouterr().out
    assert log_lines(out)[-1] == '|WARNING| Media group chunk 1/1 was not sent'
    assert 'Traceback' not in out and TOKEN not in out
    os.remove(path)  # On Windows a file that is still open cannot be removed


@BROKEN_LOCATIONS
def test_redirect_with_broken_location_is_sent_once(server, tmp_path, capsys, location):
    """
    requests raises ValueError on a Location it cannot parse (it prepares Response.next even with
    allow_redirects=False). post() does not retry a ValueError, so each 3xx is requested once.
    """
    path = write_file(tmp_path / 'report.csv')
    server.responses.extend([redirect_to(location)] * 4)
    tg = make_telegram(server, tmp_path)  # max_request_attempts=2
    results = record_post_results(tg)

    tg.send_message('report')
    tg.send_media_group([path])

    assert results == [False, False]
    assert [request.path for request in server.requests] == [MESSAGE_PATH, MEDIA_GROUP_PATH]
    lines = log_lines(capsys.readouterr().out)
    assert len(lines) == 3, lines
    assert lines[0].startswith("|WARNING| Unable to send 'sendMessage': ")
    assert lines[1].startswith("|WARNING| Unable to send 'sendMediaGroup' with files: report.csv: ")
    assert lines[2] == '|WARNING| Media group chunk 1/1 was not sent'
    os.remove(path)  # On Windows a file that is still open cannot be removed


def test_media_group_failed_chunk_is_skipped_and_next_chunk_is_sent(server, tmp_path, capsys):
    """
    11 files go as two media groups, of 10 and of 1. Telegram rejects the first one: it is not retried, and the
    second one is still sent.
    """
    names = [f'file_{number:02}.txt' for number in range(11)]
    paths = [write_file(tmp_path / name, name.encode('ascii')) for name in names]
    server.responses.append(
        (400, 'application/json', b'{"ok":false,"error_code":400,"description":"Bad Request: wrong file"}')
    )
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_media_group(paths, caption='nightly')

    assert results == [False, True]
    assert [request.path for request in server.requests] == [MEDIA_GROUP_PATH] * 2
    first, second = (parse_multipart(request) for request in server.requests)
    assert list(first) == ['chat_id', 'media'] + names[:10]
    assert list(second) == ['chat_id', 'media', names[10]]
    assert second[names[10]].data == names[10].encode('ascii')
    assert log_lines(capsys.readouterr().out) == [
        f"|WARNING| Telegram rejected 'sendMediaGroup' with files: {', '.join(names[:10])}: "
        "HTTP 400: Bad Request: wrong file",
        '|WARNING| Media group chunk 1/2 was not sent',
    ]

    for path in paths:
        os.remove(path)  # On Windows a file that is still open cannot be removed


@pytest.mark.xfail(
    raises=AssertionError, strict=True,
    reason='MediaGroup keys the files by basename: of two files named report.csv only the second one is uploaded, '
           'and both media items point to it'
)
def test_media_group_sends_files_with_the_same_name(server, tmp_path):
    paths = [write_file(tmp_path / folder / 'report.csv', folder.encode('ascii')) for folder in ('first', 'second')]
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    tg.send_media_group(paths)

    assert results == [True]
    fields = parse_multipart(server.requests[0])
    media = json.loads(fields['media'].data.decode('utf-8'))
    attached = [item['media'][len('attach://'):] for item in media]
    assert len(set(attached)) == 2, f"both media items point to {attached}"
    assert [fields[name].data for name in attached] == [b'first', b'second']


@pytest.mark.xfail(
    raises=AssertionError, strict=True,
    reason='Telegram.send_media_group does not pass its tmp_dir: MediaGroup makes Message(requests) with the '
           'default tmp_dir (the system temp dir), so full_caption.txt is written there'
)
def test_media_group_writes_full_caption_file_to_tmp_dir(server, tmp_path, default_tmp, made_docs):
    tg_tmp = tmp_path / 'tg_tmp'
    tg_tmp.mkdir()
    path = write_file(tmp_path / 'report.csv')
    tg = make_telegram(server, tmp_path, tmp_dir=str(tg_tmp))
    results = record_post_results(tg)

    tg.send_media_group([path], caption='c' * 1001)

    assert results == [True]
    assert 'full_caption.txt' in parse_multipart(server.requests[0])
    assert made_docs == [os.path.join(str(tg_tmp), 'full_caption.txt')]


@pytest.mark.xfail(
    raises=AssertionError, strict=True,
    reason='MediaGroup.send never deletes full_caption.txt, while Message.send deletes its message.txt'
)
def test_media_group_deletes_full_caption_file_after_sending(server, tmp_path, default_tmp, made_docs):
    tg_tmp = tmp_path / 'tg_tmp'
    tg_tmp.mkdir()
    path = write_file(tmp_path / 'report.csv')
    tg = make_telegram(server, tmp_path, tmp_dir=str(tg_tmp))
    results = record_post_results(tg)

    tg.send_media_group([path], caption='c' * 1001)

    assert results == [True]
    assert len(made_docs) == 1
    assert not os.path.exists(made_docs[0]), f"{made_docs[0]} is left behind"


@pytest.mark.xfail(
    raises=AssertionError, strict=True,
    reason='Document.prepare never compresses a file: "not isdir(path) or ..." returns every file as is, so a file '
           'over MAX_DOCUMENT_SIZE is uploaded uncompressed'
)
def test_document_over_max_size_is_sent_as_zip(server, tmp_path, monkeypatch):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 1024)
    tg_tmp = tmp_path / 'tg_tmp'
    tg_tmp.mkdir()
    content = b'x2t: converted\n' * 512
    path = write_file(tmp_path / 'x2t.log', content)
    tg = make_telegram(server, tmp_path, tmp_dir=str(tg_tmp))
    results = record_post_results(tg)

    tg.send_document(path)

    assert results == [True]
    document = parse_multipart(server.requests[0])['document']
    assert document.filename == 'x2t.log.zip'
    with zipfile.ZipFile(io.BytesIO(document.data)) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == {'x2t.log': content}
