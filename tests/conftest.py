# -*- coding: utf-8 -*-
import pytest

from telegram.Proxy import ProxyFile
from telegram.Proxy.ProxyChecker import ProxyChecker
from telegram.Send.tools import TelegramRequests

TOKEN = '123456789:TEST-token_secret-VALUE'
CHAT_ID = '-1001234567890'


@pytest.fixture(autouse=True)
def no_real_proxy(monkeypatch):
    """
    Keeps tests away from the real ~/.telegram/proxy.json and from the proxy check request.
    """
    monkeypatch.setattr(TelegramRequests, '_get_proxies', staticmethod(lambda proxy=None, proxy_file=None: {}))
    monkeypatch.setattr(ProxyFile, '_checked_files', {})
    monkeypatch.setattr(ProxyFile, '_checked_paths', {})
    monkeypatch.setattr(ProxyChecker, '_checked_proxies', {})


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
