# -*- coding: utf-8 -*-
"""
Unit tests of TelegramRequests.post and its helpers: timeouts, retries, the deadline, the request body,
parsing of responses and the output: hidden secrets, literal text, a print or a stdout that fails.

requests.post, time.sleep and time.monotonic are mocked: nothing goes to the network and no test waits.
The few tests that need real sockets talk only to local servers on 127.0.0.1.

The transport: without files post() passes the data dict to requests.post as is. With files it builds the
multipart body itself, once, puts it in a BytesIO and passes that as data with a multipart Content-Type header,
so requests sends it in blocks with a Content-Length. Redirects are never followed (allow_redirects=False).
The fake requests.post below checks this on every call.

The output: every line goes through TelegramRequests._log, which prints rich.text.Text (no markup, no emoji codes)
through a new _LogConsole per line, without wrapping, and falls back to an ASCII builtins.print if that fails.
"""
import collections
import contextlib
import http.client
import http.server
import io
import json
import os
import re
import socket
import ssl
import sys
import threading
from urllib.parse import quote, urlsplit

import pytest
import requests
import urllib3

import telegram.Send.tools.telegram_request as tr_module
from telegram.Send.tools import TelegramRequests
from telegram.config import Config

from conftest import CHAT_ID, TOKEN

REAL_POST = requests.api.post
CUT = tr_module.MAX_ERROR_LENGTH
MULTIPART = re.compile(r"multipart/form-data; boundary=([0-9A-Za-z'()+_,./:=?-]{1,70})$")

Part = collections.namedtuple('Part', 'name filename content_type content')


class FakeClock:
    """
    Stands in for time.monotonic and time.sleep. sleep() only moves the clock forward and, like time.sleep,
    rejects NaN and negative values.
    """

    def __init__(self, now: float = 1000.0):
        self.now = now
        self.sleeps = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds) -> None:
        if seconds != seconds:
            raise ValueError('Invalid value NaN (not a number)')
        if seconds < 0:
            raise ValueError('sleep length must be non-negative')
        self.sleeps.append(seconds)
        self.now += seconds


class Sent:
    """
    What one call of the fake requests.post got, taken at the moment of the call.

    A stream body is read to its end here, like a real send does, so the next attempt gets a complete body only
    if post() rewinds it. Content-Length is what requests itself would send for the body: it is computed from
    the current position of the stream without reading it.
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


def check_transport(sent: Sent) -> None:
    """
    The contract of post() with requests.post: no files=, no redirects, a BytesIO multipart body rewound to its
    start and sent with Content-Length when there are files, the data dict and no headers otherwise.
    """
    assert 'files' not in sent.kwargs, 'files= is passed to requests.post: the upload is one sendall again'
    assert sent.kwargs.get('allow_redirects') is False, 'requests.post may follow a redirect of the Bot API url'

    if not sent.is_stream:
        assert sent.headers is None
        return

    assert isinstance(sent.data, io.BytesIO)
    assert sent.position == 0, 'the body is not rewound before the attempt'
    assert MULTIPART.match(sent.headers['Content-Type']), sent.headers
    assert sent.content_length == str(len(sent.body))
    assert sent.transfer_encoding is None


class FakePost:
    """
    Stands in for requests.post. Call N gets outcome N, the last outcome repeats. An outcome is a response,
    an exception to raise, or a function(url, kwargs) that returns one of them. Every call moves the clock
    forward by `duration` seconds and is checked against the transport contract.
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
    assert kwargs['data'] == data
    assert kwargs['headers'] is None
    assert kwargs['proxies'] == {}
    assert kwargs['allow_redirects'] is False
    assert sorted(kwargs) == ['allow_redirects', 'data', 'headers', 'proxies', 'timeout']


@pytest.mark.parametrize('timeout', [(5, 7), (2.5, 60), 12, (None, 20), (3, None)])
def test_explicit_timeout_is_passed_to_requests_post(make_requests, fake_post, timeout):
    post = fake_post(response(200))

    assert make_requests(timeout=timeout).post('sendMessage', data={}) is True
    assert post.calls[0][1]['timeout'] == timeout


# 2. The request body: ReadTimeout, then 200, and the body is complete on every attempt

@pytest.mark.parametrize('files', [None, {}], ids=['none', 'empty'])
def test_without_files_data_dict_is_sent_without_headers(make_requests, fake_post, files):
    post = fake_post(requests.exceptions.ConnectionError('Connection reset'), response(200))
    data = {'chat_id': CHAT_ID, 'text': 'hello'}

    assert make_requests().post('sendMessage', data=data, files=files) is True

    assert len(post.calls) == 2
    for _, kwargs in post.calls:
        assert kwargs['data'] is data
        assert kwargs['headers'] is None
        assert 'files' not in kwargs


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
    Real requests and urllib3: the BytesIO body goes out with Content-Length (not chunked), in full on the retry.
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
    post = fake_post(requests.exceptions.ConnectionError('Connection refused'))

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

    assert make_requests(max_send_time=60).post('sendMediaGroup', data={}) is True
    assert len(post.calls) == 2
    assert clock.sleeps == [52]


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
