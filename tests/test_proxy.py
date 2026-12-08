# -*- coding: utf-8 -*-
"""
Unit tests of telegram/Proxy: Proxy.configs, ProxyFile (finding proxy.json, reading and validating it, the caches
of paths and configs) and the per-proxy cache of ProxyChecker.check.

The real home is never touched: ProxyFile._default_proxy_file points into tmp_path in every test.
Nothing goes to the network: the post of ProxyChecker is replaced in every test, and requests refuses any request.
"""
import codecs
import importlib
import json
import pathlib

import pytest
import requests
from requests import exceptions as rexc

from telegram import Proxy, ProxyFile
from telegram.Proxy.ProxyChecker import ProxyChecker
from telegram.utils import File

proxy_file_module = importlib.import_module('telegram.Proxy.ProxyFile')
proxy_checker_module = importlib.import_module('telegram.Proxy.ProxyChecker')

CONFIG = {'login': 'user', 'password': 'secret', 'ip': '10.0.0.1', 'port': '3128'}
PROXY_URL = 'http://user:secret@10.0.0.1:3128'
PROXIES = {'http': PROXY_URL, 'https': PROXY_URL}
KEYS = ['login', 'password', 'ip', 'port']
NOT_FOUND = 'Proxy configuration file not found'
UNREACHABLE = '|ERROR| Unable to access the proxy server. Check configs.'


def _refuse(*args, **kwargs):
    raise AssertionError('A test made a real HTTP request')


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(requests.sessions.Session, 'request', _refuse)
    monkeypatch.setattr(proxy_checker_module, 'post', _refuse)


@pytest.fixture(autouse=True)
def default_file(tmp_path, monkeypatch):
    """
    Points the default proxy file into tmp_path. The file does not exist until a test writes it.
    """
    path = tmp_path / 'home' / '.telegram' / 'proxy.json'
    monkeypatch.setattr(ProxyFile, '_default_proxy_file', str(path))
    return path


class FakePost(object):
    """
    Stands in for the post of ProxyChecker: records the proxies of every call and fails for the proxy urls in `failing`.
    """

    def __init__(self):
        self.calls = []
        self.failing = set()

    def __call__(self, url, **kwargs):
        self.calls.append(dict(kwargs['proxies']))
        if kwargs['proxies'].get('https') in self.failing:
            raise rexc.ConnectionError('proxy refused')


@pytest.fixture
def checker_post(monkeypatch):
    fake = FakePost()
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


