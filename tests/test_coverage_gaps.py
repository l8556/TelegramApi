# -*- coding: utf-8 -*-
"""
Tests for what the coverage report cannot show as missing.

config.py and the __init__ files of the package count as fully covered as soon as they are imported, but no other
test checks the non-timeout values of Config, its immutability or the names the packages export.
The timeouts of Config are checked in test_send.py.
"""
import dataclasses
import importlib

import pytest

from telegram.config import Config


def test_api_host_is_telegram_over_https_without_trailing_slash():
    assert Config.API_HOST == 'https://api.telegram.org'
    assert not Config.API_HOST.endswith(('/', '\\'))


@pytest.mark.parametrize('name, value', [
    ('MAX_DOCUMENT_SIZE', 50000000),
    ('MAX_CAPTCHA_LENGTH', 1000),
    ('MAX_MESSAGE_LENGTH', 4096),
    ('MAX_MEDIA_GROUP_LENGTH', 10),
    ('DEFAULT_PARSE_MOD', 'Markdown'),
])
def test_config_limit_value(name, value):
    assert getattr(Config, name) == value


def test_config_instance_is_read_only():
    config = Config()

    with pytest.raises(dataclasses.FrozenInstanceError):
        config.MAX_MESSAGE_LENGTH = 1

    assert config.MAX_MESSAGE_LENGTH == Config.MAX_MESSAGE_LENGTH


@pytest.mark.parametrize('package, name, module', [
    ('telegram', 'Telegram', 'telegram.telegram'),
    ('telegram', 'Proxy', 'telegram.Proxy.Proxy'),
    ('telegram', 'ProxyFile', 'telegram.Proxy.ProxyFile'),
    ('telegram.Auth', 'Auth', 'telegram.Auth.Auth'),
    ('telegram.utils', 'File', 'telegram.utils.File'),
    ('telegram.Send', 'Document', 'telegram.Send.Document'),
    ('telegram.Send', 'Message', 'telegram.Send.Message'),
    ('telegram.Send', 'MediaGroup', 'telegram.Send.MediaGroup'),
    ('telegram.Send', 'TelegramRequests', 'telegram.Send.tools.telegram_request'),
    ('telegram.Send.tools', 'Caption', 'telegram.Send.tools.Caption'),
    ('telegram.Send.tools', 'TelegramRequests', 'telegram.Send.tools.telegram_request'),
])
def test_package_exports_class_of_its_module(package, name, module):
    exported = getattr(importlib.import_module(package), name)

    assert isinstance(exported, type)
    assert exported is getattr(importlib.import_module(module), name)
