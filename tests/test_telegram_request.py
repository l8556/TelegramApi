# -*- coding: utf-8 -*-
"""
Unit tests of TelegramRequests.post and its helpers: timeouts, retries, the deadline, the request body,
parsing of responses and the output: hidden secrets, literal text, a print or a stdout that fails.

requests.post, time.sleep and time.monotonic are mocked: nothing goes to the network and no test waits.
The few tests that need real sockets talk only to local servers on 127.0.0.1.

The transport: post() builds the body itself, once: urlencoded, or multipart when there are files. It puts
the body in a _Body, a stream over bytes and over the files on disk, which are read block by block while they
are sent, and passes that as data with its Content-Type header. So requests sends it in blocks with
a Content-Length, a big file is never held in memory, the body tells after a failed attempt whether all of it
was written to the socket, and it stops an upload that runs past max_send_time. A request
without fields and files has no body. Redirects are never followed (allow_redirects=False) and the answer is
taken with stream=True: its status is seen before its body is read. The fake requests.post below checks this
on every call.

The output: every line goes through TelegramRequests._log, which prints rich.text.Text (no markup, no emoji codes)
through a new _LogConsole per line, without wrapping, and falls back to an ASCII builtins.print if that fails.
"""
import collections
import contextlib
import errno
import http.client
import http.server
import io
import json
import os
import re
import socket
import ssl
import struct
import sys
import threading
import tracemalloc
from types import SimpleNamespace
from urllib.parse import parse_qsl, quote, urlsplit

import pytest
import requests
import urllib3
from rich.console import Console
from rich.live import Live

import telegram.Send.tools.telegram_request as tr_module
from telegram.Send.tools import TelegramRequests
from telegram.config import Config

from conftest import CHAT_ID, TOKEN

REAL_POST = requests.api.post
CUT = tr_module.MAX_ERROR_LENGTH
MULTIPART = re.compile(r"multipart/form-data; boundary=([0-9A-Za-z'()+_,./:=?-]{1,70})$")
URLENCODED = 'application/x-www-form-urlencoded'
# requests raises these while it connects: nothing of the request body is sent
CONNECT_ERRORS = (requests.exceptions.ConnectTimeout, requests.exceptions.ProxyError, requests.exceptions.SSLError)

Part = collections.namedtuple('Part', 'name filename content_type content')


class FakeClock:
    """
    Stands in for time.monotonic and time.sleep. sleep() only moves the clock forward and, like time.sleep,
    rejects NaN, negative values and pauses that do not fit into its 64-bit count of nanoseconds.
    Every pause takes `late` seconds longer than asked, like on a computer that was busy or suspended.
    """

    def __init__(self, now: float = 1000.0):
        self.now = now
        self.late = 0
        self.sleeps = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds) -> None:
        if seconds != seconds:
            raise ValueError('Invalid value NaN (not a number)')
        if seconds < 0:
            raise ValueError('sleep length must be non-negative')
        if seconds * 10 ** 9 >= 2 ** 63:
            raise OverflowError('timestamp too large to convert to C PyTime_t')
        self.sleeps.append(seconds)
        self.now += seconds + self.late


class Cut:
    """
    An outcome of the fake requests.post: the error is raised when `uploaded` bytes of the body were read
    and the write of the last block of them failed. With all the bytes of the body it is a failed write
    of the last block: the request was not sent in full.
    """

    def __init__(self, error: BaseException, uploaded: int = 0):
        self.error = error
        self.uploaded = uploaded


def not_sent(error: BaseException) -> Cut:
    """
    The error is raised before the request is sent, e.g. a refused connection.
    """
    return Cut(error, 0)


class Sent:
    """
    What one call of the fake requests.post got, taken at the moment of the call.

    The body is read here like requests reads one that reaches the server: to its end, and then once more
    for the block after the last one. So the next attempt gets a complete body only if post() rewinds it.
    Content-Length is what requests itself would send for the body: it is computed from the current position
    of the stream without reading it.
    """

    def __init__(self, url, kwargs):
        self.url = url
        self.kwargs = kwargs
        self.data = kwargs.get('data')
        self.headers = kwargs.get('headers')
        self.is_stream = hasattr(self.data, 'read')
        self.position = self.data.tell() if self.is_stream else None
        self.content_length = self.transfer_encoding = None
        self.body = None

        if self.is_stream:
            prepared = requests.Request('POST', url, data=self.data, headers=self.headers).prepare()
            self.content_length = prepared.headers.get('Content-Length')
            self.transfer_encoding = prepared.headers.get('Transfer-Encoding')
            self.body = self.data.read()
            assert self.data.read() == b''

    @property
    def fields(self) -> dict:
        """
        The form fields of an urlencoded body.
        """
        assert self.headers['Content-Type'] == URLENCODED, self.headers
        return dict(parse_qsl(self.body.decode('ascii'), keep_blank_values=True, strict_parsing=True))


def check_transport(sent: Sent) -> None:
    """
    The contract of post() with requests.post: no files=, no redirects, stream=True, and the body in a _Body
    rewound to its start and sent with Content-Length: multipart when there are files, urlencoded otherwise.
    A request without fields and files has no body and no headers.
    """
    assert 'files' not in sent.kwargs, 'files= is passed to requests.post: the upload is one sendall again'
    assert sent.kwargs.get('allow_redirects') is False, 'requests.post may follow a redirect of the Bot API url'
    assert sent.kwargs.get('stream') is True, 'requests.post reads the body of the answer before post() sees the status'

    if sent.data is None:
        assert sent.headers is None
        return

    assert isinstance(sent.data, tr_module._Body)
    assert sent.position == 0, 'the body is not rewound before the attempt'
    content_type = sent.headers['Content-Type']
    assert content_type == URLENCODED or MULTIPART.match(content_type), sent.headers
    assert sent.content_length == str(len(sent.body))
    assert sent.transfer_encoding is None


class FakePost:
    """
    Stands in for requests.post. Call N gets outcome N, the last outcome repeats. An outcome is a response,
    an exception to raise, a Cut, or a function(url, kwargs) that returns one of them. Every call moves the clock
    forward by `duration` seconds and is checked against the transport contract.

    An exception is raised with the whole body sent, like a lost answer. The errors of a connect (CONNECT_ERRORS)
    are raised with nothing sent, and a Cut says how much was sent.
    """

    def __init__(self, clock: FakeClock, outcomes: tuple, duration: float = 0):
        self.clock = clock
        self.outcomes = list(outcomes)
        self.duration = duration
        self.calls = []
        self.sent = []

    def __call__(self, url, **kwargs):
        sent = Sent(url, kwargs)
        self.calls.append((url, kwargs))
        self.sent.append(sent)
        check_transport(sent)
        self.clock.now += self.duration
        outcome = self.outcomes[min(len(self.calls), len(self.outcomes)) - 1]

        if callable(outcome) and not isinstance(outcome, BaseException):
            outcome = outcome(url, kwargs)

        uploaded = 0 if isinstance(outcome, CONNECT_ERRORS) else None
        if isinstance(outcome, Cut):
            outcome, uploaded = outcome.error, outcome.uploaded

        if uploaded is not None and sent.is_stream:
            sent.data.seek(0)
            sent.data.read(uploaded)

        if isinstance(outcome, BaseException):
            raise outcome

        return outcome


def _no_network(*args, **kwargs):
    raise AssertionError('requests.post was called without a fake')


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(tr_module.time, 'monotonic', fake.monotonic)
    monkeypatch.setattr(tr_module.time, 'sleep', fake.sleep)
    monkeypatch.setattr(tr_module.requests, 'post', _no_network)
    return fake


@pytest.fixture
def fake_post(monkeypatch, clock):
    def _install(*outcomes, duration=0):
        fake = FakePost(clock, outcomes, duration)
        monkeypatch.setattr(tr_module.requests, 'post', fake)
        return fake

    return _install


@pytest.fixture
def real_network(monkeypatch):
    """
    Lets post() use the real requests.post, and keeps the loopback traffic away from a proxy from the environment.
    """
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    monkeypatch.setattr(tr_module.requests, 'post', REAL_POST)


Received = collections.namedtuple('Received', 'method path content_type content_length transfer_encoding body')


