# -*- coding: utf-8 -*-
"""
Keeps the README and the docstrings true: the numbers of the README are the ones of the code, its list of
parameters is the signature of Telegram, its examples compile and import only what the package exports.
"""
import ast
import importlib
import inspect
import re
import tempfile
from pathlib import Path

import pytest

import telegram
from conftest import TOKEN, CHAT_ID
from telegram import Config, Telegram, set_log_handler

request_module = importlib.import_module('telegram.Send.tools.telegram_request')
media_group_module = importlib.import_module('telegram.Send.MediaGroup')

README = (Path(__file__).resolve().parent.parent / 'README.md').read_text(encoding='utf-8')
# The README as one line: a sentence is found wherever its lines are broken
TEXT = ' '.join(README.split())
PYTHON_BLOCKS = re.findall(r'^```python\n(.*?)^```$', README, flags=re.DOTALL | re.MULTILINE)
PARAMETERS = inspect.signature(Telegram.__init__).parameters
CONNECT_TIMEOUT, READ_TIMEOUT = Config.REQUEST_TIMEOUT
MAX_LINE_LENGTH = 80  # The default of the line length rule of markdownlint, MD013


def default(name: str):
    return PARAMETERS[name].default


def get_parameters_block() -> str:
    """
    Returns the example of the README that lists every parameter of Telegram with its default.
    """
    blocks = [block for block in PYTHON_BLOCKS if block.startswith('Telegram(\n')]
    assert len(blocks) == 1, 'the README must have one block that starts with "Telegram("'
    return blocks[0]


def test_readme_has_python_examples():
    assert len(PYTHON_BLOCKS) >= 6


@pytest.mark.parametrize('number', range(len(PYTHON_BLOCKS)))
def test_readme_python_example_compiles(number):
    compile(PYTHON_BLOCKS[number], f"README.md, python block {number + 1}", 'exec')


def test_readme_examples_import_only_what_the_package_exports():
    """
    The package has subpackages with the names of its classes (telegram.Proxy): what an example imports
    must be the class or the function, which can be called, not a module.
    """
    imported = [
        alias.name
        for block in PYTHON_BLOCKS
        for node in ast.walk(ast.parse(block))
        if isinstance(node, ast.ImportFrom) and node.module == 'telegram'
        for alias in node.names
    ]

    assert {'Telegram', 'Proxy', 'set_log_handler'} <= set(imported)
    assert [name for name in imported if not callable(getattr(telegram, name, None))] == []


def test_readme_lists_every_parameter_of_telegram_in_the_order_of_the_signature():
    call = ast.parse(get_parameters_block()).body[0].value

    assert [keyword.arg for keyword in call.keywords] == [name for name in PARAMETERS if name != 'self']
    assert call.args == []


def test_readme_gives_the_defaults_of_the_parameters_of_telegram():
    call = ast.parse(get_parameters_block()).body[0].value
    defaults = {}

    for keyword in call.keywords:
        if isinstance(keyword.value, ast.Constant):
            defaults[keyword.arg] = keyword.value.value
        else:
            assert ast.unparse(keyword.value) == 'gettempdir()'
            defaults[keyword.arg] = tempfile.gettempdir()

    assert defaults == {name: parameter.default for name, parameter in PARAMETERS.items() if name != 'self'}


@pytest.mark.parametrize('name, value', [
    ('timeout', Config.REQUEST_TIMEOUT),
    ('max_send_time', Config.MAX_SEND_TIME),
    ('api_host', Config.API_HOST),
])
def test_readme_gives_the_value_behind_a_default_of_none(name, value):
    """
    The comment of a parameter whose default is None tells the value that is used for it.
    """
    comments = dict(re.findall(r'^\s*(\w+)=None,?\s+# (.+)$', get_parameters_block(), flags=re.MULTILINE))

    assert default(name) is None
    assert ast.literal_eval(comments[name]) == value


