# -*- coding: utf-8 -*-
"""
Unit tests of telegram.utils.log: log(), the one function that prints the lines of the package, echo(),
which prints a message as it is, and set_log_handler(), which gives the lines to a callable instead.

A line is printed as rich.text.Text (no markup, no emoji codes) through a new _LogConsole, without wrapping,
with an ASCII builtins.print as the fallback. Nothing may raise out of log() or echo(): the tests give them
a stdout that is closed, that raises BrokenPipeError, OSError or ValueError, and no stdout at all.

The last part checks the lines that Telegram() prints at its start (Auth, ProxyFile, ProxyChecker) on such
a stdout and with a handler. The real home is not used and no request is made.
"""
import builtins
import contextlib
import importlib
import io
import json
import logging
import os
import sys

import pytest
from requests import exceptions as rexc
from rich.console import Console
from rich.live import Live

import telegram
from conftest import TOKEN, CHAT_ID, REAL_GET_PROXIES
from telegram import Proxy, ProxyFile, Telegram, set_log_handler
from telegram.Send.tools import TelegramRequests
from telegram.utils.log import echo, log

log_module = importlib.import_module('telegram.utils.log')
auth_module = importlib.import_module('telegram.Auth.Auth')
proxy_checker_module = importlib.import_module('telegram.Proxy.ProxyChecker')

LITERAL_TEXTS = [
    pytest.param('|WARNING| plain line', id='plain'),
    pytest.param('|WARNING| [bold]not bold[/bold] [name] [/]', id='markup'),
    pytest.param('wrong file id :x: :thumbs_up: :smiley:', id='emoji codes'),
    pytest.param('no such folder C:\\reports\\', id='trailing backslash'),
    pytest.param('two trailing backslashes \\\\', id='two trailing backslashes'),
    pytest.param('\\[escaped] [link=http://example.com]x[/link] [/default/]', id='escaped markup and a link'),
    pytest.param('x' * 1000, id='a line longer than a terminal'),
    pytest.param(u'Отчёт 中文 😀 ✓', id='not ASCII'),
    pytest.param('', id='empty'),
]