class LocalServer:
    """
    HTTP server on 127.0.0.1 that records every POST and GET and answers with the given (status, text) or
    (status, text, headers) in turn, the last answer repeats.
    """

    def __init__(self, answers):
        recorder = self
        self.received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def _answer(self):
                length = self.headers.get('Content-Length')
                body = self.rfile.read(int(length)) if length is not None else b''
                recorder.received.append(Received(
                    self.command, self.path, self.headers.get('Content-Type'), length,
                    self.headers.get('Transfer-Encoding'), body
                ))
                answer = answers[min(len(recorder.received), len(answers)) - 1]
                status, text, headers = (tuple(answer) + ({},))[:3]
                payload = text.encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json' if text.startswith('{') else 'text/html')
                self.send_header('Content-Length', str(len(payload)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(payload)
                self.close_connection = True

            do_POST = do_GET = _answer

            def log_message(self, format, *args):
                pass

        self._httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={'poll_interval': 0.05}, name='local-telegram', daemon=True
        )
        self._thread.start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(5)


@pytest.fixture
def local_server():
    servers = []

    def _start(*answers):
        server = LocalServer(answers)
        servers.append(server)
        return server

    yield _start

    for server in servers:
        server.close()


def response(
        status_code: int, body=None, text: str = None, content_type: str = None, headers: dict = None
) -> requests.Response:
    result = requests.Response()
    result.status_code = status_code

    if text is None:
        text = json.dumps({'ok': True, 'result': {}} if body is None else body)
        content_type = content_type or 'application/json'

    result.headers['Content-Type'] = content_type or 'text/html'
    result.headers.update(headers or {})
    result._content = text.encode('utf-8')
    result._content_consumed = True
    result.encoding = 'utf-8'
    return result


def error_response(status_code: int, description: str, **extra) -> requests.Response:
    body = {'ok': False, 'error_code': status_code, 'description': description}
    body.update(extra)
    return response(status_code, body)


def json_response(status_code: int, value) -> requests.Response:
    return response(status_code, text=json.dumps(value), content_type='application/json')


def flat(text: str) -> str:
    """
    Drops all whitespace, so a substring check does not depend on line breaks and spacing of the output.
    """
    return ''.join(text.split())


def output(capsys) -> str:
    captured = capsys.readouterr()
    return flat(captured.out + captured.err)


def output_lines(capsys) -> list:
    """
    The exact lines printed to stdout. _log does not wrap long lines, so every _log call is one line.
    """
    captured = capsys.readouterr()
    assert captured.err == ''
    return captured.out.splitlines()


def ascii_escaped(text: str) -> str:
    return text.encode('ascii', 'backslashreplace').decode('ascii')


def parse_multipart(body: bytes, content_type: str) -> list:
    """
    Splits a multipart/form-data body on its boundary.

    :return: [Part(name, filename or None, content type or None, exact bytes)] in the order of the body.
    """
    match = MULTIPART.match(content_type)
    assert match, content_type
    delimiter = b'--' + match.group(1).encode('ascii')
    closing = b'\r\n' + delimiter + b'--\r\n'
    assert body.startswith(delimiter + b'\r\n'), 'the body does not start with the boundary'
    assert body.endswith(closing), 'the body does not end with the closing boundary'

    parts = []
    for raw in body[len(delimiter) + 2:-len(closing)].split(b'\r\n' + delimiter + b'\r\n'):
        head, separator, content = raw.partition(b'\r\n\r\n')
        assert separator, f"a part without headers: {raw[:100]!r}"
        headers = {}
        for line in head.decode('utf-8').split('\r\n'):
            key, _, value = line.partition(': ')
            headers[key.lower()] = value

        disposition = headers['content-disposition']
        assert disposition.startswith('form-data; '), disposition
        filename = re.search(r'; filename="([^"]*)"', disposition)
        parts.append(Part(
            re.search(r'; name="([^"]*)"', disposition).group(1),
            filename.group(1) if filename else None,
            headers.get('content-type'),
            content
        ))

    return parts


def sent_parts(sent: Sent) -> list:
    return parse_multipart(sent.body, sent.headers['Content-Type'])


def failing_print(error: BaseException):
    """
    A function that raises `error`: stands in for _LogConsole.print, _LogConsole itself or builtins.print.
    """
    def _print(*args, **kwargs):
        raise error

    return _print


class BrokenPipeStdout:
    """
    stdout whose reader has gone, as after `script | head -1` on Linux: write() and flush() raise BrokenPipeError.

    fileno() is a file of the test: rich's default reaction to a broken pipe (dup2 of devnull onto
    sys.stdout.fileno(), then SystemExit) could not touch the real stdout even if _LogConsole lost its override.
    """
    encoding = 'utf-8'

    def __init__(self, fd: int):
        self.fd = fd
        self.writes = []

    def write(self, text):
        self.writes.append(text)
        raise BrokenPipeError(32, 'Broken pipe')

    def flush(self):
        raise BrokenPipeError(32, 'Broken pipe')

    def isatty(self):
        return False

    def fileno(self):
        return self.fd


class MisreportedStdout:
    """
    stdout that reports utf-8 but writes cp1251 strictly, like a console whose code page is not the encoding
    Python was told: _log cannot escape what it cannot encode in advance, so the write itself fails.
    """
    encoding = 'utf-8'

    def __init__(self):
        self.raw = b''

    def write(self, text):
        self.raw += text.encode('cp1251')
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        return False

    def lines(self) -> list:
        return self.raw.decode('cp1251').splitlines()


def cp1251_stdout():
    """
    :return: (the bytes written, a stdout that encodes cp1251 strictly), like a Windows console with code page 1251.
    """
    raw = io.BytesIO()
    return raw, io.TextIOWrapper(raw, encoding='cp1251', errors='strict', newline='\n', write_through=True)


class ColorLogConsole(tr_module._LogConsole):
    """
    _LogConsole on a color terminal: the style of a line shows in the output as ANSI codes.
    """

    def __init__(self, **kwargs):
        super().__init__(force_terminal=True, color_system='standard', legacy_windows=False, no_color=False, **kwargs)


@pytest.fixture(autouse=True)
def plain_console(monkeypatch):
    """
    Keeps rich from treating the captured output as a terminal: these variables would add ANSI codes to every line.
    """
    for name in ('FORCE_COLOR', 'TTY_COMPATIBLE', 'TTY_INTERACTIVE'):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def broken_stdout(tmp_path):
    """
    A BrokenPipeStdout. The test sets it as sys.stdout itself: pytest puts its capture back before the test runs.
    """
    fd = os.open(str(tmp_path / 'stdout.txt'), os.O_WRONLY | os.O_CREAT)
    yield BrokenPipeStdout(fd)
    os.close(fd)


@pytest.fixture
def broken_pipe_calls(monkeypatch):
    """
    Records the calls of _LogConsole.on_broken_pipe, which still run: the override itself is what is tested.
    """
    calls = []
    original = tr_module._LogConsole.on_broken_pipe

    def spy(self):
        calls.append(self)
        return original(self)

    monkeypatch.setattr(tr_module._LogConsole, 'on_broken_pipe', spy)
    return calls


def setup_print_case(tg, case: str) -> list:
    """
    Sets up a post() that prints a line outside the retry loop: the proxy line, or a decorator line.

    :return: The lines post() prints when requests.post returns 200 at once.
    """
    if case == 'proxy':
        tg.proxies = {'https': 'http://10.0.0.1:3128'}
        return ['|INFO| The message to Telegram will be sent via proxy']
    if case == 'no token':
        tg.auth.token = None
        return ['pls check token']
    tg.auth.chat_id = None
    return ['pls check chat id']


BAD_GATEWAY_HTML = '<html><head><title>502 Bad Gateway</title></head><body><h1>502 Bad Gateway</h1></body></html>'


# 1. timeout is passed to requests.post

def test_default_timeout_is_passed_to_requests_post(make_requests, fake_post):
    post = fake_post(response(200))
    tg = make_requests()
    data = {'chat_id': CHAT_ID, 'text': 'hello'}

    assert tg.timeout == Config.REQUEST_TIMEOUT
    assert tg.max_send_time == Config.MAX_SEND_TIME
    assert tg.post('sendMessage', data=data) is True

    assert len(post.calls) == 1
    url, kwargs = post.calls[0]
    assert url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert kwargs['timeout'] == Config.REQUEST_TIMEOUT
    assert post.sent[0].fields == data
    assert kwargs['headers'] == {'Content-Type': URLENCODED}
    assert kwargs['proxies'] == {}
    assert kwargs['allow_redirects'] is False
    assert kwargs['stream'] is True
    assert sorted(kwargs) == ['allow_redirects', 'data', 'headers', 'proxies', 'stream', 'timeout']


@pytest.mark.parametrize('timeout', [(5, 7), (2.5, 60), 12, (None, 20), (3, None)])
def test_explicit_timeout_is_passed_to_requests_post(make_requests, fake_post, timeout):
    post = fake_post(response(200))

    assert make_requests(timeout=timeout).post('sendMessage', data={}) is True
    assert post.calls[0][1]['timeout'] == timeout


# 2. The request body: ReadTimeout, then 200, and the body is complete on every attempt

@pytest.mark.parametrize('files', [None, {}], ids=['none', 'empty'])
def test_without_files_fields_are_sent_urlencoded(make_requests, fake_post, files):
    post = fake_post(requests.exceptions.ConnectionError('Connection reset'), response(200))
    data = {'chat_id': CHAT_ID, 'text': 'Отчёт: a_b.docx & c=d\n100% +1', 'parse_mode': 'Markdown', 'empty': ''}

    assert make_requests().post('sendMessage', data=data, files=files) is True

    assert len(post.calls) == 2
    assert post.sent[0].body == post.sent[1].body
    for sent in post.sent:
        assert sent.headers == {'Content-Type': URLENCODED}
        assert sent.fields == data
        assert 'files' not in sent.kwargs


@pytest.mark.parametrize('data', [None, {}], ids=['none', 'empty'])
def test_request_without_fields_and_files_has_no_body(make_requests, fake_post, data):
    post = fake_post(response(200))

    assert make_requests().post('getMe', data=data) is True

    assert post.sent[0].data is None
    assert post.sent[0].headers is None


def test_field_values_reach_local_server_urlencoded(make_requests, real_network, local_server):
    """
    Real requests and urllib3: the urlencoded body goes out with Content-Length and its Content-Type.
    """
    server = local_server((200, '{"ok": true, "result": {}}'))
    data = {'chat_id': CHAT_ID, 'text': 'Отчёт: a_b.docx & c=d\n100% +1 ✅', 'parse_mode': 'Markdown'}
    tg = make_requests(timeout=(5, 5))
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    assert tg.post('sendMessage', data=data) is True

    assert len(server.received) == 1
    received = server.received[0]
    assert received.path == f"/bot{TOKEN}/sendMessage"
    assert received.content_type == URLENCODED
    assert received.transfer_encoding is None
    assert received.content_length == str(len(received.body))
    assert dict(parse_qsl(received.body.decode('ascii'), keep_blank_values=True)) == data


@pytest.mark.parametrize('pack, content_type', [
    pytest.param(lambda file: {'document': file}, None, id='file object'),
    pytest.param(lambda file: {'document': ('report.csv', file)}, None, id='tuple (name, file)'),
    pytest.param(lambda file: {'document': ('report.csv', file, 'text/csv')}, 'text/csv', id='tuple (name, file, type)'),
    pytest.param(lambda file: [('document', ('report.csv', file))], None, id='list of (field, tuple)'),
])
def test_read_timeout_then_success_sends_complete_body_every_time(
        make_requests, fake_post, clock, tmp_path, pack, content_type
):
    content = b'name,result\n' + b'file.docx,passed\n' * 20000
    path = tmp_path / 'report.csv'
    path.write_bytes(content)
    post = fake_post(requests.exceptions.ReadTimeout('Read timed out. (read timeout=180)'), response(200))

    with open(str(path), 'rb') as file:
        file.read(10)  # the caller left the file in the middle
        result = make_requests(interval=3).post('sendDocument', data={'chat_id': CHAT_ID}, files=pack(file))

    assert result is True
    assert len(post.calls) == 2
    assert clock.sleeps == [3]

    first, second = post.sent
    assert [first.position, second.position] == [0, 0]
    assert first.headers == second.headers
    assert second.body == first.body
    assert sent_parts(first) == [
        Part('chat_id', None, None, CHAT_ID.encode('ascii')),
        Part('document', 'report.csv', content_type, content),  # the whole file, not from where the caller left it
    ]


def test_media_group_body_has_fields_and_every_file(make_requests, fake_post, tmp_path):
    csv = b'name,result\r\nfile.docx,passed\r\n'
    binary = bytes(range(256)) * 64 + b'\r\n--\r\n\r\n--'  # every byte value and lines that look like multipart
    notes = 'Заметки ✓\n'.encode('utf-8')
    (tmp_path / 'report.csv').write_bytes(csv)
    (tmp_path / 'report_full.zip').write_bytes(binary)
    media = json.dumps([
        {'type': 'document', 'media': 'attach://report.csv'},
        {'type': 'document', 'media': 'attach://report_full.zip'},
        {'type': 'document', 'media': 'attach://notes', 'caption': 'Отчёт [full] *готов*'},
    ], ensure_ascii=False)
    data = {'chat_id': CHAT_ID, 'media': media}
    post = fake_post(response(502, text=BAD_GATEWAY_HTML), response(200))

    with open(str(tmp_path / 'report.csv'), 'rb') as a, open(str(tmp_path / 'report_full.zip'), 'rb') as b:
        files = {
            'report.csv': a,
            'report_full.zip': ('report_full.zip', b, 'application/zip'),
            'notes': ('заметки.txt', io.BytesIO(notes)),
        }
        assert make_requests().post('sendMediaGroup', data=data, files=files) is True

    assert len(post.calls) == 2
    assert post.sent[0].body == post.sent[1].body

    parts = sent_parts(post.sent[1])
    assert parts == [
        Part('chat_id', None, None, CHAT_ID.encode('ascii')),
        Part('media', None, None, media.encode('utf-8')),
        Part('report.csv', 'report.csv', None, csv),
        Part('report_full.zip', 'report_full.zip', 'application/zip', binary),
        Part('notes', 'заметки.txt', None, notes),
    ]
    assert json.loads(parts[1].content.decode('utf-8')) == json.loads(media)


class CountingReads(io.BytesIO):
    def __init__(self, content: bytes):
        super().__init__(content)
        self.reads = 0

    def read(self, *args):
        self.reads += 1
        return super().read(*args)


def test_files_are_read_once_for_all_attempts(make_requests, fake_post):
    file = CountingReads(b'content of the report')
    post = fake_post(
        requests.exceptions.ConnectionError('Connection reset by peer'),
        response(503, text=BAD_GATEWAY_HTML),
        response(200)
    )

    assert make_requests().post('sendDocument', data={'chat_id': CHAT_ID}, files={'document': ('r.txt', file)}) is True

    assert len(post.calls) == 3
    assert file.reads == 1
    assert len({sent.body for sent in post.sent}) == 1
    assert sent_parts(post.sent[2])[1] == Part('document', 'r.txt', None, b'content of the report')


@pytest.mark.parametrize('value, content', [
    pytest.param(('raw.bin', b'\x00raw\xffbytes'), b'\x00raw\xffbytes', id='bytes'),
    pytest.param(('text.txt', 'текст'), 'текст'.encode('utf-8'), id='str'),
    pytest.param(('empty.txt', io.BytesIO()), b'', id='empty file'),
])
def test_file_content_given_as_value_is_sent_as_is(make_requests, fake_post, value, content):
    post = fake_post(response(200))

    assert make_requests().post('sendDocument', data={'chat_id': CHAT_ID}, files={'document': value}) is True
    assert sent_parts(post.sent[0])[1] == Part('document', value[0], None, content)


def test_body_reaches_local_server_whole_on_every_attempt(make_requests, real_network, local_server, tmp_path):
    """
    Real requests and urllib3: the body with a file read from disk goes out with Content-Length (not chunked),
    in full on the retry.
    """
    server = local_server((502, BAD_GATEWAY_HTML), (200, '{"ok": true, "result": []}'))
    content = bytes(range(256)) * 1024 + b'\r\n--\r\n'  # 256 KB: many 16 KB blocks
    path = tmp_path / 'report_full.zip'
    path.write_bytes(content)
    media = json.dumps([{'type': 'document', 'media': 'attach://report_full.zip'}])
    tg = make_requests(timeout=(5, 5))
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    with open(str(path), 'rb') as file:
        file.read(100)
        result = tg.post('sendMediaGroup', data={'chat_id': CHAT_ID, 'media': media}, files={'report_full.zip': file})

    assert result is True
    assert len(server.received) == 2
    first, second = server.received
    assert first.path == f"/bot{TOKEN}/sendMediaGroup"
    assert first.transfer_encoding is None
    assert first.content_length == str(len(first.body))
    assert second == first
    assert parse_multipart(first.body, first.content_type) == [
        Part('chat_id', None, None, CHAT_ID.encode('ascii')),
        Part('media', None, None, media.encode('utf-8')),
        Part('report_full.zip', 'report_full.zip', None, content),
    ]


# Files on disk are read while they are sent: the body is the one requests builds, but it is not held in memory

BOUNDARY = 'boundary-of-the-test-0123456789'
BLOCK = 16384  # urllib3 reads the body in blocks of this size
CSV = b'name,result\r\nfile.docx,passed\r\n'
BINARY = bytes(range(256)) * 300 + b'\r\n--\r\n\r\n--'  # every byte value, 5 blocks, lines that look like multipart


class DiskFile:
    """
    A file on disk as post() takes one: a binary file object with a file descriptor and seek(). It wraps
    an open file, keeps the size asked by every read and calls before_read(size) first, which may move
    the clock or raise.
    """

    def __init__(self, file, before_read=None):
        self.file = file
        self.name = file.name
        self.before_read = before_read
        self.reads = []

    def fileno(self) -> int:
        return self.file.fileno()

    def seekable(self) -> bool:
        return True

    def seek(self, offset, whence=0):
        return self.file.seek(offset, whence)

    def tell(self):
        return self.file.tell()

    def read(self, size=-1):
        self.reads.append(size)
        if self.before_read:
            self.before_read(size)
        return self.file.read(size)


class BlockPost:
    """
    Stands in for requests.post and takes the body the way urllib3 sends it: read(16384) until a read gives
    nothing. It keeps the sizes of the blocks of every call, not the blocks. Call N returns answer N,
    the last answer repeats. An error of a read leaves the call like it leaves requests.post.
    """

    def __init__(self, *answers):
        self.answers = answers
        self.blocks = []

    def __call__(self, url, data=None, **kwargs):
        sizes = []
        self.blocks.append(sizes)

        while True:
            block = data.read(BLOCK)
            assert len(block) <= BLOCK, 'a read gave more than was asked'
            if not block:
                return self.answers[min(len(self.blocks), len(self.answers)) - 1]
            sizes.append(len(block))


@pytest.fixture
def block_post(monkeypatch):
    def _install(*answers):
        fake = BlockPost(*answers)
        monkeypatch.setattr(tr_module.requests, 'post', fake)
        return fake

    return _install


@pytest.fixture
def fixed_boundary(monkeypatch):
    """
    requests takes a random multipart boundary from urllib3. With a fixed one, two bodies built from the same
    input are the same bytes.
    """
    monkeypatch.setattr(urllib3.filepost, 'choose_boundary', lambda: BOUNDARY)


def built_by_requests(data, files) -> tuple:
    """
    The body and the Content-Type that requests builds in memory for requests.post(data=data, files=files)
    with every file at its start: what post() sent before it read the files from disk while sending.
    """
    TelegramRequests._rewind(files)
    prepared = requests.Request('POST', 'http://127.0.0.1/', data=data, files=files).prepare()
    body = prepared.body or b''
    return body.encode('utf-8') if isinstance(body, str) else body, prepared.headers.get('Content-Type')


def write(folder, name: str, content: bytes) -> str:
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(content)
    return str(path)


def opened(folder, stack, name: str, content: bytes, mode: str = 'rb', **kwargs):
    """
    Writes the file and opens it until the stack is closed.
    """
    return stack.enter_context(open(write(folder, name, content), mode, **kwargs))


def files_on_disk(body) -> list:
    """
    The names of the files that the body reads from disk, in the order of the body. An empty one has no part.
    """
    return [part.name for part, _ in body._parts if isinstance(part, tr_module._FilePart)]


def _left_in_the_middle(folder, stack):
    file = opened(folder, stack, 'report.csv', CSV * 2000)
    file.read(10)
    return {'chat_id': CHAT_ID}, {'document': file}


def _given_twice(folder, stack):
    file = opened(folder, stack, 'twice.csv', CSV)
    return {'chat_id': CHAT_ID}, {'first': file, 'second': ('copy.csv', file, 'text/csv')}


BODY_INPUTS = [
    pytest.param(
        lambda folder, stack: ({'chat_id': CHAT_ID, 'text': 'Отчёт: a_b.docx & c=d\n100% +1 ✅', 'empty': ''}, None),
        [], id='fields only'
    ),
    pytest.param(
        lambda folder, stack: (
            {'chat_id': CHAT_ID, 'caption': 'Отчёт *готов*', 'parse_mode': 'Markdown'},
            {'document': opened(folder, stack, 'report.csv', CSV)}
        ),
        ['report.csv'], id='file object'
    ),
    pytest.param(
        lambda folder, stack: ({'chat_id': CHAT_ID, 'media': '[{"type": "document", "media": "attach://a.csv"}]'}, {
            'a.csv': opened(folder, stack, 'a.csv', CSV),
            'b.zip': ('b.zip', opened(folder, stack, 'b.zip', BINARY)),
            'c.log': ('c.log', opened(folder, stack, 'c.log', b'x2t: converted\n' * 5000), 'text/plain'),
            'd.bin': ['d.bin', opened(folder, stack, 'd.bin', b'\x00\xff'), 'application/zip', {'X-Note': 'kept'}],
        }),
        ['a.csv', 'b.zip', 'c.log', 'd.bin'], id='several files in every form'
    ),
    pytest.param(
        lambda folder, stack: ({'chat_id': CHAT_ID}, {
            'first': opened(folder, stack, 'first.csv', CSV),
            'raw': ('raw.bin', b'\x00raw\xffbytes'),
            'text': ('text.txt', 'текст'),
            'memory': ('memory.bin', io.BytesIO(BINARY), 'application/octet-stream'),
            'last': ('last.csv', opened(folder, stack, 'last.csv', CSV * 3), 'text/csv'),
        }),
        ['first.csv', 'last.csv'], id='bytes, str and BytesIO between files'
    ),
    pytest.param(
        lambda folder, stack: ({'chat_id': CHAT_ID}, {
            'отчёт': opened(folder, stack, 'отчёт конвертации.csv', CSV),
            'notes': ('заметки ✓ "final".txt', opened(folder, stack, 'notes.txt', 'Заметки ✓\n'.encode('utf-8'))),
        }),
        ['отчёт конвертации.csv', 'заметки ✓ "final".txt'], id='non-ASCII file names'
    ),
    pytest.param(
        lambda folder, stack: ({'chat_id': CHAT_ID}, {
            'empty': opened(folder, stack, 'empty.txt', b''),
            'after': ('after.csv', opened(folder, stack, 'after.csv', CSV)),
        }),
        ['after.csv'], id='empty file before another file'
    ),
    pytest.param(
        lambda folder, stack: ({'chat_id': CHAT_ID}, {'document': ('empty.txt', opened(folder, stack, 'e.txt', b''))}),
        [], id='empty file only'
    ),
    pytest.param(_left_in_the_middle, ['report.csv'], id='file left in the middle'),
    pytest.param(
        lambda folder, stack: ([('chat_id', CHAT_ID), ('tags', ['a', 'b']), ('raw', b'\xff\x00')], [
            ('files', opened(folder, stack, 'a.csv', CSV)),
            ('files', ('b.csv', opened(folder, stack, 'b.csv', CSV * 2))),
        ]),
        ['a.csv', 'b.csv'], id='lists of pairs'
    ),
    pytest.param(
        lambda folder, stack: ({'chat_id': CHAT_ID}, {
            'document': opened(
                folder, stack, 'text.csv', 'Отчёт\r\nстрока\r\n'.encode('utf-8'), mode='r', encoding='utf-8'
            ),
        }),
        [], id='text file'
    ),
    pytest.param(
        lambda folder, stack: ({'chat_id': CHAT_ID}, {
            'document': opened(
                folder, stack, 'tricky.bin',
                f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="x"\r\n\r\n'
                f'<file 0 of the request 0123456789abcdef0123456789abcdef>\r\n--{BOUNDARY}--\r\n'.encode('ascii')
            ),
        }),
        ['tricky.bin'], id='content that looks like a body'
    ),
    pytest.param(_given_twice, ['twice.csv'], id='file object given twice'),
    pytest.param(
        lambda folder, stack: ({'chat_id': CHAT_ID}, {
            'skipped': None,
            'named': ('none.txt', None),
            'document': opened(folder, stack, 'report.csv', CSV),
        }),
        ['report.csv'], id='None in place of a file'
    ),
]


@pytest.mark.parametrize('make_input, on_disk', BODY_INPUTS)
def test_body_is_the_one_requests_builds_in_memory(tmp_path, fixed_boundary, make_input, on_disk):
    with contextlib.ExitStack() as stack:
        expected, content_type = built_by_requests(*make_input(tmp_path / 'reference', stack))
        body, headers = TelegramRequests._encode_body(*make_input(tmp_path / 'sent', stack))

        assert body.getvalue() == expected
        assert body.len == len(expected)
        assert headers == {'Content-Type': content_type}
        assert files_on_disk(body) == on_disk


@pytest.mark.parametrize('make_input, on_disk', BODY_INPUTS)
def test_body_reaches_local_server_as_requests_builds_it(
        make_requests, real_network, local_server, tmp_path, fixed_boundary, make_input, on_disk
):
    """
    Real requests and urllib3: whatever the files are, the body goes out with Content-Length (not chunked),
    and the server gets the bytes that requests.post(data=..., files=...) would send, on the retry as well.
    """
    server = local_server((502, BAD_GATEWAY_HTML), (200, '{"ok": true, "result": {}}'))
    tg = make_requests(timeout=(5, 5))
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    with contextlib.ExitStack() as stack:
        expected, content_type = built_by_requests(*make_input(tmp_path / 'reference', stack))
        data, files = make_input(tmp_path / 'sent', stack)
        assert tg.post('sendMediaGroup', data=data, files=files) is True

    assert len(server.received) == 2
    for received in server.received:
        assert received.content_type == content_type
        assert received.transfer_encoding is None
        assert received.content_length == str(len(expected))
        assert received.body == expected


def test_file_on_disk_is_not_read_while_the_body_is_built(tmp_path):
    """
    Only the first byte is read, to find a file that cannot be read before any request is made.
    """
    with contextlib.ExitStack() as stack:
        disk = DiskFile(opened(tmp_path, stack, 'big.zip', BINARY))

        body, _ = TelegramRequests._encode_body({'chat_id': CHAT_ID}, {'document': disk})

        assert files_on_disk(body) == ['big.zip']
        assert body.len > len(BINARY)
        assert disk.reads == [1]


class PipeFile(DiskFile):
    """
    A file object with a file descriptor that cannot seek, like a pipe.
    """

    def seekable(self) -> bool:
        return False


class ProcFile(DiskFile):
    """
    Like a file of /proc on Linux: its size is 0, but a read gives its content.
    """

    def seek(self, offset, whence=0):
        return self.file.seek(0 if whence == io.SEEK_END else offset)


class NoEndFile(DiskFile):
    """
    A file object that says it can seek and fails to find its end.
    """

    def seek(self, offset, whence=0):
        if whence == io.SEEK_END:
            raise OSError(errno.ESPIPE, 'Illegal seek')
        return self.file.seek(offset, whence)


class NoTellFile(DiskFile):
    """
    A file object that finds its end and then fails to tell where it is.
    """

    def tell(self):
        raise OSError(errno.ESPIPE, 'Illegal seek')


class NoDescriptorFile(DiskFile):
    fileno = None


@pytest.mark.parametrize('wrap', [PipeFile, ProcFile, NoEndFile, NoTellFile, NoDescriptorFile])
def test_file_whose_size_cannot_be_taken_is_read_into_memory_as_before(tmp_path, fixed_boundary, wrap):
    with contextlib.ExitStack() as stack:
        expected, content_type = built_by_requests(
            {'chat_id': CHAT_ID}, {'document': opened(tmp_path / 'reference', stack, 'report.bin', BINARY)}
        )
        file = wrap(opened(tmp_path / 'sent', stack, 'report.bin', BINARY))
        file.read(100)  # the caller left the file in the middle

        body, headers = TelegramRequests._encode_body({'chat_id': CHAT_ID}, {'document': file})

        assert files_on_disk(body) == []
        assert body.getvalue() == expected
        assert headers == {'Content-Type': content_type}
        assert file.reads[-1] == -1, 'the file was not read whole by requests'


def test_file_object_whose_read_gives_text_is_read_into_memory_as_before(tmp_path, fixed_boundary):
    """
    The size of a file opened as text is not the number of bytes that its text takes in the body.
    """
    content = 'Отчёт\r\nстрока\r\n'.encode('utf-8')

    with contextlib.ExitStack() as stack:
        expected, content_type = built_by_requests(
            {}, {'document': opened(tmp_path / 'reference', stack, 'text.csv', content, mode='r', encoding='utf-8')}
        )
        file = DiskFile(opened(tmp_path / 'sent', stack, 'text.csv', content, mode='r', encoding='utf-8'))

        body, headers = TelegramRequests._encode_body({}, {'document': file})

        assert files_on_disk(body) == []
        assert body.getvalue() == expected
        assert 'Отчёт\nстрока\n'.encode('utf-8') in expected
        assert headers == {'Content-Type': content_type}


@pytest.mark.parametrize('make_files', [
    pytest.param(lambda file: {'document': ('report.csv',)}, id='name without a file'),
    pytest.param(lambda file: {'document': ('report.csv', file, 'text/csv', {}, 'extra')}, id='five values'),
    pytest.param(lambda file: [('document', file, 'extra')], id='three values in place of a pair'),
    pytest.param(lambda file: 'report.csv', id='str'),
])
def test_files_that_requests_does_not_take_are_refused_as_before(make_requests, fake_post, capsys, tmp_path, make_files):
    """
    post() looks through the files for the ones on disk, but what requests cannot take is left for requests
    to refuse: the line has the error of requests.
    """
    post = fake_post(response(200))

    with contextlib.ExitStack() as stack:
        with pytest.raises(ValueError) as refused:
            built_by_requests({'chat_id': CHAT_ID}, make_files(opened(tmp_path / 'reference', stack, 'report.csv', CSV)))

        files = make_files(opened(tmp_path / 'sent', stack, 'report.csv', CSV))
        assert make_requests().post('sendDocument', data={'chat_id': CHAT_ID}, files=files) is False

    assert post.calls == []
    lines = output_lines(capsys)
    assert len(lines) == 1, lines
    assert lines[0].startswith("|WARNING| Unable to prepare 'sendDocument'"), lines
    assert lines[0].endswith(f": ValueError: {refused.value}"), lines


def test_place_of_a_file_that_is_not_found_in_the_body_returns_false_without_request(
        make_requests, fake_post, monkeypatch, capsys, tmp_path
):
    """
    requests is given a marker in place of a file on disk. A body that comes back without the marker cannot be
    put together: nothing is sent.
    """
    post = fake_post(response(200))
    monkeypatch.setattr(
        requests.PreparedRequest, 'prepare_body', lambda self, data, files: setattr(self, 'body', b'no marker here')
    )

    with open(write(tmp_path, 'report.csv', CSV), 'rb') as file:
        assert make_requests().post('sendDocument', data={'chat_id': CHAT_ID}, files={'document': file}) is False

    assert post.calls == []
    assert output_lines(capsys) == [
        "|WARNING| Unable to prepare 'sendDocument' with files: report.csv: ValueError: the place of the file "
        "report.csv was not found in the request body"
    ]


def test_file_on_disk_that_cannot_be_read_returns_false_without_request(make_requests, fake_post, capsys, tmp_path):
    def fail(size):
        raise OSError(errno.EIO, 'Input/output error')

    post = fake_post(response(200))

    with open(write(tmp_path, 'report.csv', CSV), 'rb') as file:
        files = {'document': DiskFile(file, before_read=fail)}
        assert make_requests().post('sendDocument', data={'chat_id': CHAT_ID}, files=files) is False

    assert post.calls == []
    assert output_lines(capsys) == [
        "|WARNING| Unable to prepare 'sendDocument' with files: report.csv: OSError: [Errno 5] Input/output error"
    ]


def test_big_file_is_read_from_disk_in_blocks_on_every_attempt(make_requests, block_post, tmp_path):
    """
    No read of the body gives more than was asked, and no read of the file asks for more than one block:
    the file is never read whole, on the first attempt or on the retry.
    """
    size = 5 * 1024 * 1024 + 123
    post = block_post(response(502, text=BAD_GATEWAY_HTML), response(200))

    with open(write(tmp_path, 'big.zip', os.urandom(size)), 'rb') as file:
        disk = DiskFile(file)
        assert make_requests().post('sendDocument', data={'chat_id': CHAT_ID}, files={'document': disk}) is True

    assert len(post.blocks) == 2
    assert post.blocks[0] == post.blocks[1]
    assert sum(post.blocks[0]) > size
    assert set(post.blocks[0][:-1]) == {BLOCK}
    assert disk.reads[0] == 1
    assert max(disk.reads) <= BLOCK
    assert sum(disk.reads[1:]) == 2 * size


def test_sending_a_big_file_does_not_hold_it_in_memory(make_requests, block_post, tmp_path):
    """
    The memory that post() takes for an 8 MB file stays far below the size of the file. Built in memory,
    the body took twice the size of the file.
    """
    size = 8 * 1024 * 1024
    post = block_post(response(200))
    tg = make_requests()
    tracing = tracemalloc.is_tracing()

    with open(write(tmp_path, 'big.zip', bytes(size)), 'rb') as file:
        if not tracing:
            tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            tracemalloc.reset_peak()
            result = tg.post('sendDocument', data={'chat_id': CHAT_ID}, files={'document': file})
            peak = tracemalloc.get_traced_memory()[1] - before
        finally:
            if not tracing:
                tracemalloc.stop()

    assert result is True
    assert sum(post.blocks[0]) > size
    assert peak < size // 16, f"post() took {peak} bytes of memory for a file of {size} bytes"


def test_file_that_became_shorter_fails_every_attempt_like_an_upload_that_broke_off(
        make_requests, block_post, clock, capsys, tmp_path
):
    """
    The length of the body was announced with the size the file had: a shorter file cannot fill it, and
    the attempt fails before the request is complete. Telegram cannot have accepted it, so it is retried.
    """
    path = write(tmp_path, 'x2t.log', b'x' * 50000)
    post = block_post(response(200))

    def cut(size):
        if size > 1:
            os.truncate(path, 20000)

    with open(path, 'rb', buffering=0) as file:  # no buffer: a read never gives bytes that the file has lost
        files = {'document': DiskFile(file, before_read=cut)}
        tg = make_requests(max_request_attempts=3, interval=2)
        assert tg.post('sendDocument', data={'chat_id': CHAT_ID}, files=files) is False

    assert len(post.blocks) == 3
    assert all(sum(sizes) < 20000 for sizes in post.blocks)
    assert clock.sleeps == [2, 2]
    error = 'OSError: The file x2t.log ended after 20000 bytes, it had 50000 bytes when the request was prepared'
    lines = output_lines(capsys)
    assert lines[:3] == [
        f"|WARNING| Attempt {number}/3 to send 'sendDocument' with files: x2t.log failed: {error}"
        for number in (1, 2, 3)
    ]
    assert lines[3:] == [f"|WARNING| Telegram send failed after 3 attempts / 4 s: {error}"]


def test_bytes_added_to_a_file_after_the_body_was_built_are_not_sent(make_requests, fake_post, tmp_path):
    """
    A log that is still being written: the request has the bytes the file had when the body was built.
    """
    content = b'x2t: converted\n' * 4000
    path = write(tmp_path, 'x2t.log', content)

    def grow(url, kwargs):
        with open(path, 'ab') as log:
            log.write(b'written later\n' * 4000)
        return response(502, text=BAD_GATEWAY_HTML)

    post = fake_post(grow, grow, response(200))

    with open(path, 'rb') as file:
        assert make_requests().post('sendDocument', data={'chat_id': CHAT_ID}, files={'document': file}) is True

    assert len(post.calls) == 3
    assert len({sent.body for sent in post.sent}) == 1
    assert sent_parts(post.sent[2]) == [
        Part('chat_id', None, None, CHAT_ID.encode('ascii')),
        Part('document', 'x2t.log', None, content),
    ]


@pytest.mark.parametrize('error', [KeyboardInterrupt(), SystemExit(1)], ids=['KeyboardInterrupt', 'SystemExit'])
def test_interrupt_while_a_file_is_read_reaches_the_caller(make_requests, block_post, tmp_path, error):
    def interrupt(size):
        if size > 1:
            raise error

    post = block_post(response(200))

    with open(write(tmp_path, 'report.csv', CSV), 'rb') as file:
        with pytest.raises(type(error)):
            make_requests().post(
                'sendDocument', data={'chat_id': CHAT_ID}, files={'document': DiskFile(file, before_read=interrupt)}
            )

    assert len(post.blocks) == 1


# Files that cannot be read: no request, no exception

class UnreadableFile:
    """
    A file object whose read() fails, like a file on a share that went away.
    """

    def __init__(self, name: str, error: BaseException):
        self.name = name
        self.error = error

    def seek(self, offset, whence=0):
        return 0

    def tell(self):
        return 0

    def read(self, size=-1):
        raise self.error


def _closed_file(tmp_path, stack, name='closed.csv'):
    path = tmp_path / name
    path.write_bytes(b'content')
    file = open(str(path), 'rb')
    file.close()
    return file


def _undecodable_text_file(tmp_path, stack):
    path = tmp_path / 'text.csv'
    path.write_bytes('Отчёт'.encode('utf-8'))
    return stack.enter_context(open(str(path), 'r', encoding='ascii'))


def _good_file(tmp_path, stack):
    path = tmp_path / 'good.csv'
    path.write_bytes(b'content')
    return stack.enter_context(open(str(path), 'rb'))


@pytest.mark.parametrize('make_files, name', [
    pytest.param(lambda tmp, stack: {'document': _closed_file(tmp, stack)}, 'closed.csv', id='closed file'),
    pytest.param(
        lambda tmp, stack: {'document': ('closed.csv', _closed_file(tmp, stack), 'text/csv')}, 'closed.csv',
        id='closed file in a tuple'
    ),
    pytest.param(
        lambda tmp, stack: {'document': UnreadableFile('/mnt/share/gone.csv', OSError(5, 'Input/output error'))},
        'gone.csv', id='read raises OSError'
    ),
    pytest.param(
        lambda tmp, stack: {'document': UnreadableFile('locked.csv', PermissionError(13, 'Permission denied'))},
        'locked.csv', id='read raises PermissionError'
    ),
    pytest.param(lambda tmp, stack: {'document': _undecodable_text_file(tmp, stack)}, 'text.csv',
                 id='read raises UnicodeDecodeError'),
    pytest.param(
        lambda tmp, stack: {'good.csv': _good_file(tmp, stack), 'closed.csv': _closed_file(tmp, stack)}, 'closed.csv',
        id='second of two files closed'
    ),
])
def test_unreadable_file_returns_false_without_request(make_requests, fake_post, capsys, tmp_path, make_files, name):
    post = fake_post(response(200))

    with contextlib.ExitStack() as stack:
        result = make_requests().post('sendMediaGroup', data={'chat_id': CHAT_ID}, files=make_files(tmp_path, stack))

    assert result is False
    assert post.calls == []
    lines = output_lines(capsys)
    assert len(lines) == 1, lines
    assert lines[0].startswith("|WARNING| Unable to prepare 'sendMediaGroup' with files: "), lines
    assert name in lines[0]
    assert TOKEN not in lines[0]


# Text that cannot be encoded: no request, no exception

@pytest.mark.parametrize('data', [
    pytest.param({'chat_id': CHAT_ID, 'text': 'Отчёт \ud83d готов'}, id='lone surrogate in a value'),
    pytest.param({'chat_id': CHAT_ID, 'te\udcffxt': 'Отчёт'}, id='lone surrogate in a key'),
    pytest.param({'chat_id': CHAT_ID, 'text': ['ok', 'bad \udfff']}, id='lone surrogate in a list value'),
])
@pytest.mark.parametrize('with_files', [False, True], ids=['no files', 'files'])
def test_text_that_cannot_be_encoded_returns_false_without_request(
        make_requests, fake_post, capsys, data, with_files
):
    """
    A lone surrogate (e.g. half of an emoji cut by a caption limit) cannot be encoded to UTF-8: post() finds it
    before the first request instead of failing the same way on every attempt.
    """
    post = fake_post(response(200))
    files = {'document': ('report.csv', io.BytesIO(b'content'))} if with_files else None
    mode = 'sendDocument' if with_files else 'sendMessage'
    described = "'sendDocument' with files: report.csv" if with_files else "'sendMessage'"

    assert make_requests().post(mode, data=data, files=files) is False

    assert post.calls == []
    lines = output_lines(capsys)
    assert len(lines) == 1, lines
    assert lines[0].startswith(f"|WARNING| Unable to prepare {described}: UnicodeEncodeError: "), lines
    assert 'surrogates not allowed' in lines[0]
    assert lines[0].isprintable()


def test_file_name_that_cannot_be_encoded_returns_false_without_request(make_requests, fake_post, capsys):
    """
    On Linux a file name that is not UTF-8 comes from os.listdir with lone surrogates (surrogateescape).
    """
    post = fake_post(response(200))
    name = 'report\udcff.csv'

    result = make_requests().post('sendMediaGroup', data={'chat_id': CHAT_ID}, files={name: (name, io.BytesIO(b'x'))})

    assert result is False
    assert post.calls == []
    lines = output_lines(capsys)
    assert len(lines) == 1, lines
    assert lines[0].startswith(
        "|WARNING| Unable to prepare 'sendMediaGroup' with files: report\\udcff.csv: UnicodeEncodeError: "
    ), lines


# 3. ConnectionError on every attempt

def test_connection_error_on_every_attempt_returns_false(make_requests, fake_post, clock, capsys):
    post = fake_post(not_sent(requests.exceptions.ConnectionError('Connection refused')))

    result = make_requests(max_request_attempts=4, interval=2).post('sendMessage', data={'text': 'hi'})

    assert result is False
    assert len(post.calls) == 4
    assert clock.sleeps == [2, 2, 2]  # no pause after the last attempt
    out = output(capsys)
    assert out.count(flat('Telegram send failed after 4 attempts')) == 1
    assert 'ConnectionError' in out


# 4. Deadline

def test_deadline_stops_retries_before_attempts_run_out(make_requests, fake_post, clock):
    post = fake_post(requests.exceptions.ConnectTimeout('Connection timed out'), duration=30)
    start = clock.now

    tg = make_requests(max_request_attempts=10, interval=5, max_send_time=100, timeout=(30, 180))

    assert tg.post('sendMediaGroup', data={}) is False
    assert len(post.calls) == 3
    assert clock.now - start <= 100
    # Every part of the timeout is cut down to the time left before the deadline
    assert [kwargs['timeout'] for _, kwargs in post.calls] == [(30, 100), (30, 65), (30, 30)]


def test_request_longer_than_send_time_is_not_retried(make_requests, fake_post, clock):
    post = fake_post(requests.exceptions.ConnectionError('Connection aborted'), duration=150)

    assert make_requests(max_request_attempts=10, max_send_time=100).post('sendMessage', data={}) is False
    assert len(post.calls) == 1
    assert clock.sleeps == []


def test_pause_between_attempts_does_not_cross_deadline(make_requests, fake_post, clock):
    post = fake_post(requests.exceptions.ConnectionError('Connection refused'))
    start = clock.now

    assert make_requests(max_request_attempts=10, interval=50, max_send_time=60).post('sendMessage', data={}) is False
    assert len(post.calls) == 2
    assert clock.sleeps == [50]
    assert clock.now - start <= 60


# The deadline during an upload: the body hands out no block after it

def uploading(clock, seconds_per_block: float):
    """
    An outcome of the fake requests.post: the body is read the way urllib3 sends it, block by block, and every
    block takes the given time to write. Then a 200 comes. An error of a read leaves the fake like it leaves
    requests.post.
    """
    def _upload(url, kwargs):
        body = kwargs['data']
        body.seek(0)

        while body.read(BLOCK):
            clock.now += seconds_per_block

        return response(200)

    return _upload


@pytest.mark.parametrize('on_disk', [False, True], ids=['fields', 'file on disk'])
def test_upload_that_is_not_finished_when_max_send_time_has_passed_is_stopped(
        make_requests, fake_post, clock, capsys, tmp_path, on_disk
):
    """
    Every block takes 10 s, well within the socket timeout: only the time limit of post() can stop this upload.
    The blocks leave at 0, 10, 20 and 30 s, and at 40 s the limit of 35 s has passed.
    """
    post = fake_post(uploading(clock, 10))
    tg = make_requests(max_request_attempts=5, interval=1, max_send_time=35)

    with contextlib.ExitStack() as stack:
        if on_disk:
            data, files = {'chat_id': CHAT_ID}, {'document': opened(tmp_path, stack, 'big.zip', b'z' * 200000)}
        else:
            data, files = {'chat_id': CHAT_ID, 'text': 'x' * 100000}, None

        assert tg.post('sendDocument', data=data, files=files) is False

    assert len(post.calls) == 1
    assert clock.sleeps == []
    target = "'sendDocument' with files: big.zip" if on_disk else "'sendDocument'"
    stopped = (
        f"the upload was stopped by the time limit (max_send_time is 35 s) "
        f"at 65,536 of {len(post.sent[0].body):,} bytes"
    )
    assert output_lines(capsys) == [
        f"|WARNING| Attempt 1/5 to send {target} failed: {stopped}",
        f"|WARNING| Telegram send failed after 1 attempts / 40 s: {stopped}",
    ]


def test_upload_of_a_retry_is_stopped_by_max_send_time_too(make_requests, fake_post, clock, capsys):
    """
    The time limit is one for the call: the retry starts at 5 s, its blocks leave at 5, 15 and 25 s,
    and at 35 s the limit of 30 s has passed.
    """
    post = fake_post(not_sent(requests.exceptions.ConnectionError('Connection refused')), uploading(clock, 10))
    tg = make_requests(max_request_attempts=5, interval=5, max_send_time=30)

    assert tg.post('sendMessage', data={'chat_id': CHAT_ID, 'text': 'x' * 100000}) is False

    assert len(post.calls) == 2
    assert clock.sleeps == [5]
    lines = output_lines(capsys)
    assert len(lines) == 3, lines
    stopped = 'the upload was stopped by the time limit (max_send_time is 30 s) at 49,152 of '
    assert lines[1].startswith(f"|WARNING| Attempt 2/5 to send 'sendMessage' failed: {stopped}"), lines
    assert lines[2].startswith(f"|WARNING| Telegram send failed after 2 attempts / 35 s: {stopped}"), lines


def test_upload_whose_last_block_leaves_before_max_send_time_is_not_stopped(make_requests, fake_post, clock, capsys):
    """
    The three blocks leave at 0, 10 and 20 s. The read that finds the end of the body comes at 30 s, after
    the limit of 25 s: the request was sent in full by then, and its answer is taken.
    """
    post = fake_post(uploading(clock, 10))
    data = {'chat_id': CHAT_ID, 'text': 'x' * 40000}

    assert make_requests(max_send_time=25).post('sendMessage', data=data) is True

    assert len(post.calls) == 1
    assert 2 * BLOCK < len(post.sent[0].body) <= 3 * BLOCK
    assert output_lines(capsys) == []


def test_upload_stopped_by_max_send_time_after_a_lost_answer_keeps_the_note_of_it(
        make_requests, fake_post, clock, capsys
):
    """
    The first attempt was sent in full and got no answer, the upload of the second one is stopped:
    the last line still says that the message may have been delivered.
    """
    post = fake_post(requests.exceptions.ReadTimeout('Read timed out.'), uploading(clock, 10))
    tg = make_requests(max_request_attempts=5, interval=5, max_send_time=30)

    assert tg.post('sendMessage', data={'chat_id': CHAT_ID, 'text': 'x' * 100000}) is False

    assert len(post.calls) == 2
    lines = output_lines(capsys)
    assert len(lines) == 3, lines
    assert lines[0].endswith(SENT_IN_FULL), lines
    assert 'the upload was stopped by the time limit (max_send_time is 30 s) at 49,152 of ' in lines[1], lines
    assert lines[2].startswith(
        '|WARNING| Telegram send was not confirmed after 2 attempts / 35 s: the upload was stopped by the time limit'
    ), lines
    assert lines[2].endswith(
        '. Attempts that sent the request in full and got no answer: 1, the message may have been delivered'
    ), lines


# 5. 429 with retry_after

def test_429_sleeps_retry_after_plus_two_and_retries(make_requests, fake_post, clock):
    post = fake_post(
        error_response(429, 'Too Many Requests: retry after 3', parameters={'retry_after': 3}),
        response(200)
    )

    assert make_requests(interval=1).post('sendMediaGroup', data={}) is True
    assert len(post.calls) == 2
    assert clock.sleeps == [5]


def test_429_retry_after_past_deadline_returns_false_without_sleeping_past_it(make_requests, fake_post, clock):
    post = fake_post(
        error_response(429, 'Too Many Requests: retry after 100', parameters={'retry_after': 100}),
        response(200)
    )
    start = clock.now

    assert make_requests(max_send_time=60).post('sendMediaGroup', data={}) is False
    assert len(post.calls) == 1
    assert clock.now - start <= 60


def test_429_retry_after_within_deadline_is_waited(make_requests, fake_post, clock):
    post = fake_post(
        error_response(429, 'Too Many Requests: retry after 50', parameters={'retry_after': 50}),
        response(200)
    )

    assert make_requests(max_send_time=62).post('sendMediaGroup', data={}) is True
    assert len(post.calls) == 2
    assert clock.sleeps == [52]
    assert post.calls[1][1]['timeout'] == (10, 10)  # the least time a retry is started with


def test_429_retry_after_that_leaves_no_time_for_the_answer_is_not_waited(make_requests, fake_post, clock):
    """
    After the pause 8 s would be left: the request would be sent with a read timeout too short to get the answer.
    """
    post = fake_post(
        error_response(429, 'Too Many Requests: retry after 50', parameters={'retry_after': 50}),
        response(200)
    )

    assert make_requests(max_send_time=60).post('sendMediaGroup', data={}) is False
    assert len(post.calls) == 1
    assert clock.sleeps == []


def test_429_on_every_attempt_returns_false(make_requests, fake_post, clock):
    post = fake_post(error_response(429, 'Too Many Requests: retry after 1', parameters={'retry_after': 1}))

    assert make_requests(max_request_attempts=3).post('sendMediaGroup', data={}) is False
    assert len(post.calls) == 3
    assert clock.sleeps == [3, 3]


# 6. 4xx other than 429: no retries

@pytest.mark.parametrize('status_code, description', [
    (400, 'Bad Request: file must be non-empty'),
    (401, 'Unauthorized'),
    (403, 'Forbidden: bot was kicked from the group chat'),
    (404, 'Not Found'),
])
def test_4xx_returns_false_after_one_call(make_requests, fake_post, clock, capsys, status_code, description):
    post = fake_post(error_response(status_code, description), response(200))

    assert make_requests().post('sendDocument', data={}) is False
    assert len(post.calls) == 1
    assert clock.sleeps == []
    assert output_lines(capsys) == [f"|WARNING| Telegram rejected 'sendDocument': HTTP {status_code}: {description}"]


# 3xx: the Bot API never redirects, a redirect is not followed and not retried

@pytest.mark.parametrize('status_code', [301, 302, 303, 307, 308])
def test_redirect_returns_false_after_one_call(make_requests, fake_post, clock, capsys, status_code):
    moved = response(status_code, text='<html>Moved</html>', headers={'Location': 'https://example.com/elsewhere'})
    post = fake_post(moved, response(200))

    assert make_requests().post('sendMessage', data={'chat_id': CHAT_ID}) is False

    assert len(post.calls) == 1
    assert post.calls[0][1]['allow_redirects'] is False
    assert clock.sleeps == []
    assert output_lines(capsys) == [f"|WARNING| Telegram rejected 'sendMessage': HTTP {status_code}: <html>Moved</html>"]


@pytest.mark.parametrize('status_code, location', [
    (302, '/moved'),
    (307, '/moved'),
    (302, 'http://127.0.0.1:99999/moved'),
])
def test_redirect_of_local_server_is_not_followed(
        make_requests, real_network, local_server, capsys, status_code, location
):
    """
    Real requests: the redirect would go to the same local server (302 as a GET, 307 as a POST), so a followed
    redirect or a retry would show up there as a second request.
    """
    server = local_server((status_code, '<html>Moved</html>', {'Location': location}), (200, '{"ok": true, "result": {}}'))
    tg = make_requests(timeout=(5, 5))
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    assert tg.post('sendMessage', data={'chat_id': CHAT_ID, 'text': 'hi'}) is False

    assert [(received.method, received.path) for received in server.received] == [('POST', f"/bot{TOKEN}/sendMessage")]
    assert output_lines(capsys) == [f"|WARNING| Telegram rejected 'sendMessage': HTTP {status_code}: <html>Moved</html>"]


@pytest.mark.parametrize('location', [
    pytest.param('http://[broken/', id='invalid IPv6 host'),
    pytest.param('/moved/\xff', id='not UTF-8'),
])
def test_redirect_with_unusable_location_returns_false_after_one_request(
        make_requests, real_network, local_server, capsys, location
):
    """
    requests prepares the next request of a redirect even with allow_redirects=False (Response.next) and raises
    ValueError on a Location it cannot parse. post() does not retry a ValueError, so the 3xx is sent once.
    """
    server = local_server((302, '<html>Moved</html>', {'Location': location}), (200, '{"ok": true, "result": {}}'))
    tg = make_requests(timeout=(5, 5), max_request_attempts=3)
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    assert tg.post('sendMessage', data={'chat_id': CHAT_ID, 'text': 'hi'}) is False

    lines = output_lines(capsys)
    assert len(server.received) == 1, lines
    assert len(lines) == 1 and lines[0].startswith("|WARNING| Unable to send 'sendMessage': "), lines


# 7. 5xx with an HTML body

@pytest.mark.parametrize('status_code', [500, 502, 503, 504])
def test_5xx_with_html_body_is_retried(make_requests, fake_post, clock, status_code):
    post = fake_post(response(status_code, text=BAD_GATEWAY_HTML), response(200))

    assert make_requests(interval=4).post('sendMediaGroup', data={}) is True
    assert len(post.calls) == 2
    assert clock.sleeps == [4]


def test_502_with_html_body_on_every_attempt_returns_false(make_requests, fake_post, capsys):
    post = fake_post(response(502, text=BAD_GATEWAY_HTML))

    assert make_requests(max_request_attempts=3).post('sendMediaGroup', data={}) is False
    assert len(post.calls) == 3
    out = output(capsys)
    assert 'HTTP502' in out
    assert flat('502 Bad Gateway') in out


def test_html_body_with_markup_like_text_does_not_escape(make_requests, fake_post, capsys):
    html = '<html><script>var m = location.pathname.match(/bot/) || [/default/];</script>502 Bad Gateway</html>'
    post = fake_post(response(502, text=html), response(200))

    assert make_requests().post('sendMediaGroup', data={}) is True
    assert len(post.calls) == 2
    assert flat('match(/bot/) || [/default/];</script>') in output(capsys)


@pytest.mark.parametrize('source', ['http body', 'network error'])
def test_long_error_text_is_cut_in_output(make_requests, fake_post, capsys, source):
    prefix = 'HTTP 502: ' if source == 'http body' else 'ConnectionError: '
    head = 'x' * (CUT - len(prefix))
    text = head + 'TAIL' * 500
    fake_post(response(502, text=text) if source == 'http body' else requests.exceptions.ConnectionError(text))

    assert make_requests(max_request_attempts=1).post('sendMessage', data={}) is False

    # The lines are longer than any terminal and are not wrapped
    assert output_lines(capsys) == [
        f"|WARNING| Attempt 1/1 to send 'sendMessage' failed: {prefix}{head}...",
        f"|WARNING| Telegram send failed after 1 attempts / 0 s: {prefix}{head}...",
    ]


# A deeply nested JSON body: json raises RecursionError, not ValueError

DEEP_JSON = [
    pytest.param('[' * 100000, id='unclosed arrays'),
    pytest.param('[' * 100000 + ']' * 100000, id='closed arrays'),
    pytest.param('{"a": ' * 100000, id='objects'),
]


@pytest.mark.parametrize('text', DEEP_JSON)
def test_parse_body_of_deeply_nested_json_returns_text(text):
    assert TelegramRequests._parse_body(response(502, text=text, content_type='application/json')) == {
        'description': text
    }


@pytest.mark.parametrize('text', DEEP_JSON)
@pytest.mark.parametrize('status_code, calls, sleeps, expected', [
    (400, 1, [], False),
    (502, 2, [1], True),
    (429, 2, [12], True),  # no retry_after in the body: the default 10 + 2
])
def test_deeply_nested_json_body_does_not_escape(
        make_requests, fake_post, clock, capsys, text, status_code, calls, sleeps, expected
):
    post = fake_post(response(status_code, text=text, content_type='application/json'), response(200))

    assert make_requests(interval=1).post('sendMessage', data={}) is expected

    assert len(post.calls) == calls
    assert clock.sleeps == sleeps
    prefix = f"HTTP {status_code}: "
    lines = output_lines(capsys)
    assert len(lines) == 1
    assert lines[0].endswith(f": {prefix}{text[:CUT - len(prefix)]}...")


# A body that json has parsed but str() cannot print. Python 3.14 limits the nesting by the stack size, and where
# printing takes more stack than parsing (Linux), '[' * 100000 + ']' * 100000 passes the first and fails the second

class Unprintable(list):
    def __repr__(self) -> str:
        raise RecursionError('maximum recursion depth exceeded while getting the repr of an object')


UNPRINTABLE_TEXT = '{"ok": false, "result": [[[[]]]]}'

UNPRINTABLE_BODIES = [
    pytest.param(lambda: Unprintable(), id='list'),
    pytest.param(lambda: {'ok': False, 'result': Unprintable()}, id='dict'),
    pytest.param(lambda: {'ok': False, 'description': Unprintable()}, id='description'),
]


def unprintable_response(status_code: int, body) -> requests.Response:
    result = response(status_code, text=UNPRINTABLE_TEXT, content_type='application/json')
    result.json = lambda **kwargs: body
    return result


@pytest.mark.parametrize('make_body', UNPRINTABLE_BODIES)
def test_parse_body_that_cannot_be_printed_returns_text(make_body):
    result = TelegramRequests._parse_body(unprintable_response(502, make_body()))

    assert list(result) == ['description']
    assert result['description'] == UNPRINTABLE_TEXT


@pytest.mark.parametrize('make_body', UNPRINTABLE_BODIES)
@pytest.mark.parametrize('status_code, calls, sleeps, expected', [
    (400, 1, [], False),
    (502, 2, [1], True),
    (429, 2, [12], True),  # no retry_after in the text: the default 10 + 2
])
def test_body_that_cannot_be_printed_does_not_escape(
        make_requests, fake_post, clock, capsys, make_body, status_code, calls, sleeps, expected
):
    post = fake_post(unprintable_response(status_code, make_body()), response(200))

    assert make_requests(interval=1).post('sendMessage', data={}) is expected

    assert len(post.calls) == calls
    assert clock.sleeps == sleeps
    lines = output_lines(capsys)
    assert len(lines) == 1
    assert lines[0].endswith(f": HTTP {status_code}: {UNPRINTABLE_TEXT}")


# 8. Secrets are not printed

def test_token_is_not_printed_on_network_error(make_requests, fake_post, capsys):
    fake_post(
        requests.exceptions.ConnectionError(
            f"HTTPSConnectionPool(host='api.telegram.org', port=443): "
            f"Max retries exceeded with url: /bot{TOKEN}/sendMediaGroup"
        ),
        requests.exceptions.ReadTimeout(f"Read timed out: /bot{quote(TOKEN, safe='')}/sendMediaGroup"),
    )

    assert make_requests(max_request_attempts=3).post('sendMediaGroup', data={}) is False

    out = output(capsys)
    assert TOKEN not in out
    assert quote(TOKEN, safe='') not in out
    assert TOKEN.split(':')[1] not in out
    assert '/bot***/sendMediaGroup' in out


@pytest.mark.parametrize('token', [TOKEN + ' ', ' ' + TOKEN, TOKEN + '\n', TOKEN + '\r\n', TOKEN + '\t'],
                         ids=['trailing space', 'leading space', 'trailing LF', 'trailing CRLF', 'trailing tab'])
def test_token_with_whitespace_is_masked_in_network_error(make_requests, fake_post, capsys, token):
    """
    requests sends such a token in the url percent-encoded (a space as %20), so it is neither the token nor
    quote(token, safe='') in the text of the error.
    """
    paths = []

    def refuse(url, kwargs):
        paths.append(urlsplit(requests.Request('POST', url).prepare().url).path)
        return requests.exceptions.ConnectionError(
            f"HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries exceeded with url: {paths[-1]} "
            f"(Caused by NewConnectionError('Failed to establish a new connection: [Errno 111] Connection refused'))"
        )

    fake_post(refuse)

    assert make_requests(token=token, max_request_attempts=2).post('sendMessage', data={}) is False

    assert TOKEN in paths[0] and token not in paths[0]  # the url has the token, encoded
    out = output(capsys)
    assert TOKEN[:12] not in out
    assert TOKEN.split(':')[1] not in out
    assert out.count('/bot***/sendMessage') == 3


def test_token_with_trailing_space_is_masked_in_real_connection_error(make_requests, real_network, monkeypatch, capsys):
    """
    The text of a real requests error: a port with nothing listening on it refuses (or, on Windows, times out).
    """
    errors = []

    def recording_post(url, **kwargs):
        assert kwargs.get('allow_redirects') is False
        try:
            return REAL_POST(url, **kwargs)
        except Exception as e:
            errors.append(str(e))
            raise

    monkeypatch.setattr(tr_module.requests, 'post', recording_post)
    closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    try:
        closed.bind(('127.0.0.1', 0))  # bound, not listening: connections to it are refused
        tg = make_requests(token=TOKEN + ' ', max_request_attempts=1, timeout=(0.5, 0.5))
        tg.tg_host = f"http://127.0.0.1:{closed.getsockname()[1]}"
        assert tg.post('sendMessage', data={}) is False
    finally:
        closed.close()

    assert len(errors) == 1
    assert f"/bot{TOKEN}%20/sendMessage" in errors[0], errors[0]
    out = output(capsys)
    assert TOKEN[:12] not in out
    assert TOKEN.split(':')[1] not in out
    assert '/bot***/sendMessage' in out


@pytest.mark.parametrize('inside', [12, 20, 30])
@pytest.mark.parametrize('secret', [TOKEN, quote(TOKEN, safe='')], ids=['token', 'quoted token'])
@pytest.mark.parametrize('source', ['http body', 'network error'])
def test_secret_straddling_the_cut_is_not_printed_even_partly(make_requests, fake_post, capsys, source, secret, inside):
    """
    The secret starts `inside` characters before the cut of the error text: it is masked before the text is cut.
    """
    prefix = 'HTTP 502: ' if source == 'http body' else 'ConnectionError: '
    text = 'x' * (CUT - len(prefix) - inside) + secret + ' tail' * 200
    fake_post(response(502, text=text) if source == 'http body' else requests.exceptions.ConnectionError(text))

    assert make_requests(max_request_attempts=2).post('sendMessage', data={}) is False

    out = output(capsys)
    for form in (TOKEN, quote(TOKEN, safe='')):
        assert form[:12] not in out
    assert out.count(flat('x' * 10 + '***')) == 3
    assert '...' in out


def test_token_is_not_printed_in_error_description(make_requests, fake_post, capsys):
    fake_post(error_response(404, f"Not Found: /bot{TOKEN}/sendMessage"))

    assert make_requests().post('sendMessage', data={}) is False
    out = output(capsys)
    assert TOKEN not in out
    assert '***' in out


@pytest.mark.parametrize('password', ['Pr0xy-S3cret', 'p@ss:w0rd!'])
def test_proxy_password_is_masked(make_requests, fake_post, capsys, password):
    proxy_url = f"http://proxy-user:{password}@10.0.0.1:3128"
    tg = make_requests(max_request_attempts=2)
    tg.proxies = {'http': proxy_url, 'https': proxy_url}
    post = fake_post(requests.exceptions.ProxyError(
        f"Unable to connect to proxy {proxy_url}, quoted: {quote(password, safe='')}"
    ))

    assert tg.post('sendMessage', data={}) is False
    assert post.calls[0][1]['proxies'] == tg.proxies

    out = output(capsys)
    assert flat(password) not in out
    assert quote(password, safe='') not in out
    assert '***' in out


def test_output_has_mode_and_file_names_but_not_data(make_requests, fake_post, capsys, tmp_path):
    path = tmp_path / 'conversion_full.zip'
    path.write_bytes(b'PK\x03\x04 zip content')
    data = {
        'chat_id': CHAT_ID,
        'caption': 'Private caption 7f3a',
        'media': json.dumps([{'type': 'document', 'media': 'attach://conversion_full.zip'}]),
    }
    post = fake_post(
        requests.exceptions.ConnectionError('Connection reset by peer'),
        error_response(400, 'Bad Request: file must be non-empty')
    )

    with open(str(path), 'rb') as file:
        assert make_requests().post('sendMediaGroup', data=data, files={'conversion_full.zip': file}) is False

    assert len(post.calls) == 2
    out = output(capsys)
    assert CHAT_ID not in out
    assert flat('Private caption 7f3a') not in out
    assert 'attach://' not in out
    assert 'sendMediaGroup' in out
    assert 'conversion_full.zip' in out


# The output: text is printed literally, a failing print or stdout does not break the send

def failure_lines(source: str, text: str) -> list:
    """
    The lines of a post('sendMessage') with max_request_attempts=1 that fails with a 400 `text` description or a
    ConnectionError(`text`).
    """
    if source == 'error description':
        return [f"|WARNING| Telegram rejected 'sendMessage': HTTP 400: {text}"]
    return [
        f"|WARNING| Attempt 1/1 to send 'sendMessage' failed: ConnectionError: {text}",
        f"|WARNING| Telegram send failed after 1 attempts / 0 s: ConnectionError: {text}",
    ]


@pytest.mark.parametrize('text', [
    '[name]', '[bold red]alarm[/bold red]', '[/]', '[/default/]', '[link=http://example.com]x[/link]',
    'C:\\temp\\[name]', '\\[escaped]',
])
@pytest.mark.parametrize('source', ['network error', 'error description'])
def test_markup_like_text_in_error_is_printed_literally(make_requests, fake_post, capsys, source, text):
    message = f"Bad thing {text} happened"
    fake_post(error_response(400, message) if source == 'error description'
              else requests.exceptions.ConnectionError(message))

    assert make_requests(max_request_attempts=1).post('sendMessage', data={}) is False
    assert output_lines(capsys) == failure_lines(source, message)


@pytest.mark.parametrize('text', [
    pytest.param('Bad Request: wrong file id :x: or :thumbs_up:', id='emoji code'),
    pytest.param('Bad Request: no such folder C:\\reports\\', id='trailing backslash'),
    pytest.param('Bad Request: [bold]:x:[/bold] in C:\\a\\\\', id='markup, emoji code and two trailing backslashes'),
])
@pytest.mark.parametrize('source', ['network error', 'error description'])
def test_other_rich_syntax_in_error_is_printed_literally(make_requests, fake_post, capsys, source, text):
    fake_post(error_response(400, text) if source == 'error description' else requests.exceptions.ConnectionError(text))

    assert make_requests(max_request_attempts=1).post('sendMessage', data={}) is False
    assert output_lines(capsys) == failure_lines(source, text)


LITERAL_TEXTS = [
    pytest.param('|WARNING| [bold]not bold[/bold] [name] [/]', id='markup'),
    pytest.param('wrong file id :x: :thumbs_up: :smiley:', id='emoji codes'),
    pytest.param('no such folder C:\\reports\\', id='trailing backslash'),
    pytest.param('two trailing backslashes \\\\', id='two trailing backslashes'),
    pytest.param('\\[escaped] [link=http://example.com]x[/link] [/default/]', id='escaped markup and a link'),
    pytest.param('x' * 1000, id='a line longer than a terminal'),
]


@pytest.mark.parametrize('text', LITERAL_TEXTS)
@pytest.mark.parametrize('style', ['default', None, 'bold blue'])
def test_log_prints_text_literally(capsys, text, style):
    if style == 'default':
        TelegramRequests._log(text)
    else:
        TelegramRequests._log(text, style=style)

    assert capsys.readouterr().out == text + '\n'


@pytest.mark.parametrize('text, expected', [
    pytest.param('surrogate \ud800 here', 'surrogate \\ud800 here', id='lone surrogate'),
    pytest.param(12345, '12345', id='not a str'),
])
def test_log_prints_any_text(capsys, text, expected):
    TelegramRequests._log(text)

    assert capsys.readouterr().out == expected + '\n'


def test_log_style_none_prints_plain_text(monkeypatch, capsys):
    monkeypatch.setattr(tr_module, '_LogConsole', ColorLogConsole)

    TelegramRequests._log('|WARNING| a [b]warning[/b]')
    TelegramRequests._log('an echo of a [b]message[/b] :x:', style=None)
    TelegramRequests._log('an empty style', style='')

    assert capsys.readouterr().out == (
        '\x1b[31m|WARNING| a [b]warning[/b]\x1b[0m\n'
        'an echo of a [b]message[/b] :x:\n'
        'an empty style\n'
    )


# stdout that cannot encode the text

def test_text_that_stdout_cannot_encode_is_escaped(monkeypatch):
    raw, stdout = cp1251_stdout()
    monkeypatch.setattr(sys, 'stdout', stdout)

    TelegramRequests._log('Отчёт 中文 😀 ✓')
    TelegramRequests._log('Следующая строка')

    assert raw.getvalue().decode('cp1251') == 'Отчёт \\u4e2d\\u6587 \\U0001f600 \\u2713\nСледующая строка\n'


def test_post_with_cp1251_stdout_prints_every_line(make_requests, fake_post, monkeypatch):
    raw, stdout = cp1251_stdout()
    monkeypatch.setattr(sys, 'stdout', stdout)
    fake_post(
        requests.exceptions.ConnectionError('Соединение разорвано 中文 😀'),
        error_response(400, 'Bad Request: чат не найден')
    )

    assert make_requests().post('sendMessage', data={}) is False

    assert raw.getvalue().decode('cp1251').splitlines() == [
        "|WARNING| Attempt 1/10 to send 'sendMessage' failed: ConnectionError: "
        "Соединение разорвано \\u4e2d\\u6587 \\U0001f600",
        "|WARNING| Telegram rejected 'sendMessage': HTTP 400: Bad Request: чат не найден",
    ]


def test_failed_write_does_not_break_the_next_line(make_requests, fake_post, monkeypatch):
    """
    rich's global print keeps a line it failed to write in its buffer, and every later print fails on it again.
    _log uses a new console for every line: after a failed write the next line is printed by rich, once.
    """
    stdout = MisreportedStdout()
    monkeypatch.setattr(sys, 'stdout', stdout)
    fake_post(
        requests.exceptions.ConnectionError('Соединение разорвано 中文 😀'),
        error_response(400, 'Bad Request: чат не найден')
    )

    assert make_requests().post('sendMessage', data={}) is False

    assert stdout.lines() == [
        # The write of rich failed: the ASCII fallback
        ascii_escaped(
            "|WARNING| Attempt 1/10 to send 'sendMessage' failed: ConnectionError: Соединение разорвано 中文 😀"
        ),
        # Printed by rich: the fallback would have escaped the Cyrillic text
        "|WARNING| Telegram rejected 'sendMessage': HTTP 400: Bad Request: чат не найден",
    ]


# A broken pipe, a closed pipe, no stdout

def attempt_lines(case: str) -> list:
    """
    The lines of post('sendMessage') with max_request_attempts=2 and ConnectionError('Connection reset')
    on every attempt, with the proxy line before every attempt in the case 'proxy'.
    """
    proxy_line = '|INFO| The message to Telegram will be sent via proxy'
    lines = [
        "|WARNING| Attempt 1/2 to send 'sendMessage' failed: ConnectionError: Connection reset",
        "|WARNING| Attempt 2/2 to send 'sendMessage' failed: ConnectionError: Connection reset",
        '|WARNING| Telegram send failed after 2 attempts / 0 s: ConnectionError: Connection reset',
    ]
    if case == 'proxy':
        return [proxy_line, lines[0], proxy_line, lines[1], lines[2]]
    return lines


@pytest.mark.parametrize('case', ['network error', 'proxy', 'no token', 'no chat id'])
def test_broken_pipe_stdout_does_not_exit_or_escape_post(
        make_requests, fake_post, monkeypatch, broken_stdout, broken_pipe_calls, case
):
    post = fake_post(requests.exceptions.ConnectionError('Connection reset'))
    tg = make_requests(max_request_attempts=2)
    expected = attempt_lines(case)
    if case != 'network error':
        decorator_lines = setup_print_case(tg, case)
        if case != 'proxy':
            expected = decorator_lines
    monkeypatch.setattr(sys, 'stdout', broken_stdout)

    try:
        result = tg.post('sendMessage', data={})
    except SystemExit as e:  # rich's own reaction to a broken pipe
        pytest.fail(f"post() raised SystemExit({e.code}) on a broken pipe")

    assert result is False
    assert len(post.calls) == (2 if case in ('network error', 'proxy') else 0)
    assert broken_stdout.writes == [line + '\n' for line in expected]  # every line was tried once
    assert len(broken_pipe_calls) == len(expected)


def test_line_after_broken_pipe_is_printed(monkeypatch, capsys, broken_stdout, broken_pipe_calls):
    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stdout', broken_stdout)
        TelegramRequests._log('to the broken pipe')

    TelegramRequests._log('to the working stdout')

    assert broken_stdout.writes == ['to the broken pipe\n']
    assert len(broken_pipe_calls) == 1
    assert capsys.readouterr().out == 'to the working stdout\n'


def test_closed_pipe_stdout_does_not_escape_post(make_requests, fake_post, monkeypatch):
    """
    A real pipe whose reader is closed: a write raises BrokenPipeError on POSIX and OSError(EINVAL) on Windows.
    """
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    stdout = io.TextIOWrapper(io.FileIO(write_fd, 'w'), encoding='utf-8', write_through=True)
    post = fake_post(requests.exceptions.ConnectionError('Connection reset'), response(200))
    tg = make_requests()
    setup_print_case(tg, 'proxy')

    try:
        with monkeypatch.context() as patch:
            patch.setattr(sys, 'stdout', stdout)
            result = tg.post('sendMessage', data={})
    except SystemExit as e:
        pytest.fail(f"post() raised SystemExit({e.code}) on a closed pipe")
    finally:
        with contextlib.suppress(OSError, ValueError):
            stdout.close()

    assert result is True
    assert len(post.calls) == 2


@pytest.mark.parametrize('case', ['network error', 'proxy', 'no token', 'no chat id'])
def test_no_stdout_does_not_escape_post(make_requests, fake_post, monkeypatch, case):
    """
    pythonw.exe and Windows services run with sys.stdout None.
    """
    post = fake_post(requests.exceptions.ConnectionError('Connection reset'), response(200))
    tg = make_requests()
    if case != 'network error':
        setup_print_case(tg, case)
    monkeypatch.setattr(sys, 'stdout', None)

    assert tg.post('sendMessage', data={}) is (case in ('network error', 'proxy'))
    assert len(post.calls) == (2 if case in ('network error', 'proxy') else 0)


# A console that fails: the ASCII fallback

CONSOLE_ERRORS = [
    pytest.param(
        UnicodeEncodeError('charmap', 'Соединение', 0, 1, 'character maps to <undefined>'), id='UnicodeEncodeError'
    ),
    pytest.param(OSError(22, 'Invalid argument'), id='OSError'),
    pytest.param(ValueError('I/O operation on closed file.'), id='ValueError'),
    pytest.param(RuntimeError('reentrant call'), id='RuntimeError'),
]


def break_console(monkeypatch, where: str, error: BaseException) -> None:
    """
    Makes the rich output of _log fail: its print(), or the creation of the console.
    """
    if where == 'print':
        monkeypatch.setattr(tr_module._LogConsole, 'print', failing_print(error))
    else:
        monkeypatch.setattr(tr_module, '_LogConsole', failing_print(error))


@pytest.mark.parametrize('where', ['print', 'console'])
@pytest.mark.parametrize('error', CONSOLE_ERRORS)
@pytest.mark.parametrize('outcomes, expected, lines', [
    pytest.param((requests.exceptions.ConnectionError('Connection reset'),), False, 3, id='network error'),
    pytest.param((error_response(400, 'Bad Request'),), False, 1, id='4xx'),
    pytest.param((response(502, text=BAD_GATEWAY_HTML), response(200)), True, 1, id='5xx then 200'),
])
def test_failing_console_does_not_escape_post(
        make_requests, fake_post, monkeypatch, capsys, where, error, outcomes, expected, lines
):
    fake_post(*outcomes)
    break_console(monkeypatch, where, error)

    assert make_requests(max_request_attempts=2).post('sendMessage', data={}) is expected
    assert len(output_lines(capsys)) == lines  # printed by the fallback


@pytest.mark.parametrize('where', ['print', 'console'])
def test_failing_console_falls_back_to_ascii_text(make_requests, fake_post, monkeypatch, capsys, where):
    break_console(
        monkeypatch, where, UnicodeEncodeError('charmap', 'Соединение', 0, 1, 'character maps to <undefined>')
    )
    fake_post(requests.exceptions.ConnectionError(f"Соединение разорвано ✗ [name] :x: /bot{TOKEN}/sendMessage\\"))

    assert make_requests(max_request_attempts=2).post('sendMessage', data={}) is False

    captured = capsys.readouterr()
    assert captured.err == ''
    assert captured.out.isascii()
    error = ascii_escaped('ConnectionError: Соединение разорвано ✗ [name] :x: /bot***/sendMessage\\')
    assert captured.out.splitlines() == [
        f"|WARNING| Attempt 1/2 to send 'sendMessage' failed: {error}",
        f"|WARNING| Attempt 2/2 to send 'sendMessage' failed: {error}",
        f"|WARNING| Telegram send failed after 2 attempts / 0 s: {error}",
    ]
    assert TOKEN not in captured.out


@pytest.mark.parametrize('where', ['print', 'console'])
def test_failing_console_and_builtin_print_do_not_escape_post(make_requests, fake_post, monkeypatch, capsys, where):
    fake_post(requests.exceptions.ConnectionError('Соединение разорвано'))
    break_console(monkeypatch, where, UnicodeEncodeError('charmap', 'С', 0, 1, 'no'))
    tg = make_requests(max_request_attempts=2)

    with monkeypatch.context() as patch:
        patch.setattr(tr_module.builtins, 'print', failing_print(OSError(22, 'Invalid argument')))
        result = tg.post('sendMessage', data={})

    assert result is False
    assert capsys.readouterr().out == ''


def test_keyboard_interrupt_in_console_is_not_swallowed(make_requests, fake_post, monkeypatch):
    post = fake_post(requests.exceptions.ConnectionError('Connection reset'), response(200))
    break_console(monkeypatch, 'print', KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        make_requests().post('sendMessage', data={})

    assert len(post.calls) == 1


# The lines outside the retry loop: the proxy line and the lines of the decorators

@pytest.mark.parametrize('case', ['proxy', 'no token', 'no chat id'])
def test_lines_outside_retry_loop_are_printed(make_requests, fake_post, capsys, case):
    post = fake_post(response(200))
    tg = make_requests()
    expected = setup_print_case(tg, case)

    assert tg.post('sendMessage', data={}) is (case == 'proxy')
    assert len(post.calls) == (1 if case == 'proxy' else 0)
    assert output_lines(capsys) == expected


def test_proxy_line_is_printed_before_every_attempt(make_requests, fake_post, capsys):
    post = fake_post(requests.exceptions.ConnectionError('Connection reset'))
    tg = make_requests(max_request_attempts=2)
    setup_print_case(tg, 'proxy')

    assert tg.post('sendMessage', data={}) is False
    assert len(post.calls) == 2
    assert post.calls[0][1]['proxies'] == {'https': 'http://10.0.0.1:3128'}
    assert output_lines(capsys) == attempt_lines('proxy')


@pytest.mark.parametrize('where', ['print', 'console'])
@pytest.mark.parametrize('error', CONSOLE_ERRORS)
@pytest.mark.parametrize('case', ['proxy', 'no token', 'no chat id'])
def test_failing_console_outside_retry_loop_does_not_escape_post(
        make_requests, fake_post, monkeypatch, capsys, case, error, where
):
    post = fake_post(response(200))
    tg = make_requests()
    expected = setup_print_case(tg, case)
    break_console(monkeypatch, where, error)

    assert tg.post('sendMessage', data={}) is (case == 'proxy')
    assert len(post.calls) == (1 if case == 'proxy' else 0)
    assert output_lines(capsys) == expected  # printed by the fallback


@pytest.mark.parametrize('case', ['proxy', 'no token', 'no chat id'])
def test_failing_console_and_builtin_print_outside_retry_loop_do_not_escape_post(
        make_requests, fake_post, monkeypatch, capsys, case
):
    post = fake_post(response(200))
    tg = make_requests()
    setup_print_case(tg, case)
    break_console(monkeypatch, 'print', OSError(22, 'Invalid argument'))

    with monkeypatch.context() as patch:
        patch.setattr(tr_module.builtins, 'print', failing_print(OSError(22, 'Invalid argument')))
        result = tg.post('sendMessage', data={})

    assert result is (case == 'proxy')
    assert len(post.calls) == (1 if case == 'proxy' else 0)
    assert capsys.readouterr().out == ''


# Errors that are not RequestException

LOW_LEVEL_ERRORS = [
    pytest.param(lambda: OSError('Network is unreachable'), id='OSError'),
    pytest.param(lambda: ConnectionResetError(104, 'Connection reset by peer'), id='ConnectionResetError'),
    pytest.param(lambda: socket.timeout('timed out'), id='socket.timeout'),
    pytest.param(lambda: ssl.SSLError('EOF occurred in violation of protocol'), id='ssl.SSLError'),
    pytest.param(lambda: http.client.IncompleteRead(b'{"ok":', 100), id='http.client.IncompleteRead'),
    pytest.param(
        lambda: http.client.RemoteDisconnected('Remote end closed connection without response'),
        id='http.client.RemoteDisconnected'
    ),
    pytest.param(
        lambda: urllib3.exceptions.ProtocolError('Connection aborted.', ConnectionResetError(104, 'reset')),
        id='urllib3.ProtocolError'
    ),
    pytest.param(lambda: urllib3.exceptions.ReadTimeoutError(None, '/', 'Read timed out.'), id='urllib3.ReadTimeoutError'),
]


@pytest.mark.parametrize('make_error', LOW_LEVEL_ERRORS)
def test_low_level_error_on_every_attempt_does_not_escape(make_requests, fake_post, make_error):
    post = fake_post(lambda url, kwargs: make_error())

    assert make_requests(max_request_attempts=3).post('sendMessage', data={}) is False
    assert len(post.calls) == 3


@pytest.mark.parametrize('make_error', LOW_LEVEL_ERRORS)
def test_low_level_error_then_success_returns_true(make_requests, fake_post, make_error):
    post = fake_post(make_error(), response(200))

    assert make_requests().post('sendMessage', data={}) is True
    assert len(post.calls) == 2


# ValueError from requests.post, e.g. a proxy url that cannot be parsed: it fails the same way every time,
# so post() returns False after one call, without a pause and without raising

VALUE_ERRORS = [
    pytest.param(lambda: ValueError('Invalid IPv6 URL'), id='ValueError'),
    pytest.param(
        lambda: UnicodeEncodeError('latin-1', 'Отчёт', 0, 1, 'ordinal not in range(256)'), id='UnicodeEncodeError'
    ),
    pytest.param(lambda: ValueError('Port out of range 0-65535'), id='port out of range'),
    pytest.param(lambda: urllib3.exceptions.LocationParseError('[broken'), id='urllib3.LocationParseError'),
]


@pytest.mark.parametrize('make_error', VALUE_ERRORS)
def test_value_error_from_requests_post_is_not_retried(make_requests, fake_post, clock, make_error):
    post = fake_post(make_error(), response(200))

    assert make_requests(interval=3).post('sendMessage', data={}) is False
    assert len(post.calls) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize('make_error', VALUE_ERRORS)
def test_value_error_returns_false_after_one_call(make_requests, fake_post, clock, capsys, make_error):
    post = fake_post(lambda url, kwargs: make_error())

    assert make_requests(max_request_attempts=3, interval=2).post('sendMessage', data={}) is False
    assert len(post.calls) == 1
    assert clock.sleeps == []
    lines = output_lines(capsys)
    assert len(lines) == 1 and lines[0].startswith("|WARNING| Unable to send 'sendMessage': ")


@pytest.mark.parametrize('error', [
    pytest.param(requests.exceptions.InvalidURL('Invalid URL'), id='InvalidURL'),
    pytest.param(requests.exceptions.MissingSchema('No scheme supplied'), id='MissingSchema'),
    pytest.param(requests.exceptions.InvalidSchema('No connection adapters'), id='InvalidSchema'),
    pytest.param(ValueError('Attempted to set connect timeout to 0'), id='invalid timeout'),
])
def test_config_errors_are_not_retried(make_requests, fake_post, clock, error):
    post = fake_post(error)

    assert make_requests(max_request_attempts=10, interval=5).post('sendMessage', data={}) is False
    assert len(post.calls) == 1
    assert clock.sleeps == []


def test_value_error_text_is_printed_without_secrets(make_requests, fake_post, capsys):
    proxy_url = 'http://proxy-user:Pr0xy-S3cret@10.0.0.1:99999'
    tg = make_requests(max_request_attempts=2, interval=2)
    tg.proxies = {'https': proxy_url}
    fake_post(ValueError(f"Failed to parse: {proxy_url} for /bot{TOKEN}/sendMessage"))

    assert tg.post('sendMessage', data={}) is False

    error = 'ValueError: Failed to parse: http://proxy-user:***@10.0.0.1:99999 for /bot***/sendMessage'
    assert output_lines(capsys) == [
        '|INFO| The message to Telegram will be sent via proxy',
        f"|WARNING| Unable to send 'sendMessage': {error}",
    ]


def _no_dns(*args, **kwargs):
    raise AssertionError(f"a name lookup was made: {args}")


@pytest.mark.parametrize('password', ['Pr0xy[S3cret', 'Pr0xy]S3cret'])
def test_unparsable_proxy_url_returns_false_without_connecting(
        make_requests, real_network, monkeypatch, clock, capsys, password
):
    """
    Real requests: a bracket in the proxy password makes requests.post raise a plain ValueError (Invalid IPv6 URL)
    before any connection. It is not retried.
    """
    monkeypatch.setattr(socket, 'getaddrinfo', _no_dns)
    proxy_url = f"http://proxy-user:{password}@10.0.0.1:3128"
    tg = make_requests(max_request_attempts=2, interval=2)
    tg.proxies = {'http': proxy_url, 'https': proxy_url}

    assert tg.post('sendMessage', data={}) is False

    assert clock.sleeps == []
    lines = output_lines(capsys)
    assert lines == [
        '|INFO| The message to Telegram will be sent via proxy',
        "|WARNING| Unable to send 'sendMessage': ValueError: Invalid IPv6 URL",
    ]
    assert 'S3cret' not in ''.join(lines)


# JSON body that is not a dict

NOT_DICT_BODIES = [
    pytest.param([1, 2, 3], id='list'),
    pytest.param('just a string', id='string'),
    pytest.param(None, id='null'),
    pytest.param(42, id='number'),
]


@pytest.mark.parametrize('body', NOT_DICT_BODIES)
def test_4xx_with_body_that_is_not_a_dict(make_requests, fake_post, body):
    post = fake_post(json_response(400, body), response(200))

    assert make_requests().post('sendMessage', data={}) is False
    assert len(post.calls) == 1


@pytest.mark.parametrize('body', NOT_DICT_BODIES)
def test_5xx_with_body_that_is_not_a_dict_is_retried(make_requests, fake_post, body):
    post = fake_post(json_response(502, body), response(200))

    assert make_requests().post('sendMessage', data={}) is True
    assert len(post.calls) == 2


@pytest.mark.parametrize('body', NOT_DICT_BODIES)
def test_429_with_body_that_is_not_a_dict_is_retried(make_requests, fake_post, clock, body):
    post = fake_post(json_response(429, body), response(200))

    assert make_requests().post('sendMessage', data={}) is True
    assert len(post.calls) == 2
    assert len(clock.sleeps) == 1
    assert 2 <= clock.sleeps[0] < Config.MAX_SEND_TIME


# retry_after that is not a usable number

@pytest.mark.parametrize('parameters', [
    pytest.param({'retry_after': 'soon'}, id='text'),
    pytest.param({'retry_after': None}, id='null'),
    pytest.param({'retry_after': [5]}, id='list'),
    pytest.param({'retry_after': {'seconds': 5}}, id='dict'),
    pytest.param({}, id='missing'),
    pytest.param('not a dict', id='parameters is a string'),
    pytest.param(None, id='parameters is null'),
    pytest.param({'retry_after': -5}, id='negative'),
])
def test_429_with_bad_retry_after_is_retried(make_requests, fake_post, clock, parameters):
    post = fake_post(error_response(429, 'Too Many Requests', parameters=parameters), response(200))

    assert make_requests().post('sendMessage', data={}) is True
    assert len(post.calls) == 2
    assert len(clock.sleeps) == 1
    assert 0 <= clock.sleeps[0] < Config.MAX_SEND_TIME


@pytest.mark.parametrize('retry_after, pause', [('3', 5), (1.5, 3.5), (0, 2)])
def test_429_with_numeric_retry_after(make_requests, fake_post, clock, retry_after, pause):
    post = fake_post(error_response(429, 'Too Many Requests', parameters={'retry_after': retry_after}), response(200))

    assert make_requests().post('sendMessage', data={}) is True
    assert len(post.calls) == 2
    assert clock.sleeps == [pause]


@pytest.mark.parametrize('retry_after', ['Infinity', '"inf"', '"Infinity"', '1e999'])
def test_429_with_infinite_retry_after_returns_false(make_requests, fake_post, clock, retry_after):
    post = fake_post(
        response(429, text='{"ok": false, "error_code": 429, "parameters": {"retry_after": %s}}' % retry_after),
        response(200)
    )

    assert make_requests().post('sendMessage', data={}) is False
    assert len(post.calls) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize('body', [
    pytest.param('{"ok": false, "error_code": 429, "parameters": {"retry_after": NaN}}', id='NaN literal'),
    pytest.param('{"ok": false, "error_code": 429, "parameters": {"retry_after": "nan"}}', id='"nan" string'),
])
def test_429_with_nan_retry_after_waits_default_pause(make_requests, fake_post, clock, body):
    post = fake_post(response(429, text=body, content_type='application/json'), response(200))

    assert make_requests().post('sendMessage', data={}) is True
    assert len(post.calls) == 2
    assert clock.sleeps == [12]  # the default retry_after 10 + 2


def test_429_with_huge_integer_retry_after_gives_up_without_sleeping(make_requests, fake_post, clock, capsys):
    """
    A JSON integer of 400 digits: float() of it raises OverflowError. It is an endless wait, so post() gives up.
    """
    post = fake_post(
        response(
            429,
            text='{"ok": false, "error_code": 429, "description": "Too Many Requests", '
                 '"parameters": {"retry_after": 1%s}}' % ('0' * 400)
        ),
        response(200)
    )

    assert make_requests().post('sendMessage', data={}) is False

    assert len(post.calls) == 1
    assert clock.sleeps == []
    assert output_lines(capsys) == [
        "|WARNING| Attempt 1/10 to send 'sendMessage' failed: HTTP 429: Too Many Requests",
        '|WARNING| Telegram send failed after 1 attempts / 0 s: HTTP 429: Too Many Requests',
    ]


def test_429_with_huge_negative_integer_retry_after_is_retried_at_once(make_requests, fake_post, clock):
    post = fake_post(
        response(429, text='{"ok": false, "error_code": 429, "parameters": {"retry_after": -1%s}}' % ('0' * 400)),
        response(200)
    )

    assert make_requests().post('sendMessage', data={}) is True
    assert len(post.calls) == 2
    assert clock.sleeps == [2]


@pytest.mark.parametrize('retry_after, expected', [
    (5, 5), ('5', 5), (1.5, 1.5), (0, 0), (-5, 0), (True, 1),
    (float('inf'), float('inf')), ('inf', float('inf')), (float('-inf'), 0),
    (float('nan'), 10), ('nan', 10), ('soon', 10), (None, 10), ([5], 10),
    (10 ** 400, float('inf')), (-10 ** 400, 0), ('1' + '0' * 400, float('inf')),
])
def test_get_retry_after(retry_after, expected):
    assert TelegramRequests._get_retry_after({'parameters': {'retry_after': retry_after}}) == expected


def test_get_retry_after_without_parameters_is_default():
    assert TelegramRequests._get_retry_after({}) == 10
    assert TelegramRequests._get_retry_after({'parameters': 'x'}, default=7) == 7


# max_request_attempts of post()

@pytest.mark.parametrize('instance_attempts, call_attempts, expected_calls', [(10, 2, 2), (1, 3, 3), (4, None, 4)])
def test_max_request_attempts_argument_overrides_instance_value(
        make_requests, fake_post, instance_attempts, call_attempts, expected_calls
):
    post = fake_post(requests.exceptions.ConnectionError('Connection refused'))
    tg = make_requests(max_request_attempts=instance_attempts)

    assert tg.post('sendMediaGroup', data={}, max_request_attempts=call_attempts) is False
    assert len(post.calls) == expected_calls


# Missing token or chat id

@pytest.mark.parametrize('field, value', [('token', None), ('token', ''), ('chat_id', None), ('chat_id', '')])
def test_missing_token_or_chat_id_returns_false(make_requests, fake_post, capsys, field, value):
    post = fake_post(response(200))
    tg = make_requests()
    setattr(tg.auth, field, value)

    assert tg.post('sendMessage', data={}) is False
    assert post.calls == []
    assert output_lines(capsys) == ['pls check token' if field == 'token' else 'pls check chat id']


def test_missing_token_and_chat_id_prints_the_chat_id_line(make_requests, fake_post, capsys):
    post = fake_post(response(200))
    tg = make_requests()
    tg.auth.token = tg.auth.chat_id = None

    assert tg.post('sendMessage', data={}) is False
    assert post.calls == []
    assert output_lines(capsys) == ['pls check chat id']


# _get_timeout

@pytest.mark.parametrize('timeout, remaining, expected', [
    ((30, 180), 600, (30, 180)),
    ((30, 180), 50, (30, 50)),
    ((30, 180), 10, (10, 10)),
    ((30, 180), 0.2, (1, 1)),
    ((30, 180), -5, (1, 1)),
    ((None, 180), 50, (None, 50)),
    ((30, None), 50, (30, None)),
    ((None, None), 50, (None, None)),
    ([30, 180], 50, (30, 50)),
    (20, 5, 5),
    (20, 100, 20),
    (20, 0.5, 1),
    (None, 50, None),
])
def test_get_timeout(make_requests, timeout, remaining, expected):
    tg = make_requests()
    tg.timeout = timeout

    result = tg._get_timeout(remaining)

    assert result == expected
    assert type(result) is type(expected)


# _hide_secrets

def test_hide_secrets_masks_token_and_quoted_token(make_requests):
    text = f"url: /bot{TOKEN}/sendMessage and /bot{quote(TOKEN, safe='')}/sendMessage"

    result = make_requests()._hide_secrets(text)

    assert TOKEN not in result
    assert quote(TOKEN, safe='') not in result
    assert result == 'url: /bot***/sendMessage and /bot***/sendMessage'


def test_hide_secrets_masks_token_outside_url(make_requests):
    text = f"token={TOKEN}; quoted={quote(TOKEN, safe='')}"

    assert make_requests()._hide_secrets(text) == 'token=***; quoted=***'


@pytest.mark.parametrize('text, expected', [
    pytest.param('url: /bot987654321:OTHER-token/getMe', 'url: /bot***/getMe', id='another token'),
    pytest.param(f"url: /bot{TOKEN}%20/sendMessage", 'url: /bot***/sendMessage', id='token with %20'),
    pytest.param(f"https://api.telegram.org/bot{TOKEN}%0A is down", 'https://api.telegram.org/bot*** is down',
                 id='token with %0A at the end of a word'),
])
def test_hide_secrets_masks_every_bot_path(make_requests, text, expected):
    assert make_requests()._hide_secrets(text) == expected


def test_hide_secrets_without_proxies_or_token_keeps_text(make_requests):
    tg = make_requests()
    tg.auth.token = None
    tg.proxies = {}

    assert tg._hide_secrets('nothing secret here') == 'nothing secret here'


def test_hide_secrets_ignores_proxy_url_without_password(make_requests):
    tg = make_requests()
    tg.proxies = {'http': 'http://10.0.0.1:3128', 'https': 'http://[broken'}

    assert tg._hide_secrets('Cannot connect to http://10.0.0.1:3128') == 'Cannot connect to http://10.0.0.1:3128'


# _parse_body

def test_parse_body_returns_json_dict():
    body = {'ok': False, 'error_code': 400, 'description': 'Bad Request'}

    assert TelegramRequests._parse_body(response(400, body)) == body


def test_parse_body_of_html_returns_description_with_text():
    assert TelegramRequests._parse_body(response(502, text=BAD_GATEWAY_HTML)) == {'description': BAD_GATEWAY_HTML}


def test_parse_body_keeps_long_text_whole():
    """
    The text is cut only for the output, after the secrets in it are masked.
    """
    text = '<html>' + 'x' * 2000 + '</html>'

    assert TelegramRequests._parse_body(response(504, text=text)) == {'description': text}


def test_parse_body_of_empty_body():
    assert TelegramRequests._parse_body(response(502, text='')) == {'description': ''}


@pytest.mark.parametrize('body', NOT_DICT_BODIES)
def test_parse_body_of_json_that_is_not_a_dict_returns_dict(body):
    result = TelegramRequests._parse_body(json_response(500, body))

    assert isinstance(result, dict)
    assert result['description'] == str(body)


# _rewind

def test_rewind_moves_all_files_to_start(tmp_path):
    paths = []
    for name in ('a.csv', 'b.csv', 'c.csv', 'd.csv'):
        path = tmp_path / name
        path.write_bytes(b'some content')
        paths.append(path)

    files = [open(str(path), 'rb') for path in paths]
    try:
        for file in files:
            file.read()

        TelegramRequests._rewind({
            'a': files[0],
            'b': ('b.csv', files[1]),
            'c': ('c.csv', files[2], 'text/csv'),
        })
        TelegramRequests._rewind([('d', ('d.csv', files[3]))])

        assert [file.tell() for file in files] == [0, 0, 0, 0]
    finally:
        for file in files:
            file.close()


def test_rewind_moves_in_memory_files_to_start():
    stream = io.BytesIO(b'content')
    stream.read()

    TelegramRequests._rewind({'document': ('doc.txt', stream)})

    assert stream.tell() == 0


@pytest.mark.parametrize('files', [
    pytest.param(None, id='none'),
    pytest.param({}, id='empty'),
    pytest.param({'document': b'raw bytes'}, id='bytes'),
    pytest.param({'document': 'text'}, id='str'),
    pytest.param({'document': ('doc.txt', b'raw bytes')}, id='tuple with bytes'),
    pytest.param({'document': ('doc.txt',)}, id='tuple with name only'),
    pytest.param({'document': io.RawIOBase()}, id='not seekable'),
])
def test_rewind_skips_what_cannot_be_rewound(files):
    TelegramRequests._rewind(files)


def test_rewind_skips_closed_file(tmp_path):
    path = tmp_path / 'closed.csv'
    path.write_bytes(b'content')
    file = open(str(path), 'rb')
    file.close()

    TelegramRequests._rewind({'document': file})


# Requests whose answer was lost: sent in full, no answer

MESSAGE = {'chat_id': CHAT_ID, 'text': 'report is ready'}
SENT_IN_FULL = '. The request was sent in full: the message may have been delivered'

LOST_ANSWERS = [
    pytest.param(lambda: requests.exceptions.ReadTimeout('Read timed out. (read timeout=180)'), id='ReadTimeout'),
    pytest.param(
        lambda: requests.exceptions.ConnectionError(
            'Connection aborted.', http.client.RemoteDisconnected('Remote end closed connection without response')
        ),
        id='RemoteDisconnected'
    ),
    pytest.param(
        lambda: requests.exceptions.ChunkedEncodingError('Connection broken: IncompleteRead'),
        id='ChunkedEncodingError'
    ),
    pytest.param(lambda: ConnectionResetError(104, 'Connection reset by peer'), id='ConnectionResetError'),
    pytest.param(lambda: http.client.BadStatusLine('garbage'), id='BadStatusLine'),
    pytest.param(lambda: urllib3.exceptions.ProtocolError('Connection aborted.'), id='ProtocolError'),
]

NOT_SENT_ERRORS = [
    pytest.param(
        lambda: requests.exceptions.ConnectTimeout('Connection to api.telegram.org timed out'), id='ConnectTimeout'
    ),
    pytest.param(lambda: requests.exceptions.ProxyError('Unable to connect to proxy'), id='ProxyError'),
    pytest.param(lambda: requests.exceptions.SSLError('certificate verify failed'), id='SSLError'),
    pytest.param(lambda: not_sent(requests.exceptions.ConnectionError('Connection refused')), id='refused'),
    pytest.param(lambda: not_sent(OSError(101, 'Network is unreachable')), id='OSError'),
]


@pytest.mark.parametrize('make_error', LOST_ANSWERS)
@pytest.mark.parametrize('with_files', [False, True], ids=['fields', 'files'])
def test_lost_answer_is_followed_by_one_more_attempt(make_requests, fake_post, clock, capsys, make_error, with_files):
    """
    Telegram may have accepted a request that was sent in full, and the Bot API cannot tell a repeat from
    a new message: every repeat can post one more copy.
    """
    post = fake_post(make_error())
    files = {'document': ('report.csv', io.BytesIO(b'a;b\n' * 10000))} if with_files else None

    assert make_requests(interval=3).post('sendDocument', data=MESSAGE, files=files) is False

    assert len(post.calls) == 2
    assert post.sent[0].body == post.sent[1].body
    assert clock.sleeps == [3]
    lines = output_lines(capsys)
    assert len(lines) == 3, lines
    for number, line in enumerate(lines[:2], start=1):
        assert line.startswith(f"|WARNING| Attempt {number}/10 to send 'sendDocument'"), line
        assert line.endswith(SENT_IN_FULL), line
    assert lines[2].startswith('|WARNING| Telegram send was not confirmed after 2 attempts / '), lines
    assert lines[2].endswith(
        '. Attempts that sent the request in full and got no answer: 2, the message may have been delivered'
    ), lines


def test_lost_answer_then_answer_returns_true(make_requests, fake_post, capsys):
    post = fake_post(requests.exceptions.ReadTimeout('Read timed out.'), response(200))

    assert make_requests().post('sendMessage', data=MESSAGE) is True

    assert len(post.calls) == 2
    lines = output_lines(capsys)
    assert len(lines) == 1 and lines[0].endswith(SENT_IN_FULL), lines


@pytest.mark.parametrize('retries, calls', [(0, 1), (1, 2), (3, 4), (5, 6), (100, 6)])
def test_unconfirmed_retries_limits_the_repeats_of_a_lost_answer(make_requests, fake_post, retries, calls):
    post = fake_post(requests.exceptions.ReadTimeout('Read timed out.'))
    tg = make_requests(max_request_attempts=6, unconfirmed_retries=retries)

    assert tg.post('sendMessage', data=MESSAGE) is False
    assert len(post.calls) == calls


def test_one_repeat_of_a_lost_answer_is_the_default(make_requests):
    assert make_requests().unconfirmed_retries == 1


@pytest.mark.parametrize('make_error', NOT_SENT_ERRORS)
def test_error_before_the_request_is_sent_is_retried_on_every_attempt(make_requests, fake_post, capsys, make_error):
    post = fake_post(make_error())

    assert make_requests(max_request_attempts=5, unconfirmed_retries=0).post('sendMessage', data=MESSAGE) is False

    assert len(post.calls) == 5
    lines = output_lines(capsys)
    assert len(lines) == 6, lines
    assert lines[5].startswith('|WARNING| Telegram send failed after 5 attempts / '), lines
    assert 'may have been delivered' not in ''.join(lines)


def test_upload_that_breaks_off_is_retried_on_every_attempt(make_requests, fake_post, capsys):
    """
    The connection broke in the middle of the upload: Telegram does not have the whole request, a repeat is safe.
    """
    error = requests.exceptions.ConnectionError('Connection aborted.', ConnectionResetError(104, 'Connection reset'))
    post = fake_post(Cut(error, uploaded=16384))
    files = {'document': ('report.zip', io.BytesIO(b'z' * 100000))}
    tg = make_requests(max_request_attempts=4, unconfirmed_retries=0)

    assert tg.post('sendDocument', data=MESSAGE, files=files) is False

    assert len(post.calls) == 4
    out = ''.join(output_lines(capsys))
    assert 'Telegram send failed after 4 attempts' in out
    assert 'may have been delivered' not in out
    assert 'The upload stopped' not in out


@pytest.mark.parametrize('with_files', [False, True], ids=['fields', 'files'])
def test_failed_write_of_the_last_block_is_not_a_lost_answer(make_requests, fake_post, capsys, with_files):
    """
    requests reads a block of the body and then writes it to the socket. When the write of the last block
    fails, the body is read to its end, but Telegram does not have the whole request: a repeat is safe.
    A message is one block, so this is any message whose connection breaks right after it is opened.
    """
    error = requests.exceptions.ConnectionError('Connection aborted.', ConnectionResetError(104, 'Connection reset'))
    post = fake_post(lambda url, kwargs: Cut(error, uploaded=len(kwargs['data'].getvalue())))
    files = {'document': ('report.zip', io.BytesIO(b'z' * 100000))} if with_files else None
    tg = make_requests(max_request_attempts=4, unconfirmed_retries=0)

    assert tg.post('sendDocument', data=MESSAGE, files=files) is False

    assert len(post.calls) == 4
    out = ''.join(output_lines(capsys))
    assert 'Telegram send failed after 4 attempts' in out
    assert 'may have been delivered' not in out


def test_body_is_in_flight_from_a_block_to_the_next_read():
    body = tr_module._Body(b'x' * 40000)
    assert body.in_flight is False

    for length in (16384, 16384, 7232):
        assert len(body.read(16384)) == length
        assert body.in_flight is True

    assert body.tell() == 40000
    assert body.read(16384) == b''
    assert body.in_flight is False

    body.seek(0)
    body.read(100)
    assert body.in_flight is True
    body.seek(0)
    assert body.in_flight is False


# The body: a stream over bytes kept in memory and files read from disk

@pytest.mark.parametrize('block', [1, 7, 4096, BLOCK, 10 ** 6, -1, None])
def test_body_hands_out_its_parts_in_order_in_blocks_of_the_size_asked(tmp_path, block):
    first, second = bytes(range(256)) * 40, b'second file\r\n' * 1000
    expected = b'--head\r\n' + first + b'\r\n--middle\r\n' + second + b'\r\n--tail--\r\n'

    with contextlib.ExitStack() as stack:
        body = tr_module._Body(
            b'--head\r\n',
            tr_module._FilePart(opened(tmp_path, stack, 'first.bin', first), len(first), 'first.bin'),
            b'',
            b'\r\n--middle\r\n',
            tr_module._FilePart(opened(tmp_path, stack, 'empty.bin', b''), 0, 'empty.bin'),
            tr_module._FilePart(opened(tmp_path, stack, 'second.bin', second), len(second), 'second.bin'),
            b'\r\n--tail--\r\n',
        )
        assert body.len == len(expected)
        blocks = []

        while body.tell() < len(expected):
            left = len(expected) - body.tell()
            blocks.append(body.read(block))
            assert len(blocks[-1]) == (left if block is None or block < 0 else min(block, left))
            assert body.tell() == len(expected) - left + len(blocks[-1])

        assert b''.join(blocks) == expected
        assert body.read(block) == b''
        assert body.tell() == len(expected)
        assert body.getvalue() == expected


def test_body_gives_requests_its_length_without_reading_its_files(tmp_path):
    """
    requests takes the length of a stream from its len attribute and its position: the body is sent with
    Content-Length, not chunked, and nothing is read to learn the length.
    """
    with contextlib.ExitStack() as stack:
        disk = DiskFile(opened(tmp_path, stack, 'report.bin', BINARY))
        body = tr_module._Body(b'head', tr_module._FilePart(disk, len(BINARY), 'report.bin'), b'tail')
        size = len(BINARY) + 8

        assert body.len == size
        assert requests.utils.super_len(body) == size
        prepared = requests.Request('POST', 'http://127.0.0.1/', data=body).prepare()
        assert prepared.body is body
        assert prepared.headers['Content-Length'] == str(size)
        assert 'Transfer-Encoding' not in prepared.headers
        assert disk.reads == []

        body.read(10)
        assert requests.utils.super_len(body) == size - 10
        assert disk.reads == [6]


def test_body_seek_and_tell():
    body = tr_module._Body(b'01234', b'56789')

    assert (body.readable(), body.seekable(), body.writable()) == (True, True, False)
    assert body.seek(4) == 4
    assert body.read(2) == b'45'
    assert body.seek(-3, io.SEEK_CUR) == 3
    assert body.tell() == 3
    assert body.seek(-2, io.SEEK_END) == 8
    assert body.read() == b'89'
    assert body.seek(0, io.SEEK_END) == 10
    assert body.seek(15) == 15
    assert body.read(5) == b''
    assert body.tell() == 15

    for arguments in [(-1,), (-11, io.SEEK_END), (0, 3)]:
        with pytest.raises(ValueError):
            body.seek(*arguments)

    assert body.tell() == 15
    assert body.seek(0) == 0
    assert body.read() == b'0123456789'


def test_body_without_parts_is_empty():
    body = tr_module._Body()

    assert body.len == 0
    assert body.read() == b''
    assert body.read(BLOCK) == b''
    assert body.getvalue() == b''
    assert body.in_flight is False


def test_getvalue_leaves_the_position_in_flight_and_the_time_limit_alone(clock, tmp_path):
    with contextlib.ExitStack() as stack:
        file = opened(tmp_path, stack, 'report.bin', BINARY)
        body = tr_module._Body(b'head', tr_module._FilePart(file, len(BINARY), 'report.bin'))
        body.deadline = clock.now + 10
        body.read(100)
        clock.now += 60

        assert body.getvalue() == b'head' + BINARY
        assert (body.tell(), body.in_flight, body.expired) == (100, True, False)


def test_body_reads_a_file_at_its_own_place_wherever_the_file_was_left(tmp_path):
    with contextlib.ExitStack() as stack:
        file = opened(tmp_path, stack, 'report.bin', BINARY)
        body = tr_module._Body(b'head', tr_module._FilePart(file, len(BINARY), 'report.bin'))
        start = body.read(1004)
        file.seek(7)
        file.read(30000)

        assert start + body.read() == b'head' + BINARY

        body.seek(0)
        assert body.read() == b'head' + BINARY


def test_body_file_that_became_shorter_raises_os_error(tmp_path):
    path = write(tmp_path, 'x2t.log', BINARY)

    with open(path, 'rb', buffering=0) as file:  # no buffer: a read never gives bytes that the file has lost
        body = tr_module._Body(b'head', tr_module._FilePart(file, len(BINARY), 'x2t.log'), b'tail')
        assert body.read(BLOCK) == (b'head' + BINARY)[:BLOCK]
        os.truncate(path, 40000)
        assert body.read(BLOCK) == BINARY[BLOCK - 4:2 * BLOCK - 4]

        with pytest.raises(OSError) as raised:
            body.read(BLOCK)  # the file has 7236 bytes of the 16384

        assert type(raised.value) is OSError
        assert raised.value.errno is None
        assert str(raised.value) == (
            f"The file x2t.log ended after 40000 bytes, it had {len(BINARY)} bytes when the request was prepared"
        )
        assert (body.tell(), body.in_flight) == (2 * BLOCK, False)


def test_body_does_not_read_a_file_beyond_the_size_it_was_built_with(tmp_path):
    with contextlib.ExitStack() as stack:
        disk = DiskFile(opened(tmp_path, stack, 'x2t.log', BINARY))
        body = tr_module._Body(b'head', tr_module._FilePart(disk, 20000, 'x2t.log'), b'tail')

        assert body.len == 20008
        assert b''.join(iter(lambda: body.read(BLOCK), b'')) == b'head' + BINARY[:20000] + b'tail'
        assert disk.reads == [BLOCK - 4, 20000 - (BLOCK - 4)]


@pytest.mark.parametrize('error', [
    ConnectionResetError(errno.ECONNRESET, 'Connection reset by peer'),
    BrokenPipeError(errno.EPIPE, 'Broken pipe'),
    PermissionError(errno.EACCES, 'Permission denied'),
    ValueError('read of closed file'),
    MemoryError(),
], ids=lambda error: type(error).__name__)
def test_error_of_a_file_read_becomes_os_error_without_errno(tmp_path, error):
    """
    urllib3 takes a reset or a broken pipe that is raised while a request is sent for an error of the connection
    and goes on to wait for the answer. An error that is not an OSError would leave post().
    """
    def fail(size):
        raise error

    with contextlib.ExitStack() as stack:
        disk = DiskFile(opened(tmp_path, stack, 'report.bin', BINARY), before_read=fail)
        body = tr_module._Body(b'head', tr_module._FilePart(disk, len(BINARY), 'report.bin'))
        assert body.read(4) == b'head'

        with pytest.raises(OSError) as raised:
            body.read(BLOCK)

    assert type(raised.value) is OSError
    assert raised.value.errno is None
    assert raised.value.__cause__ is error
    assert str(raised.value) == f"Unable to read the file report.bin: {type(error).__name__}: {error}"
    assert (body.tell(), body.in_flight) == (4, False)


@pytest.mark.parametrize('result', ['text', None, b''], ids=['str', 'None', 'nothing'])
def test_file_read_that_gives_no_bytes_raises_os_error(result):
    file = SimpleNamespace(seek=lambda offset: offset, read=lambda size: result)
    body = tr_module._Body(tr_module._FilePart(file, 100, 'report.bin'))

    with pytest.raises(OSError) as raised:
        body.read(BLOCK)

    assert raised.value.errno is None
    assert 'report.bin' in str(raised.value)
    assert body.tell() == 0


def test_file_read_that_gives_more_than_was_asked_is_cut():
    file = SimpleNamespace(seek=lambda offset: offset, read=lambda size: b'x' * (size + 50))
    body = tr_module._Body(b'head', tr_module._FilePart(file, 100, 'report.bin'), b'tail')

    assert body.read(54) == b'head' + b'x' * 50
    assert body.read() == b'x' * 50 + b'tail'


def test_body_hands_out_no_block_once_the_deadline_has_passed(clock):
    body = tr_module._Body(b'x' * 40000)
    body.deadline = clock.now + 10
    clock.now = body.deadline - 0.5
    assert len(body.read(BLOCK)) == BLOCK

    clock.now = body.deadline
    with pytest.raises(TimeoutError) as raised:
        body.read(BLOCK)

    assert raised.value.errno is None  # with the errno of a reset urllib3 would go on to wait for the answer
    assert (body.expired, body.in_flight, body.tell()) == (True, False, BLOCK)

    with pytest.raises(TimeoutError):
        body.readinto(bytearray(100))

    with pytest.raises(TimeoutError):
        body.read()

    assert body.tell() == BLOCK


def test_body_read_that_only_finds_the_end_never_raises(clock):
    """
    All of the request was written when the last block was followed by another read: stopping the upload
    there would turn a request that was sent into a failed one.
    """
    body = tr_module._Body(b'x' * 100)
    body.deadline = clock.now + 10
    assert len(body.read(BLOCK)) == 100

    clock.now += 1000
    assert body.read(BLOCK) == b''
    assert body.read() == b''
    assert body.readinto(bytearray(100)) == 0
    assert (body.expired, body.in_flight, body.tell()) == (False, False, 100)

    body.seek(0)
    assert body.read(0) == b''  # nothing is asked for: nothing is refused
    assert body.expired is False


def test_body_without_a_deadline_is_never_stopped(clock):
    body = tr_module._Body(b'x' * 100)
    clock.now += 10 ** 9

    assert body.deadline is None
    assert body.read() == b'x' * 100
    assert body.expired is False


def test_post_gives_the_body_its_deadline(make_requests, fake_post, clock):
    post = fake_post(response(200))

    assert make_requests(max_send_time=77).post('sendMessage', data=MESSAGE) is True
    assert post.sent[0].data.deadline == clock.now + 77


def test_body_read_to_its_end_in_another_way_counts_as_sent_in_full(make_requests, fake_post):
    """
    If the body is taken without read(), its position is all that is known: at the end it counts as sent,
    which is the cautious answer.
    """
    def lost(url, kwargs):
        body = kwargs['data']
        size = len(body.getvalue())
        body.seek(0)
        assert body.readinto(bytearray(size)) == size
        return requests.exceptions.ReadTimeout('Read timed out.')

    post = fake_post(lost)

    assert make_requests(max_request_attempts=5).post('sendMessage', data=MESSAGE) is False
    assert len(post.calls) == 2


def test_only_lost_answers_use_up_the_repeats(make_requests, fake_post):
    """
    Errors before the end of the upload and answers of the server are retried as before and are not counted.
    """
    lost = requests.exceptions.ReadTimeout('Read timed out.')
    post = fake_post(
        requests.exceptions.ConnectTimeout('Connection timed out'),
        lost,
        response(502, text=BAD_GATEWAY_HTML),
        error_response(429, 'Too Many Requests: retry after 1', parameters={'retry_after': 1}),
        Cut(requests.exceptions.ConnectionError('Connection aborted.'), uploaded=5),
        lost,
        response(200)
    )

    assert make_requests(max_request_attempts=10).post('sendMessage', data=MESSAGE) is False
    assert len(post.calls) == 6


@pytest.mark.parametrize('status_code', [500, 502, 503, 504])
def test_5xx_answer_is_retried_on_every_attempt(make_requests, fake_post, capsys, status_code):
    post = fake_post(response(status_code, text=BAD_GATEWAY_HTML))

    assert make_requests(max_request_attempts=4, unconfirmed_retries=0).post('sendMessage', data=MESSAGE) is False

    assert len(post.calls) == 4
    out = ''.join(output_lines(capsys))
    assert 'Telegram send failed after 4 attempts' in out
    assert 'may have been delivered' not in out


def test_upload_over_the_size_limit_that_breaks_off_names_the_limit(make_requests, fake_post, monkeypatch, capsys):
    """
    A server may close the connection instead of reading a body that is too big: the line says so.
    """
    monkeypatch.setattr(Config, 'MAX_DOCUMENT_SIZE', 1000000)
    error = requests.exceptions.ConnectionError('Connection aborted.', ConnectionAbortedError(10053, 'aborted'))
    post = fake_post(Cut(error, uploaded=1250000))
    files = {'document': ('big.zip', io.BytesIO(b'z' * 3100000))}

    assert make_requests(max_request_attempts=2).post('sendDocument', data=MESSAGE, files=files) is False

    assert len(post.calls) == 2
    lines = output_lines(capsys)
    assert len(lines) == 3, lines
    for line in lines[:2]:
        assert line.endswith('. The upload stopped at 1 of 3 MB: the Bot API accepts files up to 1 MB'), line
    assert lines[2].startswith('|WARNING| Telegram send failed after 2 attempts / '), lines


class UnreadableAnswer(requests.Response):
    """
    An answer whose status came and whose body breaks off: reading the body raises. close() calls are counted.
    """

    def __init__(self, status_code: int, error: BaseException):
        super().__init__()
        self.status_code = status_code
        self.error = error
        self.closes = 0

    @property
    def content(self):
        raise self.error

    def close(self):
        self.closes += 1


BODY_ERRORS = [
    pytest.param(
        lambda: requests.exceptions.ChunkedEncodingError('Connection broken: IncompleteRead(6 bytes read)'),
        id='ChunkedEncodingError'
    ),
    pytest.param(lambda: requests.exceptions.ConnectionError('Read timed out.'), id='ConnectionError'),
    pytest.param(lambda: requests.exceptions.ContentDecodingError('failed to decode it'), id='ContentDecodingError'),
    pytest.param(lambda: ConnectionResetError(104, 'Connection reset by peer'), id='ConnectionResetError'),
    pytest.param(lambda: RuntimeError('The content for this response was already consumed'), id='RuntimeError'),
]


@pytest.mark.parametrize('make_error', BODY_ERRORS)
def test_status_200_is_success_even_if_the_body_breaks_off(make_requests, fake_post, capsys, make_error):
    """
    Telegram accepted the request: an error while the rest of the answer is read must not send it again.
    """
    answer = UnreadableAnswer(200, make_error())
    post = fake_post(answer)

    assert make_requests().post('sendMessage', data=MESSAGE) is True

    assert len(post.calls) == 1
    assert answer.closes == 1
    assert output_lines(capsys) == []


@pytest.mark.parametrize('make_error', BODY_ERRORS)
@pytest.mark.parametrize('status_code, calls, sleeps, expected', [
    (400, 1, [], False), (502, 2, [0], True), (429, 2, [12], True)
])
def test_error_answer_whose_body_breaks_off_is_handled_by_its_status(
        make_requests, fake_post, clock, capsys, make_error, status_code, calls, sleeps, expected
):
    answer = UnreadableAnswer(status_code, make_error())
    post = fake_post(answer, response(200))

    assert make_requests().post('sendMessage', data=MESSAGE) is expected

    assert len(post.calls) == calls
    assert clock.sleeps == sleeps
    assert answer.closes == 1
    lines = output_lines(capsys)
    assert len(lines) == 1, lines
    error = type(answer.error).__name__
    assert lines[0].endswith(f"HTTP {status_code}: the body of the answer was not read ({error})"), lines


@pytest.mark.parametrize('status_code', [200, 400, 502])
def test_answer_is_closed_after_it_is_read(make_requests, fake_post, monkeypatch, status_code):
    closes = []
    answer = response(status_code)
    monkeypatch.setattr(answer, 'close', lambda: closes.append(status_code))
    fake_post(answer, response(200))

    make_requests().post('sendMessage', data=MESSAGE)

    assert closes == [status_code]


@pytest.mark.parametrize('error', [
    AttributeError("'PreparedRequest' object has no attribute 'prepare_body'"), MemoryError(), RuntimeError('boom'),
], ids=lambda error: type(error).__name__)
def test_any_error_while_the_body_is_built_returns_false_without_request(
        make_requests, fake_post, monkeypatch, capsys, error
):
    post = fake_post(response(200))
    monkeypatch.setattr(requests.PreparedRequest, 'prepare_body', failing_print(error))

    assert make_requests().post('sendMessage', data=MESSAGE) is False

    assert post.calls == []
    lines = output_lines(capsys)
    assert len(lines) == 1, lines
    assert lines[0].startswith(f"|WARNING| Unable to prepare 'sendMessage': {type(error).__name__}"), lines


# The least time a retry is started with

def test_retry_is_not_started_without_time_to_wait_for_the_answer(make_requests, fake_post, clock):
    post = fake_post(requests.exceptions.ConnectTimeout('Connection timed out'), duration=24)
    tg = make_requests(max_request_attempts=10, interval=5, max_send_time=60, timeout=(30, 180))

    assert tg.post('sendMessage', data=MESSAGE) is False

    assert len(post.calls) == 2  # the third attempt would start with 2 s left
    assert clock.sleeps == [5]
    assert [kwargs['timeout'] for _, kwargs in post.calls] == [(30, 60), (30, 31)]


def test_short_read_timeout_lets_retries_run_closer_to_the_deadline(make_requests, fake_post, clock):
    post = fake_post(requests.exceptions.ConnectTimeout('Connection timed out'), duration=1)
    tg = make_requests(max_request_attempts=10, interval=1, max_send_time=10, timeout=(2, 3))

    assert tg.post('sendMessage', data=MESSAGE) is False

    assert len(post.calls) == 4  # attempts start at 0, 2, 4 and 6 s; the fifth would start with 2 s left
    assert [kwargs['timeout'] for _, kwargs in post.calls] == [(2, 3)] * 4


def test_first_attempt_is_made_with_less_time_than_a_retry_needs(make_requests, fake_post):
    """
    The time reserve is asked of retries only: a short max_send_time does not keep the request from being sent.
    """
    post = fake_post(response(200))

    assert make_requests(max_send_time=5, timeout=(30, 180)).post('sendMessage', data=MESSAGE) is True
    assert [kwargs['timeout'] for _, kwargs in post.calls] == [(5, 5)]


@pytest.mark.parametrize('late, timeouts', [
    pytest.param(0, [(30, 60), (30, 55)], id='in time'),
    pytest.param(44, [(30, 60), (11, 11)], id='11 s are left'),
    pytest.param(45, [(30, 60), (10, 10)], id='10 s are left'),
    pytest.param(45.5, [(30, 60)], id='9.5 s are left'),
    pytest.param(54.5, [(30, 60)], id='half a second is left'),
    pytest.param(500, [(30, 60)], id='the time is over'),
])
def test_retry_is_not_started_when_the_pause_took_the_time_for_the_answer(
        make_requests, fake_post, clock, capsys, late, timeouts
):
    """
    The time is enough when the pause starts, but the pause takes longer than asked. The retry would be sent
    with a read timeout of the seconds that are left: it is not started with less than MIN_ATTEMPT_TIME.
    """
    clock.late = late
    post = fake_post(requests.exceptions.ConnectTimeout('Connection timed out'))
    tg = make_requests(max_request_attempts=2, interval=5, max_send_time=60, timeout=(30, 180))

    assert tg.post('sendMessage', data=MESSAGE) is False

    assert [kwargs['timeout'] for _, kwargs in post.calls] == timeouts
    assert clock.sleeps == [5]
    assert flat(f"Telegram send failed after {len(timeouts)} attempts") in output(capsys)


@pytest.mark.parametrize('timeout, expected', [
    ((30, 180), 10), ((5, 4), 4), ((1, 10), 10), (7, 7), (60, 10), ((3, None), 10), ((None, 2.5), 2.5),
])
def test_min_attempt_time_is_the_read_timeout_up_to_ten_seconds(make_requests, timeout, expected):
    assert tr_module.MIN_ATTEMPT_TIME == 10
    assert make_requests(timeout=timeout)._get_min_attempt_time() == expected


# Endless settings and pauses: nothing may reach time.sleep or a socket that cannot take it

ENDLESS = float('inf')


@pytest.mark.parametrize('retry_after', [ENDLESS, 10 ** 400, 1e300], ids=['inf', 'int too big for float', '1e300'])
def test_429_with_an_endless_retry_after_gives_up_without_a_time_limit(make_requests, fake_post, clock, retry_after):
    """
    Without a time limit only the pause itself says that it is endless: its difference to the deadline is
    not a number, and time.sleep raises OverflowError for it.
    """
    post = fake_post(error_response(429, 'Too Many Requests', parameters={'retry_after': retry_after}))

    assert make_requests(max_send_time=ENDLESS).post('sendMessage', data=MESSAGE) is False

    assert len(post.calls) == 1
    assert clock.sleeps == []


def test_endless_interval_gives_up_without_a_time_limit(make_requests, fake_post, clock):
    post = fake_post(response(502, text=BAD_GATEWAY_HTML))

    assert make_requests(interval=ENDLESS, max_send_time=ENDLESS).post('sendMessage', data=MESSAGE) is False

    assert len(post.calls) == 1
    assert clock.sleeps == []


def test_pause_that_can_be_waited_is_waited_without_a_time_limit(make_requests, fake_post, clock):
    post = fake_post(error_response(429, 'Too Many Requests', parameters={'retry_after': 3600}), response(200))

    assert make_requests(max_send_time=ENDLESS).post('sendMessage', data=MESSAGE) is True

    assert len(post.calls) == 2
    assert clock.sleeps == [3602]


@pytest.mark.parametrize('timeout, remaining, expected', [
    (ENDLESS, ENDLESS, None),
    ((30, ENDLESS), ENDLESS, (30, None)),
    ((ENDLESS, ENDLESS), ENDLESS, (None, None)),
    (ENDLESS, 50, 50),
    ((ENDLESS, 20), 50, (50, 20)),
    (1e300, ENDLESS, 2147483),
    ((5, 10 ** 30), ENDLESS, (5, 2147483)),
    ((5, ENDLESS), 30 * 86400, (5, 2147483)),
    (3000000, 1e7, 2147483),
    ((2147483, 2147484), ENDLESS, (2147483, 2147483)),
    ((2000000, 2147482.5), ENDLESS, (2000000, 2147482.5)),
])
def test_endless_timeout_is_cut_to_the_time_left_or_means_no_timeout(make_requests, timeout, remaining, expected):
    """
    A socket takes no infinite timeout: socket.settimeout(inf) raises OverflowError. So it does on Windows
    for a timeout above 2 ** 31 - 1 ms, which is cut to that many whole seconds.
    """
    assert tr_module.MAX_SOCKET_TIMEOUT == 2147483
    assert make_requests(timeout=timeout)._get_timeout(remaining) == expected


# Lost answers and cut uploads on real sockets

SILENCE, RESET = 'silence', 'reset'
CUT_ANSWER = b'HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n{"ok":'


class RawServer:
    """
    TCP server on 127.0.0.1 that plays one behaviour per connection, the last one repeats. SILENCE reads the
    whole request and closes without an answer. RESET reads the headers and resets the connection while the body
    is still being uploaded. Bytes are sent as the answer to the whole request, then the connection is closed.

    :param rcvbuf: Size of the receive buffer: a small one keeps a big body from fitting into the socket buffers.
    """

    def __init__(self, *behaviours, rcvbuf: int = None):
        self.behaviours = behaviours
        self.requests = []
        self._stop = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if rcvbuf:
            self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        self._listener.bind(('127.0.0.1', 0))
        self._listener.listen(8)
        self._listener.settimeout(0.05)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, name='raw-telegram', daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                connection, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return

            try:
                connection.settimeout(10)
                self._play(connection, self.behaviours[min(len(self.requests), len(self.behaviours) - 1)])
            except OSError:
                pass
            finally:
                connection.close()

    def _play(self, connection, behaviour):
        received = b''
        while b'\r\n\r\n' not in received:
            block = connection.recv(65536)
            if not block:
                return
            received += block

        head, _, body = received.partition(b'\r\n\r\n')

        if behaviour == RESET:
            self.requests.append((head, None))
            self._stop.wait(0.3)  # the client fills the socket buffers and waits to send the rest
            linger = struct.pack('hh' if os.name == 'nt' else 'ii', 1, 0)
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)  # close() resets the connection
            return

        length = int(re.search(rb'(?i)content-length: *(\d+)', head).group(1))
        while len(body) < length:
            block = connection.recv(65536)
            if not block:
                break
            body += block

        self.requests.append((head, body))
        if behaviour != SILENCE:
            connection.sendall(behaviour)

    def close(self):
        self._stop.set()
        self._thread.join(5)
        self._listener.close()


@pytest.fixture
def raw_server():
    servers = []

    def _start(*behaviours, **kwargs):
        server = RawServer(*behaviours, **kwargs)
        servers.append(server)
        return server

    yield _start

    for server in servers:
        server.close()


def sent_fields(server: RawServer) -> list:
    return [dict(parse_qsl(body.decode('ascii'), keep_blank_values=True)) for _, body in server.requests]


@pytest.mark.parametrize('retries, sent', [(1, 2), (0, 1)])
def test_request_that_gets_no_answer_is_sent_again_only_unconfirmed_retries_times(
        make_requests, real_network, raw_server, capsys, retries, sent
):
    """
    Real requests and urllib3: the server reads the whole request and closes the connection without an answer.
    """
    server = raw_server(SILENCE)
    tg = make_requests(timeout=(5, 5), unconfirmed_retries=retries)
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    assert tg.post('sendMessage', data=MESSAGE) is False

    assert sent_fields(server) == [MESSAGE] * sent
    out = output(capsys)
    assert flat(f"Telegram send was not confirmed after {sent} attempts") in out
    assert out.count(flat(SENT_IN_FULL)) == sent


def test_request_that_gets_no_answer_and_then_an_answer_returns_true(make_requests, real_network, raw_server):
    server = raw_server(SILENCE, b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{"ok":true}')
    tg = make_requests(timeout=(5, 5))
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    assert tg.post('sendMessage', data=MESSAGE) is True
    assert sent_fields(server) == [MESSAGE] * 2


def test_200_whose_body_breaks_off_is_not_sent_again(make_requests, real_network, raw_server, capsys):
    """
    Real requests and urllib3: the status line and the headers of a 200 come, the body stops after 6 of 1000 bytes.
    """
    server = raw_server(CUT_ANSWER % b'200 OK')
    tg = make_requests(timeout=(5, 5))
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    assert tg.post('sendMessage', data=MESSAGE) is True

    assert sent_fields(server) == [MESSAGE]
    assert output_lines(capsys) == []


def test_400_whose_body_breaks_off_is_rejected_after_one_request(make_requests, real_network, raw_server, capsys):
    server = raw_server(CUT_ANSWER % b'400 Bad Request')
    tg = make_requests(timeout=(5, 5))
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    assert tg.post('sendMessage', data=MESSAGE) is False

    assert sent_fields(server) == [MESSAGE]
    lines = output_lines(capsys)
    assert len(lines) == 1, lines
    assert re.search(
        r"^\|WARNING\| Telegram rejected 'sendMessage': HTTP 400: the body of the answer was not read \(\w+\)$",
        lines[0]
    ), lines


def test_refused_connection_is_not_a_lost_answer(make_requests, real_network, capsys):
    """
    Real requests and urllib3: nothing of the body is read when the connection is refused, so every attempt is made.
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(('127.0.0.1', 0))
    port = listener.getsockname()[1]
    listener.close()
    tg = make_requests(timeout=(5, 5), max_request_attempts=2, unconfirmed_retries=0)
    tg.tg_host = f"http://127.0.0.1:{port}"

    assert tg.post('sendMessage', data=MESSAGE) is False

    out = output(capsys)
    assert flat('Telegram send failed after 2 attempts') in out
    assert flat('may have been delivered') not in out


def test_upload_reset_by_the_server_is_not_a_lost_answer(make_requests, real_network, raw_server, capsys):
    """
    Real requests and urllib3: the body is read block by block as it is uploaded, so after a reset in the middle
    of an upload its position shows that the request was not sent in full, and every attempt is made.
    The 8 MB of the body fit into the socket buffers of no system: Linux lets up to 4 MB wait in a send buffer.
    """
    server = raw_server(RESET, rcvbuf=16 * 1024)
    tg = make_requests(timeout=(5, 5), max_request_attempts=3, unconfirmed_retries=0)
    tg.tg_host = f"http://127.0.0.1:{server.port}"
    files = {'document': ('big.bin', io.BytesIO(bytes(range(256)) * 4 * 8192))}

    assert tg.post('sendDocument', data=MESSAGE, files=files) is False

    assert len(server.requests) == 3
    out = output(capsys)
    assert flat('Telegram send failed after 3 attempts') in out
    assert flat('may have been delivered') not in out


def wait_for(condition, timeout: float = 5) -> bool:
    """
    Waits for what a server thread does after the client is done. time.sleep is faked here, an Event is not.
    """
    waiter = threading.Event()

    for _ in range(int(timeout / 0.01)):
        if condition():
            return True
        waiter.wait(0.01)

    return condition()


@pytest.mark.parametrize('size, tail', [(0, b'report+is+ready'), (40000, b'--\r\n')], ids=['message', 'document'])
def test_last_block_that_is_not_written_is_not_a_lost_answer(
        make_requests, real_network, raw_server, monkeypatch, capsys, size, tail
):
    """
    Real requests and urllib3: the write of the block that ends the body fails. requests has read the body
    to its end by then, and still the server does not have the whole request: every attempt is made.
    The error is not a reset: urllib3 goes on to read the answer after a reset while the request is sent.
    """
    real_send = http.client.HTTPConnection.send

    def send(connection, data):
        if bytes(data).endswith(tail):
            raise ConnectionAbortedError(errno.ECONNABORTED, 'Software caused connection abort')
        return real_send(connection, data)

    monkeypatch.setattr(http.client.HTTPConnection, 'send', send)
    server = raw_server(SILENCE)
    tg = make_requests(timeout=(5, 5), max_request_attempts=3, unconfirmed_retries=0)
    tg.tg_host = f"http://127.0.0.1:{server.port}"
    files = {'document': ('report.bin', io.BytesIO(b'z' * size))} if size else None

    assert tg.post('sendDocument', data=MESSAGE, files=files) is False

    assert wait_for(lambda: len(server.requests) == 3), server.requests
    for head, body in server.requests:
        assert len(body) < int(re.search(rb'(?i)content-length: *(\d+)', head).group(1))
    out = output(capsys)
    assert flat('Telegram send failed after 3 attempts') in out
    assert flat('may have been delivered') not in out


def test_file_on_disk_that_gets_no_answer_counts_as_sent_in_full(
        make_requests, real_network, raw_server, capsys, tmp_path
):
    """
    Real requests and urllib3: a body with a file read from disk is read to its end, and then once more
    for the block after the last one. So it tells that it was sent in full, like a body kept in memory.
    """
    server = raw_server(SILENCE)
    tg = make_requests(timeout=(5, 5), max_request_attempts=5)
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    with open(write(tmp_path, 'report.bin', BINARY), 'rb') as file:
        assert tg.post('sendDocument', data=MESSAGE, files={'document': file}) is False

    assert len(server.requests) == 2
    for head, body in server.requests:
        assert len(body) == int(re.search(rb'(?i)content-length: *(\d+)', head).group(1))
        assert BINARY in body
    assert server.requests[0][1] == server.requests[1][1]
    out = output(capsys)
    assert flat('Telegram send was not confirmed after 2 attempts') in out
    assert out.count(flat(SENT_IN_FULL)) == 2


def test_upload_of_a_file_on_disk_reset_by_the_server_is_not_a_lost_answer(
        make_requests, real_network, raw_server, capsys, tmp_path
):
    """
    Real requests and urllib3: like test_upload_reset_by_the_server_is_not_a_lost_answer, with the 8 MB read
    from disk while they are uploaded.
    """
    server = raw_server(RESET, rcvbuf=16 * 1024)
    tg = make_requests(timeout=(5, 5), max_request_attempts=3, unconfirmed_retries=0)
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    with open(write(tmp_path, 'big.bin', bytes(range(256)) * 4 * 8192), 'rb') as file:
        assert tg.post('sendDocument', data=MESSAGE, files={'document': file}) is False

    assert len(server.requests) == 3
    out = output(capsys)
    assert flat('Telegram send failed after 3 attempts') in out
    assert flat('may have been delivered') not in out


def test_upload_past_max_send_time_is_stopped_on_real_sockets(
        make_requests, real_network, raw_server, clock, capsys, tmp_path
):
    """
    Real requests and urllib3: every read of the file takes 10 s on the clock of the test. Three blocks leave
    at 0, 10 and 20 s; at 30 s the body refuses the next one. urllib3 closes the connection, requests raises
    a ConnectionError, and post() names the time limit and makes no other attempt.
    """
    server = raw_server(SILENCE)
    tg = make_requests(timeout=(5, 5), max_request_attempts=3, max_send_time=30)
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    def tick(size):
        if size > 1:
            clock.now += 10

    with open(write(tmp_path, 'big.zip', os.urandom(400000)), 'rb') as file:
        files = {'document': DiskFile(file, before_read=tick)}
        assert tg.post('sendDocument', data={'chat_id': CHAT_ID}, files=files) is False

    assert wait_for(lambda: len(server.requests) == 1), server.requests
    head, body = server.requests[0]
    length = int(re.search(rb'(?i)content-length: *(\d+)', head).group(1))
    assert length > 400000
    assert len(body) == 3 * BLOCK
    stopped = f"the upload was stopped by the time limit (max_send_time is 30 s) at 49,152 of {length:,} bytes"
    assert output_lines(capsys) == [
        f"|WARNING| Attempt 1/3 to send 'sendDocument' with files: big.zip failed: {stopped}",
        f"|WARNING| Telegram send failed after 1 attempts / 30 s: {stopped}",
    ]
    assert len(server.requests) == 1


def test_error_of_a_file_read_that_looks_like_a_reset_fails_the_attempt_at_once(
        make_requests, real_network, raw_server, capsys, tmp_path
):
    """
    Real requests and urllib3: urllib3 goes on to read the answer when a ConnectionResetError is raised while
    it sends the request. Raised by a read of the file, it would make the attempt wait for an answer to a request
    that was not sent in full, until the read timeout. The body raises an OSError without errno instead.
    """
    server = raw_server(SILENCE)
    tg = make_requests(timeout=(5, 5), max_request_attempts=1)
    tg.tg_host = f"http://127.0.0.1:{server.port}"
    reads = []

    def fail(size):
        reads.append(size)
        if len(reads) > 3:
            raise ConnectionResetError(errno.ECONNRESET, 'Connection reset by peer')

    with open(write(tmp_path, 'big.zip', os.urandom(400000)), 'rb') as file:
        files = {'document': DiskFile(file, before_read=fail)}
        assert tg.post('sendDocument', data={'chat_id': CHAT_ID}, files=files) is False

    lines = output_lines(capsys)
    assert len(lines) == 2, lines
    assert 'Unable to read the file big.zip: ConnectionResetError: ' in lines[0], lines
    assert 'Connection aborted.' in lines[0], lines
    assert 'Read timed out' not in lines[0], lines
    assert lines[1].startswith('|WARNING| Telegram send failed after 1 attempts / '), lines


OK_ANSWER = b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{"ok":true}'


def test_endless_read_timeout_without_a_time_limit_sends_the_request(make_requests, real_network, raw_server):
    """
    Real sockets: an infinite timeout does not reach socket.settimeout, which would raise OverflowError
    after the request was sent.
    """
    server = raw_server(OK_ANSWER)
    tg = make_requests(timeout=(5, ENDLESS), max_send_time=ENDLESS)
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    assert tg.post('sendMessage', data=MESSAGE) is True
    assert sent_fields(server) == [MESSAGE]


@pytest.mark.parametrize('timeout, max_send_time', [
    pytest.param(1e300, ENDLESS, id='one number'),
    pytest.param((5, 1e300), ENDLESS, id='read timeout'),
    pytest.param((5, 3000000), 1e7, id='35 days with a time limit of 116 days'),
    pytest.param((5, ENDLESS), 30 * 86400, id='endless with a time limit of 30 days'),
])
def test_timeout_too_long_for_a_socket_sends_the_request(
        make_requests, real_network, raw_server, capsys, timeout, max_send_time
):
    """
    Real sockets: socket.settimeout raises OverflowError for a timeout it cannot keep, on Windows above
    24.8 days, and for the read timeout it does so after the request was sent. The timeout is cut instead.
    """
    server = raw_server(OK_ANSWER)
    tg = make_requests(timeout=timeout, max_send_time=max_send_time, max_request_attempts=3)
    tg.tg_host = f"http://127.0.0.1:{server.port}"

    assert tg.post('sendMessage', data=MESSAGE) is True

    assert sent_fields(server) == [MESSAGE]
    assert output_lines(capsys) == []


def test_overflow_error_of_a_request_returns_false_after_one_attempt(make_requests, fake_post, clock, capsys):
    """
    An OverflowError fails the same way every time, so one attempt is made and nothing is raised.
    """
    post = fake_post(not_sent(OverflowError("timeout doesn't fit into C timeval")), response(200))

    assert make_requests(max_request_attempts=3, interval=2).post('sendMessage', data=MESSAGE) is False

    assert len(post.calls) == 1
    assert clock.sleeps == []
    assert output_lines(capsys) == [
        "|WARNING| Unable to send 'sendMessage': OverflowError: timeout doesn't fit into C timeval"
    ]


# _hide_secrets: other forms of the token, proxy passwords by their place, a text that cannot be masked

TOKEN_SECRET = TOKEN.split(':', 1)[1]
PROXY_ERROR = (
    "HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries exceeded with url: /getMe "
    "(Caused by ProxyError('Unable to connect to proxy', NewConnectionError('Failed to establish a new connection')))"
)


@pytest.mark.parametrize('text', [
    pytest.param(f"/bot{quote(TOKEN, safe='').lower()}/sendMessage", id='lower case'),
    pytest.param(f"%2fbot123456789%3a{TOKEN_SECRET}%2fsendMessage", id='quoted path with lower-case hex'),
    pytest.param(f"%252Fbot{quote(quote(TOKEN, safe=''), safe='')}%252FsendMessage", id='quoted twice'),
    pytest.param(f"token {TOKEN_SECRET.upper()} and {TOKEN_SECRET.lower()}", id='upper and lower case'),
    pytest.param(f'{{"url": "https:\\/\\/api.telegram.org\\/bot123456789\\u003a{TOKEN_SECRET}"}}', id='JSON-escaped'),
])
def test_hide_secrets_masks_the_token_in_other_encodings(make_requests, text):
    """
    A filtering proxy may answer with a page that has the request url in its own encoding.
    """
    result = make_requests()._hide_secrets(text)

    assert TOKEN_SECRET.lower() not in result.lower()
    assert '***' in result


def test_hide_secrets_keeps_a_short_part_of_the_token_unmasked_on_its_own(make_requests):
    tg = make_requests(token='1:AB')

    assert tg._hide_secrets('ABOUT /bot1:AB/getMe, token 1:AB') == 'ABOUT /bot***/getMe, token ***'


@pytest.mark.parametrize('token', ['123456:AAF\ud800secret-part', '\udcff', '123:\udfffsecret-part'])
def test_hide_secrets_does_not_raise_on_a_token_with_a_lone_surrogate(make_requests, token):
    """
    On Linux a TELEGRAM_TOKEN with a byte that is not UTF-8 is read as a lone surrogate.
    """
    text = f"Max retries exceeded with url: /bot{token}/sendMessage"

    assert make_requests(token=token)._hide_secrets(text) == 'Max retries exceeded with url: /bot***/sendMessage'


def test_post_with_a_lone_surrogate_in_the_token_does_not_raise(make_requests, fake_post, capsys):
    post = fake_post(requests.exceptions.ConnectionError('Connection refused'))
    tg = make_requests(token='123456:AAF\ud800secret-part', max_request_attempts=2)

    assert tg.post('getMe', data={}) is False

    assert len(post.calls) == 2
    assert len(output_lines(capsys)) == 3


def test_hide_secrets_returns_a_fixed_text_when_masking_fails(make_requests, monkeypatch):
    tg = make_requests()
    monkeypatch.setattr(tg, '_mask_secrets', failing_print(RuntimeError('boom')))

    assert tg._hide_secrets(f"/bot{TOKEN}/sendMessage") == 'the text is hidden: its secrets could not be masked'


@pytest.mark.parametrize('password', ['443', 'proxy', 'port', 'Max', 'a', 'telegram', 'api.telegram.org'])
def test_proxy_password_that_is_a_word_of_the_text_does_not_mask_the_text(make_requests, password):
    """
    Replacing a short or host-like password everywhere would put stars into the fixed text of the error,
    and the place of the stars would show what the password is.
    """
    tg = make_requests()
    tg.proxies = {'https': f"http://proxy-user:{password}@10.0.0.1:3128"}

    assert tg._hide_secrets(PROXY_ERROR) == PROXY_ERROR
    assert tg._hide_secrets(f"Failed to parse: http://proxy-user:{password}@10.0.0.1:3128") == (
        'Failed to parse: http://proxy-user:***@10.0.0.1:3128'
    )


@pytest.mark.parametrize('password', ['pa/ss', 'pa ss', 'p@ss:w0rd!', 'Pr0xy[S3cret', 'pass#1?x', '1'])
def test_proxy_password_is_masked_by_its_place_in_the_proxy_url(make_requests, password):
    proxy_url = f"http://proxy-user:{password}@10.0.0.1:3128"
    tg = make_requests()
    tg.proxies = {'http': proxy_url, 'https': proxy_url}

    assert tg._hide_secrets(f"Failed to parse: {proxy_url}") == 'Failed to parse: http://proxy-user:***@10.0.0.1:3128'


def test_long_proxy_password_is_masked_on_its_own(make_requests):
    tg = make_requests()
    tg.proxies = {'https': 'http://proxy-user:Pr0xy-S3cret@10.0.0.1:3128'}

    assert tg._hide_secrets('407: bad password Pr0xy-S3cret (Pr0xy%2DS3cret)') == '407: bad password *** (Pr0xy%2DS3cret)'
    assert tg._hide_secrets('user proxy-user is unknown') == 'user proxy-user is unknown'


def test_password_in_a_url_that_is_not_the_proxy_of_the_instance_is_masked(make_requests):
    """
    requests also takes a proxy from HTTPS_PROXY, which TelegramRequests does not know.
    """
    tg = make_requests()

    assert tg._hide_secrets('Cannot connect to proxy http://env-user:env-pass@10.1.1.1:8080/ (timed out)') == (
        'Cannot connect to proxy http://env-user:***@10.1.1.1:8080/ (timed out)'
    )
    assert tg._hide_secrets('Failed to parse: http://user@example.com:env-pass@10.1.1.1:99999') == (
        'Failed to parse: http://user@example.com:***@10.1.1.1:99999'
    )


@pytest.mark.parametrize('text', [
    PROXY_ERROR,
    'http://host:8080/path?mail=user@example.com',
    'see https://example.org/docs/api#sendmessage and write to support@example.com: now',
    'http://user@host:8080/ has a login and no password',
])
def test_text_without_a_password_in_a_url_is_kept(make_requests, text):
    assert make_requests()._hide_secrets(text) == text


def test_hide_secrets_masks_the_token_in_a_page_read_in_the_wrong_encoding(make_requests):
    """
    requests reads a text page without a charset as Latin-1: a page in UTF-16 then has a NUL after every
    character, and a terminal shows the url in it as if it had none.
    """
    tg = make_requests()
    page = f"Access denied: {tg._get_url('sendMessage')}".encode('utf-16').decode('latin-1')
    assert TOKEN_SECRET not in page

    hidden = tg._hide_secrets(page)

    assert '\x00' not in hidden
    assert TOKEN_SECRET not in hidden
    assert hidden.endswith('/bot***/sendMessage')


@pytest.mark.parametrize('where', ['instance', 'environment'])
@pytest.mark.parametrize('password', ['Secret#2024', 'S3cr3t/pw', 'hunter?22', 'b4ck\\slash9', 'top secret/1'])
def test_part_of_a_proxy_password_that_urllib3_prints_is_masked(
        make_requests, real_network, monkeypatch, capsys, password, where
):
    """
    Real requests and urllib3: an unescaped '/', '?', '#' or '\\' in the password cuts the proxy url there,
    and the error names what stands before it: the login and the start of the password. post() gives no such
    url to requests, so its check is switched off here: the masking is the second guard.
    """
    monkeypatch.setattr(TelegramRequests, '_proxy_url_is_cut', lambda self, url: False)
    proxy_url = f"http://proxy-user:{password}@127.0.0.1:3128"
    tg = make_requests()
    tg.tg_host = 'http://127.0.0.1:9'

    if where == 'instance':
        tg.proxies = {'http': proxy_url}
    else:
        monkeypatch.setenv('HTTP_PROXY', proxy_url)
        for name in ('NO_PROXY', 'no_proxy'):  # two variables where the names are case-sensitive
            monkeypatch.delenv(name, raising=False)

    assert tg.post('sendMessage', data=MESSAGE) is False

    out = capsys.readouterr().out
    assert re.split(r'[/?#\\]', password)[0] not in out
    assert 'proxy-user:***' in out


def test_password_of_a_proxy_from_the_environment_is_masked_on_its_own(make_requests, monkeypatch):
    """
    requests takes the proxy of HTTPS_PROXY when the instance has none, so its password is a secret too.
    """
    monkeypatch.delenv('https_proxy', raising=False)  # it wins where the names are case-sensitive
    monkeypatch.setenv('HTTPS_PROXY', 'http://env-user:Env-S3cret-Pass@10.1.1.1:8080')

    assert make_requests()._hide_secrets('407: bad password Env-S3cret-Pass') == '407: bad password ***'


def test_proxies_of_the_environment_that_cannot_be_read_do_not_hide_the_text(make_requests, monkeypatch):
    monkeypatch.setattr(tr_module, 'getproxies', failing_print(OSError('the registry cannot be read')))

    assert make_requests()._hide_secrets(f"plain text /bot{TOKEN}/") == 'plain text /bot***/'


# A proxy url with an unescaped character in its login or password is not given to requests

CUT_PROXY_URL = (
    "|WARNING| Unable to send 'sendMessage': the proxy url is not valid. A '/', '?', '#' or '\\' in its "
    "login or password must be percent-encoded (%2F, %3F, %23, %5C)"
)
PROXY_VARIABLES = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY')


@pytest.fixture
def proxy_env(monkeypatch):
    """
    Sets the proxy variables of the environment to the given values and removes the other ones, in both
    spellings: the lower-case names win where the names are case-sensitive.
    """
    def _set(**values):
        for name in PROXY_VARIABLES:
            monkeypatch.delenv(name, raising=False)
            monkeypatch.delenv(name.lower(), raising=False)
        for name, value in values.items():
            monkeypatch.setenv(name, value)

    _set()
    return _set


@pytest.mark.parametrize('where', ['instance', 'environment'])
@pytest.mark.parametrize('proxy_url', [
    pytest.param('http://proxy-user:Secret#2024@10.0.0.1:3128', id='#'),
    pytest.param('http://proxy-user:hunter?22@10.0.0.1:3128', id='?'),
    pytest.param('http://proxy-user:b4ck\\slash9@10.0.0.1:3128', id='backslash'),
    pytest.param('http://user@corp.example:S3cr3t/pw@10.0.0.1:3128', id='login with @'),
    pytest.param('http://proxy-user:8443/Winter@10.0.0.1:3128', id='digits before the slash'),
    pytest.param('http://proxy-user:Qw@Winter2026/x1@10.0.0.1:3128', id='@ before the slash'),
    pytest.param('http://pro/xy-user:Pr0xy-S3cret@10.0.0.1:3128/', id='slash in the login'),
    pytest.param('john.doe:Qw@Winter2026/x1@10.0.0.1:3128', id='no scheme'),
    pytest.param('john.doe:Qw@Winter2026://x1@10.0.0.1:3128', id='no scheme and :// in the password'),
    pytest.param('//proxy-user:S3cr3t/pw@10.0.0.1:3128', id='two slashes for a scheme'),
])
def test_proxy_url_cut_inside_its_login_or_password_is_not_given_to_requests(
        make_requests, proxy_env, capsys, proxy_url, where
):
    """
    urllib3 would take the text before the character for the address of the proxy: the start of the password
    would be printed as a host or a port and looked up as a host name. requests.post is not called (the fake
    of the clock fixture fails the test), and one line says what is wrong with the url.
    """
    tg = make_requests(max_request_attempts=3)

    if where == 'instance':
        tg.proxies = {'https': proxy_url}
    else:
        proxy_env(HTTPS_PROXY=proxy_url)

    assert tg.post('sendMessage', data=MESSAGE) is False

    assert output_lines(capsys) == [CUT_PROXY_URL]


@pytest.mark.parametrize('where', ['instance', 'environment'])
@pytest.mark.parametrize('proxy_url', [
    pytest.param('http://proxy-user:Pr0xy-S3cret@10.0.0.1:3128', id='plain'),
    pytest.param('http://proxy-user:Pr0xy-S3cret@10.0.0.1:3128/', id='slash at the end'),
    pytest.param('http://proxy-user:Pr0xy%2FS3%23cr%3Fet%5C1@10.0.0.1:3128/', id='percent-encoded'),
    pytest.param('http://user%40corp.example:Pr0xy-S3cret@10.0.0.1:3128/#top', id='fragment'),
    pytest.param('http://10.0.0.1:3128/path?x=1', id='no login, a path and a query'),
    pytest.param('10.0.0.1:3128', id='no scheme and no login'),
    pytest.param('//proxy-user:Pr0xy-S3cret@10.0.0.1:3128', id='two slashes for a scheme'),
    pytest.param('http://proxy-user:Pr0xy@S3cret:1@10.0.0.1:3128', id='@ and : in the password'),
])
def test_proxy_url_with_a_whole_login_and_password_is_given_to_requests(
        make_requests, fake_post, proxy_env, capsys, proxy_url, where
):
    post = fake_post(response(200))
    tg = make_requests()

    if where == 'instance':
        tg.proxies = {'https': proxy_url}
    else:
        proxy_env(HTTPS_PROXY=proxy_url)

    assert tg.post('sendMessage', data=MESSAGE) is True

    assert len(post.calls) == 1
    assert CUT_PROXY_URL not in output_lines(capsys)


CUT_URL = 'http://proxy-user:S3cr3t/pw@10.0.0.1:3128'
WHOLE_URL = 'http://proxy-user:Pr0xy-S3cret@10.0.0.1:3128'


@pytest.mark.parametrize('own, environment', [
    pytest.param({'http': CUT_URL}, {}, id='own proxy of another scheme'),
    pytest.param({}, {'HTTP_PROXY': CUT_URL}, id='proxy of another scheme in the environment'),
    pytest.param({}, {'HTTPS_PROXY': CUT_URL, 'NO_PROXY': 'api.telegram.org'}, id='NO_PROXY has the API host'),
    pytest.param({'https': WHOLE_URL}, {'HTTPS_PROXY': CUT_URL}, id='own proxy instead of the environment'),
    pytest.param({'https': CUT_URL, 'https://api.telegram.org': WHOLE_URL}, {}, id='own proxy of the API host'),
    pytest.param({'https': None}, {'HTTPS_PROXY': CUT_URL}, id='own proxy of the scheme is None'),
    pytest.param({'no_proxy': 'api.telegram.org'}, {'HTTPS_PROXY': CUT_URL}, id='own no_proxy has the API host'),
])
def test_cut_proxy_url_that_requests_does_not_take_for_the_request_is_ignored(
        make_requests, fake_post, proxy_env, own, environment
):
    post = fake_post(response(200))
    proxy_env(**environment)
    tg = make_requests()
    tg.proxies = own

    assert tg.post('sendMessage', data=MESSAGE) is True
    assert len(post.calls) == 1


@pytest.mark.parametrize('own, environment', [
    pytest.param({'https': CUT_URL, 'http': WHOLE_URL}, {}, id='own proxy of the scheme'),
    pytest.param({'https://api.telegram.org': CUT_URL, 'https': WHOLE_URL}, {}, id='own proxy of the API host'),
    pytest.param({'all': CUT_URL}, {'HTTP_PROXY': WHOLE_URL}, id='own proxy of all schemes'),
    pytest.param({'http': WHOLE_URL}, {'HTTPS_PROXY': CUT_URL}, id='environment for the scheme without an own proxy'),
    pytest.param({}, {'ALL_PROXY': CUT_URL}, id='ALL_PROXY'),
    pytest.param({}, {'HTTPS_PROXY': CUT_URL, 'NO_PROXY': 'example.org'}, id='NO_PROXY has another host'),
    pytest.param({'http': None, 'https': None}, {'ALL_PROXY': CUT_URL}, id='own proxies are None, ALL_PROXY'),
    pytest.param({'https': None, 'all': CUT_URL}, {}, id='own proxy of the scheme is None, own proxy of all'),
    pytest.param(
        {'https://api.telegram.org': None, 'https': CUT_URL}, {}, id='own proxy of the API host is None'
    ),
    pytest.param({None: WHOLE_URL}, {'HTTPS_PROXY': CUT_URL}, id='a key that is not a string'),
])
def test_cut_proxy_url_that_requests_takes_for_the_request_is_found(
        make_requests, proxy_env, capsys, own, environment
):
    proxy_env(**environment)
    tg = make_requests()
    tg.proxies = own

    assert tg.post('sendMessage', data=MESSAGE) is False
    assert output_lines(capsys) == [CUT_PROXY_URL]


def test_proxies_of_the_environment_that_cannot_be_read_do_not_stop_the_send(
        make_requests, fake_post, proxy_env, monkeypatch
):
    post = fake_post(response(200))
    monkeypatch.setattr(tr_module, 'get_environ_proxies', failing_print(OSError('the registry cannot be read')))
    tg = make_requests()
    tg.proxies = {'https': CUT_URL}

    assert tg.post('sendMessage', data=MESSAGE) is True
    assert len(post.calls) == 1


# The settings are checked when TelegramRequests is created

@pytest.mark.parametrize('kwargs, attribute, expected', [
    ({}, 'max_request_attempts', 10),
    ({'max_request_attempts': None}, 'max_request_attempts', 10),
    ({'max_request_attempts': '3'}, 'max_request_attempts', 3),
    ({'max_request_attempts': 4.0}, 'max_request_attempts', 4),
    ({'max_request_attempts': 0}, 'max_request_attempts', 1),
    ({'max_request_attempts': -5}, 'max_request_attempts', 1),
    ({}, 'interval', 5),
    ({'interval': None}, 'interval', 5),
    ({'interval': '2.5'}, 'interval', 2.5),
    ({'interval': 0}, 'interval', 0),
    ({}, 'timeout', Config.REQUEST_TIMEOUT),
    ({'timeout': None}, 'timeout', Config.REQUEST_TIMEOUT),
    ({'timeout': '30'}, 'timeout', 30),
    ({'timeout': ['5', 7]}, 'timeout', (5, 7)),
    ({'timeout': (None, 20)}, 'timeout', (None, 20)),
    ({'timeout': (3, None)}, 'timeout', (3, None)),
    ({}, 'max_send_time', Config.MAX_SEND_TIME),
    ({'max_send_time': None}, 'max_send_time', Config.MAX_SEND_TIME),
    ({'max_send_time': '90'}, 'max_send_time', 90),
    ({'max_send_time': float('inf')}, 'max_send_time', float('inf')),
    ({}, 'unconfirmed_retries', 1),
    ({'unconfirmed_retries': None}, 'unconfirmed_retries', 1),
    ({'unconfirmed_retries': '2'}, 'unconfirmed_retries', 2),
    ({'unconfirmed_retries': 0}, 'unconfirmed_retries', 0),
    ({'unconfirmed_retries': -1}, 'unconfirmed_retries', 0),
])
def test_setting_is_taken_as_a_number_and_none_means_the_default(kwargs, attribute, expected):
    """
    Settings often come from a config file or the environment: as text, or as None when they are not set.
    """
    assert getattr(TelegramRequests(token=TOKEN, chat_id=CHAT_ID, **kwargs), attribute) == expected


def test_valid_numbers_are_kept_as_they_are():
    tg = TelegramRequests(token=TOKEN, chat_id=CHAT_ID, interval=2, timeout=(5, 7.5), max_send_time=90)

    assert [type(value) for value in (tg.interval, tg.max_send_time, *tg.timeout)] == [int, int, int, float]


@pytest.mark.parametrize('kwargs, message', [
    ({'max_request_attempts': 'many'}, "max_request_attempts must be a whole number, got 'many'"),
    ({'max_request_attempts': 2.5}, 'max_request_attempts must be a whole number, got 2.5'),
    ({'max_request_attempts': float('inf')}, 'max_request_attempts must be a whole number, got inf'),
    ({'max_request_attempts': [3]}, 'max_request_attempts must be a whole number, got [3]'),
    ({'interval': -1}, 'interval must be a non-negative number, got -1'),
    ({'interval': 'soon'}, "interval must be a non-negative number, got 'soon'"),
    ({'interval': float('nan')}, 'interval must be a non-negative number, got nan'),
    ({'timeout': 0}, 'timeout must be a positive number, got 0'),
    ({'timeout': -3}, 'timeout must be a positive number, got -3'),
    ({'timeout': 'fast'}, "timeout must be a positive number, got 'fast'"),
    ({'timeout': {'connect': 5}}, "timeout must be a positive number, got {'connect': 5}"),
    ({'timeout': (5,)}, 'timeout must be a number or a (connect, read) pair, got (5,)'),
    ({'timeout': (1, 2, 3)}, 'timeout must be a number or a (connect, read) pair, got (1, 2, 3)'),
    ({'timeout': (5, 0)}, 'timeout must be a positive number, got 0'),
    ({'timeout': (5, 'x')}, "timeout must be a positive number, got 'x'"),
    ({'max_send_time': 0}, 'max_send_time must be a positive number, got 0'),
    ({'max_send_time': -10}, 'max_send_time must be a positive number, got -10'),
    ({'max_send_time': '10 min'}, "max_send_time must be a positive number, got '10 min'"),
    ({'max_send_time': 10 ** 400}, f"max_send_time must be a positive number, got {10 ** 400}"),
    ({'interval': 10 ** 400}, f"interval must be a non-negative number, got {10 ** 400}"),
    ({'unconfirmed_retries': 'no'}, "unconfirmed_retries must be a whole number, got 'no'"),
    ({'unconfirmed_retries': 0.5}, 'unconfirmed_retries must be a whole number, got 0.5'),
])
def test_bad_setting_raises_value_error_when_the_instance_is_created(kwargs, message):
    """
    A wrong value fails where it is given, not on the first send at the end of a long run.
    """
    with pytest.raises(ValueError) as error:
        TelegramRequests(token=TOKEN, chat_id=CHAT_ID, **kwargs)

    assert str(error.value) == message


@pytest.mark.parametrize('call_attempts, calls', [('2', 2), (3.0, 3), (0, 1), (-4, 1)])
def test_max_request_attempts_of_a_call_is_taken_as_a_number(make_requests, fake_post, call_attempts, calls):
    post = fake_post(requests.exceptions.ConnectTimeout('Connection timed out'))

    assert make_requests().post('sendMessage', data={}, max_request_attempts=call_attempts) is False
    assert len(post.calls) == calls


def test_bad_max_request_attempts_of_a_call_raises_value_error_before_any_request(make_requests, fake_post):
    post = fake_post(response(200))

    with pytest.raises(ValueError, match='max_request_attempts must be a whole number'):
        make_requests().post('sendMessage', data={}, max_request_attempts='twice')

    assert post.calls == []


@pytest.mark.parametrize('max_send_time', [0, -5])
def test_send_time_that_has_run_out_makes_no_request(make_requests, fake_post, capsys, max_send_time):
    """
    The constructor does not take such a value, but the attribute can be set later.
    """
    post = fake_post(response(200))
    tg = make_requests()
    tg.max_send_time = max_send_time

    assert tg.post('sendMessage', data={}) is False

    assert post.calls == []
    assert output_lines(capsys) == ['|WARNING| Telegram send failed after 0 attempts / 0 s: no attempts were made']


@pytest.mark.parametrize('error', [KeyboardInterrupt(), SystemExit(1)], ids=['KeyboardInterrupt', 'SystemExit'])
def test_interrupt_during_the_request_reaches_the_caller(make_requests, fake_post, clock, capsys, error):
    """
    A send spends nearly all of its time in requests.post: Ctrl+C there must stop the script, not start a retry.
    """
    post = fake_post(error)

    with pytest.raises(type(error)):
        make_requests().post('sendMessage', data={'chat_id': CHAT_ID, 'text': 'hello'})

    assert len(post.calls) == 1
    assert clock.sleeps == []
    assert output_lines(capsys) == []


def test_interrupt_while_the_answer_is_read_reaches_the_caller(make_requests, fake_post):
    answer = UnreadableAnswer(502, KeyboardInterrupt())
    post = fake_post(answer)

    with pytest.raises(KeyboardInterrupt):
        make_requests().post('sendMessage', data={})

    assert len(post.calls) == 1
    assert answer.closes == 1


class ProxiedStdout(io.StringIO):
    """
    stdout as a rich Live or Progress display leaves it: a proxy that prints the lines above the display.
    """
    rich_proxied_file = object()


def test_log_prints_through_the_stdout_of_a_rich_live_display(monkeypatch):
    stdout = ProxiedStdout()
    monkeypatch.setattr(sys, 'stdout', stdout)
    monkeypatch.setattr(tr_module, '_LogConsole', failing_print(AssertionError('a second console was made')))

    TelegramRequests._log('|WARNING| [bold]line[/bold] :x:')

    assert stdout.getvalue() == '|WARNING| [bold]line[/bold] :x:\n'


def test_log_line_with_carriage_returns_is_printed_under_a_rich_live_display():
    """
    A real rich Live display: its stdout proxy keeps of every line only what follows the last carriage return,
    and the error pages of nginx have CRLF line ends.
    """
    shown = io.StringIO()
    console = Console(file=shown, force_terminal=True, width=200, color_system=None)

    with Live('sending', console=console, auto_refresh=False):
        assert getattr(sys.stdout, 'rich_proxied_file', None) is not None
        TelegramRequests._log('HTTP 502: <html>\r\n<head><title>502 Bad Gateway</title></head>\r\n</html>\r')

    for line in ('HTTP 502: <html>', '<head><title>502 Bad Gateway</title></head>', '</html>'):
        assert line in shown.getvalue()