@pytest.mark.parametrize('sentence', [
    f"`parse_mode='{Config.DEFAULT_PARSE_MOD}'` by default",
    f"A message longer than {Config.MAX_MESSAGE_LENGTH} characters is sent as the document `message.txt`",
    f"with its first {Config.MAX_CAPTCHA_LENGTH} characters as a plain text caption",
    f"A caption longer than {Config.MAX_CAPTCHA_LENGTH} characters is cut",
    f"so is a file larger than {Config.MAX_DOCUMENT_SIZE // 10 ** 6} MB.",
    f"An archive that is still larger than {Config.MAX_DOCUMENT_SIZE // 10 ** 6} MB is sent anyway",
    (
        f"With the other media types a directory and a file larger than {Config.MAX_DOCUMENT_SIZE // 10 ** 6} MB "
        f"are skipped"
    ),
    (
        f"a chunk has at most {Config.MAX_MEDIA_GROUP_LENGTH} files "
        f"and at most {Config.MAX_MEDIA_GROUP_SIZE // 10 ** 6} MB"
    ),
    f"one request through it to `{Config.API_HOST}`, with timeouts of {Config.PROXY_CHECK_TIMEOUT[0]} seconds",
    f"a check that failed is repeated at most once in {Config.PROXY_RECHECK_TIME} seconds",
    f"a `(connect, read)` pair or one number for both. Default is `{Config.REQUEST_TIMEOUT}`.",
    f"`max_request_attempts`: attempts to send one request. Default is `{default('max_request_attempts')}`.",
    f"`interval`: pause between attempts in seconds. Default is `{default('interval')}`.",
    f"time limit of one request with all its retries in seconds. Default is `{Config.MAX_SEND_TIME}`.",
    f"at least {request_module.MIN_ATTEMPT_TIME} seconds (or the read timeout, if it is shorter)",
    f"and no answer came. Default is `{default('unconfirmed_retries')}`.",
    f"Default is `'{Config.API_HOST}'`.",
    f"a request returns within {Config.MAX_SEND_TIME} + {CONNECT_TIMEOUT} + {READ_TIMEOUT} seconds",
    (
        f"which is {CONNECT_TIMEOUT} seconds while the request is sent and {READ_TIMEOUT} seconds "
        f"while the answer is waited for"
    ),
])
def test_readme_gives_the_numbers_of_the_code(sentence):
    assert sentence in TEXT


def test_proxy_check_has_one_timeout_for_the_readme_to_name():
    assert len(set(Config.PROXY_CHECK_TIMEOUT)) == 1


def test_readme_names_only_limits_that_config_has():
    names = re.search(r'The limits are attributes of `telegram\.Config` \(([^)]+)\)', TEXT).group(1)
    names = re.findall(r'`(\w+)`', names)

    assert len(names) == 5
    assert [name for name in names if not isinstance(getattr(Config, name, None), int)] == []


def test_readme_names_the_sources_of_the_token_and_the_chat_id_in_their_order():
    assert (
        "1. the argument of `Telegram`: `token`, `chat_id`; "
        "2. the file `~/.telegram/token`, `~/.telegram/chat`; "
        "3. the environment variable `TELEGRAM_TOKEN`, `CHANNEL_ID`."
    ) in TEXT


def test_readme_quotes_the_line_of_a_skipped_file(tmp_path):
    lines = []
    set_log_handler(lines.append)
    path = tmp_path / 'missing.txt'
    tg = Telegram(token=TOKEN, chat_id=CHAT_ID)

    assert tg.send_document(path) is False

    assert lines == [f"|WARNING| File skipped: {path}: the file does not exist"]
    assert tg.last_error == lines[0][len('|WARNING| '):]
    assert '`|WARNING| File skipped: <path>: <reason>`' in TEXT


def test_readme_names_the_media_types_that_a_media_group_takes():
    media_types = importlib.import_module('telegram.Send.MediaGroup').MediaGroup.MEDIA_TYPES
    sentence = re.search(r'`send_media_group` takes the media types (.+?) \(the default\)', TEXT).group(1)

    assert re.findall(r"`'(\w+)'`", sentence) == list(media_types)
    assert inspect.signature(Telegram.send_media_group).parameters['media_type'].default == media_types[-1]


def test_readme_lines_fit_the_line_length_of_markdownlint():
    """
    markdownlint lets a line pass the limit only if nothing but one word (a long url) stands beyond it.
    """
    too_long = [
        number for number, line in enumerate(README.splitlines(), start=1)
        if len(line) > MAX_LINE_LENGTH and ' ' in line[MAX_LINE_LENGTH:]
    ]

    assert too_long == []


def test_docstring_of_telegram_tells_about_ctrl_c_on_windows():
    text = ' '.join(Telegram.__doc__.split())

    assert (
        'On Windows Ctrl+C during a request takes effect when the current socket wait ends, at most the timeout '
        'later; Ctrl+Break stops the process at once.'
    ) in text


@pytest.mark.parametrize('owner', [Telegram, request_module.TelegramRequests])
def test_docstring_of_max_send_time_tells_that_an_upload_is_stopped(owner):
    text = ' '.join(owner.__doc__.split())
    start = text.index(':param max_send_time:')
    description = text[start:text.index(':param unconfirmed_retries:', start)]

    assert 'upload' in description and 'is stopped' in description
    assert 'one connect and one read timeout' in description


