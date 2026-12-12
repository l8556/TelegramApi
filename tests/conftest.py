# -*- coding: utf-8 -*-
import importlib
import os

import pytest
from urllib3.util import connection as urllib3_connection

from telegram.Proxy import ProxyFile
from telegram.Proxy.ProxyChecker import ProxyChecker
from telegram.Send.tools import TelegramRequests

log_module = importlib.import_module('telegram.utils.log')
request_module = importlib.import_module('telegram.Send.tools.telegram_request')

TOKEN = '123456789:TEST-token_secret-VALUE'
CHAT_ID = '-1001234567890'
# The real TelegramRequests._get_proxies: the no_real_proxy fixture replaces it in every test
REAL_GET_PROXIES = TelegramRequests.__dict__['_get_proxies']


@pytest.fixture(autouse=True)
def no_real_proxy(monkeypatch):
    """
    Keeps tests away from the real ~/.telegram/proxy.json and from the proxy check request, and from what
    earlier tests left in the process: the results of the proxy checks and the warnings that ProxyFile
    prints only once.
    """
    monkeypatch.setattr(TelegramRequests, '_get_proxies', staticmethod(lambda proxy=None, proxy_file=None: {}))
    monkeypatch.setattr(ProxyFile, '_reported', set())
    monkeypatch.setattr(ProxyChecker, '_checked_proxies', {})
    monkeypatch.setattr(ProxyChecker, '_failed_checks', {})


@pytest.fixture(autouse=True)
def default_log_output(monkeypatch):
    """
    Puts the default output of the package back after a test that called set_log_handler:
    the handler is kept for the whole process.
    """
    monkeypatch.setattr(log_module, '_handler', None)


@pytest.fixture(autouse=True)
def no_token_filter_left():
    """
    Takes the filter of tokens off the loggers of urllib3 and empties it, before and after every test:
    the filter and its tokens are kept for the whole process.
    """
    request_module._TOKEN_FILTER.clear()
    yield
    request_module._TOKEN_FILTER.clear()


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    """
    Fails a test that connects to any host but 127.0.0.1. The tests with real sockets talk to local servers
    only: a mistake in a test or in the code must not send the fake token and megabytes of files to Telegram.
    """
    real_create_connection = urllib3_connection.create_connection

    def _create_connection(address, *args, **kwargs):
        if address[0] != '127.0.0.1':
            raise AssertionError(f"A test connected to {address}")
        return real_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(urllib3_connection, 'create_connection', _create_connection)


@pytest.fixture(autouse=True)
def no_outside_proxy(monkeypatch):
    """
    Removes the proxy variables of the machine, in any spelling. post() reads them before it calls
    requests.post, so a test with a fake requests.post would depend on them as well.
    """
    for name in list(os.environ):
        if name.lower().endswith('_proxy'):
            monkeypatch.delenv(name)


@pytest.fixture
def make_requests():
    """
    Returns a factory of TelegramRequests with a fake token and chat id.
    """
    def _make(**kwargs):
        params = dict(token=TOKEN, chat_id=CHAT_ID, interval=0)
        params.update(kwargs)
        return TelegramRequests(**params)

    return _make
