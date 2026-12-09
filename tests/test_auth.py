# -*- coding: utf-8 -*-
"""
Unit tests of telegram.Auth.Auth: where the bot token and the chat id come from.

Order of sources for each value: explicit argument, then <home>/.telegram/token (chat),
then the environment variable TELEGRAM_TOKEN (CHANNEL_ID), else None with an info line that names the three.
A file may be in UTF-8 or in UTF-16 with a byte order mark; an empty or unreadable file counts as missing.
The real home directory and the real environment are never used.
"""
import codecs
import importlib
import io
from os.path import join

import pytest

from telegram.Auth import Auth

auth_module = importlib.import_module('telegram.Auth.Auth')
log_module = importlib.import_module('telegram.utils.log')

FILE_TOKEN = '123456789:FILE-token_value'
FILE_CHAT_ID = '-1001111111111'
ENV_TOKEN = '987654321:ENV-token_value'
ENV_CHAT_ID = '-1002222222222'
ARG_TOKEN = '555555555:ARG-token_value'
ARG_CHAT_ID = '-1003333333333'

UTF8_BOM = codecs.BOM_UTF8


@pytest.fixture(autouse=True)
def plain_console(monkeypatch):
    """
    Keeps rich from treating the captured output as a terminal: these variables would add ANSI codes to every line.
    """
    for name in ('FORCE_COLOR', 'TTY_COMPATIBLE', 'TTY_INTERACTIVE'):
        monkeypatch.delenv(name, raising=False)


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


def token_missing(home_dir):
    return '|INFO| Telegram token is not set: pass token=..., or use the file {} or the variable TELEGRAM_TOKEN'.format(
        join(str(home_dir), '.telegram', 'token')
    )


def chat_id_missing(home_dir):
    return '|INFO| Telegram chat id is not set: pass chat_id=..., or use the file {} or the variable CHANNEL_ID'.format(
        join(str(home_dir), '.telegram', 'chat')
    )


def unreadable(home_dir, name, kind):
    return '|WARNING| Unable to read the file {}: {}'.format(join(str(home_dir), '.telegram', name), kind)


def lines(capsys):
    """
    The exact lines printed to stdout: log() does not wrap, so every message is one line. Nothing goes to stderr.
    """
    captured = capsys.readouterr()
    assert captured.err == ''
    return captured.out.splitlines()


def failing_open(error):
    """
    Stands in for the open of Auth: raises `error`.
    """
    def _open(*args, **kwargs):
        raise error

    return _open


def utf16_le(text):
    """
    What `"text" > file` of Windows PowerShell 5.1 writes: UTF-16 LE with a byte order mark and a CRLF.
    """
    return codecs.BOM_UTF16_LE + (text + '\r\n').encode('utf-16-le')


def utf16_be(text):
    return codecs.BOM_UTF16_BE + (text + '\n').encode('utf-16-be')


# --- explicit arguments ---------------------------------------------------------------------------------------------

def test_explicit_token_and_chat_id_win_over_files_and_env(home, monkeypatch, capsys):
    write_credentials(home)
    set_env(monkeypatch)

    auth = Auth(token=ARG_TOKEN, chat_id=ARG_CHAT_ID)

    assert (auth.token, auth.chat_id) == (ARG_TOKEN, ARG_CHAT_ID)
    assert capsys.readouterr().out == ''


def test_explicit_values_do_not_read_credential_files(home, monkeypatch, capsys):
    write_credentials(home, token=b'\xa3\xff not utf-8', chat_id=b'\xa3\xff not utf-8')
    monkeypatch.setattr(auth_module, 'open', failing_open(AssertionError('a file was read')), raising=False)

    auth = Auth(token=ARG_TOKEN, chat_id=ARG_CHAT_ID)

    assert (auth.token, auth.chat_id) == (ARG_TOKEN, ARG_CHAT_ID)
    assert lines(capsys) == []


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
    assert lines(capsys) == [token_missing(home), chat_id_missing(home)]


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


def test_directories_named_token_and_chat_are_skipped_for_env(home, monkeypatch, capsys):
    (home / '.telegram' / 'token').mkdir(parents=True)
    (home / '.telegram' / 'chat').mkdir()
    set_env(monkeypatch)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (ENV_TOKEN, ENV_CHAT_ID)
    assert lines(capsys) == []


