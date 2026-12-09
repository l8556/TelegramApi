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
import pathlib
import re
import socket
import sys
import tempfile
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
from telegram.Send.tools import Caption

auth_module = importlib.import_module('telegram.Auth.Auth')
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
# The description of the 400 that the Bot API gives to a text whose entities it cannot parse,
# and what post() leaves in last_error for it
PARSE_ERROR_DESCRIPTION = "Bad Request: can't parse entities: Can't find end of the entity starting at byte offset 3"
PARSE_ERROR = 'HTTP 400: ' + PARSE_ERROR_DESCRIPTION
PLAIN_TEXT_LINE = "|WARNING| Telegram could not parse the markup of the text: '{}' is sent again as plain text"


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


def read_from_start(file):
    """
    Reads an opened file like post() does: from its start, wherever a request before left it.
    """
    file.seek(0)
    return file.read()


class FakeRequests(object):
    """
    Stands in for TelegramRequests: records every post() call and the state of its files at that moment.
    A file is an opened file or (name, content), as post() takes them. Like post(), a call leaves in
    last_error the reason of its failure, None when it returns True.

    :param results: Values returned by consecutive calls, the last one repeats. An exception instance is raised.
        A str is the last_error of a call that returns False.
    """

    def __init__(self, *results):
        self.auth = SimpleNamespace(token=TOKEN, chat_id=CHAT_ID)
        self.results = list(results) or [True]
        self.calls = []
        self.last_error = None

    def post(self, mode, data, files=None, max_request_attempts=None):
        files = dict(files or {})
        in_memory = {name for name, file in files.items() if isinstance(file, tuple)}
        self.calls.append(SimpleNamespace(
            mode=mode,
            data=dict(data),
            files=files,
            max_request_attempts=max_request_attempts,
            closed={name: name not in in_memory and file.closed for name, file in files.items()},
            contents={
                name: file[1] if name in in_memory else None if file.closed else read_from_start(file)
                for name, file in files.items()
            },
        ))
        result = self.results[min(len(self.calls), len(self.results)) - 1]

        if isinstance(result, BaseException):
            raise result

        self.last_error = None if result is True else result or 'ConnectTimeout: no answer'
        return result is True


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
    Decodes the bytes of a text document (message.txt, full_caption.txt): it has the line ends of the text
    as they are.
    """
    return content.decode('utf-8')


def make_dir(root, name='reports'):
    """
    Makes a directory with two files, one of them in a folder.

    :return: The path of the directory and what its archive must hold.
    """
    directory = root / name
    (directory / 'nested').mkdir(parents=True)
    (directory / 'a.txt').write_bytes(b'first file')
    (directory / 'nested' / 'b.txt').write_bytes(b'second file')
    return directory, {'a.txt': b'first file', 'nested/b.txt': b'second file'}


def unzip(content):
    """
    Returns the files of a zip archive given as bytes: {name: content}.
    """
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def parse_error_response():
    """
    The answer of the Bot API to a text whose entities it cannot parse.
    """
    return FakeResponse(400, {'ok': False, 'error_code': 400, 'description': PARSE_ERROR_DESCRIPTION})


@pytest.fixture
def system_tmp(tmp_path, monkeypatch):
    """
    Points the system temp dir of the tempfile module to a directory of the test.
    """
    path = tmp_path / 'system_tmp'
    path.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(path))
    return path


@pytest.fixture
def no_credentials(tmp_path, monkeypatch):
    """
    Gives Auth an empty home directory and an environment without the token and the chat id.
    """
    home = tmp_path / 'empty_home'
    home.mkdir()
    monkeypatch.setattr(auth_module, 'expanduser', lambda path: str(home) if path == '~' else path)
    monkeypatch.delenv('TELEGRAM_TOKEN', raising=False)
    monkeypatch.delenv('CHANNEL_ID', raising=False)
    return home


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
    # A caption that had to be cut is plain text: it has no parse mode
    assert call.data == {'chat_id': CHAT_ID, 'caption': caption[:Config.MAX_CAPTCHA_LENGTH]}
    assert len(opened) == 1 and opened[0].closed


@pytest.mark.parametrize('result', [True, False])
def test_document_send_returns_the_result_of_post(tmp_path, result):
    fake = FakeRequests(result)

    assert Document(fake, str(tmp_path)).send(make_files(tmp_path, 1)[0]) is result

    assert [call.mode for call in fake.calls] == ['sendDocument']
    assert fake.calls[0].max_request_attempts is None
    assert fake.last_error == (None if result else 'ConnectTimeout: no answer')


@pytest.mark.parametrize('convert', [str, os.fsencode, pathlib.Path], ids=['str', 'bytes', 'PathLike'])
def test_document_send_takes_a_path_of_any_kind(tmp_path, convert):
    path = make_files(tmp_path, 1)[0]
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_path)).send(convert(path)) is True

    assert fake.calls[0].files['document'].name == path
    assert fake.calls[0].contents == {'document': b'content of file_00.txt'}


@pytest.mark.parametrize('parse_mode, expected', [
    (None, {'parse_mode': 'Markdown'}), ('HTML', {'parse_mode': 'HTML'}), ('MarkdownV2', {'parse_mode': 'MarkdownV2'}),
    ('', {}), (False, {}),
], ids=['default', 'HTML', 'MarkdownV2', 'empty', 'False'])
def test_document_send_parse_mode(tmp_path, parse_mode, expected):
    """
    None is the default parse mode. An empty string or False is plain text: the request has no parse_mode field.
    """
    fake = FakeRequests(True)

    Document(fake, str(tmp_path)).send(make_files(tmp_path, 1)[0], 'a_b *c', parse_mode)

    assert [call.data for call in fake.calls] == [dict({'chat_id': CHAT_ID, 'caption': 'a_b *c'}, **expected)]


def test_document_send_reads_the_default_parse_mode_from_config_when_it_sends(tmp_path, monkeypatch):
    fake = FakeRequests(True)
    document = Document(fake, str(tmp_path))
    path = make_files(tmp_path, 1)[0]

    monkeypatch.setattr(Config, 'DEFAULT_PARSE_MOD', 'HTML')
    document.send(path, 'first')
    monkeypatch.setattr(Config, 'DEFAULT_PARSE_MOD', '')
    document.send(path, 'second')
    monkeypatch.setattr(Document, '_DEFAULT_PARSE_MOD', 'MarkdownV2')
    document.send(path, 'third')

    assert [call.data for call in fake.calls] == [
        {'chat_id': CHAT_ID, 'caption': 'first', 'parse_mode': 'HTML'},
        {'chat_id': CHAT_ID, 'caption': 'second'},
        {'chat_id': CHAT_ID, 'caption': 'third', 'parse_mode': 'MarkdownV2'},
    ]


@pytest.mark.parametrize('caption, text', [
    (None, ''),
    (7, '7'),
    (0, '0'),
    (b'\xd0\xbe\xd1\x82\xd1\x87\xd1\x91\xd1\x82 a_b', u'отчёт a_b'),
    (ValueError('conversion failed'), 'conversion failed'),
], ids=['None', 'int', 'zero', 'bytes', 'exception'])
def test_document_send_converts_a_caption_that_is_not_a_str(tmp_path, log_calls, caption, text):
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_path)).send(make_files(tmp_path, 1)[0], caption) is True

    assert [call.data for call in fake.calls] == [{'chat_id': CHAT_ID, 'caption': text, 'parse_mode': 'Markdown'}]
    assert log_calls == []


# Document: the caption over the limit

@pytest.mark.parametrize('parse_mode, plain_text_note', [
    (None, ', and it is sent as plain text'), ('HTML', ', and it is sent as plain text'), ('', ''), (False, ''),
], ids=['default', 'HTML', 'empty', 'False'])
def test_document_send_tells_how_many_characters_of_the_caption_were_dropped(
        tmp_path, log_calls, capsys, parse_mode, plain_text_note
):
    """
    The document is sent all the same, with the start of the caption as plain text: the cut can split an entity.
    """
    caption = 'd' * Config.MAX_CAPTCHA_LENGTH + 'TOTAL: 70 passed, 3 FAILED'
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_path)).send(make_files(tmp_path, 1)[0], caption, parse_mode) is True

    line = '|WARNING| The caption is longer than 1000 characters: its last 26 characters are not sent' + plain_text_note
    assert [call.data for call in fake.calls] == [{'chat_id': CHAT_ID, 'caption': 'd' * Config.MAX_CAPTCHA_LENGTH}]
    assert log_calls == [(line, 'red')]
    assert plain(capsys.readouterr().out) == line + '\n'
    assert fake.last_error is None


def test_document_send_with_a_caption_of_the_limit_prints_nothing_and_keeps_the_parse_mode(tmp_path, log_calls):
    caption = '*' + 'd' * (Config.MAX_CAPTCHA_LENGTH - 2) + '*'
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_path)).send(make_files(tmp_path, 1)[0], caption) is True

    assert [call.data for call in fake.calls] == [{'chat_id': CHAT_ID, 'caption': caption, 'parse_mode': 'Markdown'}]
    assert log_calls == []


def test_document_send_reads_the_caption_limit_from_config_when_it_sends(tmp_path, monkeypatch, log_calls):
    fake = FakeRequests(True)
    document = Document(fake, str(tmp_path))
    monkeypatch.setattr(Config, 'MAX_CAPTCHA_LENGTH', 4)

    document.send(make_files(tmp_path, 1)[0], '0123456789')

    assert [call.data for call in fake.calls] == [{'chat_id': CHAT_ID, 'caption': '0123'}]
    assert log_calls == [(
        '|WARNING| The caption is longer than 4 characters: its last 6 characters are not sent, '
        'and it is sent as plain text', 'red'
    )]


def test_document_send_names_the_caption_limit_that_is_in_use(tmp_path, monkeypatch, log_calls):
    """
    The limit that a test or a caller set on the Caption class is used instead of the one of Config.
    """
    monkeypatch.setattr(Caption, '_captcha_length', 6)
    fake = FakeRequests(True)

    Document(fake, str(tmp_path)).send(make_files(tmp_path, 1)[0], '0123456789', parse_mode='')

    assert [call.data for call in fake.calls] == [{'chat_id': CHAT_ID, 'caption': '012345'}]
    assert log_calls == [
        ('|WARNING| The caption is longer than 6 characters: its last 4 characters are not sent', 'red')
    ]


def test_document_send_with_a_cut_caption_that_fails_returns_false(tmp_path, log_calls):
    fake = FakeRequests('HTTP 403: Forbidden: bot was blocked by the user')

    assert Document(fake, str(tmp_path)).send(make_files(tmp_path, 1)[0], 'd' * 1001) is False

    assert len(fake.calls) == 1
    assert len(log_calls) == 1 and 'its last 1 characters are not sent' in log_calls[0][0]
    assert fake.last_error == 'HTTP 403: Forbidden: bot was blocked by the user'


# Document: a file that cannot be sent is skipped

@pytest.mark.parametrize('kind, reason', [
    ('missing', 'the file does not exist'), ('empty', 'the file is empty'),
])
def test_document_send_skips_a_file_that_cannot_be_sent(tmp_path, monkeypatch, log_calls, capsys, kind, reason):
    """
    A report file that was not written, or is empty because the tool wrote nothing: no request is made
    (Telegram refuses an empty file), nothing is raised and the result is False.
    """
    opened = track_open(monkeypatch, document_module)
    path = tmp_path / 'errors.log'
    if kind == 'empty':
        path.write_bytes(b'')
    fake = FakeRequests(True)
    fake.last_error = 'the reason of an earlier send'

    assert Document(fake, str(tmp_path)).send(str(path), caption='c' * 2000) is False

    reason = 'File skipped: {}: {}'.format(path, reason)
    assert fake.calls == []
    assert log_calls == [('|WARNING| ' + reason, 'red')]  # And no line about the caption that is too long
    assert plain(capsys.readouterr().out) == '|WARNING| ' + reason + '\n'
    assert fake.last_error == reason
    assert opened == []
    assert os.listdir(str(tmp_path)) == (['errors.log'] if kind == 'empty' else [])


@pytest.mark.parametrize('path', [None, 5, 2.5, ['report.csv'], {'path': 'report.csv'}],
                         ids=['None', 'int', 'float', 'list', 'dict'])
def test_document_send_skips_what_is_not_a_path(tmp_path, log_calls, path):
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_path)).send(path, caption='report') is False

    reason = 'File skipped: {!r}: the path is not a str, bytes or os.PathLike'.format(path)
    assert fake.calls == []
    assert log_calls == [('|WARNING| ' + reason, 'red')]
    assert fake.last_error == reason


@pytest.mark.parametrize('error, shown', [
    (PermissionError(13, 'Permission denied', 'file_00.txt'), 'PermissionError: Permission denied'),
    (FileNotFoundError(2, 'No such file or directory', 'file_00.txt'), 'FileNotFoundError: No such file or directory'),
    (OSError(24, 'Too many open files'), 'OSError: Too many open files'),
    (ValueError('embedded null byte'), 'ValueError: embedded null byte'),
], ids=['locked', 'removed', 'no-descriptors', 'ValueError'])
def test_document_send_skips_a_file_that_cannot_be_opened(tmp_path, monkeypatch, log_calls, error, shown):
    """
    For example a file that the tested program still holds open without sharing, on Windows.
    """
    path = make_files(tmp_path, 1)[0]
    monkeypatch.setattr(document_module, 'open', failing(error), raising=False)
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_path)).send(path) is False

    reason = 'File skipped: {}: {}'.format(path, shown)
    assert fake.calls == []
    assert log_calls == [('|WARNING| ' + reason, 'red')]
    assert fake.last_error == reason


def test_document_send_does_not_swallow_an_interrupt_while_it_opens_the_file(tmp_path, monkeypatch):
    path = make_files(tmp_path, 1)[0]
    monkeypatch.setattr(document_module, 'open', failing(KeyboardInterrupt()), raising=False)

    with pytest.raises(KeyboardInterrupt):
        Document(FakeRequests(True), str(tmp_path)).send(path)


def test_document_send_after_a_skipped_file_sends_the_next_one(tmp_path, log_calls):
    fake = FakeRequests(True)
    document = Document(fake, str(tmp_path))

    assert document.send(str(tmp_path / 'missing.txt')) is False
    assert fake.last_error is not None

    assert document.send(make_files(tmp_path, 1)[0]) is True
    assert fake.last_error is None
    assert len(fake.calls) == 1 and len(log_calls) == 1


# Document: a directory and a file over the size limit are sent as an archive

@pytest.mark.parametrize('result', [True, False, RuntimeError('post exploded'), KeyboardInterrupt()],
                         ids=['ok', 'failed', 'raised', 'interrupted'])
def test_document_send_compresses_a_directory_into_a_private_directory_and_removes_it(tmp_path, monkeypatch, result):
    """
    The archive is written into a new directory inside tmp_dir, so two sends cannot take each other's file,
    and the directory is removed after the send, also when the send fails or is interrupted.
    """
    opened = track_open(monkeypatch, document_module)
    directory, contents = make_dir(tmp_path)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()
    fake = FakeRequests(result)
    document = Document(fake, str(tmp_dir))

    if isinstance(result, BaseException):
        with pytest.raises(type(result)):
            document.send(str(directory), caption='report')
    else:
        assert document.send(str(directory), caption='report') is result

    assert len(fake.calls) == 1
    call = fake.calls[0]
    private_dir, name = os.path.split(call.files['document'].name)
    assert name == 'reports.zip'
    assert os.path.dirname(private_dir) == str(tmp_dir)
    assert os.path.basename(private_dir).startswith('telegram_')
    assert unzip(call.contents['document']) == contents
    assert call.data == {'chat_id': CHAT_ID, 'caption': 'report', 'parse_mode': 'Markdown'}
    assert len(opened) == 1 and opened[0].closed
    assert os.listdir(str(tmp_dir)) == []
    assert sorted(os.listdir(str(directory))) == ['a.txt', 'nested']


def test_document_send_compresses_a_file_over_the_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, 'MAX_DOCUMENT_SIZE', 10)
    path = tmp_path / 'big.log'
    path.write_bytes(b'x' * 11)
    exact = tmp_path / 'exact.log'
    exact.write_bytes(b'x' * 10)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()
    fake = FakeRequests(True)
    document = Document(fake, str(tmp_dir))

    assert document.send(str(path)) is True
    assert document.send(str(exact)) is True

    big, small = fake.calls
    assert os.path.basename(big.files['document'].name) == 'big.log.zip'
    assert os.path.dirname(os.path.dirname(big.files['document'].name)) == str(tmp_dir)
    assert unzip(big.contents['document']) == {'big.log': b'x' * 11}
    assert small.files['document'].name == str(exact)
    assert small.contents == {'document': b'x' * 10}
    assert os.listdir(str(tmp_dir)) == []
    assert path.read_bytes() == b'x' * 11


def test_document_send_of_a_file_makes_no_temp_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, 'mkdtemp', failing(AssertionError('a temp directory was made')))
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_path)).send(make_files(tmp_path, 1)[0]) is True

    assert os.listdir(str(tmp_path)) == ['file_00.txt']


@pytest.mark.parametrize('kind', ['missing', 'file'])
def test_document_send_writes_the_archive_into_the_system_temp_dir_when_tmp_dir_cannot_be_used(
        tmp_path, system_tmp, kind
):
    """
    A tmp_dir that does not exist is not made: the archive goes to the system temp dir and is removed as well.
    """
    (tmp_path / 'files').mkdir()
    directory, contents = make_dir(tmp_path / 'files')
    tmp_dir = tmp_path / 'own_tmp'
    if kind == 'file':
        tmp_dir.write_bytes(b'not a directory')
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_dir)).send(str(directory)) is True

    private_dir, name = os.path.split(fake.calls[0].files['document'].name)
    assert name == 'reports.zip' and os.path.dirname(private_dir) == str(system_tmp)
    assert unzip(fake.calls[0].contents['document']) == contents
    assert os.listdir(str(system_tmp)) == []
    assert tmp_dir.is_file() if kind == 'file' else not tmp_dir.exists()


@pytest.mark.parametrize('error', [
    PermissionError(13, 'Permission denied'), OSError(28, 'No space left on device'),
    zipfile.LargeZipFile('Filesize would require ZIP64 extensions'), RuntimeError('the archive is closed'),
], ids=lambda error: type(error).__name__)
def test_document_send_skips_what_cannot_be_compressed(tmp_path, monkeypatch, log_calls, error):
    monkeypatch.setattr(document_module.File, 'compress', failing(error))
    directory, _ = make_dir(tmp_path)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_dir)).send(str(directory)) is False

    reason = 'File skipped: {}: unable to compress it: {}: {}'.format(directory, type(error).__name__, error)
    assert fake.calls == []
    assert log_calls == [('|WARNING| ' + reason, 'red')]
    assert fake.last_error == reason
    assert os.listdir(str(tmp_dir)) == []


def test_document_send_names_the_path_of_the_caller_when_the_archive_cannot_be_opened(
        tmp_path, monkeypatch, log_calls
):
    """
    The archive is in a private temp directory that is gone after the send: the line names the directory
    that was to be sent.
    """
    monkeypatch.setattr(document_module, 'open', failing(PermissionError(13, 'Permission denied')), raising=False)
    directory, _ = make_dir(tmp_path)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_dir)).send(str(directory)) is False

    assert fake.calls == []
    assert fake.last_error == 'File skipped: {}: PermissionError: Permission denied'.format(directory)
    assert os.listdir(str(tmp_dir)) == []


# Document: the repeat as plain text

def test_document_whose_caption_telegram_cannot_parse_is_sent_again_as_plain_text(tmp_path, monkeypatch, log_calls):
    opened = track_open(monkeypatch, document_module)
    fake = FakeRequests(PARSE_ERROR, True)
    path = make_files(tmp_path, 1)[0]

    assert Document(fake, str(tmp_path)).send(path, caption='Bug_12345.docx: failed') is True

    assert [(call.mode, call.data) for call in fake.calls] == [
        ('sendDocument', {'chat_id': CHAT_ID, 'caption': 'Bug_12345.docx: failed', 'parse_mode': 'Markdown'}),
        ('sendDocument', {'chat_id': CHAT_ID, 'caption': 'Bug_12345.docx: failed'}),
    ]
    # The same opened file goes with both requests, and post() reads it from its start
    assert fake.calls[0].files['document'] is fake.calls[1].files['document']
    assert [call.closed for call in fake.calls] == [{'document': False}] * 2
    assert [call.contents for call in fake.calls] == [{'document': b'content of file_00.txt'}] * 2
    assert log_calls == [(PLAIN_TEXT_LINE.format('sendDocument'), 'red')]
    assert fake.last_error is None
    assert len(opened) == 1 and opened[0].closed


def test_document_that_is_refused_as_plain_text_too_is_not_sent_a_third_time(tmp_path, log_calls):
    fake = FakeRequests(PARSE_ERROR, 'HTTP 400: Bad Request: chat not found')

    assert Document(fake, str(tmp_path)).send(make_files(tmp_path, 1)[0], 'a_b', 'HTML') is False

    assert [call.data.get('parse_mode') for call in fake.calls] == ['HTML', None]
    assert log_calls == [(PLAIN_TEXT_LINE.format('sendDocument'), 'red')]
    assert fake.last_error == 'HTTP 400: Bad Request: chat not found'


@pytest.mark.parametrize('caption, parse_mode', [
    ('a_b', ''), ('a_b', False), ('a_b' * 400, None),
], ids=['plain', 'False', 'cut-caption'])
def test_document_that_was_sent_as_plain_text_is_not_sent_again(tmp_path, caption, parse_mode):
    fake = FakeRequests(PARSE_ERROR)

    assert Document(fake, str(tmp_path)).send(make_files(tmp_path, 1)[0], caption, parse_mode) is False

    assert len(fake.calls) == 1
    assert 'parse_mode' not in fake.calls[0].data
    assert fake.last_error == PARSE_ERROR


@pytest.mark.parametrize('reason', [
    'HTTP 400: Bad Request: file must be non-empty',
    'HTTP 413: Request Entity Too Large',
    "HTTP 502: can't parse entities",
    False,
], ids=['other-400', '413', '502', 'network'])
def test_document_that_failed_for_another_reason_is_not_sent_again(tmp_path, log_calls, reason):
    fake = FakeRequests(reason)

    assert Document(fake, str(tmp_path)).send(make_files(tmp_path, 1)[0], 'a_b') is False

    assert len(fake.calls) == 1
    assert log_calls == []


# Document.send_text

def test_document_send_text_uploads_the_text_from_memory(tmp_path, monkeypatch, log_calls):
    opened = track_open(monkeypatch, document_module, message_module)
    monkeypatch.setattr(tempfile, 'mkdtemp', failing(AssertionError('a temp directory was made')))
    text = utf8_text(Config.MAX_CAPTCHA_LENGTH + 300)
    fake = FakeRequests(True)

    document = Document(fake, str(tmp_path / 'missing'))

    result = document.send_text(text, 'full_caption.txt', '<b>full</b> caption', 'HTML')

    assert result is True
    assert [(call.mode, call.data, call.files, call.max_request_attempts) for call in fake.calls] == [(
        'sendDocument',
        {'chat_id': CHAT_ID, 'caption': '<b>full</b> caption', 'parse_mode': 'HTML'},
        {'document': ('full_caption.txt', text.encode('utf-8'))},
        None
    )]
    assert (opened, log_calls) == ([], [])
    assert os.listdir(str(tmp_path)) == []
    assert fake.last_error is None


def test_document_send_text_defaults(tmp_path):
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_path)).send_text('text') is True

    assert [(call.data, call.files) for call in fake.calls] == [
        ({'chat_id': CHAT_ID, 'caption': '', 'parse_mode': 'Markdown'}, {'document': ('message.txt', b'text')})
    ]


@pytest.mark.parametrize('text, content', [
    (b'caf\xc3\xa9', u'café'.encode('utf-8')),
    (5, b'5'),
    (u'line\r\nline\n \ud800', b'line\r\nline\n \\ud800'),
], ids=['bytes', 'int', 'line-ends-and-surrogate'])
def test_document_send_text_converts_the_text_and_keeps_its_line_ends(tmp_path, text, content):
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_path)).send_text(text, 'report.txt') is True

    assert [call.files for call in fake.calls] == [{'document': ('report.txt', content)}]


@pytest.mark.parametrize('text', ['', None, b''], ids=['empty', 'None', 'bytes'])
def test_document_send_text_skips_an_empty_text(tmp_path, log_calls, text):
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_path)).send_text(text, 'full_caption.txt', caption='c' * 2000) is False

    reason = 'File skipped: full_caption.txt: the text is empty'
    assert fake.calls == []
    assert log_calls == [('|WARNING| ' + reason, 'red')]
    assert fake.last_error == reason


def test_document_send_text_returns_false_when_the_request_fails(tmp_path):
    fake = FakeRequests('HTTP 403: Forbidden: bot was blocked by the user')

    assert Document(fake, str(tmp_path)).send_text('text') is False

    assert len(fake.calls) == 1
    assert fake.last_error == 'HTTP 403: Forbidden: bot was blocked by the user'


def test_document_send_text_passes_max_request_attempts_to_the_request_and_to_its_repeat(tmp_path, log_calls):
    fake = FakeRequests(PARSE_ERROR, True)

    assert Document(fake, str(tmp_path)).send_text('text', caption='a_b', max_request_attempts=4) is True

    assert [call.max_request_attempts for call in fake.calls] == [4, 4]
    assert [call.data.get('parse_mode') for call in fake.calls] == ['Markdown', None]
    assert [call.files for call in fake.calls] == [{'document': ('message.txt', b'text')}] * 2
    assert log_calls == [(PLAIN_TEXT_LINE.format('sendDocument'), 'red')]


def test_document_send_text_tells_about_a_caption_that_is_cut(tmp_path, log_calls):
    fake = FakeRequests(True)

    assert Document(fake, str(tmp_path)).send_text('text', caption='c' * 1003) is True

    assert [call.data for call in fake.calls] == [{'chat_id': CHAT_ID, 'caption': 'c' * 1000}]
    assert len(log_calls) == 1 and 'its last 3 characters are not sent' in log_calls[0][0]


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
def test_message_long_text_is_sent_as_document_from_memory(tmp_path, monkeypatch, log_calls, message):
    """
    The text is uploaded as message.txt without a file on disk: nothing is written to tmp_dir, opened or
    deleted, so two senders cannot take each other's text. The caption is the start of the text, as plain text.
    """
    opened = track_open(monkeypatch, document_module, message_module)
    monkeypatch.setattr(Message, 'make_doc', failing(AssertionError('make_doc was called')))
    fake = FakeRequests(True)

    assert Message(fake, str(tmp_path)).send(message) is True

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call.mode == 'sendDocument'
    assert call.files == {'document': ('message.txt', message.encode('utf-8'))}
    assert call.data == {'chat_id': CHAT_ID, 'caption': message[:Config.MAX_CAPTCHA_LENGTH]}
    assert (opened, log_calls) == ([], [])
    assert os.listdir(str(tmp_path)) == []
    assert fake.last_error is None


@pytest.mark.parametrize('message', ['short', 'm' * (Config.MAX_MESSAGE_LENGTH + 1)], ids=['message', 'document'])
@pytest.mark.parametrize('result', [True, False])
def test_message_send_returns_the_result_of_post(tmp_path, message, result):
    fake = FakeRequests(result)

    assert Message(fake, str(tmp_path)).send(message) is result

    assert len(fake.calls) == 1
    assert fake.last_error == (None if result else 'ConnectTimeout: no answer')


def test_message_long_text_is_not_sent_again_when_telegram_cannot_parse_it(tmp_path, log_calls):
    """
    The caption of the document is plain text already: there is nothing to send again.
    """
    fake = FakeRequests(PARSE_ERROR)

    assert Message(fake, str(tmp_path)).send('a_b ' * Config.MAX_MESSAGE_LENGTH) is False

    assert [call.mode for call in fake.calls] == ['sendDocument']
    assert log_calls == []


def test_message_that_telegram_cannot_parse_is_sent_again_as_plain_text(log_calls, echo_calls):
    fake = FakeRequests(PARSE_ERROR, True)

    assert Message(fake).send('Failed: test_login.docx', out_msg=True) is True

    assert [(call.mode, call.data) for call in fake.calls] == [
        ('sendMessage', {'chat_id': CHAT_ID, 'text': 'Failed: test_login.docx', 'parse_mode': 'Markdown'}),
        ('sendMessage', {'chat_id': CHAT_ID, 'text': 'Failed: test_login.docx'}),
    ]
    assert log_calls == [(PLAIN_TEXT_LINE.format('sendMessage'), 'red')]
    assert echo_calls == ['Failed: test_login.docx']  # The message is echoed once, not once per request
    assert fake.last_error is None


def test_long_messages_sent_at_the_same_time_do_not_take_each_others_text(tmp_path):
    """
    A second long message is sent while the request of the first one is being made, from the same tmp_dir:
    each request has its own text, and nothing is raised when both are done.
    """
    first = 'first ' * Config.MAX_MESSAGE_LENGTH
    second = 'second ' * Config.MAX_MESSAGE_LENGTH
    sent = []

    class Requests(object):
        auth = SimpleNamespace(token=TOKEN, chat_id=CHAT_ID)
        last_error = None

        def post(self, mode, data, files=None, max_request_attempts=None):
            if not sent:
                sent.append(None)
                assert Message(self, str(tmp_path)).send(second) is True
                sent.remove(None)

            sent.append(files['document'])
            return True

    assert Message(Requests(), str(tmp_path)).send(first) is True

    assert sent == [('message.txt', second.encode('utf-8')), ('message.txt', first.encode('utf-8'))]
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
        'timeout', 'max_send_time', 'unconfirmed_retries', 'api_host'
    ]
    assert inspect.signature(Telegram.__init__).parameters['api_host'].default is None


@pytest.mark.parametrize('method, parameters', [
    ('send_message', ['self', 'message', 'out_msg', 'parse_mode']),
    ('send_document', ['self', 'document_path', 'caption', 'parse_mode']),
    ('send_media_group', ['self', 'document_paths', 'caption', 'media_type', 'parse_mode', 'max_request_attempts']),
])
def test_telegram_send_methods_keep_the_positional_order_of_their_arguments(method, parameters):
    assert list(inspect.signature(getattr(Telegram, method)).parameters)[:len(parameters)] == parameters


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


@pytest.mark.parametrize('kind', ['directory', 'missing', 'file', 'holds-message.txt'])
def test_telegram_sends_a_long_message_whatever_its_tmp_dir_is(tmp_path, system_tmp, monkeypatch, kind):
    """
    A long message is uploaded from memory. A tmp_dir that does not exist or cannot be written to does not
    stop it, a message.txt that is there is neither replaced nor deleted, and nothing is written anywhere.
    """
    calls = fake_http(monkeypatch, FakeResponse(200))
    monkeypatch.setattr(Message, 'make_doc', failing(AssertionError('make_doc was called')))
    own_tmp = tmp_path / 'own_tmp'
    if kind == 'file':
        own_tmp.write_bytes(b'not a directory')
    elif kind != 'missing':
        own_tmp.mkdir()
    if kind == 'holds-message.txt':
        (own_tmp / 'message.txt').write_bytes(b'the notes of the user')
    message = 'm' * (Config.MAX_MESSAGE_LENGTH + 1)

    assert Telegram(TOKEN, CHAT_ID, str(own_tmp), interval=0).send_message(message) is True

    assert [call.url.rsplit('/', 1)[1] for call in calls] == ['sendDocument']
    assert calls[0].files == {'document': ('message.txt', message.encode('utf-8'))}
    assert os.listdir(str(system_tmp)) == []
    if kind == 'missing':
        assert not own_tmp.exists()
    elif kind == 'file':
        assert own_tmp.read_bytes() == b'not a directory'
    elif kind == 'holds-message.txt':
        assert (own_tmp / 'message.txt').read_bytes() == b'the notes of the user'
    else:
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

    assert Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_message(message) is True

    assert len(calls) == 1
    call = calls[0]
    assert call.url.endswith('/sendDocument')
    assert call.position == 0
    assert list(call.files) == ['document']
    filename, content = call.files['document']
    assert filename == 'message.txt'
    assert text_of(content) == message
    # The caption is the start of the message as plain text: the cut can split an entity of the markup
    assert call.fields == {'chat_id': CHAT_ID, 'caption': message[:Config.MAX_CAPTCHA_LENGTH]}
    assert os.listdir(str(tmp_path)) == []


@pytest.mark.parametrize('parse_mode', [None, 'HTML', 'MarkdownV2', ''])
def test_telegram_send_message_long_text_has_a_plain_caption_whatever_the_parse_mode(monkeypatch, parse_mode):
    calls = fake_http(monkeypatch, FakeResponse(200))
    message = '<b>case_001</b> `failed`\n' * 400

    assert Telegram(TOKEN, CHAT_ID, interval=0).send_message(message, parse_mode=parse_mode) is True

    assert [call.fields for call in calls] == [{'chat_id': CHAT_ID, 'caption': message[:Config.MAX_CAPTCHA_LENGTH]}]
    assert calls[0].files == {'document': ('message.txt', message.encode('utf-8'))}


def test_telegram_send_message_long_text_is_uploaded_whole_on_every_attempt(tmp_path, monkeypatch):
    calls = fake_http(monkeypatch, rexc.ConnectionError('refused'))
    message = utf8_text(Config.MAX_MESSAGE_LENGTH + 1)
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), max_request_attempts=2, interval=0)

    assert tg.send_message(message) is False

    assert len(calls) == 2
    assert [call.position for call in calls] == [0, 0]
    assert [text_of(call.files['document'][1]) for call in calls] == [message, message]
    assert os.listdir(str(tmp_path)) == []
    assert tg.last_error.startswith('ConnectionError: refused')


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


def test_telegram_send_message_long_text_with_lone_surrogate_is_uploaded_with_a_backslash_escape(tmp_path, monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))

    assert Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_message(
        'm' * Config.MAX_MESSAGE_LENGTH + LONE_SURROGATE
    ) is True

    assert [call.files for call in calls] == [
        {'document': ('message.txt', b'm' * Config.MAX_MESSAGE_LENGTH + b'\\ud800')}
    ]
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


# Telegram: the files that are sent

@pytest.mark.parametrize('newline', ['\n', '\r\n', '\r'], ids=['LF', 'CRLF', 'CR'])
def test_telegram_send_message_long_text_uploads_the_text_unchanged(tmp_path, monkeypatch, newline):
    """
    The document has the line ends of the message on every platform: a '\\n' is not written as '\\r\\n' on Windows.
    """
    calls = fake_http(monkeypatch, FakeResponse(200))
    line = u'файл;статус ✅' + newline
    message = line * (Config.MAX_MESSAGE_LENGTH // len(line) + 1)

    assert Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_message(message) is True

    assert len(calls) == 1
    assert calls[0].files['document'] == ('message.txt', message.encode('utf-8'))


def test_telegram_send_document_over_max_document_size_uploads_a_zip(tmp_path, monkeypatch):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 10)
    calls = fake_http(monkeypatch, FakeResponse(200))
    path = tmp_path / 'big.log'
    path.write_bytes(b'x' * 100)
    tg_tmp = tmp_path / 'tmp'
    tg_tmp.mkdir()

    assert Telegram(TOKEN, CHAT_ID, str(tg_tmp), interval=0).send_document(str(path)) is True

    assert len(calls) == 1
    filename, content = calls[0].files['document']
    assert filename == 'big.log.zip'
    assert unzip(content) == {'big.log': b'x' * 100}
    assert os.listdir(str(tg_tmp)) == [], 'the archive was left in tmp_dir'
    assert path.read_bytes() == b'x' * 100


def test_telegram_send_document_uploads_a_directory_as_a_zip_on_every_attempt(tmp_path, monkeypatch):
    opened = track_open(monkeypatch, document_module)
    calls = fake_http(monkeypatch, rexc.ConnectTimeout('connect timed out'), FakeResponse(200))
    directory, contents = make_dir(tmp_path)
    tg_tmp = tmp_path / 'tmp'
    tg_tmp.mkdir()

    assert Telegram(TOKEN, CHAT_ID, str(tg_tmp), interval=0).send_document(str(directory), caption='reports') is True

    assert len(calls) == 2
    assert [call.position for call in calls] == [0, 0]
    assert [call.files['document'][0] for call in calls] == ['reports.zip', 'reports.zip']
    assert [unzip(call.files['document'][1]) for call in calls] == [contents, contents]
    assert calls[1].fields == {'chat_id': CHAT_ID, 'caption': 'reports', 'parse_mode': 'Markdown'}
    assert len(opened) == 1 and opened[0].closed
    # The archive was written into a private directory inside the tmp_dir of the Telegram object
    private_dir, name = os.path.split(opened[0].name)
    assert name == 'reports.zip'
    assert os.path.dirname(private_dir) == str(tg_tmp) and os.path.basename(private_dir).startswith('telegram_')
    assert os.listdir(str(tg_tmp)) == [], 'the archive was left in tmp_dir'


@pytest.mark.parametrize('convert', [os.fsencode, pathlib.Path], ids=['bytes', 'PathLike'])
def test_telegram_send_document_takes_bytes_and_path_objects(tmp_path, monkeypatch, convert):
    calls = fake_http(monkeypatch, FakeResponse(200))
    path = make_files(tmp_path, 1)[0]

    assert Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_document(convert(path)) is True

    assert [call.files for call in calls] == [{'document': ('file_00.txt', b'content of file_00.txt')}]


@pytest.mark.parametrize('kind, reason', [
    ('missing', 'the file does not exist'), ('empty', 'the file is empty'), ('None', None),
])
def test_telegram_send_document_skips_a_file_that_cannot_be_sent(tmp_path, monkeypatch, capsys, kind, reason):
    """
    send_document does not raise for a report file that is missing or empty: it prints one line, makes
    no request and returns False, and the next send works.
    """
    calls = fake_http(monkeypatch, FakeResponse(200))
    path = tmp_path / 'run.log'
    if kind == 'empty':
        path.write_bytes(b'')
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0)

    assert tg.send_document(None if kind == 'None' else str(path), caption='log') is False

    line = 'File skipped: {}: {}'.format(path, reason)
    if kind == 'None':
        line = 'File skipped: None: the path is not a str, bytes or os.PathLike'
    assert calls == []
    assert plain(capsys.readouterr().out) == '|WARNING| ' + line + '\n'
    assert tg.last_error == line

    assert tg.send_document(make_files(tmp_path, 1)[0]) is True
    assert tg.last_error is None
    assert len(calls) == 1


def test_telegram_send_document_of_a_missing_file_without_credentials_does_not_raise(
        no_credentials, tmp_path, monkeypatch
):
    calls = fake_http(monkeypatch, FakeResponse(200))
    tg = Telegram(tmp_dir=str(tmp_path))

    assert tg.send_document(str(tmp_path / 'missing.txt')) is False

    assert calls == []
    assert tg.last_error == 'File skipped: {}: the file does not exist'.format(tmp_path / 'missing.txt')


@pytest.mark.parametrize('caption', [None, ''], ids=['None', 'empty'])
def test_telegram_send_document_without_a_caption(tmp_path, monkeypatch, capsys, caption):
    """
    caption=None is the default of send_media_group: send_document takes it as no caption too.
    """
    calls = fake_http(monkeypatch, FakeResponse(200))

    assert Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0).send_document(
        make_files(tmp_path, 1)[0], caption=caption
    ) is True

    assert [call.fields for call in calls] == [{'chat_id': CHAT_ID, 'caption': '', 'parse_mode': 'Markdown'}]
    assert capsys.readouterr().out == ''


def test_telegram_send_document_with_a_long_caption_sends_its_start_and_says_what_was_dropped(
        tmp_path, monkeypatch, capsys
):
    calls = fake_http(monkeypatch, FakeResponse(200))
    caption = '*case* ' * 150
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0)

    assert tg.send_document(make_files(tmp_path, 1)[0], caption=caption) is True

    assert [call.fields for call in calls] == [{'chat_id': CHAT_ID, 'caption': caption[:1000]}]
    assert plain(capsys.readouterr().out).splitlines() == [
        '|WARNING| The caption is longer than 1000 characters: its last 50 characters are not sent, '
        'and it is sent as plain text'
    ]
    assert tg.last_error is None


# Telegram: the result of a send, last_error and is_configured

SENDS = pytest.mark.parametrize('send', [
    lambda tg, path: tg.send_message('hello'),
    lambda tg, path: tg.send_message('m' * (Config.MAX_MESSAGE_LENGTH + 1)),
    lambda tg, path: tg.send_document(path, caption='report'),
], ids=['message', 'long-message', 'document'])


@SENDS
def test_telegram_send_returns_true_when_telegram_accepts_the_request(tmp_path, monkeypatch, send):
    calls = fake_http(monkeypatch, FakeResponse(200))
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0)
    assert tg.last_error is None

    assert send(tg, make_files(tmp_path, 1)[0]) is True

    assert len(calls) == 1
    assert tg.last_error is None


@SENDS
def test_telegram_send_returns_false_and_keeps_the_reason_when_telegram_refuses_the_request(
        tmp_path, monkeypatch, send
):
    calls = fake_http(
        monkeypatch,
        FakeResponse(403, {'ok': False, 'description': 'Forbidden: bot was blocked by the user'}),
        FakeResponse(200)
    )
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0)
    path = make_files(tmp_path, 1)[0]

    assert send(tg, path) is False
    assert tg.last_error == 'HTTP 403: Forbidden: bot was blocked by the user'

    assert send(tg, path) is True
    assert tg.last_error is None
    assert len(calls) == 2


@SENDS
def test_telegram_send_returns_false_when_the_network_is_down(tmp_path, monkeypatch, capsys, send):
    calls = fake_http(monkeypatch, rexc.ConnectTimeout('Max retries exceeded with url: /bot{}/x'.format(TOKEN)))
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), max_request_attempts=2, interval=0)

    assert send(tg, make_files(tmp_path, 1)[0]) is False

    assert len(calls) == 2
    assert tg.last_error == 'ConnectTimeout: Max retries exceeded with url: /bot***/x'
    assert TOKEN not in capsys.readouterr().out.replace('\n', '')


@pytest.mark.parametrize('response, expected, reason', [
    (FakeResponse(200), True, None),
    (FakeResponse(403, {'ok': False, 'description': 'Forbidden: bot was blocked by the user'}), False,
     'HTTP 403: Forbidden: bot was blocked by the user'),
], ids=['sent', 'refused'])
def test_telegram_send_media_group_without_files_returns_the_result_of_its_message(
        monkeypatch, response, expected, reason
):
    calls = fake_http(monkeypatch, response)
    tg = Telegram(TOKEN, CHAT_ID, interval=0)

    assert tg.send_media_group([], caption='nightly') is expected

    assert [call.fields['text'] for call in calls] == ['No files to send. nightly']
    assert tg.last_error == reason


def test_telegram_last_error_is_the_one_of_its_requests_and_cannot_be_set():
    tg = Telegram(TOKEN, CHAT_ID)
    tg.requests.last_error = 'HTTP 400: Bad Request: chat not found'

    assert tg.last_error == 'HTTP 400: Bad Request: chat not found'
    with pytest.raises(AttributeError):
        tg.last_error = None
    with pytest.raises(AttributeError):
        tg.is_configured = True
    assert tg.last_error == 'HTTP 400: Bad Request: chat not found'


@pytest.mark.parametrize('token, chat_id, expected', [
    (TOKEN, CHAT_ID, True), (TOKEN, None, False), (None, CHAT_ID, False), (None, None, False),
    ('', CHAT_ID, False), (TOKEN, '', False),
], ids=['both', 'no-chat-id', 'no-token', 'nothing', 'empty-token', 'empty-chat-id'])
def test_telegram_is_configured_with_the_token_and_the_chat_id(no_credentials, token, chat_id, expected):
    assert Telegram(token, chat_id).is_configured is expected


def test_telegram_is_configured_with_a_token_file_and_a_chat_id_variable(no_credentials, monkeypatch):
    (no_credentials / '.telegram').mkdir()
    (no_credentials / '.telegram' / 'token').write_text(TOKEN, encoding='utf-8')
    assert Telegram().is_configured is False

    monkeypatch.setenv('CHANNEL_ID', CHAT_ID)
    assert Telegram().is_configured is True


def test_telegram_is_configured_tells_whether_a_send_can_be_made(no_credentials, monkeypatch, capsys):
    calls = fake_http(monkeypatch, FakeResponse(200))
    tg = Telegram(TOKEN, interval=0)
    capsys.readouterr()

    assert tg.is_configured is False
    assert tg.send_message('hello') is False
    assert calls == []
    assert tg.last_error == 'the chat id is not set'
    assert plain(capsys.readouterr().out) == "|WARNING| Unable to send 'sendMessage': the chat id is not set\n"

    tg.requests.auth.chat_id = CHAT_ID

    assert tg.is_configured is True
    assert tg.send_message('hello') is True
    assert len(calls) == 1 and tg.last_error is None


# Telegram: the address of the Bot API

def test_telegram_api_host_is_where_the_requests_go(tmp_path, monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0, api_host='http://127.0.0.1:8081/')

    tg.send_message('hello')
    tg.send_document(make_files(tmp_path, 1)[0])
    tg.send_media_group(make_files(tmp_path, 2))

    assert [call.url for call in calls] == [
        'http://127.0.0.1:8081/bot{}/{}'.format(TOKEN, method)
        for method in ('sendMessage', 'sendDocument', 'sendMediaGroup')
    ]


def test_telegram_api_host_is_the_last_positional_argument(tmp_path):
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), None, None, 2, 0, (4, 5), 42, 3, 'http://127.0.0.1:8081')

    assert tg.requests.tg_host == 'http://127.0.0.1:8081'
    assert tg.requests.unconfirmed_retries == 3


def test_telegram_without_api_host_sends_to_the_one_of_config(monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    default = Telegram(TOKEN, CHAT_ID, interval=0)
    monkeypatch.setattr(Config, 'API_HOST', 'http://127.0.0.1:9000')
    changed = Telegram(TOKEN, CHAT_ID, interval=0)
    given = Telegram(TOKEN, CHAT_ID, interval=0, api_host='http://127.0.0.1:8081')

    for tg in (default, changed, given):
        tg.send_message('hello')

    assert [call.url for call in calls] == [
        '{}/bot{}/sendMessage'.format(host, TOKEN)
        for host in ('https://api.telegram.org', 'http://127.0.0.1:9000', 'http://127.0.0.1:8081')
    ]


# Telegram: plain text, and the repeat as plain text

@pytest.mark.parametrize('parse_mode', ['', False], ids=['empty', 'False'])
def test_telegram_sends_plain_text_without_a_parse_mode_field(tmp_path, monkeypatch, parse_mode):
    """
    An empty parse mode is plain text: a '_' or a '*' without its pair is no markup then.
    """
    calls = fake_http(monkeypatch, FakeResponse(200))
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0)

    assert tg.send_message('a_b *c [d', parse_mode=parse_mode) is True
    assert tg.send_document(make_files(tmp_path, 1)[0], 'a_b *c [d', parse_mode) is True

    assert [call.fields for call in calls] == [
        {'chat_id': CHAT_ID, 'text': 'a_b *c [d'}, {'chat_id': CHAT_ID, 'caption': 'a_b *c [d'}
    ]


def test_telegram_reads_the_parse_mode_and_the_limits_of_config_when_it_sends(tmp_path, monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0)
    monkeypatch.setattr(Config, 'DEFAULT_PARSE_MOD', 'HTML')
    monkeypatch.setattr(Config, 'MAX_MESSAGE_LENGTH', 10)
    monkeypatch.setattr(Config, 'MAX_CAPTCHA_LENGTH', 5)

    tg.send_message('0123456789')
    tg.send_message('0123456789A')
    tg.send_document(make_files(tmp_path, 1)[0], '01234')

    assert [(call.url.rsplit('/', 1)[1], call.fields) for call in calls] == [
        ('sendMessage', {'chat_id': CHAT_ID, 'text': '0123456789', 'parse_mode': 'HTML'}),
        ('sendDocument', {'chat_id': CHAT_ID, 'caption': '01234'}),
        ('sendDocument', {'chat_id': CHAT_ID, 'caption': '01234', 'parse_mode': 'HTML'}),
    ]


def test_telegram_send_message_that_telegram_cannot_parse_arrives_as_plain_text(monkeypatch, capsys):
    """
    'Bug_12345.docx' has a '_' without its pair: in Markdown Telegram refuses the text with a 400. The 400 is
    final, so the text is sent once more without a parse mode instead of being lost.
    """
    calls = fake_http(monkeypatch, parse_error_response(), FakeResponse(200))
    tg = Telegram(TOKEN, CHAT_ID, interval=0)

    assert tg.send_message('Bug_12345.docx: conversion failed') is True

    assert [call.url.rsplit('/', 1)[1] for call in calls] == ['sendMessage', 'sendMessage']
    assert [call.fields for call in calls] == [
        {'chat_id': CHAT_ID, 'text': 'Bug_12345.docx: conversion failed', 'parse_mode': 'Markdown'},
        {'chat_id': CHAT_ID, 'text': 'Bug_12345.docx: conversion failed'},
    ]
    assert plain(capsys.readouterr().out).splitlines() == [
        "|WARNING| Telegram rejected 'sendMessage': " + PARSE_ERROR,
        PLAIN_TEXT_LINE.format('sendMessage'),
    ]
    assert tg.last_error is None


def test_telegram_send_document_that_telegram_cannot_parse_is_uploaded_again_with_a_plain_caption(
        tmp_path, monkeypatch, capsys
):
    opened = track_open(monkeypatch, document_module)
    calls = fake_http(monkeypatch, parse_error_response(), FakeResponse(200))
    path = tmp_path / 'full_report.csv'
    path.write_bytes(u'файл;статус\r\n'.encode('utf-8') * 5000)
    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0)

    assert tg.send_document(str(path), caption='full_report.csv: 3 files failed') is True

    assert [call.position for call in calls] == [0, 0]
    assert [call.files for call in calls] == [{'document': ('full_report.csv', path.read_bytes())}] * 2
    assert [call.fields for call in calls] == [
        {'chat_id': CHAT_ID, 'caption': 'full_report.csv: 3 files failed', 'parse_mode': 'Markdown'},
        {'chat_id': CHAT_ID, 'caption': 'full_report.csv: 3 files failed'},
    ]
    assert plain(capsys.readouterr().out).splitlines() == [
        "|WARNING| Telegram rejected 'sendDocument' with files: full_report.csv: " + PARSE_ERROR,
        PLAIN_TEXT_LINE.format('sendDocument'),
    ]
    assert tg.last_error is None
    assert len(opened) == 1 and opened[0].closed


def test_telegram_send_message_refused_as_plain_text_too_returns_false(monkeypatch, capsys):
    calls = fake_http(
        monkeypatch,
        parse_error_response(),
        FakeResponse(400, {'ok': False, 'description': 'Bad Request: chat not found'}),
        FakeResponse(200)
    )
    tg = Telegram(TOKEN, CHAT_ID, interval=0)

    assert tg.send_message('a_b', parse_mode='HTML') is False

    assert [call.fields.get('parse_mode') for call in calls] == ['HTML', None]
    assert tg.last_error == 'HTTP 400: Bad Request: chat not found'
    assert plain(capsys.readouterr().out).splitlines() == [
        "|WARNING| Telegram rejected 'sendMessage': " + PARSE_ERROR,
        PLAIN_TEXT_LINE.format('sendMessage'),
        "|WARNING| Telegram rejected 'sendMessage': HTTP 400: Bad Request: chat not found",
    ]


@pytest.mark.parametrize('status, description', [
    (400, 'Bad Request: chat not found'),
    (400, 'Bad Request: message is too long'),
    (403, "Forbidden: can't parse entities"),
    (500, "Internal Server Error: can't parse entities"),
], ids=['chat-not-found', 'too-long', '403', '500'])
def test_telegram_send_message_is_sent_as_plain_text_only_when_the_entities_were_refused(
        monkeypatch, status, description
):
    calls = fake_http(monkeypatch, FakeResponse(status, {'ok': False, 'description': description}))
    tg = Telegram(TOKEN, CHAT_ID, max_request_attempts=1, interval=0)

    assert tg.send_message('a_b') is False

    assert [call.fields for call in calls] == [{'chat_id': CHAT_ID, 'text': 'a_b', 'parse_mode': 'Markdown'}]
    assert tg.last_error == 'HTTP {}: {}'.format(status, description)


def test_telegram_plain_text_that_telegram_refuses_is_not_sent_again(monkeypatch):
    calls = fake_http(monkeypatch, parse_error_response())
    tg = Telegram(TOKEN, CHAT_ID, interval=0)

    assert tg.send_message('a_b', parse_mode='') is False

    assert [call.fields for call in calls] == [{'chat_id': CHAT_ID, 'text': 'a_b'}]
    assert tg.last_error == PARSE_ERROR


# Telegram: arguments that are not a str

@pytest.mark.parametrize('message, text', [
    (5, '5'),
    (b'\xd0\xbe\xd1\x82\xd1\x87\xd1\x91\xd1\x82 a_b', u'отчёт a_b'),
    (ValueError('conversion failed'), 'conversion failed'),
    (pathlib.PurePosixPath('out/report.zip'), 'out/report.zip'),
], ids=['int', 'bytes', 'exception', 'path'])
def test_telegram_send_message_converts_a_message_that_is_not_a_str(monkeypatch, capsys, message, text):
    calls = fake_http(monkeypatch, FakeResponse(200))

    assert Telegram(TOKEN, CHAT_ID, interval=0).send_message(message, out_msg=True) is True

    assert [call.fields for call in calls] == [{'chat_id': CHAT_ID, 'text': text, 'parse_mode': 'Markdown'}]
    assert capsys.readouterr().out == text + '\n'


@pytest.mark.parametrize('message', [None, ''], ids=['None', 'empty'])
def test_telegram_send_message_sends_an_empty_text_as_it_is(monkeypatch, message):
    """
    None is an empty text and nothing is raised for it. Telegram refuses an empty text, so the result is False.
    """
    refusal = FakeResponse(400, {'ok': False, 'description': 'Bad Request: message text is empty'})
    calls = fake_http(monkeypatch, refusal)
    tg = Telegram(TOKEN, CHAT_ID, interval=0)

    assert tg.send_message(message) is False

    assert [call.fields for call in calls] == [{'chat_id': CHAT_ID, 'text': '', 'parse_mode': 'Markdown'}]
    assert tg.last_error == 'HTTP 400: Bad Request: message text is empty'


def test_telegram_send_message_of_long_bytes_is_sent_as_document(monkeypatch):
    calls = fake_http(monkeypatch, FakeResponse(200))
    message = u'строка отчёта\n'.encode('utf-8') * 400

    assert Telegram(TOKEN, CHAT_ID, interval=0).send_message(message) is True

    assert [call.files for call in calls] == [{'document': ('message.txt', message)}]
    assert calls[0].fields == {'chat_id': CHAT_ID, 'caption': message.decode('utf-8')[:Config.MAX_CAPTCHA_LENGTH]}


@pytest.mark.parametrize('caption, text', [(5, '5'), (b'caf\xc3\xa9', u'café')], ids=['int', 'bytes'])
def test_telegram_send_document_converts_a_caption_that_is_not_a_str(tmp_path, monkeypatch, caption, text):
    calls = fake_http(monkeypatch, FakeResponse(200))

    tg = Telegram(TOKEN, CHAT_ID, str(tmp_path), interval=0)

    assert tg.send_document(make_files(tmp_path, 1)[0], caption) is True

    assert [call.fields for call in calls] == [{'chat_id': CHAT_ID, 'caption': text, 'parse_mode': 'Markdown'}]