@pytest.fixture(autouse=True)
def plain_console(monkeypatch):
    """
    Keeps rich from treating the captured output as a terminal: these variables would add ANSI codes to every line.
    A narrow console shows that no line is wrapped.
    """
    for name in ('FORCE_COLOR', 'TTY_COMPATIBLE', 'TTY_INTERACTIVE'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('COLUMNS', '20')


def failing(error):
    """
    A function that raises `error`: stands in for _LogConsole.print, _LogConsole itself, builtins.print or a handler.
    """
    def _fail(*args, **kwargs):
        raise error

    return _fail


def ascii_escaped(text):
    return text.encode('ascii', 'backslashreplace').decode('ascii')


class BrokenPipeStdout(object):
    """
    stdout whose reader has gone, as after `script | head -1` on Linux: write() and flush() raise BrokenPipeError.

    fileno() is a file of the test: rich's default reaction to a broken pipe (dup2 of devnull onto
    sys.stdout.fileno(), then SystemExit) could not touch the real stdout even if _LogConsole lost its override.
    """
    encoding = 'utf-8'

    def __init__(self, fd):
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


class RaisingStdout(object):
    """
    stdout whose every write raises `error`.
    """
    encoding = 'utf-8'

    def __init__(self, error):
        self.error = error
        self.writes = []

    def write(self, text):
        self.writes.append(text)
        raise self.error

    def flush(self):
        pass

    def isatty(self):
        return False


class MisreportedStdout(object):
    """
    stdout that reports utf-8 but writes cp1251 strictly, like a console whose code page is not the encoding
    Python was told: log() cannot escape what it cannot encode in advance, so the write itself fails.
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

    def lines(self):
        return self.raw.decode('cp1251').splitlines()


class ProxiedStdout(io.StringIO):
    """
    stdout as a rich Live or Progress display leaves it: a proxy that prints the lines above the display.
    """
    rich_proxied_file = object()


class ColorLogConsole(log_module._LogConsole):
    """
    _LogConsole on a color terminal: the style of a line shows in the output as ANSI codes.
    """

    def __init__(self, **kwargs):
        super(ColorLogConsole, self).__init__(
            force_terminal=True, color_system='standard', legacy_windows=False, no_color=False, **kwargs
        )


def closed_stdout():
    """
    :return: A stdout that was closed: every write raises ValueError.
    """
    stdout = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')
    stdout.close()
    return stdout


def cp1251_stdout():
    """
    :return: (the bytes written, a stdout that encodes cp1251 strictly), like a Windows console with code page 1251.
    """
    raw = io.BytesIO()
    return raw, io.TextIOWrapper(raw, encoding='cp1251', errors='strict', newline='\n', write_through=True)


# Every stdout on which a print fails, but for the broken pipe: (name, factory)
BAD_STDOUTS = [
    pytest.param(closed_stdout, id='closed'),
    pytest.param(lambda: RaisingStdout(OSError(22, 'Invalid argument')), id='OSError'),
    pytest.param(lambda: RaisingStdout(ValueError('I/O operation on closed file.')), id='ValueError'),
    pytest.param(lambda: RaisingStdout(UnicodeEncodeError('charmap', u'Ё', 0, 1, 'undefined')), id='Unicode'),
    pytest.param(lambda: RaisingStdout(RuntimeError('reentrant call')), id='RuntimeError'),
    pytest.param(lambda: None, id='no stdout'),
]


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
    original = log_module._LogConsole.on_broken_pipe

    def spy(self):
        calls.append(self)
        return original(self)

    monkeypatch.setattr(log_module._LogConsole, 'on_broken_pipe', spy)
    return calls


def output(capsys):
    captured = capsys.readouterr()
    return captured.out, captured.err


# log(): the text

@pytest.mark.parametrize('text', LITERAL_TEXTS)
@pytest.mark.parametrize('style', ['default', None, '', 'bold blue'])
def test_log_prints_text_literally_on_one_line(capsys, text, style):
    if style == 'default':
        log(text)
    else:
        log(text, style=style)

    assert output(capsys) == (text + '\n', '')


@pytest.mark.parametrize('text, expected', [
    pytest.param(u'surrogate \ud800 here', 'surrogate \\ud800 here', id='lone surrogate'),
    pytest.param(12345, '12345', id='not a str'),
    pytest.param(None, 'None', id='None'),
    pytest.param(ValueError(u'ошибка'), u'ошибка', id='an exception'),
])
def test_log_prints_any_text(capsys, text, expected):
    log(text)

    assert output(capsys) == (expected + '\n', '')


def test_log_returns_none(capsys):
    assert log('line') is None
    assert echo('line') is None
    assert set_log_handler(None) is None


def test_log_style_is_red_by_default_and_can_be_changed_or_dropped(monkeypatch, capsys):
    monkeypatch.setattr(log_module, '_LogConsole', ColorLogConsole)

    log('|WARNING| a [b]warning[/b]')
    log('|INFO| done', style='green')
    log('a plain [b]line[/b] :x:', style=None)
    log('an empty style', style='')
    log('positional style', 'cyan')

    assert output(capsys) == (
        '\x1b[31m|WARNING| a [b]warning[/b]\x1b[0m\n'
        '\x1b[32m|INFO| done\x1b[0m\n'
        'a plain [b]line[/b] :x:\n'
        'an empty style\n'
        '\x1b[36mpositional style\x1b[0m\n',
        ''
    )


# log(): a stdout that cannot encode the text

def test_text_that_stdout_cannot_encode_is_escaped(monkeypatch):
    raw, stdout = cp1251_stdout()
    monkeypatch.setattr(sys, 'stdout', stdout)

    log(u'Отчёт 中文 😀 ✓')
    log(u'Следующая строка')

    assert raw.getvalue().decode('cp1251') == u'Отчёт \\u4e2d\\u6587 \\U0001f600 \\u2713\nСледующая строка\n'


def test_failed_write_does_not_break_the_next_line(monkeypatch):
    """
    rich's global print keeps a line it failed to write in its buffer, and every later print fails on it again.
    log() uses a new console for every line: after a failed write the next line is printed by rich, once.
    """
    stdout = MisreportedStdout()
    monkeypatch.setattr(sys, 'stdout', stdout)

    log(u'Соединение разорвано 中文 😀')
    log(u'чат не найден')

    assert stdout.lines() == [
        ascii_escaped(u'Соединение разорвано 中文 😀'),  # The write of rich failed: the ASCII fallback
        u'чат не найден',  # Printed by rich: the fallback would have escaped the Cyrillic text
    ]


# log(): a broken pipe, a closed stdout, no stdout

def test_broken_pipe_stdout_does_not_exit_or_raise(monkeypatch, broken_stdout, broken_pipe_calls):
    monkeypatch.setattr(sys, 'stdout', broken_stdout)

    try:
        log('first line')
        log('second line', style=None)
    except SystemExit as e:  # rich's own reaction to a broken pipe
        pytest.fail('log() raised SystemExit({}) on a broken pipe'.format(e.code))

    assert broken_stdout.writes == ['first line\n', 'second line\n']  # Every line was tried once
    assert len(broken_pipe_calls) == 2


def test_line_after_broken_pipe_is_printed(monkeypatch, capsys, broken_stdout, broken_pipe_calls):
    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stdout', broken_stdout)
        log('to the broken pipe')

    log('to the working stdout')

    assert broken_stdout.writes == ['to the broken pipe\n']
    assert len(broken_pipe_calls) == 1
    assert output(capsys) == ('to the working stdout\n', '')


def test_closed_pipe_stdout_does_not_raise(monkeypatch):
    """
    A real pipe whose reader is closed: a write raises BrokenPipeError on POSIX and OSError(EINVAL) on Windows.
    """
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    stdout = io.TextIOWrapper(io.FileIO(write_fd, 'w'), encoding='utf-8', write_through=True)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(sys, 'stdout', stdout)
            log('nobody reads this')
            echo('nor this')
    except SystemExit as e:
        pytest.fail('log() raised SystemExit({}) on a closed pipe'.format(e.code))
    finally:
        with contextlib.suppress(OSError, ValueError):
            stdout.close()


@pytest.mark.parametrize('make_stdout', BAD_STDOUTS)
def test_failing_stdout_does_not_raise(monkeypatch, capsys, make_stdout):
    stdout = make_stdout()

    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stdout', stdout)
        log(u'|WARNING| строка [bold]1[/bold]')
        log('|INFO| line 2', style='cyan')

    log('to the working stdout')

    if isinstance(stdout, RaisingStdout):
        assert stdout.writes[0] == u'|WARNING| строка [bold]1[/bold]\n'
    assert output(capsys) == ('to the working stdout\n', '')


@pytest.mark.parametrize('make_stderr', BAD_STDOUTS)
def test_failing_stderr_does_not_raise(monkeypatch, capsys, make_stderr):
    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stderr', make_stderr())
        log('|DELETE WARNING| line', stderr=True)

    log('to the working stderr', stderr=True)

    assert output(capsys) == ('', 'to the working stderr\n')


# log(): a console that fails, the ASCII fallback

CONSOLE_ERRORS = [
    pytest.param(UnicodeEncodeError('charmap', u'Соединение', 0, 1, 'character maps to <undefined>'), id='Unicode'),
    pytest.param(OSError(22, 'Invalid argument'), id='OSError'),
    pytest.param(ValueError('I/O operation on closed file.'), id='ValueError'),
    pytest.param(RuntimeError('reentrant call'), id='RuntimeError'),
]


def break_console(monkeypatch, where, error):
    """
    Makes the rich output of log() fail: its print(), or the creation of the console.
    """
    if where == 'print':
        monkeypatch.setattr(log_module._LogConsole, 'print', failing(error))
    else:
        monkeypatch.setattr(log_module, '_LogConsole', failing(error))


@pytest.mark.parametrize('where', ['print', 'console'])
@pytest.mark.parametrize('error', CONSOLE_ERRORS)
def test_failing_console_falls_back_to_ascii_text(monkeypatch, capsys, where, error):
    break_console(monkeypatch, where, error)

    log(u'Соединение разорвано ✗ [name] :x: C:\\reports\\')
    log('second line', stderr=True)

    out, err = output(capsys)
    assert out == ascii_escaped(u'Соединение разорвано ✗ [name] :x: C:\\reports\\') + '\n'
    assert err == 'second line\n'


@pytest.mark.parametrize('where', ['print', 'console'])
@pytest.mark.parametrize('error', CONSOLE_ERRORS)
def test_failing_console_and_builtin_print_do_not_raise(monkeypatch, capsys, where, error):
    break_console(monkeypatch, where, UnicodeEncodeError('charmap', u'С', 0, 1, 'no'))

    with monkeypatch.context() as patch:
        patch.setattr(builtins, 'print', failing(error))
        log(u'Соединение разорвано')
        log(u'Соединение разорвано', stderr=True)

    assert output(capsys) == ('', '')


def test_failing_console_without_stderr_does_not_print_the_line_to_stdout(monkeypatch, capsys):
    """
    print(text, file=None) writes to stdout: a line for stderr must not land there when there is no stderr.
    """
    break_console(monkeypatch, 'print', OSError(22, 'Invalid argument'))

    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stderr', None)
        log('|DELETE WARNING| line', stderr=True)

    assert output(capsys) == ('', '')


@pytest.mark.parametrize('error', [KeyboardInterrupt(), SystemExit(3)], ids=['KeyboardInterrupt', 'SystemExit'])
def test_interrupt_while_printing_is_not_swallowed(monkeypatch, error):
    monkeypatch.setattr(log_module._LogConsole, 'print', failing(error))

    with pytest.raises(type(error)):
        log('line')


# log(): the stdout of a rich Live display

def test_log_prints_through_the_stdout_of_a_rich_live_display(monkeypatch):
    stdout = ProxiedStdout()
    monkeypatch.setattr(sys, 'stdout', stdout)
    monkeypatch.setattr(log_module, '_LogConsole', failing(AssertionError('a second console was made')))

    log('|WARNING| [bold]line[/bold] :x:\r')

    assert stdout.getvalue() == '|WARNING| [bold]line[/bold] :x:\n'


def test_log_prints_to_the_proxied_stderr_of_a_rich_live_display(monkeypatch, capsys):
    stderr = ProxiedStdout()
    monkeypatch.setattr(sys, 'stderr', stderr)
    monkeypatch.setattr(log_module, '_LogConsole', failing(AssertionError('a second console was made')))

    log('|DELETE WARNING| line', stderr=True)

    assert stderr.getvalue() == '|DELETE WARNING| line\n'
    assert capsys.readouterr().out == ''


def test_log_line_with_carriage_returns_is_printed_under_a_rich_live_display():
    """
    A real rich Live display: its stdout proxy keeps of every line only what follows the last carriage return,
    and the error pages of nginx have CRLF line ends.
    """
    shown = io.StringIO()
    console = Console(file=shown, force_terminal=True, width=200, color_system=None)

    with Live('sending', console=console, auto_refresh=False):
        assert getattr(sys.stdout, 'rich_proxied_file', None) is not None
        log('HTTP 502: <html>\r\n<head><title>502 Bad Gateway</title></head>\r\n</html>\r')

    for line in ('HTTP 502: <html>', '<head><title>502 Bad Gateway</title></head>', '</html>'):
        assert line in shown.getvalue()


# log(): stderr

@pytest.mark.parametrize('text', LITERAL_TEXTS)
def test_log_to_stderr_prints_text_literally_to_stderr_only(capsys, text):
    log(text, stderr=True)

    assert output(capsys) == ('', text + '\n')


def test_log_to_stderr_keeps_the_style(monkeypatch, capsys):
    monkeypatch.setattr(log_module, '_LogConsole', ColorLogConsole)

    log('|DELETE ERROR| red', stderr=True)
    log('|DELETE WARNING| bold red', style='bold red', stderr=True)

    assert output(capsys) == ('', '\x1b[31m|DELETE ERROR| red\x1b[0m\n\x1b[1;31m|DELETE WARNING| bold red\x1b[0m\n')


def test_log_to_stderr_escapes_for_the_encoding_of_stderr(monkeypatch, capsys):
    raw, stderr = cp1251_stdout()
    monkeypatch.setattr(sys, 'stderr', stderr)

    log(u'Отчёт 中文', stderr=True)

    assert raw.getvalue().decode('cp1251') == u'Отчёт \\u4e2d\\u6587\n'
    assert capsys.readouterr().out == ''


# set_log_handler

def test_handler_gets_the_lines_instead_of_stdout_and_stderr(capsys):
    received = []
    set_log_handler(received.append)

    log(u'|WARNING| [bold]line[/bold] :x: Ёж 😀 \ud800')
    log(12345, style=None)
    log('to stderr', style='bold red', stderr=True)

    assert received == [u'|WARNING| [bold]line[/bold] :x: Ёж 😀 \ud800', '12345', 'to stderr']
    assert [type(line) for line in received] == [str, str, str]
    assert output(capsys) == ('', '')


def test_handler_is_set_through_the_package(capsys):
    received = []
    telegram.set_log_handler(received.append)

    log('line')

    assert telegram.set_log_handler is log_module.set_log_handler
    assert received == ['line']
    assert output(capsys) == ('', '')


def test_handler_can_be_a_method_of_a_logger(caplog, capsys):
    set_log_handler(logging.getLogger('telegram-tests').warning)

    with caplog.at_level(logging.WARNING, logger='telegram-tests'):
        log('|WARNING| Unable to send %s: 100%% [red]')

    assert [(record.name, record.getMessage()) for record in caplog.records] == [
        ('telegram-tests', '|WARNING| Unable to send %s: 100%% [red]')
    ]
    assert output(capsys) == ('', '')


def test_handler_does_not_touch_stdout(monkeypatch):
    received = []
    set_log_handler(received.append)
    stdout = RaisingStdout(AssertionError('stdout was written to'))
    monkeypatch.setattr(log_module, '_LogConsole', failing(AssertionError('a console was made')))

    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stdout', stdout)
        patch.setattr(sys, 'stderr', None)
        log('first')
        log('second', stderr=True)

    assert received == ['first', 'second']
    assert stdout.writes == []


@pytest.mark.parametrize('error', [
    RuntimeError('handler failed'), ValueError('I/O operation on closed file.'), OSError(28, 'No space left on device'),
    TypeError('takes 0 positional arguments'), UnicodeEncodeError('charmap', u'Ё', 0, 1, 'undefined'),
], ids=lambda error: type(error).__name__)
def test_handler_that_raises_is_swallowed_and_the_line_is_not_printed(capsys, error):
    calls = []

    def handler(line):
        calls.append(line)
        raise error

    set_log_handler(handler)

    log('first')
    log('second', stderr=True)

    assert calls == ['first', 'second']  # The handler stays set after it failed
    assert output(capsys) == ('', '')


def test_handler_with_a_wrong_signature_is_swallowed(capsys):
    set_log_handler(lambda: None)

    log('line')

    assert output(capsys) == ('', '')


@pytest.mark.parametrize('error', [KeyboardInterrupt(), SystemExit(3)], ids=['KeyboardInterrupt', 'SystemExit'])
def test_interrupt_in_the_handler_is_not_swallowed(error):
    set_log_handler(failing(error))

    with pytest.raises(type(error)):
        log('line')


def test_handler_none_puts_the_default_output_back(capsys):
    received = []
    set_log_handler(received.append)
    log('to the handler')
    set_log_handler(None)

    log('to stdout')
    log('to stderr', stderr=True)

    assert received == ['to the handler']
    assert output(capsys) == ('to stdout\n', 'to stderr\n')


def test_new_handler_replaces_the_old_one(capsys):
    first, second = [], []
    set_log_handler(first.append)
    set_log_handler(second.append)

    log('line')

    assert (first, second) == ([], ['line'])


@pytest.mark.parametrize('handler', ['run.log', 5, True, [], object()], ids=['str', 'int', 'True', 'list', 'object'])
def test_set_log_handler_rejects_what_cannot_be_called(capsys, handler):
    received = []
    set_log_handler(received.append)

    with pytest.raises(TypeError, match='handler must be a callable or None'):
        set_log_handler(handler)

    log('line')

    assert received == ['line']  # The handler that was set before stays
    assert output(capsys) == ('', '')


def test_handler_does_not_get_the_echo(capsys):
    received = []
    set_log_handler(received.append)

    echo('the message itself')

    assert received == []
    assert output(capsys) == ('the message itself\n', '')


# echo()

def test_echo_prints_the_text_as_it_is(capsys):
    """
    The echo is what the builtin print writes: rich would expand the tabs and drop CR, BEL, BS, VT and FF.
    """
    text = 'name\tresult\r\nfile.docx\tpassed\x07\x08\x0b\x0c end   [bold]x[/bold] :x: ' + 'x' * 1000

    echo(text)

    assert output(capsys) == (text + '\n', '')


@pytest.mark.parametrize('text, expected', [
    pytest.param(u'surrogate \ud800 here', 'surrogate \\ud800 here', id='lone surrogate'),
    pytest.param(12345, '12345', id='not a str'),
    pytest.param(None, 'None', id='None'),
])
def test_echo_prints_any_text(capsys, text, expected):
    echo(text)

    assert output(capsys) == (expected + '\n', '')


def test_echo_escapes_what_stdout_cannot_encode(monkeypatch):
    raw, stdout = cp1251_stdout()
    monkeypatch.setattr(sys, 'stdout', stdout)

    echo(u'Отчёт\t中文 😀')

    assert raw.getvalue().decode('cp1251') == u'Отчёт\t\\u4e2d\\u6587 \\U0001f600\n'


def test_echo_falls_back_to_ascii_print(monkeypatch, capsys):
    real_print = builtins.print
    printed = []

    def _print(*args, **kwargs):
        printed.append(args)
        if len(printed) == 1:  # stdout reports an encoding it does not have: the text as it is cannot be written
            raise UnicodeEncodeError('charmap', u'Ё', 0, 1, 'undefined')
        return real_print(*args, **kwargs)

    text = u'Отчёт ✅ [bold]готов[/bold]'

    with monkeypatch.context() as patch:
        patch.setattr(builtins, 'print', _print)
        echo(text)

    assert printed == [(text,), (ascii_escaped(text),)]
    assert output(capsys) == (ascii_escaped(text) + '\n', '')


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


def test_echo_is_not_printed_again_after_an_error_of_stdout(monkeypatch):
    """
    The text is in the buffer of stdout when the write fails: a second print would put it there twice.
    """
    raw = FailsOnce()
    stdout = io.TextIOWrapper(io.BufferedWriter(raw), encoding='utf-8', line_buffering=True)

    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stdout', stdout)
        echo('report line 1')
        stdout.flush()

    assert raw.written.count(b'report line 1') == 1


def test_echo_makes_one_print_after_an_os_error(monkeypatch, capsys):
    printed = []

    def _print(*args, **kwargs):
        printed.append(args)
        raise OSError(22, 'Invalid argument')

    with monkeypatch.context() as patch:
        patch.setattr(builtins, 'print', _print)
        echo(u'Отчёт')

    assert printed == [(u'Отчёт',)]
    assert output(capsys) == ('', '')


@pytest.mark.parametrize('error', [
    ValueError('I/O operation on closed file.'), RuntimeError('reentrant call'), BrokenPipeError(32, 'Broken pipe'),
    UnicodeEncodeError('charmap', u'Ё', 0, 1, 'undefined'),
], ids=lambda error: type(error).__name__)
def test_echo_with_failing_print_does_not_raise(monkeypatch, capsys, error):
    with monkeypatch.context() as patch:
        patch.setattr(builtins, 'print', failing(error))
        echo(u'Отчёт')

    assert output(capsys) == ('', '')


@pytest.mark.parametrize('make_stdout', BAD_STDOUTS)
def test_echo_on_failing_stdout_does_not_raise(monkeypatch, capsys, make_stdout):
    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stdout', make_stdout())
        echo(u'Отчёт 1')

    echo('to the working stdout')

    assert output(capsys) == ('to the working stdout\n', '')


def test_echo_on_broken_pipe_does_not_raise(monkeypatch, broken_stdout):
    monkeypatch.setattr(sys, 'stdout', broken_stdout)

    echo('nobody reads this')

    assert broken_stdout.writes == ['nobody reads this']  # No second print after an error of stdout


def test_interrupt_while_echoing_is_not_swallowed(monkeypatch):
    monkeypatch.setattr(builtins, 'print', failing(KeyboardInterrupt()))

    with pytest.raises(KeyboardInterrupt):
        echo('line')


# The lines of Telegram() at its start: Auth, ProxyFile and ProxyChecker print through log()

@pytest.fixture
def start(tmp_path, monkeypatch):
    """
    Prepares a Telegram() that prints every kind of line of its start: there is no token and no chat id,
    the proxy file that is asked for does not exist, and the proxy of the default file does not answer.

    :return: (a function that makes the Telegram object, the lines it prints).
    """
    home = tmp_path / 'home'
    default_file = home / '.telegram' / 'proxy.json'
    default_file.parent.mkdir(parents=True)
    default_file.write_text(
        json.dumps({'login': 'user', 'password': 'Pr0xy-S3cret', 'ip': '10.0.0.1', 'port': '3128'}), encoding='utf-8'
    )
    missing = str(tmp_path / 'missing.json')
    monkeypatch.delenv('TELEGRAM_TOKEN', raising=False)
    monkeypatch.delenv('CHANNEL_ID', raising=False)
    monkeypatch.setattr(auth_module, 'expanduser', lambda path: str(home) if path == '~' else path)
    monkeypatch.setattr(ProxyFile, '_default_proxy_file', str(default_file))
    monkeypatch.setattr(TelegramRequests, '_get_proxies', REAL_GET_PROXIES)
    monkeypatch.setattr(proxy_checker_module, 'post', failing(rexc.ConnectionError('proxy refused')))
    expected = [
        '|INFO| Telegram token is not set: pass token=..., or use the file {} or the variable TELEGRAM_TOKEN'.format(
            home / '.telegram' / 'token'
        ),
        '|INFO| Telegram chat id is not set: pass chat_id=..., or use the file {} or the variable CHANNEL_ID'.format(
            home / '.telegram' / 'chat'
        ),
        '|WARNING| Proxy configuration file not found: {}. The default file is used: {}'.format(missing, default_file),
        '|WARNING| Unable to access the proxy server (ConnectionError). '
        'Requests go without the proxy until it answers.',
    ]

    def _make():
        ProxyFile._reported.clear()
        proxy_checker_module.ProxyChecker._failed_checks.clear()
        return Telegram(proxy_file=missing)

    return _make, expected


def assert_started_without_proxy_and_credentials(tg):
    assert tg.requests.proxies == {}
    assert (tg.requests.auth.token, tg.requests.auth.chat_id) == (None, None)


def test_telegram_prints_the_lines_of_its_start(start, capsys):
    make, expected = start

    assert_started_without_proxy_and_credentials(make())

    captured = capsys.readouterr()
    assert sorted(captured.out.splitlines()) == sorted(expected)
    assert captured.err == ''


def test_telegram_on_broken_pipe_stdout_does_not_exit_or_raise(start, monkeypatch, broken_stdout, broken_pipe_calls):
    make, expected = start
    monkeypatch.setattr(sys, 'stdout', broken_stdout)

    try:
        tg = make()
        again = make()
    except SystemExit as e:
        pytest.fail('Telegram() raised SystemExit({}) on a broken pipe'.format(e.code))

    assert_started_without_proxy_and_credentials(tg)
    assert_started_without_proxy_and_credentials(again)
    assert sorted(broken_stdout.writes) == sorted([line + '\n' for line in expected] * 2)
    assert len(broken_pipe_calls) == 2 * len(expected)


@pytest.mark.parametrize('make_stdout', BAD_STDOUTS)
def test_telegram_on_failing_stdout_does_not_raise(start, monkeypatch, capsys, make_stdout):
    make, expected = start

    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stdout', make_stdout())
        tg = make()
        again = make()  # Nothing was left half done by the first one

    assert_started_without_proxy_and_credentials(tg)
    assert_started_without_proxy_and_credentials(again)
    assert output(capsys) == ('', '')


def test_telegram_with_proxy_object_on_failing_stdout_does_not_raise(start, monkeypatch, broken_stdout):
    monkeypatch.setattr(sys, 'stdout', broken_stdout)

    tg = Telegram(TOKEN, CHAT_ID, proxy=Proxy('user', 'Pr0xy-S3cret', '10.0.0.1', '3128'))

    assert tg.requests.proxies == {}
    assert broken_stdout.writes == [
        '|WARNING| Unable to access the proxy server (ConnectionError). '
        'Requests go without the proxy until it answers.\n'
    ]


def test_lines_of_the_start_go_to_the_handler(start, capsys):
    make, expected = start
    received = []
    set_log_handler(received.append)

    assert_started_without_proxy_and_credentials(make())

    assert sorted(received) == sorted(expected)
    assert output(capsys) == ('', '')


def test_handler_that_raises_does_not_break_the_start(start, capsys):
    make, expected = start
    calls = []

    def handler(line):
        calls.append(line)
        raise RuntimeError('handler failed')

    set_log_handler(handler)

    assert_started_without_proxy_and_credentials(make())

    assert sorted(calls) == sorted(expected)
    assert output(capsys) == ('', '')


def test_lines_of_the_start_do_not_show_the_proxy_password(start, capsys):
    make, _ = start

    make()

    out = capsys.readouterr().out
    assert 'Pr0xy-S3cret' not in out and '10.0.0.1' not in out
