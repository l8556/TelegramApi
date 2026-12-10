# -*- coding: utf-8 -*-
"""
Integration checks against a real HTTP server on 127.0.0.1.

The whole stack runs: Telegram(...) -> TelegramRequests.post -> requests -> urllib3 -> socket. The server records
every request (path, headers, raw body, read time) and answers from a script of responses, 200 {"ok":true} by
default. Nothing leaves the machine.

The log lines of the package are printed by telegram.utils.log.log (TelegramRequests._log gives them to it)
without wrapping, so the checks compare whole lines of the captured output.

The file takes about 10 s: the 429 check waits retry_after + 2 s and the slow upload check about 5 s.
"""
import http.client
import io
import json
import os
import re
import socket
import socketserver
import sys
import tempfile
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
from conftest import TOKEN, CHAT_ID, REAL_GET_PROXIES
from telegram import Proxy, ProxyFile, Telegram
from telegram.config import Config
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
def system_tmp(tmp_path, monkeypatch):
    """
    Points the system temp dir of the tempfile module to a directory of the test: a file that the code writes
    there stays inside the test directory and is seen by the test.
    """
    path = tmp_path / 'system_tmp'
    path.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(path))
    return path


def make_telegram(server, tmp_path, **kwargs):
    """
    Returns a Telegram whose Bot API is the local server: its address is given as api_host.
    """
    params = dict(
        token=TOKEN, chat_id=CHAT_ID, tmp_dir=str(tmp_path),
        timeout=(5, 10), max_request_attempts=2, interval=0, max_send_time=60, api_host=server.url
    )
    params.update(kwargs)
    return Telegram(**params)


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


def media_of(request):
    """
    Returns the media items of a sendMediaGroup request: the JSON list of its 'media' field.
    """
    return json.loads(parse_multipart(request)['media'].data.decode('utf-8'))


def group_files(request):
    """
    Returns the files of a sendMediaGroup request as [(file name, content), ...], in the order of its media items.
    The files must be keyed by their position in the request, file0, file1, ..., and every media item must point
    to the file of its own position: a name of a file on disk is never a key.
    """
    fields = parse_multipart(request)
    keys = [f'file{number}' for number in range(len(fields) - 2)]
    assert list(fields) == ['chat_id', 'media'] + keys
    assert fields['chat_id'].filename is None and fields['chat_id'].data == CHAT_ID.encode('ascii')
    assert [item['media'] for item in media_of(request)] == [f'attach://{key}' for key in keys]
    return [(fields[key].filename, fields[key].data) for key in keys]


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

    assert tg.send_media_group(paths, caption=caption) is True

    assert results == [True]
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.method == 'POST'
    assert request.path == f'/bot{TOKEN}/sendMediaGroup'
    check_body_framing(request)

    files = group_files(request)
    assert [name for name, content in files] == list(contents)
    for name, content in files:
        assert content == contents[name], f"{name} arrived damaged"

    assert media_of(request) == [
        {'type': 'document', 'media': 'attach://file0'},
        {'type': 'document', 'media': 'attach://file1'},
        {'type': 'document', 'media': 'attach://file2', 'caption': caption, 'parse_mode': 'Markdown'},
    ]
    assert tg.last_error is None

    for path in paths:
        os.remove(path)  # On Windows a file that is still open cannot be removed