@pytest.mark.parametrize('owner, sentence', [
    (Telegram, 'The check of a proxy that did not answer (see proxy) comes before a request and is not a part of'),
    (request_module.TelegramRequests, 'The check of a proxy that post() may make first (see post()) is not a part of'),
    (request_module.TelegramRequests.post, 'This check is made before the time limit of the request starts'),
], ids=['Telegram', 'TelegramRequests', 'post'])
def test_docstring_tells_that_the_proxy_check_of_a_send_is_not_a_part_of_max_send_time(owner, sentence):
    text = ' '.join(owner.__doc__.split())

    assert sentence in text
    assert 'within max_send_time' not in text


def test_readme_tells_that_the_proxy_check_of_a_send_is_not_a_part_of_max_send_time():
    assert (
        'The check is made before the send, with its own timeouts: its time is not a part of `max_send_time`.'
    ) in TEXT
    assert (
        '`max_send_time` limits the send itself: the check of a proxy that did not answer before '
        '(see "Proxy Configuration") comes before the send and is not counted either.'
    ) in TEXT


def test_readme_tells_that_the_default_proxy_file_is_not_used_for_a_local_api_host():
    assert (
        'With an `api_host` on this machine (`localhost`, `127.x.x.x` or `::1`), such as a local Bot API server, '
        '`~/.telegram/proxy.json` is not used, also not in place of a `proxy_file` that does not exist'
    ) in TEXT
    assert 'A `Proxy` object and an existing `proxy_file` are used for a local `api_host` too.' in TEXT


@pytest.mark.parametrize('owner', [Telegram, request_module.TelegramRequests])
def test_docstring_of_api_host_tells_that_the_default_proxy_file_is_not_used_for_a_local_address(owner):
    text = ' '.join(owner.__doc__.split())
    start = text.index(':param api_host:')
    description = text[start:text.index(':raises ValueError:', start)]

    assert (
        'For an address of this machine (localhost, 127.0.0.0/8 or ::1) the proxy of the default file '
        '~/.telegram/proxy.json is not used'
    ) in description
    assert 'A proxy and a proxy_file that is a file are used for any address.' in description


@pytest.mark.parametrize('method', [Telegram.send_message, Telegram.send_document, Telegram.send_media_group])
def test_docstring_of_a_send_method_tells_the_default_parse_mode_and_the_result(method):
    text = ' '.join(method.__doc__.split())

    assert f"Default is None: Config.DEFAULT_PARSE_MOD, which is '{Config.DEFAULT_PARSE_MOD}'." in text
    assert 'An empty string or False means plain text.' in text
    assert 'False otherwise: see last_error.' in text
    assert inspect.signature(method).return_annotation is bool


def test_docstring_of_send_media_group_lists_the_media_types_of_the_bot_api():
    text = ' '.join(Telegram.send_media_group.__doc__.split())

    assert ":param media_type: Type of media: 'photo', 'video', 'audio' or 'document'." in text
    assert 'voice' not in text and 'animation' not in text


@pytest.mark.parametrize('method, sentence', [
    (
        Telegram.send_media_group,
        ':raises ValueError: If max_request_attempts is given and is not a whole number: it is checked like '
        'the one of the constructor, when the first chunk is sent.'
    ),
    (
        media_group_module.MediaGroup.send,
        ':raises ValueError: If max_request_attempts is given and is not a whole number: post() checks it like '
        'the one of the constructor of TelegramRequests, when the first chunk is sent.'
    ),
    (
        request_module.TelegramRequests.post,
        ':raises ValueError: If max_request_attempts is given and is not a whole number: it is checked like '
        'the one of the constructor, after the token and the chat id and before the request is prepared.'
    ),
], ids=['Telegram.send_media_group', 'MediaGroup.send', 'TelegramRequests.post'])
def test_docstring_tells_that_max_request_attempts_of_a_call_raises_value_error(method, sentence):
    """
    The attempts of one call are checked like the ones of the constructor, and a wrong value is raised,
    not turned into a False result: a method that takes them has to say so.
    """
    text = ' '.join(method.__doc__.split())

    assert sentence in text


@pytest.mark.parametrize('attempts', ['twice', '', 2.5, [3]], ids=['text', 'empty', 'fraction', 'list'])
def test_readme_tells_that_max_request_attempts_of_a_media_group_raises_value_error(tmp_path, monkeypatch, attempts):
    requests_made = []
    monkeypatch.setattr(request_module.requests, 'post', lambda *args, **kwargs: requests_made.append(args))
    path = tmp_path / 'report.txt'
    path.write_bytes(b'report')
    tg = Telegram(token=TOKEN, chat_id=CHAT_ID, tmp_dir=str(tmp_path))

    with pytest.raises(ValueError) as error:
        tg.send_media_group([path], max_request_attempts=attempts)

    assert str(error.value) == f"max_request_attempts must be a whole number, got {attempts!r}"
    assert requests_made == []
    assert (
        'The `max_request_attempts` that `send_media_group` takes for its own requests is checked '
        'in the same way: a value that is not a whole number raises `ValueError` out of that call.'
    ) in TEXT
