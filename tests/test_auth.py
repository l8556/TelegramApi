# -*- coding: utf-8 -*-
"""
Unit tests of telegram.Auth.Auth: where the bot token and the chat id come from.

Order of sources for each value: explicit argument, then <home>/.telegram/token (chat),
then the environment variable TELEGRAM_TOKEN (CHANNEL_ID), else None with an info line.
The real home directory and the real environment are never used.
"""
import importlib
from os.path import join

import pytest

from telegram.Auth import Auth

auth_module = importlib.import_module('telegram.Auth.Auth')

FILE_TOKEN = '123456789:FILE-token_value'
FILE_CHAT_ID = '-1001111111111'
ENV_TOKEN = '987654321:ENV-token_value'
ENV_CHAT_ID = '-1002222222222'
ARG_TOKEN = '555555555:ARG-token_value'
ARG_CHAT_ID = '-1003333333333'

TOKEN_MISSING = '|INFO| Telegram token not exists.'
CHAT_ID_MISSING = '|INFO| Telegram chat id not exists.'

UTF8_BOM = b'\xef\xbb\xbf'


@pytest.fixture
def clean_env(monkeypatch):
    """
    Removes TELEGRAM_TOKEN and CHANNEL_ID from the environment.
    """
    monkeypatch.delenv('TELEGRAM_TOKEN', raising=False)
    monkeypatch.delenv('CHANNEL_ID', raising=False)
    return monkeypatch


@pytest.fixture
def home(tmp_path, clean_env):
    """
    Makes tmp_path the home directory seen by Auth; it has no .telegram dir yet.
    """
    clean_env.setattr(auth_module, 'expanduser', lambda path: str(tmp_path) if path == '~' else path)
    return tmp_path


def write_file(home_dir, name, content):
    """
    Writes <home_dir>/.telegram/<name>; str content is encoded as UTF-8 without newline translation.
    """
    telegram_dir = home_dir / '.telegram'
    telegram_dir.mkdir(exist_ok=True)
    path = telegram_dir / name
    path.write_bytes(content if isinstance(content, bytes) else content.encode('utf-8'))
    return path


def write_credentials(home_dir, token=FILE_TOKEN, chat_id=FILE_CHAT_ID):
    write_file(home_dir, 'token', token)
    write_file(home_dir, 'chat', chat_id)


def set_env(monkeypatch, token=ENV_TOKEN, chat_id=ENV_CHAT_ID):
    monkeypatch.setenv('TELEGRAM_TOKEN', token)
    monkeypatch.setenv('CHANNEL_ID', chat_id)


# --- explicit arguments ---------------------------------------------------------------------------------------------

def test_explicit_token_and_chat_id_win_over_files_and_env(home, monkeypatch, capsys):
    write_credentials(home)
    set_env(monkeypatch)

    auth = Auth(token=ARG_TOKEN, chat_id=ARG_CHAT_ID)

    assert (auth.token, auth.chat_id) == (ARG_TOKEN, ARG_CHAT_ID)
    assert capsys.readouterr().out == ''


def test_explicit_values_do_not_read_credential_files(home):
    write_credentials(home, token=b'\xff\xfe not utf-8', chat_id=b'\xff\xfe not utf-8')

    auth = Auth(token=ARG_TOKEN, chat_id=ARG_CHAT_ID)

    assert (auth.token, auth.chat_id) == (ARG_TOKEN, ARG_CHAT_ID)


def test_explicit_values_are_kept_unchanged(home):
    auth = Auth(token=' token-with-spaces\n', chat_id=-1004444444444)

    assert auth.token == ' token-with-spaces\n'
    assert auth.chat_id == -1004444444444


def test_explicit_token_with_chat_id_from_file(home, capsys):
    write_file(home, 'chat', FILE_CHAT_ID)

    auth = Auth(token=ARG_TOKEN)

    assert (auth.token, auth.chat_id) == (ARG_TOKEN, FILE_CHAT_ID)
    assert capsys.readouterr().out == ''


def test_explicit_chat_id_with_token_from_env(home, monkeypatch):
    monkeypatch.setenv('TELEGRAM_TOKEN', ENV_TOKEN)

    auth = Auth(chat_id=ARG_CHAT_ID)

    assert (auth.token, auth.chat_id) == (ENV_TOKEN, ARG_CHAT_ID)


# --- empty-string arguments -----------------------------------------------------------------------------------------

def test_empty_string_arguments_fall_back_to_files(home):
    write_credentials(home)

    auth = Auth(token='', chat_id='')

    assert (auth.token, auth.chat_id) == (FILE_TOKEN, FILE_CHAT_ID)


def test_empty_string_arguments_fall_back_to_env(home, monkeypatch):
    set_env(monkeypatch)

    auth = Auth(token='', chat_id='')

    assert (auth.token, auth.chat_id) == (ENV_TOKEN, ENV_CHAT_ID)


def test_empty_string_arguments_without_any_source_give_none(home, capsys):
    auth = Auth(token='', chat_id='')

    assert (auth.token, auth.chat_id) == (None, None)
    out = capsys.readouterr().out
    assert TOKEN_MISSING in out
    assert CHAT_ID_MISSING in out


# --- files in <home>/.telegram --------------------------------------------------------------------------------------