def test_media_group_long_caption_sends_full_caption_file(server, tmp_path, system_tmp, monkeypatch):
    """
    A caption over 1000 characters with documents: the whole caption is the last document of the group,
    full_caption.txt, and the caption of the group is its first 1000 characters, as plain text.
    The file is uploaded from memory: it is not written into tmp_dir or into the system temp directory,
    and a full_caption.txt that another run left in tmp_dir is neither sent nor replaced nor deleted.
    """
    monkeypatch.setattr(Message, 'make_doc', lambda *args, **kwargs: pytest.fail('make_doc was called'))
    tg_tmp = tmp_path / 'tg_tmp'
    write_file(tg_tmp / 'full_caption.txt', b'the caption of another run')
    content = 'файл;статус\r\n'.encode('utf-8') * 100
    path = write_file(tmp_path / 'report.csv', content)
    caption = 'Длинная подпись [/b] *x2t_7.6\r\n' * 100
    tg = make_telegram(server, tmp_path, tmp_dir=str(tg_tmp))
    results = record_post_results(tg)

    assert tg.send_media_group([path], caption=caption) is True

    assert results == [True]
    assert len(server.requests) == 1
    check_body_framing(server.requests[0])
    assert group_files(server.requests[0]) == [('report.csv', content), ('full_caption.txt', caption.encode('utf-8'))]
    assert media_of(server.requests[0]) == [
        {'type': 'document', 'media': 'attach://file0'},
        {'type': 'document', 'media': 'attach://file1', 'caption': caption[:1000]},
    ]
    assert os.listdir(str(tg_tmp)) == ['full_caption.txt']
    assert (tg_tmp / 'full_caption.txt').read_bytes() == b'the caption of another run'
    assert os.listdir(str(system_tmp)) == []
    assert tg.last_error is None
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
    """
    A message over Config.MAX_MESSAGE_LENGTH goes as the document message.txt, uploaded from memory: nothing is
    written to tmp_dir. Its caption is the start of the message as plain text, so the request has no parse_mode.
    """
    text = 'строка *отчёта_1\n' * 400  # 6800 characters: longer than Config.MAX_MESSAGE_LENGTH
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    assert tg.send_message(text) is True

    assert results == [True]
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.path == f'/bot{TOKEN}/sendDocument'
    check_body_framing(request)
    fields = parse_multipart(request)
    assert list(fields) == ['chat_id', 'caption', 'document']
    assert fields['document'].filename == 'message.txt'
    assert fields['document'].data == text.encode('utf-8')
    assert fields['caption'].data == text[:1000].encode('utf-8')
    assert os.listdir(str(tmp_path)) == [], 'the message was written to tmp_dir'