@pytest.mark.parametrize('content', [
    b'', b' \n', b'\r\n\t ', UTF8_BOM, UTF8_BOM + b'\r\n', codecs.BOM_UTF16_LE, utf16_le('  '),
], ids=['empty', 'blank', 'whitespace', 'bom-only', 'bom-and-newline', 'utf-16-bom-only', 'utf-16-blank'])
def test_blank_files_count_as_missing_and_env_is_used(home, monkeypatch, capsys, content):
    write_credentials(home, token=content, chat_id=content)
    set_env(monkeypatch)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (ENV_TOKEN, ENV_CHAT_ID)
    assert lines(capsys) == []


def test_blank_files_without_env_give_none_and_the_info_lines(home, capsys):
    write_credentials(home, token=' \n', chat_id='')

    auth = Auth()

    assert (auth.token, auth.chat_id) == (None, None)
    assert lines(capsys) == [token_missing(home), chat_id_missing(home)]


@pytest.mark.parametrize('encode', [utf16_le, utf16_be, lambda text: text.encode('utf-16')],
                         ids=['utf-16-le', 'utf-16-be', 'python-utf-16'])
def test_utf16_files_with_bom_are_read(home, monkeypatch, capsys, encode):
    """
    A file made with `"<token>" > token` in Windows PowerShell 5.1 made Auth() raise UnicodeDecodeError.
    """
    write_credentials(home, token=encode(FILE_TOKEN), chat_id=encode(FILE_CHAT_ID))
    set_env(monkeypatch)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (FILE_TOKEN, FILE_CHAT_ID)
    assert lines(capsys) == []


@pytest.mark.parametrize('name, value', [('token', FILE_TOKEN), ('chat', FILE_CHAT_ID)], ids=['token', 'chat'])
def test_utf8_bom_in_file_is_not_part_of_value(home, name, value):
    write_file(home, name, UTF8_BOM + value.encode('utf-8') + b'\r\n')

    auth = Auth()

    assert {'token': auth.token, 'chat': auth.chat_id}[name] == value


@pytest.mark.parametrize('encode', [lambda text: text.encode('utf-8'), utf16_le], ids=['utf-8', 'utf-16'])
def test_non_ascii_value_is_read(home, encode):
    write_file(home, 'chat', encode(u'@канал'))

    assert Auth(token=ARG_TOKEN).chat_id == u'@канал'


@pytest.mark.parametrize('content', [
    b'123456789:\xa3\xff-token',
    u'123456789:токен'.encode('cp1251'),
    codecs.BOM_UTF16_LE + b'1\x002\x003',
    codecs.BOM_UTF16_BE + b'\xd8\x00\x00\x31',
], ids=['not-utf-8', 'cp1251', 'utf-16-cut', 'utf-16-lone-surrogate'])
@pytest.mark.parametrize('name, attribute, variable, value', [
    ('token', 'token', 'TELEGRAM_TOKEN', ENV_TOKEN), ('chat', 'chat_id', 'CHANNEL_ID', ENV_CHAT_ID),
], ids=['token', 'chat'])
def test_file_that_cannot_be_decoded_prints_a_line_and_env_is_used(
        home, monkeypatch, capsys, content, name, attribute, variable, value
):
    write_file(home, name, content)
    monkeypatch.setenv(variable, value)

    auth = Auth(**{'chat_id' if name == 'token' else 'token': 'explicit'})

    assert getattr(auth, attribute) == value
    assert lines(capsys) == [unreadable(home, name, 'UnicodeDecodeError')]


def test_files_that_cannot_be_decoded_without_env_give_none(home, capsys):
    write_credentials(home, token=b'123456789:\xa3\xff-token', chat_id=codecs.BOM_UTF16_BE + b'\x00')

    auth = Auth()

    assert (auth.token, auth.chat_id) == (None, None)
    assert lines(capsys) == [
        unreadable(home, 'token', 'UnicodeDecodeError'), token_missing(home),
        unreadable(home, 'chat', 'UnicodeDecodeError'), chat_id_missing(home),
    ]