def test_telegram_dir_is_dot_telegram_in_home(home):
    assert Auth(token=ARG_TOKEN, chat_id=ARG_CHAT_ID)._telegram_dir == join(str(home), '.telegram')


def test_token_and_chat_id_are_read_from_files(home, capsys):
    write_credentials(home)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (FILE_TOKEN, FILE_CHAT_ID)
    assert capsys.readouterr().out == ''


@pytest.mark.parametrize('content', [
    '{}\n',
    '{}\r\n',
    '  {}  ',
    '\t{}\n\n',
    '\n{}\r\n\r\n',
], ids=['lf', 'crlf', 'spaces', 'tab-and-blank-lines', 'leading-newline'])
def test_file_values_are_stripped_of_whitespace_and_newlines(home, content):
    write_credentials(home, token=content.format(FILE_TOKEN), chat_id=content.format(FILE_CHAT_ID))

    auth = Auth()

    assert (auth.token, auth.chat_id) == (FILE_TOKEN, FILE_CHAT_ID)


def test_home_is_taken_from_home_or_userprofile_env(tmp_path, clean_env):
    clean_env.setenv('HOME', str(tmp_path))
    clean_env.setenv('USERPROFILE', str(tmp_path))
    write_credentials(tmp_path)

    auth = Auth()

    assert auth._telegram_dir == join(str(tmp_path), '.telegram')
    assert (auth.token, auth.chat_id) == (FILE_TOKEN, FILE_CHAT_ID)


def test_directories_named_token_and_chat_are_skipped_for_env(home, monkeypatch):
    (home / '.telegram' / 'token').mkdir(parents=True)
    (home / '.telegram' / 'chat').mkdir()
    set_env(monkeypatch)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (ENV_TOKEN, ENV_CHAT_ID)


def test_blank_files_give_empty_strings_without_env_fallback(home, monkeypatch, capsys):
    """
    Pins a known defect: a blank token file hides the token of the environment.
    """
    write_credentials(home, token=' \n', chat_id='')
    set_env(monkeypatch)

    auth = Auth()

    assert (auth.token, auth.chat_id) == ('', '')
    assert capsys.readouterr().out == ''


def test_non_utf8_token_file_raises_unicode_decode_error(home):
    """
    Pins a known defect: a token file in UTF-16, as Windows PowerShell 5.1 writes it, makes Auth() raise.
    """
    write_file(home, 'token', FILE_TOKEN.encode('utf-16'))

    with pytest.raises(UnicodeDecodeError):
        Auth()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason='File.read uses utf-8, not utf-8-sig: a UTF-8 BOM (Notepad, PowerShell 5.1 Set-Content -Encoding utf8) '
           'stays in the value as U+FEFF, str.strip() does not remove it',
)
@pytest.mark.parametrize('name, value', [('token', FILE_TOKEN), ('chat', FILE_CHAT_ID)], ids=['token', 'chat'])
def test_utf8_bom_in_file_is_not_part_of_value(home, name, value):
    write_file(home, name, UTF8_BOM + value.encode('utf-8') + b'\r\n')

    auth = Auth()

    assert {'token': auth.token, 'chat': auth.chat_id}[name] == value


# --- environment variables ------------------------------------------------------------------------------------------

def test_env_is_used_when_there_are_no_files(home, monkeypatch, capsys):
    set_env(monkeypatch)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (ENV_TOKEN, ENV_CHAT_ID)
    assert capsys.readouterr().out == ''


def test_file_wins_over_env(home, monkeypatch):
    write_credentials(home)
    set_env(monkeypatch)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (FILE_TOKEN, FILE_CHAT_ID)


def test_each_value_picks_its_own_source(home, monkeypatch):
    write_file(home, 'token', FILE_TOKEN)
    set_env(monkeypatch)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (FILE_TOKEN, ENV_CHAT_ID)


def test_empty_env_values_count_as_missing(home, monkeypatch, capsys):
    set_env(monkeypatch, token='', chat_id='')

    auth = Auth()

    assert (auth.token, auth.chat_id) == (None, None)
    out = capsys.readouterr().out
    assert TOKEN_MISSING in out
    assert CHAT_ID_MISSING in out


@pytest.mark.parametrize('variable, attribute, value', [
    ('TELEGRAM_TOKEN', 'token', ENV_TOKEN),
    ('CHANNEL_ID', 'chat_id', ENV_CHAT_ID),
], ids=['token', 'chat_id'])
def test_env_values_are_used_as_given(home, monkeypatch, variable, attribute, value):
    # Like explicit arguments, env values are not stripped; only file values are (editors add a trailing newline).
    monkeypatch.setenv(variable, ' {}\n'.format(value))

    auth = Auth()

    assert getattr(auth, attribute) == ' {}\n'.format(value)


# --- nothing found --------------------------------------------------------------------------------------------------

def test_nothing_found_gives_none_and_prints_info(home, capsys):
    auth = Auth()

    assert (auth.token, auth.chat_id) == (None, None)
    out = capsys.readouterr().out
    assert TOKEN_MISSING in out
    assert CHAT_ID_MISSING in out


def test_info_is_printed_only_for_the_missing_value(home, capsys):
    write_file(home, 'token', FILE_TOKEN)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (FILE_TOKEN, None)
    out = capsys.readouterr().out
    assert TOKEN_MISSING not in out
    assert CHAT_ID_MISSING in out