@pytest.mark.parametrize('newline', ['\n', '\r\n'], ids=['LF', 'CRLF'])
def test_long_message_document_keeps_line_ends(server, tmp_path, newline):
    """
    The document has the bytes of the message: on Windows an LF of the message is not sent as CRLF.
    """
    text = ('строка отчёта' + newline) * 400
    tg = make_telegram(server, tmp_path)

    assert tg.send_message(text) is True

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

    files = group_files(second)
    assert [name for name, content in files] == list(contents)
    for name, content in files:
        assert content == contents[name], f"{name} arrived damaged on the retry"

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
    on these, so post() takes the header from the answer first. send_message and send_media_group must finish
    without raising, post() must return False, and the Location must never be requested.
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
    allow_redirects=False). It does not see the Location: post() takes the header from the answer first.
    So the answer is a 3xx like any other one: it is rejected with its status and requested once.
    """
    path = write_file(tmp_path / 'report.csv')
    server.responses.extend([redirect_to(location)] * 4)
    tg = make_telegram(server, tmp_path)  # max_request_attempts=2
    results = record_post_results(tg)

    tg.send_message('report')
    tg.send_media_group([path])

    assert results == [False, False]
    assert [request.path for request in server.requests] == [MESSAGE_PATH, MEDIA_GROUP_PATH]
    assert log_lines(capsys.readouterr().out) == [
        "|WARNING| Telegram rejected 'sendMessage': HTTP 302: <html>Found</html>",
        "|WARNING| Telegram rejected 'sendMediaGroup' with files: report.csv: HTTP 302: <html>Found</html>",
        '|WARNING| Media group chunk 1/1 was not sent',
    ]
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

    assert tg.send_media_group(paths, caption='nightly') is False

    assert results == [False, True]
    assert [request.path for request in server.requests] == [MEDIA_GROUP_PATH] * 2
    first, second = (group_files(request) for request in server.requests)
    assert first == [(name, name.encode('ascii')) for name in names[:10]]
    assert second == [(names[10], names[10].encode('ascii'))]
    assert [media_of(request)[-1]['caption'] for request in server.requests] == ['nightly', 'nightly']
    assert log_lines(capsys.readouterr().out) == [
        f"|WARNING| Telegram rejected 'sendMediaGroup' with files: {', '.join(names[:10])}: "
        "HTTP 400: Bad Request: wrong file",
        '|WARNING| Media group chunk 1/2 was not sent',
    ]
    assert tg.last_error == 'Media group chunk 1/2 was not sent: HTTP 400: Bad Request: wrong file'

    for path in paths:
        os.remove(path)  # On Windows a file that is still open cannot be removed


def test_media_group_sends_files_with_the_same_name(server, tmp_path):
    """
    Two reports with the same name from two folders: both are uploaded, each under its name and with its own
    content, and each media item points to its own file.
    """
    paths = [write_file(tmp_path / folder / 'report.csv', folder.encode('ascii')) for folder in ('first', 'second')]
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    assert tg.send_media_group(paths, caption='two reports') is True

    assert results == [True]
    assert len(server.requests) == 1
    assert group_files(server.requests[0]) == [('report.csv', b'first'), ('report.csv', b'second')]
    assert media_of(server.requests[0]) == [
        {'type': 'document', 'media': 'attach://file0'},
        {'type': 'document', 'media': 'attach://file1', 'caption': 'two reports', 'parse_mode': 'Markdown'},
    ]


def unzip(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def test_document_over_max_size_is_sent_as_zip(server, tmp_path, monkeypatch):
    """
    The archive is written into a private directory inside tmp_dir, streamed from there, and the directory
    is removed after the send.
    """
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 1024)
    tg_tmp = tmp_path / 'tg_tmp'
    tg_tmp.mkdir()
    content = b'x2t: converted\n' * 512
    path = write_file(tmp_path / 'x2t.log', content)
    tg = make_telegram(server, tmp_path, tmp_dir=str(tg_tmp))
    results = record_post_results(tg)

    assert tg.send_document(path) is True

    assert results == [True]
    check_body_framing(server.requests[0])
    document = parse_multipart(server.requests[0])['document']
    assert document.filename == 'x2t.log.zip'
    assert unzip(document.data) == {'x2t.log': content}
    assert os.listdir(str(tg_tmp)) == [], 'the archive was left in tmp_dir'


def test_directory_is_sent_as_zip(server, tmp_path):
    """
    A directory cannot be uploaded: it goes as <name>.zip. A 502 comes first, so the archive is uploaded twice
    and must still be there for the retry. Afterwards nothing is left in tmp_dir.
    """
    contents = {'summary.csv': b'file;status\r\n', 'logs/x2t.log': os.urandom(200 * 1024)}
    for name, content in contents.items():
        write_file(tmp_path / 'reports' / name, content)
    tg_tmp = tmp_path / 'tg_tmp'
    tg_tmp.mkdir()
    server.responses.append((502, 'text/html', b'<html>502 Bad Gateway</html>'))
    tg = make_telegram(server, tmp_path, tmp_dir=str(tg_tmp))

    assert tg.send_document(str(tmp_path / 'reports'), caption='reports') is True

    assert [request.path for request in server.requests] == [f'/bot{TOKEN}/sendDocument'] * 2
    assert server.requests[0].body == server.requests[1].body
    document = parse_multipart(server.requests[1])['document']
    assert document.filename == 'reports.zip'
    assert unzip(document.data) == contents
    assert os.listdir(str(tg_tmp)) == [], 'the archive was left in tmp_dir'
    assert tg.last_error is None


@pytest.mark.parametrize('kind, reason', [('missing', 'the file does not exist'), ('empty', 'the file is empty')])
def test_file_that_cannot_be_sent_is_skipped_without_a_request(server, tmp_path, capsys, kind, reason):
    """
    send_document of a file that is missing or empty does not raise and does not ask Telegram, which would
    refuse an empty file: one line names the file, the result is False and last_error has the reason.
    """
    path = tmp_path / 'errors.log'
    if kind == 'empty':
        path.write_bytes(b'')
    tg = make_telegram(server, tmp_path)

    assert tg.send_document(str(path), caption='errors') is False

    assert server.requests == []
    assert log_lines(capsys.readouterr().out) == [f"|WARNING| File skipped: {path}: {reason}"]
    assert tg.last_error == f"File skipped: {path}: {reason}"


PARSE_ERROR_BODY = (
    b'{"ok":false,"error_code":400,"description":"Bad Request: can\'t parse entities: '
    b'Can\'t find end of the entity starting at byte offset 3"}'
)
PARSE_ERROR = "HTTP 400: Bad Request: can't parse entities: Can't find end of the entity starting at byte offset 3"


def test_message_that_telegram_cannot_parse_is_sent_again_as_plain_text(server, tmp_path, capsys):
    """
    The default parse mode is Markdown, and 'Bug_12345.docx' has a '_' without its pair: the Bot API answers
    400 "can't parse entities". The same text is then sent once more without parse_mode and arrives.
    """
    text = 'Bug_12345.docx: conversion failed & 50% done'
    server.responses.append((400, 'application/json', PARSE_ERROR_BODY))
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    assert tg.send_message(text) is True

    assert results == [False, True]
    assert [request.path for request in server.requests] == [MESSAGE_PATH] * 2
    assert [
        parse_qs(request.body.decode('ascii'), keep_blank_values=True, strict_parsing=True)
        for request in server.requests
    ] == [
        {'chat_id': [CHAT_ID], 'text': [text], 'parse_mode': ['Markdown']},
        {'chat_id': [CHAT_ID], 'text': [text]},
    ]
    assert log_lines(capsys.readouterr().out) == [
        f"|WARNING| Telegram rejected 'sendMessage': {PARSE_ERROR}",
        "|WARNING| Telegram could not parse the markup of the text: 'sendMessage' is sent again as plain text",
    ]
    assert tg.last_error is None


def test_document_whose_caption_telegram_cannot_parse_is_sent_again_as_plain_text(server, tmp_path, capsys):
    """
    The file is opened once and uploaded whole with both requests: the second request differs only in that it
    has no parse_mode field.
    """
    content = os.urandom(300 * 1024)
    path = write_file(tmp_path / 'full_report.csv', content)
    server.responses.append((400, 'application/json', PARSE_ERROR_BODY))
    tg = make_telegram(server, tmp_path)

    assert tg.send_document(path, caption='full_report.csv: 3 files failed') is True

    assert [request.path for request in server.requests] == [f'/bot{TOKEN}/sendDocument'] * 2
    first, second = (parse_multipart(request) for request in server.requests)
    assert list(first) == ['chat_id', 'caption', 'parse_mode', 'document']
    assert list(second) == ['chat_id', 'caption', 'document']
    assert first['parse_mode'].data == b'Markdown'
    for fields in (first, second):
        assert fields['caption'].data == b'full_report.csv: 3 files failed'
        assert fields['document'].filename == 'full_report.csv'
        assert fields['document'].data == content
    assert log_lines(capsys.readouterr().out) == [
        f"|WARNING| Telegram rejected 'sendDocument' with files: full_report.csv: {PARSE_ERROR}",
        "|WARNING| Telegram could not parse the markup of the text: 'sendDocument' is sent again as plain text",
    ]
    assert tg.last_error is None
    os.remove(path)  # On Windows a file that is still open cannot be removed


def test_plain_text_is_sent_without_parse_mode(server, tmp_path):
    text = 'Failed: test_login.docx *'
    path = write_file(tmp_path / 'report.csv')
    tg = make_telegram(server, tmp_path)

    assert tg.send_message(text, parse_mode='') is True
    assert tg.send_document(path, caption=text, parse_mode='') is True

    message, document = server.requests
    assert parse_qs(message.body.decode('ascii'), strict_parsing=True) == {'chat_id': [CHAT_ID], 'text': [text]}
    assert list(parse_multipart(document)) == ['chat_id', 'caption', 'document']


def test_send_returns_false_and_last_error_tells_why(server, tmp_path, capsys):
    """
    The public methods return what post() found out, and last_error keeps the reason until the next send.
    """
    path = write_file(tmp_path / 'report.csv')
    refusal = (400, 'application/json', b'{"ok":false,"error_code":400,"description":"Bad Request: chat not found"}')
    server.responses.extend([refusal, refusal])
    tg = make_telegram(server, tmp_path)
    assert tg.is_configured is True and tg.last_error is None

    assert tg.send_message('report') is False
    assert tg.last_error == 'HTTP 400: Bad Request: chat not found'

    assert tg.send_document(path, caption='report') is False
    assert tg.last_error == 'HTTP 400: Bad Request: chat not found'

    assert tg.send_message('report') is True
    assert tg.last_error is None

    assert len(server.requests) == 3
    assert log_lines(capsys.readouterr().out) == [
        "|WARNING| Telegram rejected 'sendMessage': HTTP 400: Bad Request: chat not found",
        "|WARNING| Telegram rejected 'sendDocument' with files: report.csv: HTTP 400: Bad Request: chat not found",
    ]


def test_api_host_of_config_is_used_by_a_telegram_made_after_it_was_set(server, tmp_path, monkeypatch):
    """
    Config.API_HOST is read when the object is created: pointing it at a local server is enough, and the token
    does not go to the address that Config had at import.
    """
    monkeypatch.setattr(request_module.Config, 'API_HOST', server.url + '/')
    tg = Telegram(token=TOKEN, chat_id=CHAT_ID, tmp_dir=str(tmp_path), timeout=(5, 10), interval=0)

    assert tg.send_message('report') is True

    assert [request.path for request in server.requests] == [MESSAGE_PATH]


@pytest.fixture
def proxy_server(tmp_path, monkeypatch):
    """
    A second local server, which stands in for a proxy and for the API host that the proxy check asks.
    Telegram() gets its real proxy wiring back (the conftest replaces it): it looks for the default proxy
    file, which is in tmp_path and does not exist until a test writes it, and checks the proxy.

    :return: The server. Its `proxy_file` is the path of the default proxy file.
    """
    srv = LocalServer()
    srv.proxy_file = tmp_path / 'home' / '.telegram' / 'proxy.json'
    monkeypatch.setattr(request_module.TelegramRequests, '_get_proxies', REAL_GET_PROXIES)
    monkeypatch.setattr(ProxyFile, '_default_proxy_file', str(srv.proxy_file))
    monkeypatch.setattr(request_module.Config, 'API_HOST', srv.url)
    try:
        yield srv
    finally:
        srv.close()


def test_request_to_a_local_api_host_does_not_go_to_the_proxy_of_the_default_file(
        server, proxy_server, tmp_path, capsys
):
    """
    The machine has ~/.telegram/proxy.json with the proxy that reaches Telegram, and the Bot API server is
    a local one, given as api_host. The request, which has the token in its url, goes to that server:
    the proxy gets nothing, not even the request of its check.
    """
    config = {'login': 'user', 'password': 'proxy-password', 'ip': '127.0.0.1', 'port': proxy_server.port}
    write_file(proxy_server.proxy_file, json.dumps(config).encode('utf-8'))
    tg = make_telegram(server, tmp_path)

    assert tg.send_message('report') is True

    assert [request.path for request in server.requests] == [MESSAGE_PATH]
    assert proxy_server.requests == []
    assert tg.requests.proxies == {}
    assert log_lines(capsys.readouterr().out) == []


def test_request_to_a_local_api_host_goes_through_a_proxy_that_is_given(server, proxy_server, tmp_path, capsys):
    """
    A Proxy object is in force for any api_host: the proxy gets the request of its check and the message.
    """
    tg = make_telegram(server, tmp_path, proxy=Proxy(None, None, '127.0.0.1', proxy_server.port))

    assert tg.send_message('report') is True

    assert [request.path for request in proxy_server.requests] == [proxy_server.url + '/', server.url + MESSAGE_PATH]
    assert server.requests == []
    assert log_lines(capsys.readouterr().out) == ['|INFO| The message to Telegram will be sent via proxy']


def test_media_group_of_25_paths_with_a_missing_and_an_empty_file(server, tmp_path, capsys):
    """
    25 paths of a nightly report, one of which was never written and one of which is empty. The 23 files that
    can be sent go as three requests of 10, 10 and 3, each file once and each request with the caption on its
    last item. Each of the two other paths has one line, nothing is raised and the result is False.
    """
    names = [f'report_{number:02}.csv' for number in range(25)]
    contents = {name: f'{name};ok\r\n'.encode('ascii') * (number + 1) for number, name in enumerate(names)}
    contents[names[18]] = b''
    paths = [str(tmp_path / 'reports' / name) for name in names]
    for name in names:
        if name != names[7]:
            write_file(tmp_path / 'reports' / name, contents[name])
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    assert tg.send_media_group(paths, caption='nightly: 23 of 25') is False

    sent = [name for name in names if name not in (names[7], names[18])]
    assert results == [True, True, True]
    assert [request.path for request in server.requests] == [MEDIA_GROUP_PATH] * 3
    chunks = [group_files(request) for request in server.requests]
    assert [len(chunk) for chunk in chunks] == [10, 10, 3]
    assert [file for chunk in chunks for file in chunk] == [(name, contents[name]) for name in sent]
    for request in server.requests:
        check_body_framing(request)
        media = media_of(request)
        assert [sorted(item) for item in media[:-1]] == [['media', 'type']] * (len(media) - 1)
        assert all(item['type'] == 'document' for item in media)
        assert (media[-1]['caption'], media[-1]['parse_mode']) == ('nightly: 23 of 25', 'Markdown')
    reasons = [
        f"File skipped: {paths[7]}: the file does not exist",
        f"File skipped: {paths[18]}: the file is empty",
    ]
    assert log_lines(capsys.readouterr().out) == [f"|WARNING| {reason}" for reason in reasons]
    assert tg.last_error == '; '.join(reasons)

    for path in paths:
        if os.path.exists(path):
            os.remove(path)  # On Windows a file that is still open cannot be removed


def test_media_group_of_three_files_of_20_mb_is_two_requests(server, tmp_path, monkeypatch):
    """
    Three archives of 20 MB each are 60 MB in one request, and Telegram refuses a request over 50 MB.
    The sizes are patched instead of writing 60 MB: the first two files fit Config.MAX_MEDIA_GROUP_SIZE
    and go together, the third one goes with a second request. The bodies carry the real content of the files.
    """
    contents = {name: os.urandom(4096) for name in ('docx.zip', 'xlsx.zip', 'pptx.zip')}
    paths = [write_file(tmp_path / name, content) for name, content in contents.items()]
    real_getsize = os.path.getsize
    monkeypatch.setattr(os.path, 'getsize', lambda path: 20_000_000 if path in paths else real_getsize(path))
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    assert Config.MAX_MEDIA_GROUP_SIZE == 45_000_000
    assert tg.send_media_group(paths, caption='archives') is True

    assert results == [True, True]
    first, second = server.requests
    check_body_framing(first)
    check_body_framing(second)
    assert group_files(first) == list(contents.items())[:2]
    assert group_files(second) == list(contents.items())[2:]
    assert [media_of(request)[-1]['caption'] for request in server.requests] == ['archives', 'archives']
    assert tg.last_error is None


@pytest.mark.parametrize('media_type', ['photo', 'video', 'audio'])
def test_media_group_long_caption_of_photos_is_sent_after_the_album_as_a_document(
        server, tmp_path, system_tmp, capsys, media_type
):
    """
    A text file cannot be a photo, and a document cannot be in one album with photos: Telegram would refuse
    the whole request. With a media type other than 'document' the album has only the files and the start of
    the caption, and the whole caption follows as full_caption.txt with a sendDocument request of its own.
    Nothing is written to disk for it.
    """
    tg_tmp = tmp_path / 'tg_tmp'
    tg_tmp.mkdir()
    contents = {f'page_{number}.png': os.urandom(1024) for number in range(11)}
    paths = [write_file(tmp_path / name, content) for name, content in contents.items()]
    caption = '*Отчёт* сравнения_страниц\n' * 60
    tg = make_telegram(server, tmp_path, tmp_dir=str(tg_tmp))
    results = record_post_results(tg)

    assert tg.send_media_group(paths, caption, media_type) is True

    assert results == [True, True, True]
    assert [request.path for request in server.requests] == [MEDIA_GROUP_PATH] * 2 + [f'/bot{TOKEN}/sendDocument']
    first, second, document = server.requests
    assert group_files(first) + group_files(second) == list(contents.items())
    assert len(group_files(first)) == 10
    for request in (first, second):
        media = media_of(request)
        assert all(item['type'] == media_type for item in media)
        assert [sorted(item) for item in media[:-1]] == [['media', 'type']] * (len(media) - 1)
        assert sorted(media[-1]) == ['caption', 'media', 'type']
        assert media[-1]['caption'] == caption[:1000]
    fields = parse_multipart(document)
    assert list(fields) == ['chat_id', 'caption', 'document']
    assert fields['caption'].data == b''
    assert fields['document'].filename == 'full_caption.txt'
    assert fields['document'].data == caption.encode('utf-8')
    assert os.listdir(str(tg_tmp)) == [] and os.listdir(str(system_tmp)) == []
    assert capsys.readouterr().out == ''
    assert tg.last_error is None


def test_media_group_with_a_directory_sends_its_archive_and_removes_it(server, tmp_path, system_tmp):
    """
    A directory among the files of a group goes as <name>.zip. The archive is written into a private directory
    inside tmp_dir, is still there for the second attempt after a 502, and nothing is left when the send is over.
    """
    contents = {'summary.csv': b'file;status\r\n', 'logs/x2t.log': os.urandom(100 * 1024)}
    for name, content in contents.items():
        write_file(tmp_path / 'reports' / name, content)
    path = write_file(tmp_path / 'errors.log', b'no errors\n')
    tg_tmp = tmp_path / 'tg_tmp'
    tg_tmp.mkdir()
    server.responses.append((502, 'text/html', b'<html>502 Bad Gateway</html>'))
    tg = make_telegram(server, tmp_path, tmp_dir=str(tg_tmp))

    assert tg.send_media_group([str(tmp_path / 'reports'), path], caption='reports') is True

    assert [request.path for request in server.requests] == [MEDIA_GROUP_PATH] * 2
    assert server.requests[0].body == server.requests[1].body
    (archive_name, archive), log = group_files(server.requests[1])
    assert archive_name == 'reports.zip' and unzip(archive) == contents
    assert log == ('errors.log', b'no errors\n')
    assert os.listdir(str(tg_tmp)) == [], 'the archive was left in tmp_dir'
    assert os.listdir(str(system_tmp)) == []
    assert sorted(os.listdir(str(tmp_path / 'reports'))) == ['logs', 'summary.csv']
    assert tg.last_error is None


def test_media_group_whose_caption_telegram_cannot_parse_is_sent_again_as_plain_text(server, tmp_path, capsys):
    """
    Telegram refuses the first of two chunks with 400 "can't parse entities". The chunk is uploaded once more,
    whole and with the same items, without parse_mode. The second chunk has the same caption: it is sent as
    plain text at once instead of being refused first.
    """
    names = [f'file_{number:02}.txt' for number in range(11)]
    paths = [write_file(tmp_path / name, name.encode('ascii') * 1000) for name in names]
    server.responses.append((400, 'application/json', PARSE_ERROR_BODY))
    tg = make_telegram(server, tmp_path)
    results = record_post_results(tg)

    assert tg.send_media_group(paths, caption='Bug_12345.docx: 3 files failed') is True

    assert results == [False, True, True]
    assert [request.path for request in server.requests] == [MEDIA_GROUP_PATH] * 3
    refused, repeated, next_chunk = server.requests
    expected = [(name, name.encode('ascii') * 1000) for name in names]
    assert group_files(refused) == group_files(repeated) == expected[:10]
    assert group_files(next_chunk) == expected[10:]
    assert media_of(refused)[-1] == {
        'type': 'document', 'media': 'attach://file9', 'caption': 'Bug_12345.docx: 3 files failed',
        'parse_mode': 'Markdown'
    }
    assert media_of(repeated)[:-1] == media_of(refused)[:-1]
    assert media_of(repeated)[-1] == {
        'type': 'document', 'media': 'attach://file9', 'caption': 'Bug_12345.docx: 3 files failed'
    }
    assert media_of(next_chunk) == [
        {'type': 'document', 'media': 'attach://file0', 'caption': 'Bug_12345.docx: 3 files failed'}
    ]
    assert log_lines(capsys.readouterr().out) == [
        f"|WARNING| Telegram rejected 'sendMediaGroup' with files: {', '.join(names[:10])}: {PARSE_ERROR}",
        "|WARNING| Telegram could not parse the markup of the text: 'sendMediaGroup' is sent again as plain text",
    ]
    assert tg.last_error is None

    for path in paths:
        os.remove(path)  # On Windows a file that is still open cannot be removed


@pytest.mark.parametrize('media_type', ['voice', 'animation', 'Photo'])
def test_media_group_of_a_media_type_that_an_album_cannot_have_makes_no_request(
        server, tmp_path, capsys, media_type
):
    """
    Telegram would refuse every chunk after its upload: the group is refused here, before a file is opened.
    """
    tg_tmp = tmp_path / 'tg_tmp'
    tg_tmp.mkdir()
    write_file(tmp_path / 'reports' / 'summary.csv')
    path = write_file(tmp_path / 'report.csv')
    tg = make_telegram(server, tmp_path, tmp_dir=str(tg_tmp))

    assert tg.send_media_group([path, str(tmp_path / 'reports')], 'report', media_type) is False

    reason = (
        "Media group was not sent: the media type must be 'photo', 'video', 'audio' or 'document', "
        f"not {media_type!r}"
    )
    assert server.requests == []
    assert log_lines(capsys.readouterr().out) == [f"|WARNING| {reason}"]
    assert tg.last_error == reason
    assert os.listdir(str(tg_tmp)) == []


def test_media_group_whose_files_are_all_skipped_sends_its_caption_as_a_message(server, tmp_path, capsys):
    """
    Not one file of the report can be sent: the caption, which is the summary of the run, still arrives,
    as the text of a message. The result is False and last_error names the files.
    """
    missing = tmp_path / 'run.log'
    empty = write_file(tmp_path / 'errors.log', b'')
    tg = make_telegram(server, tmp_path)

    assert tg.send_media_group([str(missing), empty], caption='nightly: 0 failed') is False

    assert [request.path for request in server.requests] == [MESSAGE_PATH]
    assert parse_qs(server.requests[0].body.decode('ascii'), strict_parsing=True) == {
        'chat_id': [CHAT_ID], 'text': ['No files to send. nightly: 0 failed'], 'parse_mode': ['Markdown']
    }
    reasons = [f"File skipped: {missing}: the file does not exist", f"File skipped: {empty}: the file is empty"]
    assert log_lines(capsys.readouterr().out) == [f"|WARNING| {reason}" for reason in reasons] + [
        'No files to send. nightly: 0 failed'
    ]
    assert tg.last_error == '; '.join(reasons)


@pytest.mark.skipif(sys.platform != 'win32', reason='a file that is opened without sharing is a case of Windows')
def test_media_group_skips_a_file_that_another_program_holds_open(server, tmp_path, capsys):
    """
    The converter still holds its log open and does not share it: the file is there and has a size, so it
    passes the check, but it cannot be opened when its chunk is built. It is skipped with its line, the other
    files are sent in one request with the caption on the last of them, and the result is False.
    """
    import ctypes
    from ctypes import wintypes

    paths = [write_file(tmp_path / name, name.encode('ascii')) for name in ('summary.csv', 'x2t.log', 'errors.csv')]
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
        wintypes.HANDLE
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    # GENERIC_READ, no sharing, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL
    handle = kernel32.CreateFileW(paths[1], 0x80000000, 0, None, 3, 0x80, None)
    assert handle not in (None, wintypes.HANDLE(-1).value), ctypes.get_last_error()
    tg = make_telegram(server, tmp_path)

    try:
        assert tg.send_media_group(paths, caption='nightly') is False
    finally:
        kernel32.CloseHandle(handle)

    assert len(server.requests) == 1
    assert group_files(server.requests[0]) == [('summary.csv', b'summary.csv'), ('errors.csv', b'errors.csv')]
    assert media_of(server.requests[0])[-1] == {
        'type': 'document', 'media': 'attach://file1', 'caption': 'nightly', 'parse_mode': 'Markdown'
    }
    lines = log_lines(capsys.readouterr().out)
    assert len(lines) == 1
    assert lines[0].startswith(f"|WARNING| File skipped: {paths[1]}: PermissionError: ")
    assert tg.last_error == lines[0][len('|WARNING| '):]
