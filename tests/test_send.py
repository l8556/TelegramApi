# -*- coding: utf-8 -*-
"""
Tests of the layers above TelegramRequests.post: ProxyChecker, MediaGroup, Document, Message and Telegram.

Nothing leaves the machine: TelegramRequests is replaced by FakeRequests or requests.post by a fake,
and the no_network fixture fails any real HTTP request. The only real requests are made by the tests with
the real_requests fixture: to a closed port of 127.0.0.1, and a connection to any other host fails the test.

Every line of the send path is printed by TelegramRequests._log: the log_calls fixture records its calls,
and cp1252_stdout gives a stdout that cannot encode Cyrillic or emoji, like Windows output redirected to a file.
The echo of a message (out_msg=True) is printed by TelegramRequests._echo, as it is: echo_calls records it.
"""
import builtins
import importlib
import inspect
import io
import json
import os
import re
import socket
import sys
import zipfile
from types import SimpleNamespace
from urllib.parse import parse_qsl

import pytest
import requests
from requests import exceptions as rexc
from urllib3.util import connection as urllib3_connection

from conftest import TOKEN, CHAT_ID, REAL_GET_PROXIES
from telegram import Telegram, Proxy, ProxyFile
from telegram.config import Config
from telegram.Send import Document, MediaGroup, Message, TelegramRequests

proxy_checker_module = importlib.import_module('telegram.Proxy.ProxyChecker')
media_group_module = importlib.import_module('telegram.Send.MediaGroup')
document_module = importlib.import_module('telegram.Send.Document')
message_module = importlib.import_module('telegram.Send.Message')
request_module = importlib.import_module('telegram.Send.tools.telegram_request')
log_module = importlib.import_module('telegram.utils.log')

ProxyChecker = proxy_checker_module.ProxyChecker
CHUNK = Config.MAX_MEDIA_GROUP_LENGTH
REAL_SESSION_REQUEST = requests.sessions.Session.request
UTF8_LINE = u'Отчёт конвертации: ✅ ok, ❌ ошибка, 完成 🚀 Ёё\n'
PROXY_ENV = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy')
ANSI_CODE = re.compile(r'\x1b\[[0-9;]*m')
# rich markup, emoji codes and a trailing backslash: _log must print all of it as is.
RICH_SYNTAX = u'[bold]build[/bold] [red]1[/] :x: :rocket: C:\\reports\\'
LONE_SURROGATE = u'\ud800'
URLENCODED = 'application/x-www-form-urlencoded'
# requests raises these while it connects: nothing of the request body is sent
CONNECT_ERRORS = (rexc.ConnectTimeout, rexc.ProxyError, rexc.SSLError)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def _refuse(self, method, url, *args, **kwargs):
        raise AssertionError('A test made a real HTTP request')

    monkeypatch.setattr(requests.sessions.Session, 'request', _refuse)


@pytest.fixture
def real_requests(no_network, monkeypatch):
    """
    Lets requests make real connections, to 127.0.0.1 only, without proxies from the environment.

    :return: The list of (host, port) of every connection attempt.
    """
    for name in PROXY_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    monkeypatch.setattr(requests.sessions.Session, 'request', REAL_SESSION_REQUEST)

    connections = []
    real_create_connection = urllib3_connection.create_connection

    def _create_connection(address, *args, **kwargs):
        connections.append(tuple(address))
        if address[0] != '127.0.0.1':
            raise AssertionError('A test connected to {}'.format(address))
        return real_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(urllib3_connection, 'create_connection', _create_connection)
    return connections


@pytest.fixture
def closed_port():
    """
    Port of 127.0.0.1 that nothing listens on.
    """
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(('127.0.0.1', 0))
    port = server.getsockname()[1]
    server.close()
    return port


