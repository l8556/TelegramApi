# -*- coding: utf-8 -*-
"""
Unit tests of telegram/Proxy: the urls of Proxy, ProxyFile (finding proxy.json, what its values mean, files that
cannot be used) and ProxyChecker.check (the request it makes, the errors it takes, how long it remembers a result).

The real home is never touched: ProxyFile._default_proxy_file points into tmp_path in every test.
Nothing goes to the network: the post of ProxyChecker is replaced in every test, and requests refuses any request.
The few tests with the real_post fixture let requests work, with 127.0.0.1 as the only host. The clock of
ProxyChecker is a fake one: no test waits.
"""
import base64
import codecs
import gzip
import http.client
import importlib
import json
import os
import pathlib
import re
import socket
import threading
from types import SimpleNamespace

import pytest
import requests
import urllib3
from requests import exceptions as rexc
from requests.adapters import HTTPAdapter
from requests.utils import get_auth_from_url, select_proxy
from urllib3.util import connection as urllib3_connection
from urllib3.util import parse_url

from conftest import TOKEN, CHAT_ID, REAL_GET_PROXIES
from telegram import Proxy, ProxyFile, Telegram
from telegram.config import Config
from telegram.Proxy.ProxyChecker import ProxyChecker
from telegram.Send.tools import TelegramRequests
from telegram.utils import File

proxy_file_module = importlib.import_module('telegram.Proxy.ProxyFile')
proxy_checker_module = importlib.import_module('telegram.Proxy.ProxyChecker')
request_module = importlib.import_module('telegram.Send.tools.telegram_request')

CONFIG = {'login': 'user', 'password': 'secret', 'ip': '10.0.0.1', 'port': '3128'}
PROXY_URL = 'http://user:secret@10.0.0.1:3128'
PROXIES = {'http': PROXY_URL, 'https': PROXY_URL}
NO_AUTH_URL = 'http://10.0.0.1:3128'
KEYS = ['login', 'password', 'ip', 'port']
API_URL = 'https://api.telegram.org/bot{}/sendMessage'.format(TOKEN)
REAL_POST = proxy_checker_module.post
REAL_SESSION_REQUEST = requests.sessions.Session.request
# What a percent-encoded login or password may consist of: nothing that ends or splits the url
ENCODED = r'[A-Za-z0-9._~%-]*'
SPECIAL = ['/', '#', '?', '%', '[', ']', '@', ':', ' ', '\\', '+', '&', '=', '"', "'", '<', '>', '|', '^', '`', '\t']


def _refuse(*args, **kwargs):
    raise AssertionError('A test made a real HTTP request')


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(requests.sessions.Session, 'request', _refuse)
    monkeypatch.setattr(proxy_checker_module, 'post', _refuse)


@pytest.fixture(autouse=True)
def plain_console(monkeypatch):
    """
    Keeps rich from treating the captured output as a terminal: these variables would add ANSI codes to every line.
    """
    for name in ('FORCE_COLOR', 'TTY_COMPATIBLE', 'TTY_INTERACTIVE'):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def default_file(tmp_path, monkeypatch):
    """
    Points the default proxy file into tmp_path. The file does not exist until a test writes it.
    """
    path = tmp_path / 'home' / '.telegram' / 'proxy.json'
    monkeypatch.setattr(ProxyFile, '_default_proxy_file', str(path))
    return path


class FakeClock(object):
    """
    Stands in for time.monotonic of ProxyChecker.
    """

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(proxy_checker_module, 'time', SimpleNamespace(monotonic=fake.monotonic))
    return fake


class FakeResponse(object):
    """
    The answer of the fake post. It tells whether it was closed, and reading its body fails the test.
    """

    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True

    @property
    def content(self):
        raise AssertionError('The check read the body of the answer')

    text = content


class FakePost(object):
    """
    Stands in for the post of ProxyChecker: records every call and fails for the proxy urls in `failing`.
    Every call takes `duration` seconds of the fake clock.
    """

    def __init__(self, clock):
        self.clock = clock
        self.calls = []  # The proxies of every call
        self.requests = []  # (url, keyword arguments) of every call
        self.responses = []
        self.failing = set()
        self.duration = 0

    def __call__(self, url, **kwargs):
        self.calls.append(dict(kwargs['proxies']))
        self.requests.append((url, kwargs))
        self.clock.now += self.duration
        if kwargs['proxies'].get('https') in self.failing:
            # Like requests, the error names the proxy url with its password
            raise rexc.ConnectionError('Unable to connect to proxy {}'.format(kwargs['proxies'].get('https')))
        self.responses.append(FakeResponse())
        return self.responses[-1]


@pytest.fixture
def checker_post(monkeypatch, clock):
    fake = FakePost(clock)
    monkeypatch.setattr(proxy_checker_module, 'post', fake)
    return fake


class CheckStub(object):
    """
    Stands in for ProxyChecker.check: records the proxies it gets and returns `result`.
    """

    def __init__(self):
        self.calls = []
        self.result = True

    def __call__(self, proxies):
        self.calls.append(dict(proxies))
        return self.result


@pytest.fixture
def check(monkeypatch):
    stub = CheckStub()
    monkeypatch.setattr(ProxyChecker, 'check', staticmethod(stub))
    return stub


@pytest.fixture
def json_reads(monkeypatch):
    """
    Counts the reads of proxy files: returns the list of paths passed to File.read_json.
    """
    paths = []
    real_read_json = File.read_json

    def _read_json(path, *args, **kwargs):
        paths.append(path)
        return real_read_json(path, *args, **kwargs)

    monkeypatch.setattr(File, 'read_json', staticmethod(_read_json))
    return paths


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
def real_post(no_network, monkeypatch):
    """
    Gives ProxyChecker the real requests.post back. The conftest lets it connect to 127.0.0.1 only.

    :return: The list of (host, port) of every connection attempt.
    """
    monkeypatch.setattr(requests.sessions.Session, 'request', REAL_SESSION_REQUEST)
    monkeypatch.setattr(proxy_checker_module, 'post', REAL_POST)
    connections = []
    create_connection = urllib3_connection.create_connection

    def _create_connection(address, *args, **kwargs):
        connections.append(tuple(address))
        return create_connection(address, *args, **kwargs)

    monkeypatch.setattr(urllib3_connection, 'create_connection', _create_connection)
    return connections


class LocalServer(object):
    """
    A server on 127.0.0.1 that stands in for the proxy and the API host. It takes one connection and answers
    its requests with the given answers in turn (the last one for all later requests), recording their first lines.
    With `closing` it closes the connection after the first answer: a body that is shorter than its
    Content-Length then breaks off.
    """

    def __init__(self, *answers, closing=False):
        self.answers = answers
        self.closing = closing
        self.requests = []
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.bind(('127.0.0.1', 0))
        self.socket.listen(1)
        self.socket.settimeout(10)
        self.port = self.socket.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            connection, _ = self.socket.accept()
        except OSError:
            return

        with connection:
            connection.settimeout(10)
            data = b''
            while True:
                while b'\r\n\r\n' not in data:
                    try:
                        block = connection.recv(65536)
                    except OSError:
                        return
                    if not block:
                        return  # The client closed the connection
                    data += block
                head, _, data = data.partition(b'\r\n\r\n')
                self.requests.append(head.split(b'\r\n')[0].decode('latin1'))
                connection.sendall(self.answers[min(len(self.requests), len(self.answers)) - 1])
                if self.closing:
                    return

    def close(self):
        """
        Waits until the connection is closed by the client, then stops listening.
        """
        self.thread.join(10)
        self.socket.close()


@pytest.fixture
def local_server():
    servers = []

    def _start(*answers, **kwargs):
        servers.append(LocalServer(*answers, **kwargs))
        return servers[-1]

    yield _start
    for server in servers:
        server.socket.close()
        server.thread.join(10)


@pytest.fixture
def real_wiring(monkeypatch):
    """
    Puts the real TelegramRequests._get_proxies back: Telegram() looks for the proxy file and checks its proxy.
    """
    monkeypatch.setattr(TelegramRequests, '_get_proxies', REAL_GET_PROXIES)