@pytest.mark.parametrize('error', [
    PermissionError(13, 'Permission denied'), OSError(5, 'Input/output error'), FileNotFoundError(2, 'No such file'),
], ids=lambda error: type(error).__name__)
def test_file_that_cannot_be_opened_prints_a_line_and_env_is_used(home, monkeypatch, capsys, error):
    write_credentials(home)
    set_env(monkeypatch)
    monkeypatch.setattr(auth_module, 'open', failing_open(error), raising=False)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (ENV_TOKEN, ENV_CHAT_ID)
    kind = type(error).__name__
    assert lines(capsys) == [unreadable(home, 'token', kind), unreadable(home, 'chat', kind)]


def test_file_that_fails_while_it_is_read_prints_a_line_and_env_is_used(home, monkeypatch, capsys):
    class FailingFile(io.BytesIO):
        def read(self, *args):
            raise OSError(5, 'Input/output error')

    write_credentials(home)
    set_env(monkeypatch)
    monkeypatch.setattr(auth_module, 'open', lambda *args, **kwargs: FailingFile(), raising=False)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (ENV_TOKEN, ENV_CHAT_ID)
    assert lines(capsys) == [unreadable(home, 'token', 'OSError'), unreadable(home, 'chat', 'OSError')]


def test_line_about_an_unreadable_file_does_not_show_its_content(home, capsys):
    write_file(home, 'token', b'123456789:SECRET-part\xff')

    assert Auth(chat_id=ARG_CHAT_ID).token is None
    out = capsys.readouterr().out
    assert 'SECRET' not in out and '123456789' not in out


def test_other_errors_of_reading_are_not_swallowed(home, monkeypatch):
    write_credentials(home)
    monkeypatch.setattr(auth_module, 'open', failing_open(KeyboardInterrupt()), raising=False)

    with pytest.raises(KeyboardInterrupt):
        Auth()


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
    assert lines(capsys) == [token_missing(home), chat_id_missing(home)]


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
    assert lines(capsys) == [token_missing(home), chat_id_missing(home)]


def test_info_lines_name_the_three_sources_of_each_value(home, capsys):
    Auth()

    token_line, chat_line = lines(capsys)
    for source in ('token=', join(str(home), '.telegram', 'token'), 'TELEGRAM_TOKEN'):
        assert source in token_line
    for source in ('chat_id=', join(str(home), '.telegram', 'chat'), 'CHANNEL_ID'):
        assert source in chat_line


def test_info_lines_have_no_markup_in_their_text(home, capsys):
    """
    The lines were printed with the builtin print: their rich markup '[cyan]' came out as text.
    """
    Auth()

    out = capsys.readouterr().out.replace(str(home), '')
    assert '[' not in out and ']' not in out


def test_info_is_printed_only_for_the_missing_value(home, capsys):
    write_file(home, 'token', FILE_TOKEN)

    auth = Auth()

    assert (auth.token, auth.chat_id) == (FILE_TOKEN, None)
    assert lines(capsys) == [chat_id_missing(home)]


def test_info_is_printed_on_every_construction(home, capsys):
    Auth(chat_id=ARG_CHAT_ID)
    Auth(chat_id=ARG_CHAT_ID)

    assert lines(capsys) == [token_missing(home)] * 2


def test_info_line_is_cyan_and_warning_line_is_red(home, clean_env, monkeypatch, capsys):
    class ColorLogConsole(log_module._LogConsole):
        def __init__(self, **kwargs):
            super(ColorLogConsole, self).__init__(
                force_terminal=True, color_system='standard', legacy_windows=False, no_color=False, **kwargs
            )

    monkeypatch.setattr(log_module, '_LogConsole', ColorLogConsole)
    write_file(home, 'token', b'123456789:\xa3\xff-token')

    Auth(chat_id=ARG_CHAT_ID)

    assert capsys.readouterr().out == (
        '\x1b[31m' + unreadable(home, 'token', 'UnicodeDecodeError') + '\x1b[0m\n'
        '\x1b[36m' + token_missing(home) + '\x1b[0m\n'
    )