def write_json(path, data, bom=False):
    path = pathlib.Path(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
    path.write_bytes((codecs.BOM_UTF8 if bom else b'') + raw)
    return str(path)


def write_text(path, text):
    path = pathlib.Path(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode('utf-8'))
    return str(path)


def config_with(**changes):
    config = dict(CONFIG)
    config.update(changes)
    return config


# Proxy

def test_proxy_keeps_its_parameters():
    proxy = Proxy(login='user', password='secret', ip='10.0.0.1', port='3128')

    assert (proxy.login, proxy.password, proxy.ip, proxy.port) == ('user', 'secret', '10.0.0.1', '3128')


def test_proxy_configs_uses_one_url_for_http_and_https(check, capsys):
    configs = Proxy('user', 'secret', '10.0.0.1', '3128').configs

    assert configs == {'http': PROXY_URL, 'https': PROXY_URL}
    assert check.calls == [configs]
    assert capsys.readouterr().out == ''


def test_proxy_configs_formats_integer_port(check):
    configs = Proxy('user', 'secret', '10.0.0.1', 8080).configs

    assert configs == {'http': 'http://user:secret@10.0.0.1:8080', 'https': 'http://user:secret@10.0.0.1:8080'}


def test_proxy_configs_puts_credentials_into_url_as_is(check):
    """
    Pins a known defect: the login and the password are not percent-encoded, so '#', '/', '?' or '[' in them
    give a url that cannot be used.
    """
    configs = Proxy('dom\\user', 'p@ss:word', 'proxy.local', '80').configs

    assert configs['https'] == 'http://dom\\user:p@ss:word@proxy.local:80'


def test_proxy_configs_is_empty_and_prints_error_when_check_fails(check, capsys):
    check.result = False

    configs = Proxy('user', 'secret', '10.0.0.1', '3128').configs

    assert configs == {}
    assert check.calls == [PROXIES]
    assert UNREACHABLE in capsys.readouterr().out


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


# ProxyFile: finding the file

def test_explicit_existing_path_is_used_before_default_file(tmp_path, default_file, capsys):
    write_json(default_file, CONFIG)
    path = write_json(tmp_path / 'my_proxy.json', CONFIG)

    assert ProxyFile(path)._proxy_file == path
    assert capsys.readouterr().out == ''


def test_missing_explicit_path_falls_back_to_default_file_silently(tmp_path, default_file, capsys):
    """
    Pins a known defect: a proxy file that was asked for and does not exist is replaced by the default file
    without a word.
    """
    write_json(default_file, CONFIG)

    assert ProxyFile(str(tmp_path / 'missing.json'))._proxy_file == str(default_file)
    assert capsys.readouterr().out == ''


def test_missing_explicit_path_without_default_file_gives_none_and_message(tmp_path, capsys):
    assert ProxyFile(str(tmp_path / 'missing.json'))._proxy_file is None
    assert NOT_FOUND in capsys.readouterr().out


@pytest.mark.parametrize('path', [None, ''], ids=['None', 'empty'])
def test_no_path_uses_default_file(default_file, path):
    write_json(default_file, CONFIG)

    assert ProxyFile(path)._proxy_file == str(default_file)


@pytest.mark.parametrize('path', [None, ''], ids=['None', 'empty'])
def test_no_path_and_no_default_file_gives_none_and_message(path, capsys):
    assert ProxyFile(path)._proxy_file is None
    assert NOT_FOUND in capsys.readouterr().out


def test_directory_path_falls_back_to_default_file(tmp_path, default_file):
    write_json(default_file, CONFIG)

    assert ProxyFile(str(tmp_path))._proxy_file == str(default_file)


@pytest.mark.parametrize('path', [True, 1], ids=['True', 'int'])
def test_non_str_path_means_default_file(default_file, path):
    write_json(default_file, CONFIG)

    assert ProxyFile(path)._proxy_file == str(default_file)


def test_non_str_path_without_default_file_gives_none_and_message(capsys):
    assert ProxyFile(True)._proxy_file is None
    assert NOT_FOUND in capsys.readouterr().out


def test_pathlib_path_is_not_taken_as_explicit_path(tmp_path, default_file):
    """
    Pins a known defect: a pathlib.Path is ignored, only a str is taken as the path of the proxy file.
    """
    write_json(default_file, CONFIG)
    path = pathlib.Path(write_json(tmp_path / 'my_proxy.json', CONFIG))

    assert ProxyFile(path)._proxy_file == str(default_file)


# ProxyFile: cache of paths

def test_resolved_path_is_cached_per_path(tmp_path, monkeypatch):
    path = write_json(tmp_path / 'my_proxy.json', CONFIG)
    checked = []
    real_isfile = proxy_file_module.isfile
    monkeypatch.setattr(proxy_file_module, 'isfile', lambda p: checked.append(p) or real_isfile(p))

    ProxyFile(path)
    pathlib.Path(path).unlink()

    assert ProxyFile(path)._proxy_file == path
    assert checked == [path]
    assert ProxyFile._checked_paths == {path: path}


def test_not_found_result_is_cached_and_message_printed_once(default_file, capsys):
    assert ProxyFile()._proxy_file is None
    write_json(default_file, CONFIG)

    assert ProxyFile()._proxy_file is None
    assert capsys.readouterr().out.count(NOT_FOUND) == 1
    assert ProxyFile._checked_paths == {'None': None}


def test_none_and_empty_path_share_one_cache_entry(default_file):
    write_json(default_file, CONFIG)

    ProxyFile(None)
    ProxyFile('')

    assert ProxyFile._checked_paths == {'None': str(default_file)}


def test_paths_are_cached_separately(tmp_path, default_file):
    write_json(default_file, CONFIG)
    first = write_json(tmp_path / 'first.json', CONFIG)
    missing = str(tmp_path / 'missing.json')

    assert ProxyFile(first)._proxy_file == first
    assert ProxyFile(missing)._proxy_file == str(default_file)
    assert ProxyFile._checked_paths == {first: first, missing: str(default_file)}


# ProxyFile: get_configs

def test_get_configs_returns_proxies_of_valid_file(tmp_path, checker_post, capsys):
    path = write_json(tmp_path / 'proxy.json', CONFIG)

    assert ProxyFile(path).get_configs() == PROXIES
    assert checker_post.calls == [PROXIES]
    assert capsys.readouterr().out == ''


def test_get_configs_reads_default_file_without_path(default_file, checker_post):
    write_json(default_file, CONFIG)

    assert ProxyFile().get_configs() == PROXIES


def test_get_configs_of_missing_explicit_path_reads_default_file(tmp_path, default_file, checker_post):
    write_json(default_file, config_with(ip='10.9.9.9'))

    configs = ProxyFile(str(tmp_path / 'missing.json')).get_configs()

    assert configs['https'] == 'http://user:secret@10.9.9.9:3128'


def test_get_configs_reads_utf8_file_with_bom(tmp_path, checker_post):
    path = write_json(tmp_path / 'proxy.json', config_with(login=u'пользователь', password=u'пароль'), bom=True)

    configs = ProxyFile(path).get_configs()

    assert configs['https'] == u'http://пользователь:пароль@10.0.0.1:3128'


def test_get_configs_accepts_integer_port_and_ignores_extra_keys(tmp_path, checker_post):
    path = write_json(tmp_path / 'proxy.json', config_with(port=3128, comment='office proxy'))

    assert ProxyFile(path).get_configs() == PROXIES


@pytest.mark.parametrize('key', KEYS)
def test_get_configs_with_missing_key_is_empty_and_names_the_key(tmp_path, capsys, key):
    config = dict(CONFIG)
    del config[key]
    path = write_json(tmp_path / 'proxy.json', config)

    assert ProxyFile(path).get_configs() == {}
    assert '|ERROR| Empty parameter {} in proxy.json file'.format(key) in capsys.readouterr().out


@pytest.mark.parametrize('key', KEYS)
@pytest.mark.parametrize('value', ['', None], ids=['empty', 'null'])
def test_get_configs_with_empty_value_is_empty_and_names_the_key(tmp_path, capsys, key, value):
    path = write_json(tmp_path / 'proxy.json', config_with(**{key: value}))

    assert ProxyFile(path).get_configs() == {}
    assert '|ERROR| Empty parameter {} in proxy.json file'.format(key) in capsys.readouterr().out


def test_get_configs_names_only_the_first_bad_key(tmp_path, capsys):
    path = write_json(tmp_path / 'proxy.json', {'ip': '10.0.0.1'})

    ProxyFile(path).get_configs()

    out = capsys.readouterr().out
    assert out.count('|ERROR|') == 1
    assert 'Empty parameter login' in out


def test_get_configs_is_empty_when_proxy_is_unreachable(tmp_path, checker_post, capsys):
    checker_post.failing.add(PROXY_URL)
    path = write_json(tmp_path / 'proxy.json', CONFIG)

    assert ProxyFile(path).get_configs() == {}
    assert UNREACHABLE in capsys.readouterr().out


def test_get_configs_without_file_is_empty_and_reads_nothing(json_reads):
    assert ProxyFile().get_configs() == {}
    assert json_reads == []
    assert ProxyFile._checked_files == {'None': {}}


def test_get_configs_does_not_reread_file(tmp_path, checker_post, json_reads):
    path = write_json(tmp_path / 'proxy.json', CONFIG)
    proxy_file = ProxyFile(path)

    first = proxy_file.get_configs()
    write_json(path, config_with(ip='10.9.9.9'))

    assert proxy_file.get_configs() == first == PROXIES
    assert ProxyFile(path).get_configs() == PROXIES
    assert json_reads == [path]
    assert checker_post.calls == [PROXIES]
    assert ProxyFile._checked_files == {path: PROXIES}


def test_get_configs_caches_invalid_config_and_prints_error_once(tmp_path, capsys, json_reads):
    path = write_json(tmp_path / 'proxy.json', config_with(password=''))

    assert ProxyFile(path).get_configs() == {}
    assert ProxyFile(path).get_configs() == {}
    assert json_reads == [path]
    assert capsys.readouterr().out.count('Empty parameter password') == 1


def test_get_configs_caches_unreachable_proxy(tmp_path, checker_post):
    """
    Pins a known defect: one failed check switches the proxy off until the process ends.
    """
    checker_post.failing.add(PROXY_URL)
    path = write_json(tmp_path / 'proxy.json', CONFIG)

    assert ProxyFile(path).get_configs() == {}
    checker_post.failing.clear()

    assert ProxyFile(path).get_configs() == {}
    assert checker_post.calls == [PROXIES]


def test_get_configs_caches_each_file_separately(tmp_path, checker_post, json_reads):
    first = write_json(tmp_path / 'first.json', CONFIG)
    second = write_json(tmp_path / 'second.json', config_with(ip='10.9.9.9'))

    assert ProxyFile(first).get_configs() == PROXIES
    assert ProxyFile(second).get_configs()['https'] == 'http://user:secret@10.9.9.9:3128'
    assert json_reads == [first, second]


def test_get_configs_shares_cache_of_default_file_between_paths(tmp_path, default_file, json_reads, checker_post):
    write_json(default_file, CONFIG)

    assert ProxyFile().get_configs() == PROXIES
    assert ProxyFile(str(tmp_path / 'missing.json')).get_configs() == PROXIES
    assert json_reads == [str(default_file)]


@pytest.mark.xfail(strict=True, raises=AttributeError,
                   reason='_check_config calls .get on the parsed JSON: a proxy.json that is not an object crashes')
@pytest.mark.parametrize('text', ['[]', 'null', '"10.0.0.1:3128"'], ids=['array', 'null', 'string'])
def test_get_configs_with_non_object_json_is_empty_and_reports_error(tmp_path, capsys, text):
    path = write_text(tmp_path / 'proxy.json', text)

    assert ProxyFile(path).get_configs() == {}
    assert capsys.readouterr().out.strip() != ''


@pytest.mark.xfail(strict=True, raises=ValueError,
                   reason='get_configs does not handle json.JSONDecodeError: an empty or broken proxy.json crashes')
@pytest.mark.parametrize('text', ['', '{"login": "user",'], ids=['empty-file', 'broken'])
def test_get_configs_with_broken_json_is_empty_and_reports_error(tmp_path, capsys, text):
    path = write_text(tmp_path / 'proxy.json', text)

    assert ProxyFile(path).get_configs() == {}
    assert capsys.readouterr().out.strip() != ''


def test_check_config_accepts_complete_config():
    assert ProxyFile._check_config(dict(CONFIG)) is True


# ProxyChecker: cache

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


def test_check_caches_true_and_false_per_proxy(checker_post):
    bad_url = 'http://user:wrong@10.0.0.1:3128'
    bad = {'http': bad_url, 'https': bad_url}
    checker_post.failing.add(bad_url)

    assert (ProxyChecker.check(PROXIES), ProxyChecker.check(bad)) == (True, False)
    checker_post.failing = {PROXY_URL}

    assert (ProxyChecker.check(PROXIES), ProxyChecker.check(bad)) == (True, False)
    assert checker_post.calls == [PROXIES, bad]
    assert ProxyChecker._checked_proxies == {frozenset(PROXIES.items()): True, frozenset(bad.items()): False}


@pytest.mark.parametrize('cached', [True, False])
def test_check_returns_cached_result_without_post(cached):
    ProxyChecker._checked_proxies[frozenset(PROXIES.items())] = cached

    assert ProxyChecker.check(dict(PROXIES)) is cached