def write_json(path, data, bom=False):
    path = pathlib.Path(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
    path.write_bytes((codecs.BOM_UTF8 if bom else b'') + raw)
    return str(path)


def write_text(path, text):
    path = pathlib.Path(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode('utf-8'))
    return str(path)


def config_with(**changes):
    config = dict(CONFIG)
    config.update(changes)
    return config


def config_without(*keys):
    return {key: value for key, value in CONFIG.items() if key not in keys}


def lines(capsys):
    """
    The exact lines printed to stdout: log() does not wrap, so every message is one line. Nothing goes to stderr.
    """
    captured = capsys.readouterr()
    assert captured.err == ''
    return captured.out.splitlines()


def unreachable(kind='ConnectionError'):
    return '|WARNING| Unable to access the proxy server ({}). Requests go without the proxy until it answers.'.format(
        kind
    )


def not_found(path, default_file=None):
    tail = 'The default file is used: {}'.format(default_file) if default_file else 'No proxy is used.'
    return '|WARNING| Proxy configuration file not found: {}. {}'.format(path, tail)


def not_used(path, reason):
    return '|WARNING| Proxy configuration file {} is not used: {}'.format(path, reason)


def not_utf8_path(directory):
    """
    A bytes path in the directory that is not UTF-8. No file has it.
    """
    return os.fsencode(str(directory / 'proxy')) + b'\xff\xfe.json'


class FsPath(object):
    """
    An os.PathLike whose path is the value it was made with, whatever it is.
    """

    def __init__(self, value):
        self.value = value

    def __fspath__(self):
        return self.value

    def __repr__(self):
        return 'FsPath({!r})'.format(self.value)


def basic(login, password):
    return 'Basic ' + base64.b64encode('{}:{}'.format(login, password).encode('latin1')).decode('ascii')


# Proxy

def test_proxy_keeps_its_parameters():
    proxy = Proxy(login='user', password='secret', ip='10.0.0.1', port='3128')

    assert (proxy.login, proxy.password, proxy.ip, proxy.port) == ('user', 'secret', '10.0.0.1', '3128')


def test_proxy_urls_are_one_url_for_http_and_https_and_make_no_check(check):
    assert Proxy('user', 'secret', '10.0.0.1', '3128').urls == {'http': PROXY_URL, 'https': PROXY_URL}
    assert check.calls == []


def test_proxy_urls_format_integer_port():
    assert Proxy('user', 'secret', '10.0.0.1', 8080).urls['https'] == 'http://user:secret@10.0.0.1:8080'


def test_proxy_urls_strip_ip_and_port():
    assert Proxy('user', 'secret', ' 10.0.0.1\n', ' 3128 ').urls['https'] == PROXY_URL


def test_proxy_urls_percent_encode_login_and_password():
    urls = Proxy('dom\\user', 'p@ss:w/rd#1?', 'proxy.local', '80').urls

    assert urls == {
        'http': 'http://dom%5Cuser:p%40ss%3Aw%2Frd%231%3F@proxy.local:80',
        'https': 'http://dom%5Cuser:p%40ss%3Aw%2Frd%231%3F@proxy.local:80',
    }


def assert_requests_takes_the_url_apart(url, login, password, host='10.0.0.1', port=3128):
    """
    Checks with the code of requests and urllib3 that the proxy url gives back the login, the password and
    the address it was built from. No request is made.
    """
    assert re.match(r'http://{0}:{0}@[^@/?#\\]+$'.format(ENCODED), url), url
    assert get_auth_from_url(url) == (login, password)
    parsed = parse_url(url)
    assert (parsed.scheme, parsed.host, parsed.port) == ('http', host, port)
    assert select_proxy(API_URL, {'http': url, 'https': url}) == url
    adapter = HTTPAdapter()
    assert adapter.proxy_headers(url) == {'Proxy-Authorization': basic(login, password)}
    manager = adapter.proxy_manager_for(url)
    assert (manager.proxy.scheme, manager.proxy.host, manager.proxy.port) == ('http', host, port)
    assert manager.proxy_headers == {'Proxy-Authorization': basic(login, password)}
    adapter.close()


@pytest.mark.parametrize('character', SPECIAL, ids=[repr(character) for character in SPECIAL])
@pytest.mark.parametrize('place', ['start', 'middle', 'end'])
def test_special_character_in_password_reaches_requests_unchanged(character, place):
    password = {'start': '{}pass9', 'middle': 'pa{}ss9', 'end': 'pass9{}'}[place].format(character)

    url = Proxy('user', password, '10.0.0.1', '3128').urls['https']

    assert_requests_takes_the_url_apart(url, 'user', password)


@pytest.mark.parametrize('character', SPECIAL, ids=[repr(character) for character in SPECIAL])
def test_special_character_in_login_reaches_requests_unchanged(character):
    login = 'us{}er'.format(character)

    url = Proxy(login, 'secret', '10.0.0.1', '3128').urls['https']

    assert_requests_takes_the_url_apart(url, login, 'secret')


@pytest.mark.parametrize('password', [
    'p%41ss', 'p%40ss', '%2F', '100%', '%%', 'a%zzb', ''.join(SPECIAL), u'pässwörd', u'\xa3\xff',
], ids=['%41', '%40', '%2F', 'trailing-percent', 'two-percents', 'not-hex', 'all-special', 'latin-1', 'latin-1-end'])
def test_password_is_not_decoded_or_cut(password):
    url = Proxy('user', password, '10.0.0.1', '3128').urls['https']

    assert_requests_takes_the_url_apart(url, 'user', password)


def test_non_latin_credentials_are_in_the_url_in_full():
    """
    requests cannot put them into the Basic header (it encodes it as Latin-1), but the url itself is right.
    """
    url = Proxy(u'пользователь', u'пароль 中文', '10.0.0.1', '3128').urls['https']

    assert re.match(r'http://{0}:{0}@10\.0\.0\.1:3128$'.format(ENCODED), url)
    assert get_auth_from_url(url) == (u'пользователь', u'пароль 中文')
    assert parse_url(url).host == '10.0.0.1'


def test_lone_surrogate_in_password_does_not_raise():
    url = Proxy('user', u'pa\ud800ss', '10.0.0.1', '3128').urls['https']

    assert re.match(r'http://user:{}@10\.0\.0\.1:3128$'.format(ENCODED), url)


@pytest.mark.parametrize('login', ['', None, '  ', '\t\n'], ids=['empty', 'None', 'spaces', 'whitespace'])
@pytest.mark.parametrize('password', ['', None, ' ', 'secret'], ids=['empty', 'None', 'space', 'password'])
def test_empty_login_gives_url_without_credentials(login, password):
    url = Proxy(login, password, '10.0.0.1', '3128').urls['https']

    assert url == NO_AUTH_URL
    assert HTTPAdapter().proxy_headers(url) == {}


@pytest.mark.parametrize('password', ['', None, '  '], ids=['empty', 'None', 'spaces'])
def test_login_with_empty_password_is_kept(password):
    url = Proxy('user', password, '10.0.0.1', '3128').urls['https']

    assert url == 'http://user:@10.0.0.1:3128'
    assert_requests_takes_the_url_apart(url, 'user', '')


def test_numbers_as_login_and_password_are_text():
    url = Proxy(0, 12345, '10.0.0.1', 3128).urls['https']

    assert url == 'http://0:12345@10.0.0.1:3128'


def test_login_and_password_keep_their_spaces():
    url = Proxy(' user', 'secret ', '10.0.0.1', '3128').urls['https']

    assert_requests_takes_the_url_apart(url, ' user', 'secret ')


@pytest.mark.parametrize('ip, host', [
    ('::1', '[::1]'),
    ('2001:db8::10', '[2001:db8::10]'),
    ('fe80::1%eth0', '[fe80::1%eth0]'),
    ('::ffff:10.0.0.1', '[::ffff:10.0.0.1]'),
    (' ::1 ', '[::1]'),
])
def test_ipv6_address_is_put_in_brackets(ip, host):
    url = Proxy('user', 'secret', ip, '3128').urls['https']

    assert url == 'http://user:secret@{}:3128'.format(host)
    assert_requests_takes_the_url_apart(url, 'user', 'secret', host=host)


def test_ipv6_address_without_credentials():
    url = Proxy(None, None, '::1', 3128).urls['https']

    assert url == 'http://[::1]:3128'
    assert (parse_url(url).host, parse_url(url).port) == ('[::1]', 3128)


@pytest.mark.parametrize('ip', ['[::1]', '10.0.0.1', 'proxy.local', 'localhost', '[2001:db8::10]', 'bad:host'])
def test_other_addresses_stay_as_they_are(ip):
    assert Proxy('user', 'secret', ip, '3128').urls['https'] == 'http://user:secret@{}:3128'.format(ip)


def test_proxy_configs_are_the_urls_when_the_check_passes(check, capsys):
    proxy = Proxy('user', 'p#ss', '10.0.0.1', '3128')

    configs = proxy.configs

    assert configs == proxy.urls
    assert configs == {'http': 'http://user:p%23ss@10.0.0.1:3128', 'https': 'http://user:p%23ss@10.0.0.1:3128'}
    assert check.calls == [configs]
    assert lines(capsys) == []


def test_proxy_configs_are_empty_when_the_check_fails(check, capsys):
    check.result = False

    configs = Proxy('user', 'secret', '10.0.0.1', '3128').configs

    assert configs == {}
    assert check.calls == [PROXIES]
    assert lines(capsys) == []  # The line is printed by the check that was made, not by Proxy


def test_proxy_configs_asks_the_checker_on_every_access(check):
    proxy = Proxy('user', 'secret', '10.0.0.1', '3128')

    proxy.configs
    proxy.configs

    assert check.calls == [PROXIES, PROXIES]


def test_proxy_configs_repeated_access_posts_once(checker_post):
    proxy = Proxy('user', 'secret', '10.0.0.1', '3128')

    assert proxy.configs == PROXIES
    assert Proxy('user', 'secret', '10.0.0.1', '3128').configs == PROXIES
    assert checker_post.calls == [PROXIES]


def test_proxy_configs_of_unreachable_proxy_print_one_line_without_the_password(checker_post, capsys):
    checker_post.failing.add(PROXY_URL)
    proxy = Proxy('user', 'secret', '10.0.0.1', '3128')

    assert (proxy.configs, proxy.configs) == ({}, {})
    assert checker_post.calls == [PROXIES]
    assert lines(capsys) == [unreachable()]


def test_proxy_with_bracket_in_password_reaches_its_address(real_post, closed_port, monkeypatch, capsys):
    """
    Unquoted, a '[' in the password made urllib refuse the proxy url before any connection.
    """
    monkeypatch.setattr(Config, 'API_HOST', 'https://127.0.0.1:{}'.format(closed_port))

    assert Proxy('user', 'pa[ss#1/', '127.0.0.1', closed_port).configs == {}
    assert real_post == [('127.0.0.1', closed_port)]
    assert lines(capsys) == [unreachable('ProxyError')]


def test_proxy_with_credentials_that_requests_cannot_send_gives_no_configs(
        real_post, closed_port, monkeypatch, capsys
):
    """
    A login or a password outside Latin-1 does not fit into the Basic header of requests: the check fails
    with a line, nothing is raised.
    """
    monkeypatch.setattr(Config, 'API_HOST', 'https://127.0.0.1:{}'.format(closed_port))

    assert Proxy(u'пользователь', u'пароль-secret', '127.0.0.1', closed_port).configs == {}
    out = capsys.readouterr().out
    assert out.count('|WARNING| Unable to access the proxy server (') == 1
    assert u'пароль' not in out and '%D0%BF' not in out


# ProxyFile: finding the file

def test_explicit_existing_path_is_used_before_default_file(tmp_path, default_file, capsys):
    write_json(default_file, CONFIG)
    path = write_json(tmp_path / 'my_proxy.json', CONFIG)

    assert ProxyFile(path)._proxy_file == path
    assert lines(capsys) == []


@pytest.mark.parametrize('convert', [pathlib.Path, pathlib.PurePath, os.fsencode], ids=['Path', 'PurePath', 'bytes'])
def test_path_object_is_taken_as_explicit_path(tmp_path, default_file, capsys, convert):
    write_json(default_file, config_with(ip='10.9.9.9'))
    path = write_json(tmp_path / 'my_proxy.json', CONFIG)

    proxy_file = ProxyFile(convert(path))

    assert proxy_file._proxy_file == path
    assert proxy_file.get_proxy().urls == PROXIES
    assert lines(capsys) == []


def test_missing_explicit_path_falls_back_to_default_file_with_a_warning(tmp_path, default_file, capsys):
    write_json(default_file, CONFIG)
    missing = str(tmp_path / 'missing.json')

    assert ProxyFile(missing)._proxy_file == str(default_file)
    assert lines(capsys) == [not_found(missing, str(default_file))]


def test_missing_path_object_is_named_in_the_warning(tmp_path, default_file, capsys):
    write_json(default_file, CONFIG)
    missing = tmp_path / 'ci' / 'proxy.json'

    assert ProxyFile(missing)._proxy_file == str(default_file)
    assert lines(capsys) == [not_found(str(missing), str(default_file))]


@pytest.mark.parametrize('convert', [bytes, FsPath], ids=['bytes', 'PathLike'])
def test_bytes_path_that_is_not_utf8_is_reported_as_not_found(tmp_path, default_file, capsys, convert):
    """
    On Windows such bytes are not a path: os.fsdecode raised UnicodeDecodeError out of ProxyFile().
    On other systems they are the path of a file that does not exist.
    """
    write_json(default_file, CONFIG)
    path = convert(not_utf8_path(tmp_path))

    for _ in range(2):
        assert ProxyFile(path)._proxy_file == str(default_file)

    out = lines(capsys)
    assert len(out) == 1
    assert out[0].startswith('|WARNING| Proxy configuration file not found: ')
    assert 'fe.json' in out[0]
    assert out[0].endswith('. The default file is used: {}'.format(default_file))


def test_bytes_path_that_is_not_utf8_without_default_file_gives_none_and_warning(tmp_path, capsys):
    proxy_file = ProxyFile(not_utf8_path(tmp_path))

    assert proxy_file._proxy_file is None
    assert proxy_file.get_configs() == {}
    out = lines(capsys)
    assert len(out) == 1
    assert out[0].startswith('|WARNING| Proxy configuration file not found: ')
    assert out[0].endswith('. No proxy is used.')


@pytest.mark.parametrize('value', [1, None, 1.5, ['proxy.json']], ids=['int', 'None', 'float', 'list'])
def test_path_object_that_gives_no_path_is_reported_as_not_found(default_file, capsys, value):
    """
    os.fsdecode raises TypeError for an os.PathLike whose __fspath__ returns neither a str nor bytes.
    The object is named in the warning by its repr().
    """
    write_json(default_file, CONFIG)
    path = FsPath(value)

    for _ in range(2):
        assert ProxyFile(path)._proxy_file == str(default_file)

    assert lines(capsys) == [not_found(repr(path), str(default_file))]


def test_missing_explicit_path_without_default_file_gives_none_and_warning(tmp_path, capsys):
    missing = str(tmp_path / 'missing.json')

    assert ProxyFile(missing)._proxy_file is None
    assert lines(capsys) == [not_found(missing)]


def test_missing_explicit_path_is_reported_once_per_path(tmp_path, capsys):
    first, second = str(tmp_path / 'first.json'), str(tmp_path / 'second.json')

    for path in (first, first, second, first, second):
        assert ProxyFile(path).get_configs() == {}

    assert lines(capsys) == [not_found(first), not_found(second)]


def test_missing_explicit_path_is_reported_once_even_if_the_default_file_appears(tmp_path, default_file, capsys):
    missing = str(tmp_path / 'missing.json')

    assert ProxyFile(missing)._proxy_file is None
    write_json(default_file, CONFIG)

    assert ProxyFile(missing)._proxy_file == str(default_file)
    assert lines(capsys) == [not_found(missing)]


@pytest.mark.parametrize('path', [None, ''], ids=['None', 'empty'])
def test_no_path_uses_default_file(default_file, capsys, path):
    write_json(default_file, CONFIG)

    assert ProxyFile(path)._proxy_file == str(default_file)
    assert lines(capsys) == []


@pytest.mark.parametrize('path', [None, '', b'', True, 1], ids=['None', 'empty', 'empty-bytes', 'True', 'int'])
def test_no_path_and_no_default_file_gives_none_without_a_line(path, capsys, checker_post, json_reads):
    """
    A machine without a proxy is the usual one: nothing is printed, read or requested.
    """
    proxy_file = ProxyFile(path)

    assert proxy_file._proxy_file is None
    assert proxy_file.get_proxy() is None
    assert proxy_file.get_configs() == {}
    assert (lines(capsys), json_reads, checker_post.calls) == ([], [], [])


def test_directory_path_falls_back_to_default_file_with_a_warning(tmp_path, default_file, capsys):
    write_json(default_file, CONFIG)

    assert ProxyFile(str(tmp_path))._proxy_file == str(default_file)
    assert lines(capsys) == [not_found(str(tmp_path), str(default_file))]


@pytest.mark.parametrize('path', [True, 1], ids=['True', 'int'])
def test_non_path_value_means_default_file(default_file, capsys, path):
    write_json(default_file, CONFIG)

    assert ProxyFile(path)._proxy_file == str(default_file)
    assert lines(capsys) == []


def test_file_is_looked_for_every_time(tmp_path, default_file, capsys):
    """
    Nothing is remembered about a path: a file that disappears or appears is seen by the next ProxyFile.
    """
    path = write_json(tmp_path / 'my_proxy.json', CONFIG)

    assert ProxyFile(path)._proxy_file == path
    assert ProxyFile()._proxy_file is None
    pathlib.Path(path).unlink()
    write_json(default_file, CONFIG)

    assert ProxyFile(path)._proxy_file == str(default_file)
    assert ProxyFile()._proxy_file == str(default_file)
    assert lines(capsys) == [not_found(path, str(default_file))]


# ProxyFile: without the default file (use_default=False)

@pytest.mark.parametrize('path', [None, '', b'', True], ids=['None', 'empty', 'empty-bytes', 'True'])
def test_default_file_that_is_left_out_is_not_used_without_a_path(default_file, checker_post, json_reads, capsys, path):
    write_json(default_file, CONFIG)

    proxy_file = ProxyFile(path, use_default=False)

    assert proxy_file._proxy_file is None
    assert proxy_file.get_proxy() is None
    assert proxy_file.get_configs() == {}
    assert (lines(capsys), json_reads, checker_post.calls) == ([], [], [])


def test_default_file_that_is_left_out_is_not_used_in_place_of_a_missing_path(
        tmp_path, default_file, checker_post, json_reads, capsys
):
    """
    The warning tells what happens: no proxy is used.
    """
    write_json(default_file, CONFIG)
    missing = tmp_path / 'ci' / 'proxy.json'

    for _ in range(2):
        assert ProxyFile(missing, use_default=False).get_configs() == {}

    assert (json_reads, checker_post.calls) == ([], [])
    assert lines(capsys) == [not_found(str(missing))]


def test_missing_path_is_reported_once_with_and_once_without_the_default_file(tmp_path, default_file, capsys):
    """
    The line tells what is used in place of the path, and that is not the same in the two cases.
    """
    write_json(default_file, CONFIG)
    missing = str(tmp_path / 'missing.json')

    for use_default in (True, False, True, False):
        ProxyFile(missing, use_default)

    assert lines(capsys) == [not_found(missing, str(default_file)), not_found(missing)]


def test_explicit_existing_path_is_used_when_the_default_file_is_left_out(tmp_path, default_file, checker_post, capsys):
    write_json(default_file, config_with(ip='10.9.9.9'))
    path = write_json(tmp_path / 'my_proxy.json', CONFIG)

    proxy_file = ProxyFile(path, False)

    assert proxy_file._proxy_file == path
    assert proxy_file.get_configs() == PROXIES
    assert lines(capsys) == []


# ProxyFile: get_proxy and get_configs

def test_get_proxy_returns_the_proxy_of_the_file_without_a_request(tmp_path, checker_post, capsys):
    path = write_json(tmp_path / 'proxy.json', CONFIG)

    proxy = ProxyFile(path).get_proxy()

    assert isinstance(proxy, Proxy)
    assert (proxy.login, proxy.password, proxy.ip, proxy.port) == ('user', 'secret', '10.0.0.1', '3128')
    assert proxy.urls == PROXIES
    assert checker_post.calls == []
    assert lines(capsys) == []


def test_get_configs_returns_proxies_of_valid_file(tmp_path, checker_post, capsys):
    path = write_json(tmp_path / 'proxy.json', CONFIG)

    assert ProxyFile(path).get_configs() == PROXIES
    assert checker_post.calls == [PROXIES]
    assert lines(capsys) == []


def test_get_configs_reads_default_file_without_path(default_file, checker_post):
    write_json(default_file, CONFIG)

    assert ProxyFile().get_configs() == PROXIES


def test_get_configs_of_missing_explicit_path_reads_default_file(tmp_path, default_file, checker_post):
    write_json(default_file, config_with(ip='10.9.9.9'))

    configs = ProxyFile(str(tmp_path / 'missing.json')).get_configs()

    assert configs['https'] == 'http://user:secret@10.9.9.9:3128'


def test_get_configs_reads_utf8_file_with_bom(tmp_path, checker_post):
    config = config_with(login=u'пользователь', password=u'пароль')
    path = write_json(tmp_path / 'proxy.json', config, bom=True)

    configs = ProxyFile(path).get_configs()

    assert configs['https'] == (
        'http://%D0%BF%D0%BE%D0%BB%D1%8C%D0%B7%D0%BE%D0%B2%D0%B0%D1%82%D0%B5%D0%BB%D1%8C'
        ':%D0%BF%D0%B0%D1%80%D0%BE%D0%BB%D1%8C@10.0.0.1:3128'
    )
    assert get_auth_from_url(configs['https']) == (u'пользователь', u'пароль')


def test_get_configs_percent_encodes_the_password_of_the_file(tmp_path, checker_post):
    path = write_json(tmp_path / 'proxy.json', config_with(password='12#34/5?6[7'))

    url = ProxyFile(path).get_configs()['https']

    assert url == 'http://user:12%2334%2F5%3F6%5B7@10.0.0.1:3128'
    assert_requests_takes_the_url_apart(url, 'user', '12#34/5?6[7')


def test_get_configs_accepts_integer_port_and_ignores_extra_keys(tmp_path, checker_post):
    path = write_json(tmp_path / 'proxy.json', config_with(port=3128, comment='office proxy'))

    assert ProxyFile(path).get_configs() == PROXIES


def test_get_configs_strips_ip_and_port_of_the_file(tmp_path, checker_post):
    path = write_json(tmp_path / 'proxy.json', config_with(ip=' 10.0.0.1 ', port='3128\n'))

    assert ProxyFile(path).get_configs() == PROXIES


# ProxyFile: what the values of the file mean

EMPTY = ['', None, '   ', '\t\n']
EMPTY_IDS = ['empty', 'null', 'spaces', 'whitespace']


@pytest.mark.parametrize('config', [
    {'login': '', 'password': '', 'ip': '', 'port': ''},
    {'login': None, 'password': None, 'ip': None, 'port': None},
    {'login': ' ', 'password': '\t', 'ip': '\n', 'port': '  '},
    {'login': '', 'password': None},
    {},
    {'comment': 'no proxy on this machine'},
], ids=['empty-strings', 'nulls', 'whitespace', 'two-keys', 'empty-object', 'other-keys'])
def test_file_with_all_values_empty_means_no_proxy_without_a_line(default_file, checker_post, capsys, config):
    """
    Reported by the maintainer: a proxy.json with empty values ended every run with a red
    '|ERROR| Empty parameter login in proxy.json file' line.
    """
    write_json(default_file, config)

    assert ProxyFile().get_proxy() is None
    assert ProxyFile().get_configs() == {}
    assert checker_post.calls == []
    assert lines(capsys) == []


@pytest.mark.parametrize('login', EMPTY, ids=EMPTY_IDS)
@pytest.mark.parametrize('password', EMPTY, ids=EMPTY_IDS)
def test_file_with_address_only_is_a_proxy_without_credentials(tmp_path, checker_post, capsys, login, password):
    path = write_json(tmp_path / 'proxy.json', config_with(login=login, password=password))

    assert ProxyFile(path).get_configs() == {'http': NO_AUTH_URL, 'https': NO_AUTH_URL}
    assert checker_post.calls == [{'http': NO_AUTH_URL, 'https': NO_AUTH_URL}]
    assert lines(capsys) == []


def test_file_without_login_and_password_keys_is_a_proxy_without_credentials(tmp_path, checker_post, capsys):
    path = write_json(tmp_path / 'proxy.json', {'ip': '10.0.0.1', 'port': 3128})

    assert ProxyFile(path).get_configs() == {'http': NO_AUTH_URL, 'https': NO_AUTH_URL}
    assert lines(capsys) == []


@pytest.mark.parametrize('password', EMPTY, ids=EMPTY_IDS)
def test_file_with_login_and_empty_password_is_a_login_with_empty_password(tmp_path, checker_post, capsys, password):
    path = write_json(tmp_path / 'proxy.json', config_with(password=password))
    url = 'http://user:@10.0.0.1:3128'

    assert ProxyFile(path).get_configs() == {'http': url, 'https': url}
    assert lines(capsys) == []


def test_file_without_password_key_is_a_login_with_empty_password(tmp_path, checker_post, capsys):
    path = write_json(tmp_path / 'proxy.json', config_without('password'))

    assert ProxyFile(path).get_configs()['https'] == 'http://user:@10.0.0.1:3128'
    assert lines(capsys) == []


UNUSABLE = [
    pytest.param(config_without('ip'), 'ip', id='no-ip'),
    pytest.param(config_without('port'), 'port', id='no-port'),
    pytest.param(config_without('ip', 'port'), 'ip, port', id='credentials-only'),
    pytest.param(config_with(ip=''), 'ip', id='empty-ip'),
    pytest.param(config_with(ip=None), 'ip', id='null-ip'),
    pytest.param(config_with(port='  '), 'port', id='blank-port'),
    pytest.param(config_with(port=None), 'port', id='null-port'),
    pytest.param({'ip': '10.0.0.1'}, 'port', id='ip-only'),
    pytest.param({'port': 3128}, 'ip', id='port-only'),
    pytest.param({'login': 'user'}, 'ip, port', id='login-only'),
    pytest.param(config_without('login'), 'login', id='password-without-login'),
    pytest.param(config_with(login=' '), 'login', id='password-with-blank-login'),
    pytest.param({'password': 'secret'}, 'login, ip, port', id='password-only'),
    pytest.param({'password': 'secret', 'port': '3128'}, 'login, ip', id='password-and-port'),
]


@pytest.mark.parametrize('config, names', UNUSABLE)
def test_file_that_cannot_give_a_proxy_is_not_used_and_names_the_empty_parameters(
        tmp_path, checker_post, capsys, config, names
):
    path = write_json(tmp_path / 'proxy.json', config)

    assert ProxyFile(path).get_proxy() is None
    assert ProxyFile(path).get_configs() == {}
    assert checker_post.calls == []
    assert lines(capsys) == [not_used(path, 'empty parameters: {}'.format(names))]


def test_no_error_line_is_printed_for_a_proxy_file(tmp_path, default_file, checker_post, capsys):
    checker_post.failing.add(PROXY_URL)
    files = [
        write_json(default_file, {'login': '', 'password': '', 'ip': '', 'port': ''}),
        write_json(tmp_path / 'no_ip.json', config_without('ip')),
        write_text(tmp_path / 'broken.json', '{'),
        write_json(tmp_path / 'unreachable.json', CONFIG),
        str(tmp_path / 'missing.json'),
    ]

    for path in files:
        assert ProxyFile(path).get_configs() == {}

    out = capsys.readouterr().out
    assert out.count('|WARNING|') == 4
    assert '|ERROR|' not in out and 'Empty parameter' not in out


def test_unusable_file_is_reported_once_per_file_and_set_of_parameters(tmp_path, capsys):
    first = write_json(tmp_path / 'first.json', config_without('ip'))
    second = write_json(tmp_path / 'second.json', config_without('ip'))

    for path in (first, first, second, first):
        assert ProxyFile(path).get_configs() == {}

    write_json(first, config_without('ip', 'port'))
    assert ProxyFile(first).get_configs() == {}
    assert ProxyFile(first).get_configs() == {}
    write_json(first, config_without('ip'))
    assert ProxyFile(first).get_configs() == {}

    assert lines(capsys) == [
        not_used(first, 'empty parameters: ip'),
        not_used(second, 'empty parameters: ip'),
        not_used(first, 'empty parameters: ip, port'),
    ]


def test_get_missing_tells_usable_from_unconfigured():
    assert ProxyFile._get_missing(dict(CONFIG)) == []
    assert ProxyFile._get_missing({'ip': '10.0.0.1', 'port': 3128}) == []
    assert ProxyFile._get_missing({}) is None
    assert ProxyFile._get_missing({'password': 'secret'}) == ['login', 'ip', 'port']


# ProxyFile: nothing is cached

def test_get_configs_without_file_is_empty_and_reads_nothing(json_reads, checker_post):
    assert ProxyFile().get_configs() == {}
    assert json_reads == []
    assert checker_post.calls == []


def test_file_is_read_again_on_every_call(tmp_path, checker_post, json_reads):
    """
    A corrected proxy.json is used at once, by the same object and by a new one.
    """
    path = write_json(tmp_path / 'proxy.json', CONFIG)
    proxy_file = ProxyFile(path)
    other = {'http': 'http://user:secret@10.9.9.9:3128', 'https': 'http://user:secret@10.9.9.9:3128'}

    assert proxy_file.get_configs() == PROXIES
    write_json(path, config_with(ip='10.9.9.9'))

    assert proxy_file.get_configs() == other
    assert ProxyFile(path).get_configs() == other
    assert json_reads == [path, path, path]
    assert checker_post.calls == [PROXIES, other]


def test_file_that_was_not_usable_is_used_once_it_is_corrected(tmp_path, checker_post, capsys):
    path = write_json(tmp_path / 'proxy.json', config_with(ip=''))

    assert ProxyFile(path).get_configs() == {}
    write_json(path, CONFIG)

    assert ProxyFile(path).get_configs() == PROXIES
    assert lines(capsys) == [not_used(path, 'empty parameters: ip')]


def test_reachable_proxy_of_a_file_is_checked_once(tmp_path, checker_post, json_reads, capsys):
    path = write_json(tmp_path / 'proxy.json', CONFIG)

    assert [ProxyFile(path).get_configs() for _ in range(3)] == [PROXIES] * 3
    assert json_reads == [path] * 3
    assert checker_post.calls == [PROXIES]
    assert lines(capsys) == []


def test_get_configs_is_empty_when_proxy_is_unreachable(tmp_path, checker_post, capsys):
    checker_post.failing.add(PROXY_URL)
    path = write_json(tmp_path / 'proxy.json', CONFIG)

    assert ProxyFile(path).get_configs() == {}
    assert lines(capsys) == [unreachable()]


def test_unreachable_proxy_of_a_file_is_used_once_it_answers(tmp_path, checker_post, clock, capsys):
    """
    One failed check does not switch the proxy off until the process ends.
    """
    checker_post.failing.add(PROXY_URL)
    path = write_json(tmp_path / 'proxy.json', CONFIG)

    assert ProxyFile(path).get_configs() == {}
    checker_post.failing.clear()
    clock.now += Config.PROXY_RECHECK_TIME - 1

    assert ProxyFile(path).get_configs() == {}  # Too early for another check: no request and no line
    assert checker_post.calls == [PROXIES]
    clock.now += 1

    assert ProxyFile(path).get_configs() == PROXIES
    assert checker_post.calls == [PROXIES, PROXIES]
    assert lines(capsys) == [unreachable()]


def test_each_file_has_its_own_proxy(tmp_path, checker_post, json_reads):
    first = write_json(tmp_path / 'first.json', CONFIG)
    second = write_json(tmp_path / 'second.json', config_with(ip='10.9.9.9'))

    assert ProxyFile(first).get_configs() == PROXIES
    assert ProxyFile(second).get_configs()['https'] == 'http://user:secret@10.9.9.9:3128'
    assert json_reads == [first, second]


# ProxyFile: a file that cannot be read or parsed

@pytest.mark.parametrize('text', ['[]', 'null', '"10.0.0.1:3128"', '3128', 'true', '[{"ip": "10.0.0.1"}]'],
                         ids=['array', 'null', 'string', 'number', 'true', 'array-of-objects'])
def test_get_configs_with_non_object_json_is_empty_and_reports_error(tmp_path, checker_post, capsys, text):
    path = write_text(tmp_path / 'proxy.json', text)

    assert ProxyFile(path).get_proxy() is None
    assert ProxyFile(path).get_configs() == {}
    assert checker_post.calls == []
    assert lines(capsys) == [not_used(path, 'its content is not a JSON object')]


@pytest.mark.parametrize('text, reason', [
    ('', 'JSONDecodeError at line 1 column 1'),
    ('{"login": "user",', 'JSONDecodeError at line 1 column 18'),
    ('{\n  "login": "user"\n  "password": "secret"\n}', 'JSONDecodeError at line 3 column 3'),
    ("{'ip': '10.0.0.1'}", 'JSONDecodeError at line 1 column 2'),
    (json.dumps(CONFIG).encode('utf-16'), 'UnicodeDecodeError'),
    (b'{"login": "\xff\xfe"}', 'UnicodeDecodeError'),
], ids=['empty-file', 'cut', 'no-comma', 'single-quotes', 'utf-16', 'not-utf-8'])
def test_get_configs_with_broken_json_is_empty_and_reports_error(tmp_path, checker_post, capsys, text, reason):
    path = write_text(tmp_path / 'proxy.json', text)

    assert ProxyFile(path).get_proxy() is None
    assert ProxyFile(path).get_configs() == {}
    assert checker_post.calls == []
    assert lines(capsys) == [not_used(path, reason)]


def test_get_configs_with_too_deep_json_is_empty_and_reports_error(tmp_path, capsys):
    path = write_text(tmp_path / 'proxy.json', '[' * 200000)

    assert ProxyFile(path).get_configs() == {}
    assert lines(capsys) == [not_used(path, 'RecursionError')]


@pytest.mark.parametrize('error', [
    PermissionError(13, 'Permission denied'), FileNotFoundError(2, 'No such file'), OSError(5, 'Input/output error'),
], ids=lambda error: type(error).__name__)
def test_get_configs_of_file_that_cannot_be_read_is_empty_and_reports_error(tmp_path, monkeypatch, capsys, error):
    path = write_json(tmp_path / 'proxy.json', CONFIG)

    def _read_json(*args, **kwargs):
        raise error

    monkeypatch.setattr(File, 'read_json', staticmethod(_read_json))

    assert ProxyFile(path).get_configs() == {}
    assert lines(capsys) == [not_used(path, type(error).__name__)]


def test_error_line_of_a_broken_file_does_not_show_its_content(tmp_path, capsys):
    path = write_text(tmp_path / 'proxy.json', '{"login": "user", "password": "Pr0xy-S3cret" "ip": "10.0.0.1"}')

    assert ProxyFile(path).get_configs() == {}
    out = capsys.readouterr().out
    assert 'JSONDecodeError' in out
    assert 'Pr0xy-S3cret' not in out and 'user' not in out.replace(str(tmp_path), '')


def test_broken_file_is_reported_once_per_file_and_error(tmp_path, capsys):
    path = write_text(tmp_path / 'proxy.json', '{')

    for _ in range(3):
        assert ProxyFile(path).get_configs() == {}

    write_text(path, '[]')
    assert ProxyFile(path).get_configs() == {}
    assert ProxyFile(path).get_configs() == {}

    assert lines(capsys) == [
        not_used(path, 'JSONDecodeError at line 1 column 2'),
        not_used(path, 'its content is not a JSON object'),
    ]


def test_other_errors_of_reading_are_not_swallowed(tmp_path, monkeypatch):
    path = write_json(tmp_path / 'proxy.json', CONFIG)

    def _read_json(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(File, 'read_json', staticmethod(_read_json))

    with pytest.raises(KeyboardInterrupt):
        ProxyFile(path).get_configs()


# Telegram(): the proxy file at construction

@pytest.mark.parametrize('text', [
    '', '{', '[]', 'null', '{"ip": "10.0.0.1"}', '{"password": "secret"}', b'\xff\xfe{\x00}\x00',
], ids=['empty-file', 'broken', 'array', 'null', 'no-port', 'password-only', 'utf-16'])
def test_telegram_with_unusable_default_proxy_file_does_not_raise(
        real_wiring, default_file, checker_post, capsys, text
):
    write_text(default_file, text)

    tg = Telegram(TOKEN, CHAT_ID)

    assert tg.requests.proxies == {}
    assert checker_post.calls == []
    out = lines(capsys)
    assert len(out) == 1 and out[0].startswith(not_used(str(default_file), ''))


def test_telegram_with_empty_values_in_default_proxy_file_prints_nothing(
        real_wiring, default_file, checker_post, capsys
):
    """
    The machine of the maintainer: ~/.telegram/proxy.json exists and all its values are empty strings.
    """
    write_json(default_file, {'login': '', 'password': '', 'ip': '', 'port': ''})

    tg = Telegram(TOKEN, CHAT_ID)

    assert tg.requests.proxies == {}
    assert checker_post.calls == []
    assert lines(capsys) == []


def test_telegram_without_any_proxy_prints_nothing(real_wiring, checker_post, capsys):
    tg = Telegram(TOKEN, CHAT_ID)

    assert tg.requests.proxies == {}
    assert checker_post.calls == []
    assert lines(capsys) == []


def test_telegram_takes_a_path_object_as_proxy_file(real_wiring, tmp_path, default_file, checker_post, capsys):
    write_json(default_file, config_with(ip='10.9.9.9'))
    path = pathlib.Path(write_json(tmp_path / 'ci' / 'proxy.json', CONFIG))

    tg = Telegram(TOKEN, CHAT_ID, proxy_file=path)

    assert tg.requests.proxies == PROXIES
    assert lines(capsys) == []


def test_telegram_names_a_missing_proxy_file(real_wiring, tmp_path, default_file, checker_post, capsys):
    write_json(default_file, CONFIG)
    missing = tmp_path / 'ci' / 'proxy.json'

    tg = Telegram(TOKEN, CHAT_ID, proxy_file=missing)

    assert tg.requests.proxies == PROXIES
    assert lines(capsys) == [not_found(str(missing), str(default_file))]


@pytest.mark.parametrize('make', [
    not_utf8_path, lambda directory: FsPath(not_utf8_path(directory)), lambda directory: FsPath(1),
], ids=['bytes', 'PathLike-with-bytes', 'PathLike-with-int'])
def test_telegram_with_a_proxy_file_that_is_not_a_path_does_not_raise(
        real_wiring, tmp_path, default_file, checker_post, capsys, make
):
    """
    Bytes that are not UTF-8 cannot be made a path on Windows, and an os.PathLike can give something
    that is not a path anywhere. Both are reported like a file that does not exist.
    """
    write_json(default_file, CONFIG)

    tg = Telegram(TOKEN, CHAT_ID, proxy_file=make(tmp_path))

    assert tg.requests.proxies == PROXIES
    out = lines(capsys)
    assert len(out) == 1
    assert out[0].startswith('|WARNING| Proxy configuration file not found: ')
    assert out[0].endswith('. The default file is used: {}'.format(default_file))


def test_telegram_with_proxy_without_credentials(real_wiring, checker_post, capsys):
    tg = Telegram(TOKEN, CHAT_ID, proxy=Proxy(None, None, '10.0.0.1', 3128))

    assert tg.requests.proxies == {'http': NO_AUTH_URL, 'https': NO_AUTH_URL}
    assert lines(capsys) == []


# ProxyChecker: the request

def test_check_posts_to_the_api_host_without_redirects_and_closes_the_answer(checker_post):
    assert ProxyChecker.check(PROXIES) is True
    assert checker_post.requests == [(
        Config.API_HOST + '/',
        {
            'proxies': PROXIES, 'timeout': Config.PROXY_CHECK_TIMEOUT, 'allow_redirects': False, 'stream': True,
            'hooks': {'response': ProxyChecker._drop_location}
        }
    )]
    assert [response.closed for response in checker_post.responses] == [True]


def test_check_reads_host_and_timeout_from_config_at_call_time(checker_post, monkeypatch):
    monkeypatch.setattr(Config, 'API_HOST', 'http://127.0.0.1:8081/')
    monkeypatch.setattr(Config, 'PROXY_CHECK_TIMEOUT', (3, 4))

    assert ProxyChecker.check(PROXIES) is True
    url, kwargs = checker_post.requests[0]
    assert (url, kwargs['timeout']) == ('http://127.0.0.1:8081/', (3, 4))


@pytest.mark.parametrize('error', [OSError(9, 'Bad file descriptor'), RuntimeError('pool is closed')],
                         ids=lambda error: type(error).__name__)
def test_check_passes_when_the_answer_cannot_be_closed(monkeypatch, capsys, error):
    class Response(object):
        def close(self):
            raise error

    monkeypatch.setattr(proxy_checker_module, 'post', lambda *args, **kwargs: Response())

    assert ProxyChecker.check(PROXIES) is True
    assert lines(capsys) == []


def test_check_through_requests_does_not_follow_a_redirect(real_post, local_server, monkeypatch, capsys):
    """
    A local server stands in for the proxy and the API host. The root of the API host redirects:
    the check must not ask for the page it points to.
    """
    server = local_server(
        b'HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\nContent-Length: 5\r\n\r\nmoved',
        b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok',
    )
    monkeypatch.setattr(Config, 'API_HOST', 'http://127.0.0.1:{}'.format(server.port))
    monkeypatch.setattr(Config, 'PROXY_CHECK_TIMEOUT', (10, 2))
    proxy_url = 'http://127.0.0.1:{}'.format(server.port)

    assert ProxyChecker.check({'http': proxy_url, 'https': proxy_url}) is True
    server.close()

    assert server.requests == ['POST http://127.0.0.1:{}/ HTTP/1.1'.format(server.port)]
    assert real_post == [('127.0.0.1', server.port)]
    assert lines(capsys) == []


def test_check_through_requests_does_not_wait_for_the_body_of_the_answer(
        real_post, local_server, monkeypatch, capsys
):
    """
    The server promises a body and never sends it: the answer itself is enough, and its connection is closed.
    """
    server = local_server(b'HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n')
    monkeypatch.setattr(Config, 'API_HOST', 'http://127.0.0.1:{}'.format(server.port))
    monkeypatch.setattr(Config, 'PROXY_CHECK_TIMEOUT', (10, 2))
    proxy_url = 'http://127.0.0.1:{}'.format(server.port)

    assert ProxyChecker.check({'http': proxy_url, 'https': proxy_url}) is True
    server.close()

    assert len(server.requests) == 1
    assert not server.thread.is_alive()
    assert lines(capsys) == []


@pytest.fixture
def body_reads(monkeypatch):
    """
    Records the answers whose body is read through requests.

    :return: The list of their statuses.
    """
    statuses = []
    iter_content = requests.Response.iter_content

    def _iter_content(self, *args, **kwargs):
        statuses.append(self.status_code)
        return iter_content(self, *args, **kwargs)

    monkeypatch.setattr(requests.Response, 'iter_content', _iter_content)
    return statuses


@pytest.mark.parametrize('answer', [
    b'HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\nContent-Length: 5\r\n\r\nmoved',
    b'HTTP/1.1 302 Found\r\nContent-Length: 5\r\n\r\nmoved',
    b'HTTP/1.1 200 OK\r\nLocation: /elsewhere\r\nContent-Length: 5\r\n\r\nmoved',
], ids=['redirect', '302-without-Location', '200-with-Location'])
def test_check_through_requests_reads_no_body(real_post, local_server, monkeypatch, body_reads, capsys, answer):
    """
    What the docstring of check() tells. The check reads no body, and neither does requests. Left alone,
    requests reads the body of an answer that it could follow, a redirect status with a Location header,
    before it returns the answer: also when it is told not to follow redirects and to leave the body
    (allow_redirects=False, stream=True). So the check takes the header from the answer first.
    """
    server = local_server(answer)
    monkeypatch.setattr(Config, 'API_HOST', 'http://127.0.0.1:{}'.format(server.port))
    proxy_url = 'http://127.0.0.1:{}'.format(server.port)

    assert ProxyChecker.check({'http': proxy_url, 'https': proxy_url}) is True
    server.close()

    assert body_reads == []
    assert len(server.requests) == 1
    assert lines(capsys) == []


def test_check_through_requests_does_not_wait_for_the_body_of_a_redirect(
        real_post, local_server, monkeypatch, capsys
):
    """
    The server promises the page of a redirect and never sends it. requests would wait for it until the read
    timeout, and the check would fail: the answer itself is enough, and its connection is closed.
    """
    server = local_server(b'HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\nContent-Length: 1000000\r\n\r\n')
    monkeypatch.setattr(Config, 'API_HOST', 'http://127.0.0.1:{}'.format(server.port))
    monkeypatch.setattr(Config, 'PROXY_CHECK_TIMEOUT', (10, 2))
    proxy_url = 'http://127.0.0.1:{}'.format(server.port)

    assert ProxyChecker.check({'http': proxy_url, 'https': proxy_url}) is True
    server.close()

    assert len(server.requests) == 1
    assert not server.thread.is_alive()
    assert lines(capsys) == []


def cut_gzip_redirect():
    """
    A 302 with a Location header and a compressed page that breaks off, when the server closes the connection
    after it. requests read such a body itself and raised a RuntimeError: urllib3 refuses the read that
    requests makes without decoding after the one with decoding has failed.
    """
    page = gzip.compress(b'<html>' + b'<p>Sign in to the network</p>' * 500 + b'</html>')
    head = (
        b'HTTP/1.1 302 Found\r\nLocation: /login\r\nContent-Type: text/html\r\nContent-Encoding: gzip\r\n'
        b'Content-Length: %d\r\n\r\n' % len(page)
    )
    return head + page[:len(page) * 2 // 3]


def test_check_through_requests_passes_on_a_redirect_whose_compressed_body_breaks_off(
        real_post, local_server, monkeypatch, capsys
):
    """
    The answer of a captive portal or a broken proxy. It is an answer, so the proxy is reachable,
    and nothing leaves the check.
    """
    server = local_server(cut_gzip_redirect(), closing=True)
    monkeypatch.setattr(Config, 'API_HOST', 'http://127.0.0.1:{}'.format(server.port))
    proxy_url = 'http://127.0.0.1:{}'.format(server.port)

    assert ProxyChecker.check({'http': proxy_url, 'https': proxy_url}) is True
    server.close()

    assert len(server.requests) == 1
    assert lines(capsys) == []


def test_telegram_with_a_proxy_that_answers_with_a_cut_compressed_redirect_does_not_raise(
        real_wiring, real_post, local_server, monkeypatch, capsys
):
    """
    The RuntimeError of requests left the check and so Telegram().
    """
    server = local_server(cut_gzip_redirect(), closing=True)
    monkeypatch.setattr(Config, 'API_HOST', 'http://127.0.0.1:{}'.format(server.port))
    proxy_url = 'http://127.0.0.1:{}'.format(server.port)

    tg = Telegram(TOKEN, CHAT_ID, proxy=Proxy('', '', '127.0.0.1', str(server.port)))
    server.close()

    assert tg.requests.proxies == {'http': proxy_url, 'https': proxy_url}
    assert len(server.requests) == 1
    assert lines(capsys) == []


@pytest.mark.parametrize('name', ['Location', 'location'])
def test_response_hook_of_the_check_takes_the_location_header_from_the_answer(name):
    answer = requests.Response()
    answer.status_code = 302
    answer.headers[name] = '/elsewhere'
    answer.headers['Server'] = 'nginx'
    assert answer.is_redirect

    assert ProxyChecker._drop_location(answer, timeout=(10, 10), stream=True) is None

    assert dict(answer.headers) == {'Server': 'nginx'}
    assert not answer.is_redirect


@pytest.mark.parametrize('answer', [None, object(), SimpleNamespace(headers=None)], ids=['None', 'object', 'no-headers'])
def test_response_hook_of_the_check_never_raises(answer):
    assert ProxyChecker._drop_location(answer) is None


def test_docstring_of_check_tells_that_no_body_is_read():
    """
    It said that requests itself reads the body of a redirect. requests does not see a redirect any more.
    """
    text = ' '.join(ProxyChecker.check.__doc__.split())

    assert 'no body is read' in text
    assert 'One body is read all the same' not in text
    assert 'requests itself reads the body of a redirect' not in text
    assert 'only requests has' not in ' '.join(ProxyChecker._close.__doc__.split())


# ProxyChecker: the errors

CHECK_FAILURES = [
    rexc.RequestException('generic'),
    rexc.ConnectionError('refused'),
    rexc.ConnectTimeout('connect timeout'),
    rexc.ReadTimeout('read timeout'),
    rexc.ProxyError('proxy'),
    rexc.SSLError('ssl'),
    rexc.ChunkedEncodingError('chunked'),
    rexc.InvalidURL('bad url'),
    rexc.InvalidProxyURL('bad proxy url'),
    urllib3.exceptions.HTTPError('urllib3'),
    urllib3.exceptions.LocationParseError('http://user:secret@:'),
    urllib3.exceptions.ProtocolError('Connection aborted.'),
    http.client.HTTPException('http.client'),
    http.client.RemoteDisconnected('Remote end closed connection without response'),
    OSError('Could not find a suitable TLS CA certificate bundle, invalid path: ca.pem'),
    ConnectionResetError(10054, 'reset'),
    TimeoutError('timed out'),
    ValueError('Invalid IPv6 URL'),
    UnicodeEncodeError('latin-1', u'пароль', 0, 6, 'ordinal not in range(256)'),
    OverflowError('timeout doesn\'t fit into C timeval'),
]


@pytest.mark.parametrize('error', CHECK_FAILURES, ids=lambda error: type(error).__name__)
def test_check_returns_false_and_names_the_kind_of_error(monkeypatch, capsys, error):
    calls = []

    def _post(*args, **kwargs):
        calls.append(kwargs)
        raise error

    monkeypatch.setattr(proxy_checker_module, 'post', _post)

    assert ProxyChecker.check(PROXIES) is False
    assert len(calls) == 1
    assert lines(capsys) == [unreachable(type(error).__name__)]


def test_check_catches_the_same_errors_as_the_transport():
    assert proxy_checker_module.CHECK_ERRORS == request_module.NETWORK_ERRORS


def test_runtime_error_of_the_request_is_a_failed_check_that_is_remembered(monkeypatch, capsys):
    """
    Not an error of the network: requests raised it for a redirect whose compressed body broke off, and may
    raise it elsewhere. It left the check and so Telegram(), and inside post() the check was repeated with
    every send. It is a failed check like any other one: one line, and no request before PROXY_RECHECK_TIME.
    """
    calls = []

    def _post(*args, **kwargs):
        calls.append(kwargs)
        raise RuntimeError('Calling read(decode_content=False) is not supported: http://user:secret@10.0.0.1')

    monkeypatch.setattr(proxy_checker_module, 'post', _post)

    assert ProxyChecker.check(PROXIES) is False
    assert ProxyChecker.check(dict(PROXIES)) is False

    assert len(calls) == 1
    assert ProxyChecker._checked_proxies == {} and len(ProxyChecker._failed_checks) == 1
    assert lines(capsys) == [unreachable('RuntimeError')]


@pytest.mark.parametrize('error', [KeyboardInterrupt(), SystemExit(1), TypeError('a bug')],
                         ids=lambda error: type(error).__name__)
def test_check_does_not_swallow_other_errors(monkeypatch, capsys, error):
    def _post(*args, **kwargs):
        raise error

    monkeypatch.setattr(proxy_checker_module, 'post', _post)

    with pytest.raises(type(error)):
        ProxyChecker.check(PROXIES)

    assert ProxyChecker._failed_checks == {} and ProxyChecker._checked_proxies == {}
    assert lines(capsys) == []


def test_error_line_has_no_error_text_and_no_password(checker_post, capsys):
    url = 'http://user:Pr0xy-S3cret@10.0.0.1:3128'
    checker_post.failing.add(url)

    assert ProxyChecker.check({'http': url, 'https': url}) is False
    out = capsys.readouterr().out
    assert out == unreachable() + '\n'
    assert 'Pr0xy-S3cret' not in out and '10.0.0.1' not in out


def test_check_with_missing_ca_bundle_returns_false_without_connecting(
        real_post, closed_port, monkeypatch, tmp_path, capsys
):
    """
    requests raises a plain OSError for a CA bundle that does not exist, before any connection:
    it must not leave Telegram().
    """
    monkeypatch.setattr(Config, 'API_HOST', 'https://127.0.0.1:{}'.format(closed_port))
    monkeypatch.setenv('REQUESTS_CA_BUNDLE', str(tmp_path / 'missing' / 'ca.pem'))
    monkeypatch.setattr(TelegramRequests, '_get_proxies', REAL_GET_PROXIES)

    tg = Telegram(TOKEN, CHAT_ID, proxy=Proxy('user', 'secret', '127.0.0.1', closed_port))

    assert tg.requests.proxies == {}
    assert real_post == []
    assert lines(capsys) == [unreachable('OSError')]


# ProxyChecker: a proxy url with a login and no host. requests raises a TypeError for it, not an error of a check

NO_HOST_URLS = [
    'http://user:secret@', 'http://user:secret@:', 'http://user:secret@:3128', 'http://user:secret@/',
    'http://user:secret@?x=1', 'http://user@', 'http://:@', 'https://user:secret@', '//user:secret@',
]


@pytest.mark.parametrize('url', NO_HOST_URLS)
def test_check_of_a_proxy_url_with_a_login_and_no_host_fails_without_a_request(checker_post, clock, capsys, url):
    """
    The url is refused the way requests refuses a proxy url without a host, and the result is remembered
    like the one of any other failed check.
    """
    proxies = {'http': url, 'https': url}

    assert ProxyChecker.check(proxies) is False
    assert ProxyChecker.check(dict(proxies)) is False

    assert checker_post.calls == []
    assert lines(capsys) == [unreachable('InvalidProxyURL')]
    assert ProxyChecker._failed_checks == {frozenset(proxies.items()): clock.now}
    assert ProxyChecker._checked_proxies == {}


def test_proxy_with_a_login_and_no_address_gives_no_configs_through_requests(real_post, capsys):
    """
    Real requests: without the check of the url this raises
    TypeError: sequence item 1: expected str instance, NoneType found.
    """
    proxy = Proxy('user', 'secret', '', '')
    assert proxy.urls == {'http': 'http://user:secret@:', 'https': 'http://user:secret@:'}

    assert proxy.configs == {}

    assert real_post == []
    assert lines(capsys) == [unreachable('InvalidProxyURL')]


def test_proxy_without_a_login_and_an_address_gives_no_configs_through_requests(real_post, capsys):
    """
    Real requests refuse this url themselves: both kinds of a url without a host end in the same line.
    """
    assert Proxy(None, None, '', '').configs == {}

    assert real_post == []
    assert lines(capsys) == [unreachable('InvalidProxyURL')]


def test_telegram_with_a_proxy_that_has_a_login_and_no_address_does_not_raise(real_wiring, real_post, capsys):
    tg = Telegram(TOKEN, CHAT_ID, proxy=Proxy('user', 'secret', '', ''))

    assert tg.requests.proxies == {}
    assert real_post == []
    assert lines(capsys) == [unreachable('InvalidProxyURL')]


@pytest.mark.parametrize('api_host, posted', [('https://api.telegram.org', True), ('http://127.0.0.1:8081', False)])
def test_check_looks_only_at_the_proxy_url_that_requests_takes_for_the_api_host(
        checker_post, monkeypatch, api_host, posted
):
    """
    A url without a host under the other scheme is never used for the request of the check.
    """
    monkeypatch.setattr(Config, 'API_HOST', api_host)
    proxies = {'http': 'http://user:secret@', 'https': PROXY_URL}

    assert ProxyChecker.check(proxies) is posted
    assert checker_post.calls == ([proxies] if posted else [])


@pytest.mark.parametrize('url', [
    'http://:3128', 'http://', 'http://@', 'http://user:secret@[', 'http://user:secret@10.0.0.1',
    'http://user:secret@10.0.0.1:99999', '',
])
def test_check_leaves_every_other_proxy_url_to_requests(checker_post, url):
    """
    Only a login without a host is refused before the request. requests refuses the other urls that are not
    valid itself, with an error that the check takes (see CHECK_FAILURES).
    """
    proxies = {'http': url, 'https': url}

    assert ProxyChecker.check(proxies) is True
    assert checker_post.calls == [proxies]


@pytest.mark.parametrize('api_host', ['http://[', 'not a url', ''])
def test_check_with_an_api_host_that_cannot_be_parsed_leaves_the_proxy_url_to_requests(
        checker_post, monkeypatch, api_host
):
    monkeypatch.setattr(Config, 'API_HOST', api_host)

    assert ProxyChecker.check(PROXIES) is True
    assert checker_post.calls == [PROXIES]


# ProxyChecker: how long a result is remembered

def test_check_posts_once_per_distinct_proxy_dict(checker_post):
    other = 'http://user:secret@10.0.0.2:3128'
    proxies = [PROXIES, {'http': other, 'https': other}, {'https': PROXY_URL}]

    results = [ProxyChecker.check(p) for p in proxies + proxies]

    assert results == [True] * 6
    assert checker_post.calls == proxies


def test_check_cache_does_not_depend_on_key_order(checker_post):
    ProxyChecker.check({'http': PROXY_URL, 'https': PROXY_URL})
    ProxyChecker.check({'https': PROXY_URL, 'http': PROXY_URL})

    assert len(checker_post.calls) == 1


def test_passed_check_is_remembered_for_the_life_of_the_process(checker_post, clock, capsys):
    assert ProxyChecker.check(PROXIES) is True
    checker_post.failing.add(PROXY_URL)
    clock.now += 100 * 24 * 3600

    assert ProxyChecker.check(dict(PROXIES)) is True
    assert checker_post.calls == [PROXIES]
    assert lines(capsys) == []


def test_failed_check_is_remembered_for_the_recheck_time_only(checker_post, clock, capsys):
    checker_post.failing.add(PROXY_URL)

    assert ProxyChecker.check(PROXIES) is False
    for passed in (0, 1, Config.PROXY_RECHECK_TIME - 0.001):
        clock.now = 1000.0 + passed
        assert ProxyChecker.check(dict(PROXIES)) is False

    assert checker_post.calls == [PROXIES]
    assert lines(capsys) == [unreachable()]  # An answer that is remembered prints nothing
    clock.now = 1000.0 + Config.PROXY_RECHECK_TIME

    assert ProxyChecker.check(PROXIES) is False
    assert checker_post.calls == [PROXIES, PROXIES]
    assert lines(capsys) == [unreachable()]


def test_proxy_that_answers_at_the_recheck_is_used_from_then_on(checker_post, clock, capsys):
    checker_post.failing.add(PROXY_URL)

    assert ProxyChecker.check(PROXIES) is False
    checker_post.failing.clear()
    clock.now += Config.PROXY_RECHECK_TIME

    assert ProxyChecker.check(PROXIES) is True
    checker_post.failing.add(PROXY_URL)
    clock.now += 10 * Config.PROXY_RECHECK_TIME

    assert ProxyChecker.check(PROXIES) is True
    assert checker_post.calls == [PROXIES, PROXIES]
    assert ProxyChecker._failed_checks == {}
    assert lines(capsys) == [unreachable()]


def test_recheck_time_is_counted_from_the_end_of_the_failed_check(checker_post, clock):
    checker_post.failing.add(PROXY_URL)
    checker_post.duration = 20  # The check waits for its timeouts

    assert ProxyChecker.check(PROXIES) is False
    assert clock.now == 1020.0
    clock.now = 1020.0 + Config.PROXY_RECHECK_TIME - 1

    assert ProxyChecker.check(PROXIES) is False
    assert len(checker_post.calls) == 1
    clock.now += 1

    assert ProxyChecker.check(PROXIES) is False
    assert len(checker_post.calls) == 2


def test_every_failed_recheck_prints_its_line_and_starts_the_time_again(checker_post, clock, capsys):
    checker_post.failing.add(PROXY_URL)

    for _ in range(3):
        assert ProxyChecker.check(PROXIES) is False
        assert ProxyChecker.check(PROXIES) is False
        clock.now += Config.PROXY_RECHECK_TIME

    assert len(checker_post.calls) == 3
    assert lines(capsys) == [unreachable()] * 3


def test_recheck_time_is_read_from_config_at_call_time(checker_post, clock, monkeypatch):
    checker_post.failing.add(PROXY_URL)
    assert Config.PROXY_RECHECK_TIME == 60

    assert ProxyChecker.check(PROXIES) is False
    monkeypatch.setattr(Config, 'PROXY_RECHECK_TIME', 5)
    clock.now += 4

    assert ProxyChecker.check(PROXIES) is False
    assert len(checker_post.calls) == 1
    clock.now += 1

    assert ProxyChecker.check(PROXIES) is False
    assert len(checker_post.calls) == 2


def test_results_are_remembered_per_proxy(checker_post, clock):
    bad_url = 'http://user:wrong@10.0.0.1:3128'
    bad = {'http': bad_url, 'https': bad_url}
    checker_post.failing.add(bad_url)

    assert (ProxyChecker.check(PROXIES), ProxyChecker.check(bad)) == (True, False)
    checker_post.failing = {PROXY_URL}

    assert (ProxyChecker.check(PROXIES), ProxyChecker.check(bad)) == (True, False)
    assert checker_post.calls == [PROXIES, bad]
    assert ProxyChecker._checked_proxies == {frozenset(PROXIES.items()): True}
    assert ProxyChecker._failed_checks == {frozenset(bad.items()): clock.now}


def test_check_returns_remembered_results_without_post(clock):
    other = {'https': 'http://10.0.0.2:3128'}
    ProxyChecker._checked_proxies[frozenset(PROXIES.items())] = True
    ProxyChecker._failed_checks[frozenset(other.items())] = clock.now

    assert ProxyChecker.check(dict(PROXIES)) is True
    assert ProxyChecker.check(dict(other)) is False


def test_login_and_password_of_a_file_keep_the_whitespace_around_them(tmp_path, checker_post, capsys):
    """
    Only the test for emptiness strips a value: a login or a password may start or end with a space.
    """
    path = write_json(tmp_path / 'proxy.json', config_with(login=' user ', password=' secret '))
    url = 'http://%20user%20:%20secret%20@10.0.0.1:3128'

    proxy = ProxyFile(path).get_proxy()

    assert (proxy.login, proxy.password) == (' user ', ' secret ')
    assert proxy.urls == {'http': url, 'https': url}
    assert lines(capsys) == []


# TelegramRequests.post(): a proxy that was not there when the object was created

VIA_PROXY = '|INFO| The message to Telegram will be sent via proxy'
MESSAGE = {'chat_id': CHAT_ID, 'text': 'report'}


class SendPost(object):
    """
    Stands in for requests.post of the transport: records the proxies of every request and answers 200 {"ok": true}.
    """

    def __init__(self):
        self.proxies = []

    def __call__(self, url, **kwargs):
        self.proxies.append(dict(kwargs['proxies']))
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"ok": true}'
        response._content_consumed = True
        return response


@pytest.fixture
def send_post(monkeypatch):
    fake = SendPost()
    monkeypatch.setattr(request_module.requests, 'post', fake)
    return fake


def test_post_uses_the_proxy_once_it_answers(real_wiring, checker_post, send_post, clock, capsys):
    """
    The proxy is down when the object is created. post() asks for it again: the checker remembers the failed
    check for Config.PROXY_RECHECK_TIME, then it makes the request again, and the proxy that answers is used.
    """
    checker_post.failing.add(PROXY_URL)
    tg = TelegramRequests(token=TOKEN, chat_id=CHAT_ID, proxy=Proxy('user', 'secret', '10.0.0.1', 3128))
    assert tg.proxies == {}
    assert lines(capsys) == [unreachable()]

    assert tg.post('sendMessage', data=MESSAGE) is True
    checker_post.failing.clear()  # the proxy is up again
    assert tg.post('sendMessage', data=MESSAGE) is True

    assert send_post.proxies == [{}, {}]
    assert checker_post.calls == [PROXIES]  # the failed check is remembered: these calls of post() cost no request
    assert lines(capsys) == []
    clock.now += Config.PROXY_RECHECK_TIME

    assert tg.post('sendMessage', data=MESSAGE) is True
    assert tg.post('sendMessage', data=MESSAGE) is True

    assert send_post.proxies == [{}, {}, PROXIES, PROXIES]
    assert checker_post.calls == [PROXIES, PROXIES]
    assert tg.proxies == PROXIES
    assert lines(capsys) == [VIA_PROXY, VIA_PROXY]


def test_post_checks_a_proxy_that_is_still_down_once_per_recheck_time(
        real_wiring, checker_post, send_post, clock, capsys
):
    checker_post.failing.add(PROXY_URL)
    tg = TelegramRequests(token=TOKEN, chat_id=CHAT_ID, proxy=Proxy('user', 'secret', '10.0.0.1', 3128))

    for _ in range(3):
        clock.now += Config.PROXY_RECHECK_TIME
        assert tg.post('sendMessage', data=MESSAGE) is True
        assert tg.post('sendMessage', data=MESSAGE) is True

    assert send_post.proxies == [{}] * 6
    assert checker_post.calls == [PROXIES] * 4  # the constructor and one check per recheck time
    assert lines(capsys) == [unreachable()] * 4


def test_post_is_sent_after_a_recheck_that_took_longer_than_max_send_time(
        real_wiring, checker_post, send_post, clock, monkeypatch, capsys
):
    """
    The proxy takes the connection and never answers: every check of it ends by its timeouts, later than
    max_send_time of the object. The time limit of a send starts after the check, so the message goes directly.
    """
    monkeypatch.setattr(request_module.time, 'monotonic', clock.monotonic)  # one clock for the check and the send
    checker_post.failing.add(PROXY_URL)
    checker_post.duration = sum(Config.PROXY_CHECK_TIMEOUT)
    proxy = Proxy('user', 'secret', '10.0.0.1', 3128)
    tg = TelegramRequests(token=TOKEN, chat_id=CHAT_ID, proxy=proxy, max_send_time=checker_post.duration / 2)

    for _ in range(2):
        clock.now += Config.PROXY_RECHECK_TIME
        assert tg.post('sendMessage', data=MESSAGE) is True

    assert send_post.proxies == [{}] * 2
    assert checker_post.calls == [PROXIES] * 3  # the constructor and the two calls of post()
    assert tg.last_error is None
    assert lines(capsys) == [unreachable()] * 3


def test_post_uses_a_default_proxy_file_written_after_the_object_was_created(
        real_wiring, default_file, checker_post, send_post, capsys
):
    tg = TelegramRequests(token=TOKEN, chat_id=CHAT_ID)
    assert tg.proxies == {}

    assert tg.post('sendMessage', data=MESSAGE) is True
    write_json(default_file, CONFIG)
    assert tg.post('sendMessage', data=MESSAGE) is True
    default_file.unlink()
    assert tg.post('sendMessage', data=MESSAGE) is True  # the object has its proxy: the file is not looked for

    assert send_post.proxies == [{}, PROXIES, PROXIES]
    assert checker_post.calls == [PROXIES]
    assert lines(capsys) == [VIA_PROXY, VIA_PROXY]


def test_post_uses_a_named_proxy_file_written_after_the_object_was_created(
        real_wiring, tmp_path, checker_post, send_post, capsys
):
    """
    The line about the missing file is printed once, not by every post().
    """
    path = tmp_path / 'ci' / 'proxy.json'
    tg = TelegramRequests(token=TOKEN, chat_id=CHAT_ID, proxy_file=str(path))

    assert tg.post('sendMessage', data=MESSAGE) is True
    assert tg.post('sendMessage', data=MESSAGE) is True
    assert lines(capsys) == [not_found(str(path))]
    write_json(path, CONFIG)

    assert tg.post('sendMessage', data=MESSAGE) is True

    assert send_post.proxies == [{}, {}, PROXIES]
    assert lines(capsys) == [VIA_PROXY]


def test_post_of_an_object_without_any_proxy_makes_no_check_and_prints_nothing(
        real_wiring, checker_post, send_post, json_reads, capsys
):
    tg = TelegramRequests(token=TOKEN, chat_id=CHAT_ID)

    assert tg.post('sendMessage', data=MESSAGE) is True
    assert tg.post('sendMessage', data=MESSAGE) is True

    assert send_post.proxies == [{}, {}]
    assert checker_post.calls == []
    assert json_reads == []  # there is no proxy file: nothing is read
    assert lines(capsys) == []


def test_post_does_not_send_through_a_proxy_whose_recheck_fails_with_an_unexpected_error(
        real_wiring, send_post, monkeypatch, capsys
):
    """
    An error that the checker does not take (here a TypeError of its post) must not stop the send.
    """
    def _post(url, **kwargs):
        raise TypeError('sequence item 1: expected str instance, NoneType found')

    tg = TelegramRequests(token=TOKEN, chat_id=CHAT_ID)
    tg._proxy_source = (Proxy('user', 'secret', '10.0.0.1', 3128), None)
    monkeypatch.setattr(proxy_checker_module, 'post', _post)

    assert tg.post('sendMessage', data=MESSAGE) is True

    assert send_post.proxies == [{}]
    assert lines(capsys) == []


# Telegram(api_host=...): the default proxy file is not used for a Bot API server on this machine

LOCAL_HOST = 'http://127.0.0.1:8081'
LOCAL_HOSTS = [
    LOCAL_HOST, 'http://127.0.0.1:8081/', 'https://127.0.0.1', 'http://127.8.9.10:8081', 'http://127.255.255.254',
    'http://localhost:8081', 'HTTP://LocalHost:8081/', 'http://[::1]:8081', 'http://[0:0:0:0:0:0:0:1]',
]
OTHER_HOSTS = [
    None, '', 'https://api.telegram.org', 'http://10.0.0.5:8081', 'http://128.0.0.1:8081', 'http://126.255.255.255',
    'http://bot-api.example:8081', 'http://127.0.0.1.example:8081', 'http://localhost.example:8081',
    'http://[::2]:8081', 'http://[2001:db8::1]:8081', 'http://[::1', 'not an address',
]


@pytest.mark.parametrize('api_host', LOCAL_HOSTS)
def test_default_proxy_file_is_not_used_for_an_api_host_of_this_machine(
        real_wiring, default_file, checker_post, send_post, json_reads, clock, capsys, api_host
):
    """
    ~/.telegram/proxy.json has the proxy that reaches Telegram. A Bot API server of this machine cannot be
    reached through it, and the request would give the token to the proxy. The file is not read, no check
    is made, and no later send brings the proxy back.
    """
    write_json(default_file, CONFIG)

    tg = Telegram(TOKEN, CHAT_ID, api_host=api_host)

    assert tg.requests.proxies == {}
    assert tg.send_message('report') is True
    clock.now += Config.PROXY_RECHECK_TIME
    assert tg.send_message('report') is True

    assert send_post.proxies == [{}, {}]
    assert (json_reads, checker_post.calls) == ([], [])
    assert lines(capsys) == []


@pytest.mark.parametrize('api_host', OTHER_HOSTS)
def test_default_proxy_file_is_used_for_any_other_api_host(real_wiring, default_file, checker_post, capsys, api_host):
    """
    Also for an address that cannot be told: only localhost, 127.0.0.0/8 and ::1 leave the file out.
    """
    write_json(default_file, CONFIG)

    tg = Telegram(TOKEN, CHAT_ID, api_host=api_host)

    assert tg.requests.proxies == PROXIES
    assert checker_post.calls == [PROXIES]
    assert lines(capsys) == []


@pytest.mark.parametrize('api_host', [None, ''], ids=['None', 'empty'])
@pytest.mark.parametrize('source', ['Config.API_HOST', 'TelegramRequests._API_HOST'])
def test_default_proxy_file_is_not_used_when_the_local_address_is_not_given_as_the_argument(
        real_wiring, default_file, checker_post, send_post, json_reads, clock, monkeypatch, capsys, source, api_host
):
    """
    The rule looks at the address the requests of the object go to, wherever it comes from: without
    the api_host argument that is Config.API_HOST. Only the argument was looked at, so the token of a bot
    on a local Bot API server set up through Config went to the proxy of the file.
    """
    if source == 'Config.API_HOST':
        monkeypatch.setattr(Config, 'API_HOST', LOCAL_HOST + '/')
    else:
        monkeypatch.setattr(TelegramRequests, '_API_HOST', LOCAL_HOST)
    write_json(default_file, CONFIG)

    tg = Telegram(TOKEN, CHAT_ID, api_host=api_host)

    assert (tg.requests.tg_host, tg.requests.proxies) == (LOCAL_HOST, {})
    assert tg.send_message('report') is True
    clock.now += Config.PROXY_RECHECK_TIME
    assert tg.send_message('report') is True

    assert send_post.proxies == [{}, {}]
    assert (json_reads, checker_post.calls) == ([], [])
    assert lines(capsys) == []


def test_default_proxy_file_is_used_for_another_api_host_when_the_api_host_of_config_is_local(
        real_wiring, default_file, checker_post, monkeypatch, capsys
):
    """
    The argument is the address of the requests then, and Config.API_HOST is not looked at.
    """
    monkeypatch.setattr(Config, 'API_HOST', LOCAL_HOST)
    write_json(default_file, CONFIG)

    tg = Telegram(TOKEN, CHAT_ID, api_host='http://bot-api.example:8081')

    assert (tg.requests.tg_host, tg.requests.proxies) == ('http://bot-api.example:8081', PROXIES)
    assert checker_post.calls == [PROXIES]
    assert lines(capsys) == []


def test_proxy_object_and_proxy_file_are_used_when_the_api_host_of_config_is_local(
        real_wiring, tmp_path, default_file, checker_post, monkeypatch, capsys
):
    """
    A proxy that the caller gives is in force for any address, as with the api_host argument.
    """
    monkeypatch.setattr(Config, 'API_HOST', LOCAL_HOST)
    path = write_json(tmp_path / 'proxy.json', config_with(ip='10.0.0.2'))
    url = 'http://user:secret@10.0.0.2:3128'

    assert Telegram(TOKEN, CHAT_ID, proxy=Proxy('user', 'secret', '10.0.0.1', '3128')).requests.proxies == PROXIES
    assert Telegram(TOKEN, CHAT_ID, proxy_file=path).requests.proxies == {'http': url, 'https': url}
    assert lines(capsys) == []


def test_proxy_object_is_used_for_an_api_host_of_this_machine(
        real_wiring, default_file, checker_post, send_post, capsys
):
    write_json(default_file, config_with(ip='10.9.9.9'))
    proxy = Proxy('user', 'secret', '10.0.0.1', 3128)

    tg = Telegram(TOKEN, CHAT_ID, proxy=proxy, api_host=LOCAL_HOST)

    assert tg.requests.proxies == PROXIES
    assert tg.send_message('report') is True
    assert send_post.proxies == [PROXIES]
    assert checker_post.calls == [PROXIES]
    assert lines(capsys) == [VIA_PROXY]


def test_proxy_object_that_did_not_answer_is_asked_for_again_for_an_api_host_of_this_machine(
        real_wiring, checker_post, send_post, clock, capsys
):
    checker_post.failing.add(PROXY_URL)
    tg = Telegram(TOKEN, CHAT_ID, proxy=Proxy('user', 'secret', '10.0.0.1', 3128), api_host=LOCAL_HOST)
    assert tg.requests.proxies == {}
    checker_post.failing.clear()  # the proxy is up again
    clock.now += Config.PROXY_RECHECK_TIME

    assert tg.send_message('report') is True

    assert send_post.proxies == [PROXIES]
    assert lines(capsys) == [unreachable(), VIA_PROXY]


def test_proxy_file_that_is_given_is_used_for_an_api_host_of_this_machine(
        real_wiring, tmp_path, default_file, checker_post, send_post, capsys
):
    write_json(default_file, config_with(ip='10.9.9.9'))
    path = write_json(tmp_path / 'ci' / 'proxy.json', CONFIG)

    tg = Telegram(TOKEN, CHAT_ID, proxy_file=path, api_host=LOCAL_HOST)

    assert tg.requests.proxies == PROXIES
    assert tg.send_message('report') is True
    assert send_post.proxies == [PROXIES]
    assert checker_post.calls == [PROXIES]
    assert lines(capsys) == [VIA_PROXY]


def test_missing_proxy_file_is_not_replaced_by_the_default_file_for_an_api_host_of_this_machine(
        real_wiring, tmp_path, default_file, checker_post, send_post, json_reads, capsys
):
    """
    The line about the missing file says that no proxy is used, and it is printed once.
    """
    write_json(default_file, CONFIG)
    missing = tmp_path / 'ci' / 'proxy.json'

    tg = Telegram(TOKEN, CHAT_ID, proxy_file=missing, api_host=LOCAL_HOST)

    assert tg.requests.proxies == {}
    assert tg.send_message('report') is True
    assert tg.send_message('report') is True
    assert send_post.proxies == [{}, {}]
    assert (json_reads, checker_post.calls) == ([], [])
    assert lines(capsys) == [not_found(str(missing))]


def test_named_proxy_file_written_later_is_used_for_an_api_host_of_this_machine(
        real_wiring, tmp_path, default_file, checker_post, send_post, capsys
):
    write_json(default_file, config_with(ip='10.9.9.9'))
    path = tmp_path / 'ci' / 'proxy.json'
    tg = TelegramRequests(token=TOKEN, chat_id=CHAT_ID, proxy_file=str(path), api_host=LOCAL_HOST)

    assert tg.post('sendMessage', data=MESSAGE) is True
    write_json(path, CONFIG)
    assert tg.post('sendMessage', data=MESSAGE) is True

    assert send_post.proxies == [{}, PROXIES]
    assert checker_post.calls == [PROXIES]
    assert lines(capsys) == [not_found(str(path)), VIA_PROXY]


def test_default_proxy_file_written_later_is_not_used_for_an_api_host_of_this_machine(
        real_wiring, default_file, checker_post, send_post, json_reads, capsys
):
    tg = TelegramRequests(token=TOKEN, chat_id=CHAT_ID, api_host=LOCAL_HOST)

    assert tg.post('sendMessage', data=MESSAGE) is True
    write_json(default_file, CONFIG)
    assert tg.post('sendMessage', data=MESSAGE) is True

    assert send_post.proxies == [{}, {}]
    assert (json_reads, checker_post.calls) == ([], [])
    assert lines(capsys) == []