@pytest.fixture
def log_calls(monkeypatch):
    """
    Records every TelegramRequests._log call as (text, style), with the default style filled in, and lets it print.
    """
    calls = []
    real_log = TelegramRequests._log
    signature = inspect.signature(real_log)

    def _log(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        calls.append((bound.arguments['text'], bound.arguments['style']))
        return real_log(*args, **kwargs)

    monkeypatch.setattr(TelegramRequests, '_log', staticmethod(_log))
    return calls


@pytest.fixture
def echo_calls(monkeypatch):
    """
    Records the text of every TelegramRequests._echo call and lets it print.
    """
    calls = []
    real_echo = TelegramRequests._echo

    def _echo(text):
        calls.append(text)
        return real_echo(text)

    monkeypatch.setattr(TelegramRequests, '_echo', staticmethod(_echo))
    return calls


@pytest.fixture
def cp1252_stdout(monkeypatch):
    """
    Returns a function that replaces stdout with a strict cp1252 one, like Windows output redirected to a file
    or a pipe: Cyrillic, CJK and emoji raise UnicodeEncodeError there. Call it in the test body, pytest sets
    its own capture stdout again when the test call starts. monkeypatch restores the real stdout afterwards.
    """
    def _use():
        stdout = io.TextIOWrapper(io.BytesIO(), encoding='cp1252', errors='strict', newline='')
        monkeypatch.setattr(sys, 'stdout', stdout)
        return stdout

    return _use


def written(stdout):
    """
    Returns the text written to a cp1252_stdout, without ANSI colour codes (FORCE_COLOR may be set).
    """
    stdout.flush()
    return plain(stdout.buffer.getvalue().decode('cp1252'))


def plain(text):
    return ANSI_CODE.sub('', text)


def as_cp1252(text):
    """
    Returns the text as _log prints it to a cp1252 stdout: characters it cannot encode are backslash-escaped.
    """
    return text.encode('cp1252', 'backslashreplace').decode('cp1252')


def failing(error):
    def _fail(*args, **kwargs):
        raise error

    return _fail


class FakeRequests(object):
    """
    Stands in for TelegramRequests: records every post() call and the state of its files at that moment.

    :param results: Values returned by consecutive calls, the last one repeats. An exception instance is raised.
    """

    def __init__(self, *results):
        self.auth = SimpleNamespace(token=TOKEN, chat_id=CHAT_ID)
        self.results = list(results) or [True]
        self.calls = []

    def post(self, mode, data, files=None, max_request_attempts=None):
        files = dict(files or {})
        self.calls.append(SimpleNamespace(
            mode=mode,
            data=dict(data),
            files=files,
            max_request_attempts=max_request_attempts,
            closed={name: file.closed for name, file in files.items()},
            contents={name: None if file.closed else file.read() for name, file in files.items()},
        ))
        result = self.results[min(len(self.calls), len(self.results)) - 1]

        if isinstance(result, BaseException):
            raise result

        return result


class FakeResponse(object):
    """
    An answer of the fake requests.post. Like a requests.Response taken with stream=True it gives its body
    in blocks: post() never reads an answer in one piece.

    :param status_code: The HTTP status.
    :param body: The body, sent as JSON. Without one a 200 says {"ok": true} and any other status {"ok": false}.
    """
    encoding = 'utf-8'
    raw = None

    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = {'ok': status_code == 200} if body is None else body
        self.text = json.dumps(self._body)
        self.closed = 0

    def json(self):
        return self._body

    def iter_content(self, chunk_size=1):
        content = self.text.encode(self.encoding)
        return iter([content[start:start + chunk_size] for start in range(0, len(content), chunk_size)])

    def close(self):
        self.closed += 1


def make_files(directory, count, prefix='file'):
    paths = []
    for number in range(count):
        path = directory / '{}_{:02d}.txt'.format(prefix, number)
        path.write_bytes('content of {}'.format(path.name).encode())
        paths.append(str(path))
    return paths


def track_open(monkeypatch, *modules):
    """
    Records every file opened by the given modules.
    """
    opened = []

    def _open(*args, **kwargs):
        file = open(*args, **kwargs)
        opened.append(file)
        return file

    for module in modules:
        monkeypatch.setattr(module, 'open', _open, raising=False)

    return opened


def media_of(call):
    return json.loads(call.data['media'])


def utf8_text(length, newlines=True):
    """
    Returns a text of the given length in characters with Cyrillic, emoji and CJK.
    """
    line = UTF8_LINE if newlines else UTF8_LINE.replace('\n', ' ')
    return (line * (length // len(line) + 1))[:length]


def text_of(content):
    """
    Decodes the bytes of a text file written by make_doc. Text mode writes os.linesep for every newline
    (test_telegram_send_message_long_text_uploads_the_text_unchanged checks the exact bytes).
    """
    return content.decode('utf-8').replace(os.linesep, '\n')


def parse_multipart(body, content_type):
    """
    Splits a multipart/form-data body into its form fields {name: text} and files {name: (filename, bytes)}.
    """
    boundary = re.search(r'boundary=([^;\s]+)', content_type).group(1).encode()
    fields, files = {}, {}

    for part in body.split(b'--' + boundary)[1:-1]:
        head, _, content = part[2:-2].partition(b'\r\n\r\n')
        head = head.decode('utf-8')
        name = re.search(r'; name="([^"]*)"', head).group(1)
        filename = re.search(r'; filename="([^"]*)"', head)

        if filename:
            files[name] = (filename.group(1), content)
        else:
            fields[name] = content.decode('utf-8')

    return fields, files


def fake_http(monkeypatch, *results):
    """
    Replaces requests.post used by TelegramRequests. Results: FakeResponse or exception instances, the last repeats.

    A call takes as data the stream of the body (_Body): an urlencoded body, or a multipart one when there are
    files, and its Content-Type header. It must pass allow_redirects=False (the Bot API never redirects, and
    requests follows redirects by default) and stream=True (the status of the answer is seen before its body
    is read). Every call is recorded with the fields and files decoded from its body and the position of
    the stream at the moment of the call. The body is read like requests reads one that reaches the server: to the end,
    and then once more for the block after the last one. An error of a connect (CONNECT_ERRORS) is raised
    with nothing sent.
    """
    calls = []

    def _post(url, data=None, headers=None, proxies=None, timeout=None, allow_redirects=True, stream=False,
              **unexpected):
        assert not unexpected, 'requests.post got unexpected arguments: {}'.format(sorted(unexpected))
        assert allow_redirects is False, 'requests.post must not follow redirects: allow_redirects={!r}'.format(
            allow_redirects
        )
        assert stream is True, 'requests.post reads the body of the answer before post() sees its status'
        assert isinstance(data, request_module._Body), 'unexpected body {!r}, headers {!r}'.format(data, headers)
        call = SimpleNamespace(
            url=url, data=data, headers=headers, proxies=proxies, timeout=timeout, allow_redirects=allow_redirects,
            position=data.tell()
        )

        if headers['Content-Type'] == URLENCODED:
            call.fields = dict(parse_qsl(data.read().decode('ascii'), keep_blank_values=True, strict_parsing=True))
            call.files = {}
        else:
            assert headers['Content-Type'].startswith('multipart/form-data; boundary=')
            call.fields, call.files = parse_multipart(data.read(), headers['Content-Type'])

        assert data.read() == b''
        calls.append(call)
        result = results[min(len(calls), len(results)) - 1]
        if isinstance(result, CONNECT_ERRORS):
            data.seek(0)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(request_module.requests, 'post', _post)
    return calls


# ProxyChecker

def test_config_has_timeouts_of_the_brief():
    assert Config.REQUEST_TIMEOUT == (30, 180)
    assert Config.MAX_SEND_TIME == 600
    assert Config.PROXY_CHECK_TIMEOUT == (10, 10)


def test_proxy_check_passes_timeout_and_returns_true(monkeypatch):
    calls = []
    monkeypatch.setattr(proxy_checker_module, 'post', lambda *args, **kwargs: calls.append((args, kwargs)))
    proxies = {'http': 'http://user:pass@127.0.0.1:3128', 'https': 'http://user:pass@127.0.0.1:3128'}

    assert ProxyChecker.check(proxies) is True
    assert calls == [((Config.API_HOST + '/',), {
        'proxies': proxies, 'timeout': Config.PROXY_CHECK_TIMEOUT, 'allow_redirects': False, 'stream': True
    })]


def test_proxy_check_reads_timeout_from_config(monkeypatch):
    calls = []
    monkeypatch.setattr(Config, 'PROXY_CHECK_TIMEOUT', (3, 4))
    monkeypatch.setattr(proxy_checker_module, 'post', lambda *args, **kwargs: calls.append(kwargs))

    ProxyChecker.check({'http': 'http://127.0.0.1:3128'})

    assert calls[0]['timeout'] == (3, 4)


@pytest.mark.parametrize('error', [
    rexc.RequestException('generic'),
    rexc.ConnectionError('refused'),
    rexc.ConnectTimeout('connect timeout'),
    rexc.ReadTimeout('read timeout'),
    rexc.ProxyError('proxy'),
    rexc.SSLError('ssl'),
    rexc.ChunkedEncodingError('chunked'),
], ids=lambda error: type(error).__name__)
def test_proxy_check_returns_false_on_request_errors(monkeypatch, error):
    calls = []

    def _post(*args, **kwargs):
        calls.append(kwargs)
        raise error

    monkeypatch.setattr(proxy_checker_module, 'post', _post)

    assert ProxyChecker.check({'http': 'http://127.0.0.1:3128'}) is False
    assert calls[0]['timeout'] == Config.PROXY_CHECK_TIMEOUT


@pytest.mark.parametrize('error', [None, rexc.ConnectTimeout('timeout')])
def test_proxy_check_caches_result(monkeypatch, error):
    calls = []

    def _post(*args, **kwargs):
        calls.append(kwargs)
        if error:
            raise error

    monkeypatch.setattr(proxy_checker_module, 'post', _post)
    proxies = {'http': 'http://127.0.0.1:3128'}

    first, second = ProxyChecker.check(proxies), ProxyChecker.check(dict(proxies))

    assert first is second is (error is None)
    assert len(calls) == 1


@pytest.mark.parametrize('error, expected_empty', [(None, False), (rexc.ConnectTimeout('timeout'), True)])
def test_proxy_configs_are_checked_with_timeout(monkeypatch, error, expected_empty):
    calls = []

    def _post(*args, **kwargs):
        calls.append(kwargs)
        if error:
            raise error

    monkeypatch.setattr(proxy_checker_module, 'post', _post)

    configs = Proxy('user', 'pass', '127.0.0.1', '3128').configs

    assert calls[0]['timeout'] == Config.PROXY_CHECK_TIMEOUT
    assert (configs == {}) is expected_empty
    if not expected_empty:
        assert configs == {'http': 'http://user:pass@127.0.0.1:3128', 'https': 'http://user:pass@127.0.0.1:3128'}


@pytest.mark.parametrize('password', ['pa[ss', 'pa]ss', 'p[a]ss'])
def test_proxy_check_returns_false_when_proxy_url_cannot_be_parsed(monkeypatch, password):
    calls = []

    def _post(*args, **kwargs):
        calls.append(kwargs)
        raise ValueError('Invalid IPv6 URL')

    monkeypatch.setattr(proxy_checker_module, 'post', _post)
    proxy_url = 'http://user:{}@127.0.0.1:3128'.format(password)
    proxies = {'http': proxy_url, 'https': proxy_url}

    assert ProxyChecker.check(proxies) is False
    assert ProxyChecker.check(dict(proxies)) is False
    assert calls == [{
        'proxies': proxies, 'timeout': Config.PROXY_CHECK_TIMEOUT, 'allow_redirects': False, 'stream': True
    }]


def test_proxy_configs_with_unparsable_proxy_url_are_empty(monkeypatch, capsys):
    def _post(*args, **kwargs):
        raise ValueError('Invalid IPv6 URL')

    monkeypatch.setattr(proxy_checker_module, 'post', _post)

    assert Proxy('user', 'pa[ss', '127.0.0.1', '3128').configs == {}
    # Proxy prints through rich's global print, which wraps at the terminal width (COLUMNS) and may add colour codes
    assert 'Unable to access the proxy server' in ' '.join(plain(capsys.readouterr().out).split())


def spy_on_proxy_check_post(monkeypatch):
    """
    Wraps the real post of ProxyChecker and records the errors it raises.
    """
    errors = []
    real_post = proxy_checker_module.post

    def _post(*args, **kwargs):
        try:
            return real_post(*args, **kwargs)
        except Exception as error:
            errors.append(error)
            raise

    monkeypatch.setattr(proxy_checker_module, 'post', _post)
    return errors


@pytest.mark.parametrize('password', ['pa[ss', 'pa]ss'])
def test_proxy_check_through_requests_with_bracket_in_password_returns_false(
        real_requests, closed_port, monkeypatch, password
):
    monkeypatch.setattr(Config, 'API_HOST', 'https://127.0.0.1:{}'.format(closed_port))
    errors = spy_on_proxy_check_post(monkeypatch)
    proxy_url = 'http://user:{}@127.0.0.1:{}'.format(password, closed_port)

    assert ProxyChecker.check({'http': proxy_url, 'https': proxy_url}) is False
    assert len(errors) == 1
    assert isinstance(errors[0], ValueError) and not isinstance(errors[0], rexc.RequestException)
    assert real_requests == []


@pytest.mark.parametrize('password', ['p[a]ss', 'pass'])
def test_proxy_check_through_requests_with_closed_proxy_port_returns_false(
        real_requests, closed_port, monkeypatch, password
):
    monkeypatch.setattr(Config, 'API_HOST', 'https://127.0.0.1:{}'.format(closed_port))
    errors = spy_on_proxy_check_post(monkeypatch)
    proxy_url = 'http://user:{}@127.0.0.1:{}'.format(password, closed_port)

    assert ProxyChecker.check({'http': proxy_url, 'https': proxy_url}) is False
    assert len(errors) == 1
    assert set(real_requests) <= {('127.0.0.1', closed_port)}
    if password == 'pass':
        assert isinstance(errors[0], rexc.RequestException)
        assert real_requests == [('127.0.0.1', closed_port)]


def test_proxy_configs_through_requests_with_bracket_in_password_reach_the_proxy(
        real_requests, closed_port, monkeypatch
):
    """
    Proxy percent-encodes the password: requests can parse the url and connects to the proxy.
    """
    monkeypatch.setattr(Config, 'API_HOST', 'https://127.0.0.1:{}'.format(closed_port))
    monkeypatch.setattr(Config, 'PROXY_CHECK_TIMEOUT', (0.5, 0.5))
    errors = spy_on_proxy_check_post(monkeypatch)

    assert Proxy('user', 'pa[ss', '127.0.0.1', str(closed_port)).configs == {}
    assert len(errors) == 1 and isinstance(errors[0], rexc.RequestException)
    assert real_requests == [('127.0.0.1', closed_port)]


# MediaGroup

def test_media_group_sends_open_files_and_closes_them(tmp_path, monkeypatch):
    opened = track_open(monkeypatch, media_group_module)
    paths = make_files(tmp_path, 3)
    fake = FakeRequests(True)

    MediaGroup(fake).send(paths, caption='short caption')

    assert len(fake.calls) == 1
    call = fake.calls[0]
    names = [os.path.basename(path) for path in paths]
    assert call.mode == 'sendMediaGroup'
    assert call.data['chat_id'] == CHAT_ID
    assert not any(call.closed.values())
    assert call.contents == {name: 'content of {}'.format(name).encode() for name in names}
    assert [item['media'] for item in media_of(call)] == ['attach://' + name for name in names]
    assert media_of(call)[-1]['caption'] == 'short caption'
    assert media_of(call)[-1]['parse_mode'] == Config.DEFAULT_PARSE_MOD
    assert len(opened) == 3 and all(file.closed for file in opened)


def test_media_group_closes_files_when_post_fails(tmp_path, monkeypatch):
    opened = track_open(monkeypatch, media_group_module)
    fake = FakeRequests(False)

    MediaGroup(fake).send(make_files(tmp_path, 3))

    assert len(fake.calls) == 1
    assert len(opened) == 3 and all(file.closed for file in opened)


def test_media_group_closes_files_when_post_raises(tmp_path, monkeypatch):
    opened = track_open(monkeypatch, media_group_module)
    fake = FakeRequests(RuntimeError('post exploded'))

    with pytest.raises(RuntimeError):
        MediaGroup(fake).send(make_files(tmp_path, 3))

    assert len(fake.calls) == 1
    assert len(opened) == 3 and all(file.closed for file in opened)


def test_media_group_closes_opened_files_when_a_later_file_is_missing(tmp_path, monkeypatch):
    opened = track_open(monkeypatch, media_group_module)
    paths = make_files(tmp_path, 2) + [str(tmp_path / 'missing.txt')]

    try:
        MediaGroup(FakeRequests(True)).send(paths)
    except OSError:
        pass

    assert len(opened) == 2 and all(file.closed for file in opened)


def test_media_group_closes_files_with_the_same_basename(tmp_path, monkeypatch):
    opened = track_open(monkeypatch, media_group_module)
    (tmp_path / 'a').mkdir()
    (tmp_path / 'b').mkdir()
    paths = make_files(tmp_path / 'a', 1) + make_files(tmp_path / 'b', 1)

    MediaGroup(FakeRequests(True)).send(paths)

    assert len(opened) == 2 and all(file.closed for file in opened)


@pytest.mark.parametrize('result', [True, False])
@pytest.mark.parametrize('count, chunk_sizes', [
    (1, [1]),
    (CHUNK, [CHUNK]),
    (CHUNK + 1, [CHUNK, 1]),
    (2 * CHUNK + 3, [CHUNK, CHUNK, 3]),
])
def test_media_group_posts_every_chunk_exactly_once(tmp_path, monkeypatch, result, count, chunk_sizes):
    opened = track_open(monkeypatch, media_group_module)
    fake = FakeRequests(result)

    MediaGroup(fake).send(make_files(tmp_path, count))

    assert [len(call.files) for call in fake.calls] == chunk_sizes
    assert [len(media_of(call)) for call in fake.calls] == chunk_sizes
    assert len(opened) == count and all(file.closed for file in opened)


@pytest.mark.parametrize('kwargs, expected', [({}, None), ({'max_request_attempts': 3}, 3)])
def test_media_group_forwards_max_request_attempts(tmp_path, kwargs, expected):
    fake = FakeRequests(False)

    MediaGroup(fake).send(make_files(tmp_path, CHUNK + 1), **kwargs)

    assert [call.max_request_attempts for call in fake.calls] == [expected, expected]


def test_media_group_failed_chunk_does_not_stop_the_next_one(tmp_path, monkeypatch):
    opened = track_open(monkeypatch, media_group_module)
    paths = make_files(tmp_path, CHUNK + 1)
    fake = FakeRequests(False, True)

    MediaGroup(fake).send(paths, caption='report')

    assert len(fake.calls) == 2
    assert list(fake.calls[1].files) == [os.path.basename(paths[-1])]
    assert fake.calls[1].contents[os.path.basename(paths[-1])] == b'content of file_10.txt'
    assert media_of(fake.calls[1])[-1]['caption'] == 'report'
    assert len(opened) == CHUNK + 1 and all(file.closed for file in opened)


@pytest.mark.parametrize('container', [list, tuple])
def test_media_group_does_not_mutate_callers_paths(tmp_path, container):
    paths = container(make_files(tmp_path, 2))
    before = list(paths)
    caption = 'x' * (Config.MAX_CAPTCHA_LENGTH + 1)
    caption_path = str(tmp_path / 'full_caption.txt')
    fake = FakeRequests(True)
    media_group = MediaGroup(fake)

    def _make_doc(message, name='message.txt'):
        with open(caption_path, 'w') as file:
            file.write(message)
        return caption_path

    media_group.message.make_doc = _make_doc
    media_group.send(paths, caption=caption)

    assert list(paths) == before
    assert list(fake.calls[0].files) == [os.path.basename(path) for path in before] + ['full_caption.txt']


@pytest.mark.parametrize('caption', [
    'c' * (Config.MAX_CAPTCHA_LENGTH + 500),
    utf8_text(Config.MAX_CAPTCHA_LENGTH + 1, newlines=False),
    utf8_text(Config.MAX_CAPTCHA_LENGTH + 500),
], ids=['ascii', 'utf8', 'utf8_lines'])
def test_media_group_long_caption_adds_full_caption_file(tmp_path, monkeypatch, caption):
    opened = track_open(monkeypatch, media_group_module)
    written = track_open(monkeypatch, message_module)
    paths = make_files(tmp_path, 3)
    before = list(paths)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()
    fake = FakeRequests(True)
    media_group = MediaGroup(fake)
    media_group.message.tmp_dir = str(tmp_dir)

    media_group.send(paths, caption=caption)

    caption_path = os.path.join(str(tmp_dir), 'full_caption.txt')
    assert paths == before
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert list(call.files) == [os.path.basename(path) for path in paths] + ['full_caption.txt']
    assert call.files['full_caption.txt'].name == caption_path
    assert text_of(call.contents['full_caption.txt']) == caption
    assert [item['media'] for item in media_of(call)][-1] == 'attach://full_caption.txt'
    assert media_of(call)[-1]['caption'] == caption[:Config.MAX_CAPTCHA_LENGTH]
    assert [file.name for file in written] == [caption_path]
    assert len(opened) == 4 and all(file.closed for file in opened + written)


def test_media_group_caption_of_max_length_is_not_a_file(tmp_path):
    caption = utf8_text(Config.MAX_CAPTCHA_LENGTH)
    fake = FakeRequests(True)
    media_group = MediaGroup(fake)
    media_group.message.tmp_dir = str(tmp_path / 'missing')

    media_group.send(make_files(tmp_path, 2), caption=caption)

    assert list(fake.calls[0].files) == ['file_00.txt', 'file_01.txt']
    assert media_of(fake.calls[0])[-1]['caption'] == caption


@pytest.mark.xfail(strict=True, reason='MediaGroup.send never deletes full_caption.txt (Message.send deletes message.txt)')
def test_media_group_removes_full_caption_file_after_sending(tmp_path):
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()
    media_group = MediaGroup(FakeRequests(True))
    media_group.message.tmp_dir = str(tmp_dir)

    media_group.send(make_files(tmp_path, 1), caption='c' * (Config.MAX_CAPTCHA_LENGTH + 1))

    assert os.listdir(str(tmp_dir)) == []


@pytest.mark.xfail(strict=True, reason='files are keyed by basename: the second file replaces the first one')
def test_media_group_sends_every_file_with_the_same_basename(tmp_path):
    paths = []
    for folder in ('a', 'b'):
        (tmp_path / folder).mkdir()
        path = tmp_path / folder / 'report.csv'
        path.write_bytes(folder.encode())
        paths.append(str(path))
    fake = FakeRequests(True)

    MediaGroup(fake).send(paths)

    assert sorted(fake.calls[0].contents.values()) == [b'a', b'b']


def test_media_group_without_files_sends_a_message():
    fake = FakeRequests(True)

    MediaGroup(fake).send([], caption='nightly')

    assert [call.mode for call in fake.calls] == ['sendMessage']
    assert fake.calls[0].data['text'].startswith('No files to send.')
    assert 'nightly' in fake.calls[0].data['text']


def test_media_group_without_files_echoes_the_message(log_calls, echo_calls, capsys):
    fake = FakeRequests(True)

    MediaGroup(fake).send([], caption=RICH_SYNTAX)

    text = 'No files to send. ' + RICH_SYNTAX
    assert [call.data['text'] for call in fake.calls] == [text]
    assert (echo_calls, log_calls) == ([text], [])
    assert capsys.readouterr().out == text + '\n'


@pytest.mark.parametrize('make_paths', [
    lambda: [], lambda: (), lambda: None, lambda: iter([]), lambda: (path for path in []),
    lambda: map(str, []), lambda: filter(None, [])
], ids=['list', 'tuple', 'None', 'iterator', 'generator', 'map', 'filter'])
def test_media_group_without_files_in_any_iterable_sends_the_message(capsys, make_paths):
    """
    An iterator that yields nothing is not falsy: a report without files must still say so in the chat.
    """
    fake = FakeRequests(True)

    MediaGroup(fake).send(make_paths(), caption='nightly')

    assert [(call.mode, call.data['text']) for call in fake.calls] == [('sendMessage', 'No files to send. nightly')]
    assert capsys.readouterr().out == 'No files to send. nightly\n'


@pytest.mark.parametrize('error', [
    PermissionError(13, 'Permission denied'), OSError(28, 'No space left on device'), ValueError('embedded null byte'),
], ids=lambda error: type(error).__name__)
def test_media_group_sends_the_files_when_the_full_caption_cannot_be_written(tmp_path, monkeypatch, log_calls, error):
    fake = FakeRequests(True)
    monkeypatch.setattr(Message, 'make_doc', failing(error))

    MediaGroup(fake).send(make_files(tmp_path, 2), caption='c' * (Config.MAX_CAPTCHA_LENGTH + 1))

    assert [call.mode for call in fake.calls] == ['sendMediaGroup']
    assert sorted(fake.calls[0].files) == ['file_00.txt', 'file_01.txt']
    assert log_calls == [
        ('|WARNING| Unable to write the full caption: {}: {}'.format(type(error).__name__, error), 'red')
    ]


def test_media_group_takes_files_from_a_generator(tmp_path):
    fake = FakeRequests(True)
    paths = make_files(tmp_path, CHUNK + 2)

    MediaGroup(fake).send((path for path in paths), caption='nightly')

    assert [call.mode for call in fake.calls] == ['sendMediaGroup'] * 2
    assert [len(call.files) for call in fake.calls] == [CHUNK, 2]


def test_media_group_chunk_warning_goes_through_log(tmp_path, log_calls, capsys):
    fake = FakeRequests(False, True, False)

    MediaGroup(fake).send(make_files(tmp_path, 2 * CHUNK + 1))

    warnings = ['|WARNING| Media group chunk 1/3 was not sent', '|WARNING| Media group chunk 3/3 was not sent']
    assert len(fake.calls) == 3
    assert log_calls == [(warning, 'red') for warning in warnings]
    assert plain(capsys.readouterr().out) == ''.join(warning + '\n' for warning in warnings)


def test_media_group_sent_chunks_print_nothing(tmp_path, log_calls, capsys):
    MediaGroup(FakeRequests(True)).send(make_files(tmp_path, CHUNK + 1), caption='report')

    assert log_calls == []
    assert capsys.readouterr().out == ''


def test_media_group_chunk_warning_falls_back_to_ascii_print(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        log_module._LogConsole, 'print', failing(UnicodeEncodeError('charmap', u'Ё', 0, 1, 'undefined'))
    )
    fake = FakeRequests(False)

    MediaGroup(fake).send(make_files(tmp_path, CHUNK + 1))

    assert len(fake.calls) == 2
    assert capsys.readouterr().out == (
        '|WARNING| Media group chunk 1/2 was not sent\n|WARNING| Media group chunk 2/2 was not sent\n'
    )


@pytest.mark.parametrize('error', [
    OSError(22, 'Invalid argument'),
    ValueError('I/O operation on closed file.'),
    UnicodeEncodeError('charmap', u'Ё', 0, 1, 'undefined'),
], ids=lambda error: type(error).__name__)
def test_failing_output_does_not_break_media_group(tmp_path, monkeypatch, capsys, error):
    opened = track_open(monkeypatch, media_group_module)
    fake = FakeRequests(False)
    monkeypatch.setattr(log_module._LogConsole, 'print', failing(error))

    with monkeypatch.context() as patch:
        patch.setattr(builtins, 'print', failing(OSError(22, 'Invalid argument')))
        MediaGroup(fake).send(make_files(tmp_path, 2 * CHUNK + 1))
        MediaGroup(fake).send([], caption='nothing to send')

    assert [call.mode for call in fake.calls] == ['sendMediaGroup'] * 3 + ['sendMessage']
    assert len(opened) == 2 * CHUNK + 1 and all(file.closed for file in opened)
    assert capsys.readouterr().out == ''


class BrokenPipeStdout(object):
    """
    stdout of a process whose reader has gone, e.g. "python run.py | head -1": every write raises BrokenPipeError.
    fileno() is a real descriptor of a scratch file, so rich's default on_broken_pipe (dup2 of devnull onto it,
    then SystemExit(1)) would not touch the real stdout of the test run.
    """
    encoding = 'utf-8'

    def __init__(self, fileno):
        self._fileno = fileno
        self.writes = 0

    def write(self, text):
        self.writes += 1
        raise BrokenPipeError(32, 'Broken pipe')

    def flush(self):
        pass

    def isatty(self):
        return False

    def fileno(self):
        return self._fileno


def test_broken_pipe_stdout_does_not_stop_media_group(tmp_path, monkeypatch):
    opened = track_open(monkeypatch, media_group_module)
    (tmp_path / 'files').mkdir()
    paths = make_files(tmp_path / 'files', 2 * CHUNK + 1)
    fake = FakeRequests(False)
    fileno = os.open(str(tmp_path / 'stdout.txt'), os.O_WRONLY | os.O_CREAT)
    stdout = BrokenPipeStdout(fileno)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(sys, 'stdout', stdout)
            MediaGroup(fake).send(paths)
            MediaGroup(fake).send([], caption='nothing to send')
    finally:
        os.close(fileno)

    assert [call.mode for call in fake.calls] == ['sendMediaGroup'] * 3 + ['sendMessage']
    assert stdout.writes == 4  # 3 chunk warnings and the echo, no fallback print after a broken pipe
    assert len(opened) == 2 * CHUNK + 1 and all(file.closed for file in opened)


def test_keyboard_interrupt_while_printing_the_chunk_warning_is_not_swallowed(tmp_path, monkeypatch):
    opened = track_open(monkeypatch, media_group_module)
    fake = FakeRequests(False)
    monkeypatch.setattr(log_module._LogConsole, 'print', failing(KeyboardInterrupt()))

    with pytest.raises(KeyboardInterrupt):
        MediaGroup(fake).send(make_files(tmp_path, CHUNK + 1))

    assert len(fake.calls) == 1
    assert len(opened) == CHUNK and all(file.closed for file in opened)


# Document

@pytest.mark.parametrize('result', [True, False, RuntimeError('post exploded')], ids=['ok', 'failed', 'raised'])
def test_document_send_closes_file_after_post(tmp_path, monkeypatch, result):
    opened = track_open(monkeypatch, document_module)
    path = make_files(tmp_path, 1)[0]
    caption = 'd' * (Config.MAX_CAPTCHA_LENGTH + 10)
    fake = FakeRequests(result)

    if isinstance(result, BaseException):
        with pytest.raises(type(result)):
            Document(fake, str(tmp_path)).send(path, caption=caption)
    else:
        Document(fake, str(tmp_path)).send(path, caption=caption)

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call.mode == 'sendDocument'
    assert call.closed == {'document': False}
    assert call.contents == {'document': b'content of file_00.txt'}
    assert call.data == {
        'chat_id': CHAT_ID, 'caption': caption[:Config.MAX_CAPTCHA_LENGTH], 'parse_mode': Config.DEFAULT_PARSE_MOD
    }
    assert len(opened) == 1 and opened[0].closed


# Message

def test_message_short_text_is_sent_as_message():
    fake = FakeRequests(True)

    Message(fake).send('hello', parse_mode='HTML')

    assert len(fake.calls) == 1
    assert fake.calls[0].mode == 'sendMessage'
    assert fake.calls[0].data == {'chat_id': CHAT_ID, 'text': 'hello', 'parse_mode': 'HTML'}


@pytest.mark.parametrize('length', [len(RICH_SYNTAX), Config.MAX_MESSAGE_LENGTH + 1], ids=['message', 'document'])
def test_message_out_msg_echoes_the_text_literally(tmp_path, log_calls, echo_calls, capsys, length):
    message = '.' * (length - len(RICH_SYNTAX)) + RICH_SYNTAX
    fake = FakeRequests(True)

    Message(fake, str(tmp_path)).send(message, out_msg=True)

    assert (echo_calls, log_calls) == ([message], [])
    assert capsys.readouterr().out == message + '\n'  # no markup, emoji, doubled backslash or colour codes
    assert len(fake.calls) == 1
    if length <= Config.MAX_MESSAGE_LENGTH:
        assert fake.calls[0].data['text'] == message
    else:
        assert text_of(fake.calls[0].contents['document']) == message


def test_message_out_msg_keeps_tabs_and_control_characters(tmp_path, capsys):
    """
    The echo is what the builtin print writes: rich would expand the tabs and drop CR, BEL, BS, VT and FF.
    """
    message = 'name\tresult\r\nfile.docx\tpassed\x07\x08\x0b\x0c end   '
    fake = FakeRequests(True)

    Message(fake, str(tmp_path)).send(message, out_msg=True)

    assert capsys.readouterr().out == message + '\n'
    assert [call.data['text'] for call in fake.calls] == [message]


def test_message_without_out_msg_prints_nothing(tmp_path, log_calls, capsys):
    fake = FakeRequests(True)

    Message(fake, str(tmp_path)).send('quiet', out_msg=False)
    Message(fake, str(tmp_path)).send('q' * (Config.MAX_MESSAGE_LENGTH + 1))

    assert log_calls == []
    assert capsys.readouterr().out == ''
    assert [call.mode for call in fake.calls] == ['sendMessage', 'sendDocument']


@pytest.mark.parametrize('message', [
    utf8_text(300, newlines=False),
    utf8_text(Config.MAX_MESSAGE_LENGTH + 1, newlines=False),
    utf8_text(3 * Config.MAX_MESSAGE_LENGTH),
], ids=['message', 'document', 'document_lines'])
def test_message_out_msg_on_cp1252_stdout_escapes_what_it_cannot_encode(tmp_path, cp1252_stdout, message):
    fake = FakeRequests(True)
    stdout = cp1252_stdout()

    Message(fake, str(tmp_path)).send(message, out_msg=True)

    assert written(stdout) == as_cp1252(message) + '\n'
    assert len(fake.calls) == 1
    call = fake.calls[0]
    if call.mode == 'sendMessage':
        assert call.data['text'] == message
    else:
        assert call.mode == 'sendDocument'
        assert text_of(call.contents['document']) == message
    assert os.listdir(str(tmp_path)) == []


def test_message_out_msg_falls_back_to_ascii_print(tmp_path, monkeypatch, capsys):
    real_print = builtins.print
    printed = []

    def _print(*args, **kwargs):
        printed.append(args)
        if len(printed) == 1:  # stdout reports an encoding it does not have: the text as it is cannot be written
            raise UnicodeEncodeError('charmap', u'Ё', 0, 1, 'undefined')
        return real_print(*args, **kwargs)

    fake = FakeRequests(True)
    message = u'Отчёт ✅ [bold]готов[/bold]'
    escaped = message.encode('ascii', 'backslashreplace').decode('ascii')

    with monkeypatch.context() as patch:
        patch.setattr(builtins, 'print', _print)
        Message(fake, str(tmp_path)).send(message, out_msg=True)

    assert printed == [(message,), (escaped,)]
    assert capsys.readouterr().out == escaped + '\n'
    assert [call.data['text'] for call in fake.calls] == [message]


def test_message_out_msg_with_failing_output_still_sends(tmp_path, monkeypatch, capsys):
    fake = FakeRequests(True)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, 'print', failing(OSError(22, 'Invalid argument')))
        Message(fake, str(tmp_path)).send(u'Отчёт', out_msg=True)

    assert [call.data['text'] for call in fake.calls] == [u'Отчёт']
    assert capsys.readouterr().out == ''


class FailsOnce(io.RawIOBase):
    """
    A raw stream whose first write fails when the text is already in the buffer of the stream above it,
    like a disk that is full for a moment.
    """

    def __init__(self):
        super(FailsOnce, self).__init__()
        self.written = b''
        self.failed = False

    def writable(self):
        return True

    def write(self, block):
        if not self.failed:
            self.failed = True
            raise OSError(28, 'No space left on device')
        self.written += bytes(block)
        return len(block)


def test_message_out_msg_is_not_printed_again_after_an_error_of_stdout(tmp_path, monkeypatch):
    """
    The text is in the buffer of stdout when the write fails: a second print would put it there twice.
    """
    raw = FailsOnce()
    stdout = io.TextIOWrapper(io.BufferedWriter(raw), encoding='utf-8', line_buffering=True)
    fake = FakeRequests(True)

    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stdout', stdout)
        Message(fake, str(tmp_path)).send('report line 1', out_msg=True)
        stdout.flush()

    assert raw.written.count(b'report line 1') == 1
    assert [call.data['text'] for call in fake.calls] == ['report line 1']


def test_message_of_max_length_is_sent_as_message(tmp_path):
    message = utf8_text(Config.MAX_MESSAGE_LENGTH)
    fake = FakeRequests(True)

    Message(fake, str(tmp_path / 'missing')).send(message)

    assert [call.mode for call in fake.calls] == ['sendMessage']
    assert fake.calls[0].data['text'] == message


@pytest.mark.parametrize('message', [
    'm' * (Config.MAX_MESSAGE_LENGTH + 1),
    utf8_text(Config.MAX_MESSAGE_LENGTH + 1, newlines=False),
    utf8_text(3 * Config.MAX_MESSAGE_LENGTH),
], ids=['ascii', 'utf8', 'utf8_lines'])
def test_message_long_text_is_sent_as_document(tmp_path, monkeypatch, message):
    opened = track_open(monkeypatch, document_module, message_module)
    fake = FakeRequests(True)

    Message(fake, str(tmp_path)).send(message)

    doc_path = os.path.join(str(tmp_path), 'message.txt')
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call.mode == 'sendDocument'
    assert call.files['document'].name == doc_path
    assert text_of(call.contents['document']) == message
    assert call.data == {
        'chat_id': CHAT_ID, 'caption': message[:Config.MAX_CAPTCHA_LENGTH], 'parse_mode': Config.DEFAULT_PARSE_MOD
    }
    assert [file.name for file in opened] == [doc_path, doc_path]
    assert all(file.closed for file in opened)
    assert os.listdir(str(tmp_path)) == []


def test_make_doc_writes_to_tmp_dir(tmp_path):
    message = Message(FakeRequests(), str(tmp_path))

    named = message.make_doc('hello', 'note.txt')
    default = message.make_doc('world')

    assert named == os.path.join(str(tmp_path), 'note.txt')
    assert default == os.path.join(str(tmp_path), 'message.txt')
    assert (tmp_path / 'note.txt').read_bytes() == b'hello'
    assert (tmp_path / 'message.txt').read_bytes() == b'world'


def test_make_doc_uses_tmp_dir_set_after_init(tmp_path):
    message = Message(FakeRequests(), str(tmp_path / 'missing'))
    message.tmp_dir = str(tmp_path)

    assert message.make_doc('later') == os.path.join(str(tmp_path), 'message.txt')
    assert (tmp_path / 'message.txt').read_bytes() == b'later'


def test_make_doc_overwrites_existing_file(tmp_path):
    message = Message(FakeRequests(), str(tmp_path))
    (tmp_path / 'message.txt').write_bytes(b'old and longer text')

    message.make_doc(u'новый')

    assert (tmp_path / 'message.txt').read_bytes() == u'новый'.encode('utf-8')


@pytest.mark.parametrize('text', [
    u'Отчёт конвертации ✅ ❌ 完成',
    u'🚀' * 10,
    utf8_text(Config.MAX_MESSAGE_LENGTH + 1),
], ids=['mixed', 'astral', 'long_lines'])
def test_make_doc_writes_utf8(tmp_path, text):
    path = Message(FakeRequests(), str(tmp_path)).make_doc(text, 'utf8.txt')

    with open(path, 'rb') as file:
        content = file.read()

    assert not content.startswith(b'\xef\xbb\xbf')
    assert text_of(content) == text


# Telegram

def test_telegram_keeps_positional_order_of_old_arguments():
    parameters = list(inspect.signature(Telegram.__init__).parameters)

    assert parameters == [
        'self', 'token', 'chat_id', 'tmp_dir', 'proxy', 'proxy_file', 'max_request_attempts', 'interval',
        'timeout', 'max_send_time', 'unconfirmed_retries'
    ]


def test_telegram_positional_arguments_reach_requests(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        TelegramRequests, '_get_proxies',
        staticmethod(lambda proxy=None, proxy_file=None: seen.append((proxy, proxy_file)) or {})
    )
    proxy = object()

    telegram = Telegram(TOKEN, CHAT_ID, str(tmp_path), proxy, 'proxy.json', 3, 0)

    assert telegram.tmp_dir == str(tmp_path)
    assert seen == [(proxy, 'proxy.json')]
    assert (telegram.requests.auth.token, telegram.requests.auth.chat_id) == (TOKEN, CHAT_ID)
    assert (telegram.requests.max_request_attempts, telegram.requests.interval) == (3, 0)
    assert telegram.requests.timeout == Config.REQUEST_TIMEOUT
    assert telegram.requests.max_send_time == Config.MAX_SEND_TIME


# Telegram: the real proxy wiring (conftest replaces TelegramRequests._get_proxies everywhere else)

PROXY_URL = 'http://proxy-user:Pr0xy-S3cret@10.0.0.1:3128'
PROXIES = {'http': PROXY_URL, 'https': PROXY_URL}


@pytest.fixture
def real_proxy_wiring(tmp_path, monkeypatch):
    """
    Puts the real TelegramRequests._get_proxies back, with a proxy check that passes without a request and
    the default proxy file inside tmp_path.

    :return: The path of the default proxy file, which does not exist yet.
    """
    monkeypatch.setattr(TelegramRequests, '_get_proxies', REAL_GET_PROXIES)
    monkeypatch.setattr(ProxyChecker, 'check', staticmethod(lambda proxies: True))
    default_file = tmp_path / 'home' / '.telegram' / 'proxy.json'
    default_file.parent.mkdir(parents=True)
    monkeypatch.setattr(ProxyFile, '_default_proxy_file', str(default_file))
    return default_file


def write_proxy_file(path, password='Pr0xy-S3cret'):
    config = {'login': 'proxy-user', 'password': password, 'ip': '10.0.0.1', 'port': '3128'}
    path.write_text(json.dumps(config), encoding='utf-8')
    return str(path)


def test_telegram_sends_through_the_proxy_object(real_proxy_wiring, monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    write_proxy_file(real_proxy_wiring, password='password-of-the-default-file')

    tg = Telegram(TOKEN, CHAT_ID, proxy=Proxy('proxy-user', 'Pr0xy-S3cret', '10.0.0.1', '3128'), interval=0)
    tg.send_message('hello')

    assert tg.requests.proxies == PROXIES
    assert [call.proxies for call in calls] == [PROXIES]


def test_telegram_sends_through_the_proxy_of_the_given_file(real_proxy_wiring, tmp_path, monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    write_proxy_file(real_proxy_wiring, password='password-of-the-default-file')

    tg = Telegram(TOKEN, CHAT_ID, proxy_file=write_proxy_file(tmp_path / 'my_proxy.json'), interval=0)
    tg.send_message('hello')

    assert tg.requests.proxies == PROXIES
    assert [call.proxies for call in calls] == [PROXIES]


def test_telegram_sends_through_the_proxy_of_the_default_file(real_proxy_wiring, monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    write_proxy_file(real_proxy_wiring)

    tg = Telegram(TOKEN, CHAT_ID, interval=0)
    tg.send_message('hello')

    assert tg.requests.proxies == PROXIES
    assert [call.proxies for call in calls] == [PROXIES]


def test_telegram_sends_directly_without_a_proxy_object_or_file(real_proxy_wiring, monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))

    tg = Telegram(TOKEN, CHAT_ID, interval=0)
    tg.send_message('hello')

    assert tg.requests.proxies == {}
    assert [call.proxies for call in calls] == [{}]


# Telegram: parse_mode and media_type reach the request

def test_telegram_passes_parse_mode_of_a_message(monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    text = '<b>failed</b>: a_b.docx'

    Telegram(TOKEN, CHAT_ID, interval=0).send_message(text, parse_mode='HTML')

    assert [call.fields for call in calls] == [{'chat_id': CHAT_ID, 'text': text, 'parse_mode': 'HTML'}]


def test_telegram_passes_parse_mode_of_a_document(tmp_path, monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    caption = '<b>failed</b>: a_b.docx'

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_document(
        make_files(tmp_path, 1)[0], caption=caption, parse_mode='HTML'
    )

    assert [call.fields for call in calls] == [{'chat_id': CHAT_ID, 'caption': caption, 'parse_mode': 'HTML'}]


def test_telegram_passes_parse_mode_and_media_type_of_a_media_group(tmp_path, monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    caption = '<b>failed</b>: a_b.docx'

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_media_group(
        make_files(tmp_path, 2), caption=caption, media_type='photo', parse_mode='HTML'
    )

    assert len(calls) == 1
    assert json.loads(calls[0].fields['media']) == [
        {'type': 'photo', 'media': 'attach://file_00.txt'},
        {'type': 'photo', 'media': 'attach://file_01.txt', 'caption': caption, 'parse_mode': 'HTML'},
    ]


def test_telegram_writes_the_document_of_a_long_message_to_tmp_dir(tmp_path, monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    made = []
    real_make_doc = Message.make_doc

    def _make_doc(self, *args, **kwargs):
        made.append(real_make_doc(self, *args, **kwargs))
        return made[-1]

    monkeypatch.setattr(Message, 'make_doc', _make_doc)
    own_tmp = tmp_path / 'own_tmp'
    own_tmp.mkdir()

    Telegram(TOKEN, CHAT_ID, str(own_tmp), interval=0).send_message('m' * (Config.MAX_MESSAGE_LENGTH + 1))

    assert made == [str(own_tmp / 'message.txt')]
    assert [call.url.rsplit('/', 1)[1] for call in calls] == ['sendDocument']
    assert os.listdir(str(own_tmp)) == []


def test_telegram_forwards_timeout_and_max_send_time(tmp_path):
    positional = Telegram(TOKEN, CHAT_ID, str(tmp_path), None, None, 2, 0, (4, 5), 42, 3)
    keywords = Telegram(token=TOKEN, chat_id=CHAT_ID, timeout=7.5, max_send_time=9, unconfirmed_retries=0)

    assert (positional.requests.timeout, positional.requests.max_send_time) == ((4, 5), 42)
    assert (positional.requests.max_request_attempts, positional.requests.interval) == (2, 0)
    assert (keywords.requests.timeout, keywords.requests.max_send_time) == (7.5, 9)
    assert (positional.requests.unconfirmed_retries, keywords.requests.unconfirmed_retries) == (3, 0)
    assert Telegram(token=TOKEN, chat_id=CHAT_ID).requests.unconfirmed_retries == 1


def test_telegram_defaults_come_from_config(monkeypatch):
    monkeypatch.setattr(Config, 'REQUEST_TIMEOUT', (11, 22))
    monkeypatch.setattr(Config, 'MAX_SEND_TIME', 33)

    telegram = Telegram(token=TOKEN, chat_id=CHAT_ID)

    assert telegram.requests.timeout == (11, 22)
    assert telegram.requests.max_send_time == 33
    assert (telegram.requests.max_request_attempts, telegram.requests.interval) == (10, 5)


@pytest.mark.parametrize('kwargs', [{}, {'timeout': (3, 4)}], ids=['default', 'explicit'])
def test_telegram_send_message_passes_timeout_to_requests_post(monkeypatch, kwargs):
    calls = fake_http(monkeypatch, FakeResponse(200))

    Telegram(TOKEN, CHAT_ID, interval=0, **kwargs).send_message('hello')

    assert len(calls) == 1
    assert calls[0].url.endswith('/sendMessage')
    assert calls[0].timeout == kwargs.get('timeout', Config.REQUEST_TIMEOUT)
    assert calls[0].allow_redirects is False
    assert calls[0].headers == {'Content-Type': URLENCODED} and calls[0].proxies == {}
    assert calls[0].fields == {'chat_id': CHAT_ID, 'text': 'hello', 'parse_mode': Config.DEFAULT_PARSE_MOD}
    assert calls[0].files == {}


@pytest.mark.parametrize('message', [
    'm' * (Config.MAX_MESSAGE_LENGTH + 1),
    utf8_text(2 * Config.MAX_MESSAGE_LENGTH),
], ids=['ascii', 'utf8_lines'])
def test_telegram_send_message_long_text_uploads_document(tmp_path, monkeypatch, message):
    calls = fake_http(monkeypatch, FakeResponse(200))

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_message(message)

    assert len(calls) == 1
    call = calls[0]
    assert call.url.endswith('/sendDocument')
    assert call.position == 0
    assert list(call.files) == ['document']
    filename, content = call.files['document']
    assert filename == 'message.txt'
    assert text_of(content) == message
    assert call.fields == {
        'chat_id': CHAT_ID, 'caption': message[:Config.MAX_CAPTCHA_LENGTH], 'parse_mode': Config.DEFAULT_PARSE_MOD
    }
    assert os.listdir(str(tmp_path)) == []


def test_telegram_send_message_long_text_is_removed_when_send_fails(tmp_path, monkeypatch):
    calls = fake_http(monkeypatch, rexc.ConnectionError('refused'))
    message = utf8_text(Config.MAX_MESSAGE_LENGTH + 1)

    Telegram(TOKEN, CHAT_ID, str(tmp_path), max_request_attempts=2, interval=0).send_message(message)

    assert len(calls) == 2
    assert [call.position for call in calls] == [0, 0]
    assert [text_of(call.files['document'][1]) for call in calls] == [message, message]
    assert os.listdir(str(tmp_path)) == []


@pytest.fixture
def default_tmp(tmp_path, monkeypatch):
    """
    Redirects the default tmp_dir of Message (the system temp dir), which MediaGroup uses for full_caption.txt.
    """
    path = tmp_path / 'default_tmp'
    path.mkdir()
    monkeypatch.setattr(Message.__init__, '__defaults__', (str(path),))
    return path


def test_telegram_send_media_group_long_utf8_caption_uploads_full_caption(tmp_path, monkeypatch, default_tmp):
    calls = fake_http(monkeypatch, FakeResponse(200))
    (tmp_path / 'files').mkdir()
    paths = make_files(tmp_path / 'files', 2)
    caption = utf8_text(Config.MAX_CAPTCHA_LENGTH + 300)

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_media_group(paths, caption=caption)

    assert len(calls) == 1
    call = calls[0]
    assert call.url.endswith('/sendMediaGroup')
    assert call.position == 0
    assert list(call.files) == ['file_00.txt', 'file_01.txt', 'full_caption.txt']
    assert call.files['file_00.txt'] == ('file_00.txt', b'content of file_00.txt')
    assert call.files['file_01.txt'] == ('file_01.txt', b'content of file_01.txt')
    filename, content = call.files['full_caption.txt']
    assert filename == 'full_caption.txt'
    assert text_of(content) == caption
    media = json.loads(call.fields['media'])
    assert [item['media'] for item in media] == [
        'attach://file_00.txt', 'attach://file_01.txt', 'attach://full_caption.txt'
    ]
    assert media[-1]['caption'] == caption[:Config.MAX_CAPTCHA_LENGTH]
    assert call.fields['chat_id'] == CHAT_ID


@pytest.mark.xfail(strict=True, reason='Telegram.send_media_group does not pass tmp_dir: MediaGroup makes its own '
                                       'Message, so full_caption.txt goes to the system temp dir')
def test_telegram_send_media_group_writes_full_caption_to_its_tmp_dir(tmp_path, monkeypatch, default_tmp):
    fake_http(monkeypatch, FakeResponse(200))
    written = track_open(monkeypatch, message_module)
    tg_tmp = tmp_path / 'tg_tmp'
    tg_tmp.mkdir()

    Telegram(TOKEN, CHAT_ID, str(tg_tmp), interval=0).send_media_group(
        make_files(tmp_path, 1), caption='c' * (Config.MAX_CAPTCHA_LENGTH + 1)
    )

    assert [file.name for file in written] == [os.path.join(str(tg_tmp), 'full_caption.txt')]
    assert os.listdir(str(default_tmp)) == []


@pytest.mark.parametrize('kwargs, expected', [({}, None), ({'max_request_attempts': 4}, 4)])
def test_telegram_send_media_group_forwards_max_request_attempts(tmp_path, monkeypatch, kwargs, expected):
    calls = []

    def _post(self, mode, data, files=None, max_request_attempts=None):
        calls.append((mode, max_request_attempts))
        return True

    monkeypatch.setattr(TelegramRequests, 'post', _post)

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_media_group(make_files(tmp_path, 2), **kwargs)

    assert calls == [('sendMediaGroup', expected)]


@pytest.mark.parametrize('kwargs, attempts', [({}, 3), ({'max_request_attempts': 2}, 2)])
def test_telegram_send_media_group_does_not_multiply_retries(tmp_path, monkeypatch, capsys, kwargs, attempts):
    opened = track_open(monkeypatch, media_group_module)
    calls = fake_http(monkeypatch, rexc.ConnectTimeout('Max retries exceeded with url: /bot{}/x'.format(TOKEN)))
    paths = make_files(tmp_path, CHUNK + 1)

    Telegram(TOKEN, CHAT_ID, str(tmp_path), max_request_attempts=3, interval=0).send_media_group(paths, **kwargs)

    names = [os.path.basename(path) for path in paths]
    chunks = [names[:CHUNK], names[CHUNK:]]
    expected = [{name: (name, 'content of {}'.format(name).encode()) for name in chunk} for chunk in chunks]
    assert [len(call.files) for call in calls] == [CHUNK] * attempts + [1] * attempts
    assert [call.files for call in calls] == [expected[0]] * attempts + [expected[1]] * attempts
    assert all(call.position == 0 for call in calls)
    assert len(opened) == CHUNK + 1 and all(file.closed for file in opened)
    assert TOKEN not in capsys.readouterr().out.replace('\n', '')


def test_telegram_send_document_closes_file_on_rejected_request(tmp_path, monkeypatch):
    opened = track_open(monkeypatch, document_module)
    calls = fake_http(monkeypatch, FakeResponse(400, {'ok': False, 'description': 'Bad Request: chat not found'}))

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_document(make_files(tmp_path, 1)[0], caption='doc')

    assert len(calls) == 1
    assert calls[0].url.endswith('/sendDocument')
    assert calls[0].files == {'document': ('file_00.txt', b'content of file_00.txt')}
    assert calls[0].fields == {'chat_id': CHAT_ID, 'caption': 'doc', 'parse_mode': Config.DEFAULT_PARSE_MOD}
    assert len(opened) == 1 and opened[0].closed


def test_telegram_send_document_retry_uploads_the_whole_file_again(tmp_path, monkeypatch, capsys):
    opened = track_open(monkeypatch, document_module)
    calls = fake_http(
        monkeypatch,
        rexc.ConnectTimeout('connect timed out'),
        rexc.ChunkedEncodingError('connection broken'),
        FakeResponse(502, 'not json'),
        FakeResponse(200)
    )
    path = tmp_path / 'report.csv'
    path.write_bytes(u'колонка;статус\nфайл;✅\n'.encode('utf-8') * 1000)

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_document(str(path), caption=u'отчёт')

    assert len(calls) == 4
    assert [call.position for call in calls] == [0, 0, 0, 0]
    assert all(call.files == {'document': ('report.csv', path.read_bytes())} for call in calls)
    assert all(call.fields['caption'] == u'отчёт' for call in calls)
    assert len(opened) == 1 and opened[0].closed
    assert plain(capsys.readouterr().out).splitlines() == [
        "|WARNING| Attempt {}/10 to send 'sendDocument' with files: report.csv failed: {}".format(number, error)
        for number, error in enumerate([
            'ConnectTimeout: connect timed out',
            'ChunkedEncodingError: connection broken. The request was sent in full: the message may have been delivered',
            'HTTP 502: not json'
        ], start=1)
    ]


@pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
def test_telegram_send_document_does_not_follow_or_retry_a_redirect(tmp_path, monkeypatch, capsys, status):
    opened = track_open(monkeypatch, document_module)
    calls = fake_http(monkeypatch, FakeResponse(status, {'ok': False, 'description': 'Moved'}))

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_document(make_files(tmp_path, 1)[0], caption='doc')

    assert len(calls) == 1
    assert calls[0].allow_redirects is False
    assert plain(capsys.readouterr().out).splitlines() == [
        "|WARNING| Telegram rejected 'sendDocument' with files: file_00.txt: HTTP {}: Moved".format(status)
    ]
    assert len(opened) == 1 and opened[0].closed


def test_telegram_send_media_group_redirect_skips_to_the_next_chunk(tmp_path, monkeypatch, log_calls):
    opened = track_open(monkeypatch, media_group_module)
    calls = fake_http(monkeypatch, FakeResponse(302, {'ok': False, 'description': 'Found'}))

    Telegram(TOKEN, CHAT_ID, str(tmp_path), max_request_attempts=5, interval=0).send_media_group(
        make_files(tmp_path, CHUNK + 1)
    )

    assert [len(call.files) for call in calls] == [CHUNK, 1]
    assert all(call.allow_redirects is False for call in calls)
    assert [text for text, style in log_calls if 'chunk' in text] == [
        '|WARNING| Media group chunk 1/2 was not sent', '|WARNING| Media group chunk 2/2 was not sent'
    ]
    assert len(opened) == CHUNK + 1 and all(file.closed for file in opened)


@pytest.mark.parametrize('retry_after', [10 ** 6, 10 ** 400], ids=['beyond_deadline', 'too_big_for_float'])
def test_telegram_send_media_group_does_not_wait_for_retry_after_beyond_the_deadline(
        tmp_path, monkeypatch, capsys, retry_after
):
    sleeps = []
    monkeypatch.setattr(request_module.time, 'sleep', sleeps.append)
    calls = fake_http(monkeypatch, FakeResponse(429, {
        'ok': False, 'description': 'Too Many Requests', 'parameters': {'retry_after': retry_after}
    }))

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_media_group(make_files(tmp_path, CHUNK + 1))

    assert [len(call.files) for call in calls] == [CHUNK, 1]
    assert sleeps == []
    out = plain(capsys.readouterr().out)
    assert out.count('|WARNING| Telegram send failed after 1 attempts') == 2
    assert out.count('HTTP 429: Too Many Requests') == 4  # the attempt line and the final line of each chunk
    assert '|WARNING| Media group chunk 2/2 was not sent' in out


def test_telegram_send_message_through_unparsable_proxy_url_returns_after_one_attempt(
        real_requests, closed_port, monkeypatch, capsys
):
    errors = []
    real_post = request_module.requests.post

    def _post(*args, **kwargs):
        assert kwargs.get('allow_redirects') is False
        try:
            return real_post(*args, **kwargs)
        except Exception as error:
            errors.append(error)
            raise

    monkeypatch.setattr(request_module.requests, 'post', _post)
    proxy_url = 'http://user:pa[ss@127.0.0.1:{}'.format(closed_port)
    tg = Telegram(TOKEN, CHAT_ID, max_request_attempts=3, interval=0, timeout=(2, 2))
    tg.requests.tg_host = 'http://127.0.0.1:{}'.format(closed_port)
    tg.requests.proxies = {'http': proxy_url, 'https': proxy_url}

    tg.send_message('hello')

    assert len(errors) == 1 and isinstance(errors[0], ValueError)  # fails the same way every time: not retried
    assert real_requests == []
    out = plain(capsys.readouterr().out)
    assert out.count('|INFO| The message to Telegram will be sent via proxy') == 1
    assert "|WARNING| Unable to send 'sendMessage': ValueError: " in out
    assert 'pa[ss' not in out
    assert TOKEN not in out and 'pa[ss' not in out


# Telegram: output that stdout cannot encode, text that cannot be sent

@pytest.mark.parametrize('outcome', [
    FakeResponse(200),
    rexc.ConnectTimeout(u'Соединение не установлено ✗'),
], ids=['sent', 'failed'])
def test_telegram_send_media_group_without_files_on_cp1252_stdout(tmp_path, monkeypatch, cp1252_stdout, outcome):
    calls = fake_http(monkeypatch, outcome)
    caption = u'Отчёт конвертации ✅ 🚀 完成 Ёё'
    text = u'No files to send. ' + caption
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), max_request_attempts=2, interval=0)
    stdout = cp1252_stdout()

    tg.send_media_group([], caption=caption)

    failed = isinstance(outcome, Exception)
    assert [call.fields for call in calls] == [
        {'chat_id': CHAT_ID, 'text': text, 'parse_mode': Config.DEFAULT_PARSE_MOD}
    ] * (2 if failed else 1)
    lines = written(stdout).splitlines()
    assert lines[0] == as_cp1252(text)
    if failed:
        error = u'ConnectTimeout: Соединение не установлено ✗'
        assert lines[1:3] == [
            as_cp1252(u"|WARNING| Attempt {}/2 to send 'sendMessage' failed: {}".format(number, error))
            for number in (1, 2)
        ]
        assert re.match(r'\|WARNING\| Telegram send failed after 2 attempts / \d+ s: ', lines[3])
        assert lines[3].endswith(as_cp1252(error))
        assert len(lines) == 4
    else:
        assert len(lines) == 1


def test_telegram_send_media_group_rejected_chunks_on_cp1252_stdout(tmp_path, monkeypatch, cp1252_stdout):
    opened = track_open(monkeypatch, media_group_module)
    calls = fake_http(monkeypatch, FakeResponse(400, {'ok': False, 'description': u'Плохой запрос: файл ❌'}))
    paths = make_files(tmp_path, CHUNK + 1, prefix=u'отчёт')
    names = [os.path.basename(path) for path in paths]
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0)
    stdout = cp1252_stdout()

    tg.send_media_group(paths)

    assert [list(call.files) for call in calls] == [names[:CHUNK], names[CHUNK:]]
    assert written(stdout).splitlines() == [as_cp1252(line) for line in [
        u"|WARNING| Telegram rejected 'sendMediaGroup' with files: {}: HTTP 400: Плохой запрос: файл ❌".format(
            ', '.join(names[:CHUNK])
        ),
        u'|WARNING| Media group chunk 1/2 was not sent',
        u"|WARNING| Telegram rejected 'sendMediaGroup' with files: {}: HTTP 400: Плохой запрос: файл ❌".format(
            names[CHUNK]
        ),
        u'|WARNING| Media group chunk 2/2 was not sent',
    ]]
    assert len(opened) == CHUNK + 1 and all(file.closed for file in opened)


@pytest.mark.parametrize('out_msg', [False, True])
def test_telegram_send_message_with_lone_surrogate_makes_no_request(tmp_path, monkeypatch, capsys, out_msg):
    calls = fake_http(monkeypatch, FakeResponse(200))
    message = u'broken ' + LONE_SURROGATE + u' text'

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_message(message, out_msg=out_msg)

    assert calls == []
    lines = plain(capsys.readouterr().out).splitlines()
    if out_msg:
        assert lines.pop(0) == 'broken \\ud800 text'
    assert len(lines) == 1
    assert lines[0].startswith("|WARNING| Unable to prepare 'sendMessage': UnicodeEncodeError: ")
    assert 'surrogates not allowed' in lines[0]
    assert os.listdir(str(tmp_path)) == []


def test_telegram_send_message_with_lone_surrogate_on_cp1252_stdout(tmp_path, monkeypatch, cp1252_stdout):
    calls = fake_http(monkeypatch, FakeResponse(200))
    message = u'Отчёт ' + LONE_SURROGATE + u' ✅'
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0)
    stdout = cp1252_stdout()

    tg.send_message(message, out_msg=True)

    assert calls == []
    lines = written(stdout).splitlines()
    assert lines[0] == '\\u041e\\u0442\\u0447\\u0451\\u0442 \\ud800 \\u2705'
    assert lines[1].startswith("|WARNING| Unable to prepare 'sendMessage': UnicodeEncodeError: ")
    assert len(lines) == 2


def test_telegram_send_document_with_lone_surrogate_caption_makes_no_request(tmp_path, monkeypatch, capsys):
    opened = track_open(monkeypatch, document_module)
    calls = fake_http(monkeypatch, FakeResponse(200))

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_document(
        make_files(tmp_path, 1)[0], caption=u'caption ' + LONE_SURROGATE
    )

    assert calls == []
    lines = plain(capsys.readouterr().out).splitlines()
    assert len(lines) == 1
    assert lines[0].startswith(
        "|WARNING| Unable to prepare 'sendDocument' with files: file_00.txt: UnicodeEncodeError: "
    )
    assert len(opened) == 1 and opened[0].closed


def test_telegram_send_media_group_short_caption_with_lone_surrogate_is_sent_json_escaped(tmp_path, monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    caption = u'caption ' + LONE_SURROGATE

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_media_group(make_files(tmp_path, 2), caption=caption)

    assert len(calls) == 1
    assert list(calls[0].files) == ['file_00.txt', 'file_01.txt']
    assert '\\ud800' in calls[0].fields['media']
    assert json.loads(calls[0].fields['media'])[-1]['caption'] == caption


def test_telegram_send_message_long_text_with_lone_surrogate_does_not_raise(tmp_path, monkeypatch):
    # make_doc writes the surrogate as a backslash escape
    fake_http(monkeypatch, FakeResponse(200))

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_message(
        'm' * Config.MAX_MESSAGE_LENGTH + LONE_SURROGATE
    )

    assert os.listdir(str(tmp_path)) == []


def test_telegram_send_media_group_long_caption_with_lone_surrogate_still_sends_the_files(
        tmp_path, monkeypatch, default_tmp
):
    calls = fake_http(monkeypatch, FakeResponse(200))
    (tmp_path / 'files').mkdir()

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_media_group(
        make_files(tmp_path / 'files', 2), caption='c' * Config.MAX_CAPTCHA_LENGTH + LONE_SURROGATE
    )

    assert len(calls) == 1
    assert list(calls[0].files)[:2] == ['file_00.txt', 'file_01.txt']


# Telegram: known defects of the files that are sent

@pytest.mark.xfail(
    os.linesep != '\n', strict=True, raises=AssertionError,
    reason='Message.make_doc writes in text mode: on Windows every "\\n" of the message becomes "\\r\\n" and every '
           '"\\r\\n" becomes "\\r\\r\\n", so the uploaded message.txt is not the text of the message'
)
@pytest.mark.parametrize('newline', ['\n', '\r\n'], ids=['LF', 'CRLF'])
def test_telegram_send_message_long_text_uploads_the_text_unchanged(tmp_path, monkeypatch, newline):
    calls = fake_http(monkeypatch, FakeResponse(200))
    line = u'файл;статус ✅' + newline
    message = line * (Config.MAX_MESSAGE_LENGTH // len(line) + 1)

    Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_message(message)

    assert len(calls) == 1
    assert calls[0].files['document'] == ('message.txt', message.encode('utf-8'))


@pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason='Document.prepare never compresses a file: "not isdir(path) or ..." returns every file as is, '
           'so a file over MAX_DOCUMENT_SIZE is uploaded uncompressed'
)
def test_telegram_send_document_over_max_document_size_uploads_a_zip(tmp_path, monkeypatch):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 10)
    calls = fake_http(monkeypatch, FakeResponse(200))
    path = tmp_path / 'big.log'
    path.write_bytes(b'x' * 100)
    tg_tmp = tmp_path / 'tmp'
    tg_tmp.mkdir()

    Telegram(TOKEN, CHAT_ID, str(tg_tmp), interval=0).send_document(str(path))

    assert len(calls) == 1
    filename, content = calls[0].files['document']
    assert filename == 'big.log.zip'
    assert zipfile.ZipFile(io.BytesIO(content)).read('big.log') == b'x' * 100
