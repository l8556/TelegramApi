# -*- coding: utf-8 -*-
"""
Unit tests of telegram/Send outside the send paths of MediaGroup and Document:
Caption, Document.prepare, prepare_file, check_file, open_file and _generate_data, Message.send and Message.make_doc,
and the Send base class with what the senders share (the parse mode, the repeat as plain text, the conversion
of the arguments, the line about a skipped file, the private temp directory, the reasons of a failed send).
No network: TelegramRequests is replaced by StubRequests.
"""
import importlib
import os
import pathlib
import tempfile
import zipfile
from tempfile import gettempdir
from types import SimpleNamespace

import pytest

from telegram.config import Config
from telegram.Send import Document, MediaGroup, Message, TelegramRequests
from telegram.Send.Send import MAX_REASON_LENGTH, Send, TempDir
from telegram.Send.tools import Caption

document_module = importlib.import_module('telegram.Send.Document')
send_module = importlib.import_module('telegram.Send.Send')

CHAT_ID = '-1009876543210'
MAX_CAPTION = Config.MAX_CAPTCHA_LENGTH
MAX_MESSAGE = Config.MAX_MESSAGE_LENGTH
# What post() leaves in last_error when the Bot API cannot parse the entities of a text
PARSE_ERROR = "HTTP 400: Bad Request: can't parse entities: Can't find end of the entity starting at byte offset 5"
PLAIN_TEXT_LINE = "|WARNING| Telegram could not parse the markup of the text: '{}' is sent again as plain text"


class StubRequests(object):
    """
    Stands in for TelegramRequests: has auth.chat_id and last_error and records every post() call.
    A file on disk is recorded with its path, its content and whether it existed at the moment of the call,
    a file given as (name, content) with its name and content.

    :param results: What consecutive post() calls do, the last one repeats. True: the request is accepted
        and last_error is None. A str: the request fails and the str is its last_error. False: it fails
        with a reason that is no refusal of the text.
    """

    def __init__(self, *results):
        self.auth = SimpleNamespace(chat_id=CHAT_ID)
        self.results = list(results) or [True]
        self.calls = []
        self.last_error = None

    def post(self, mode, data=None, files=None, **kwargs):
        recorded_files = {}

        for key, file in (files or {}).items():
            if isinstance(file, tuple):
                recorded_files[key] = SimpleNamespace(name=file[0], content=file[1], path=None, existed=None)
            else:
                recorded_files[key] = SimpleNamespace(
                    name=os.path.basename(file.name), content=file.read(), path=file.name,
                    existed=os.path.exists(file.name)
                )

        self.calls.append(SimpleNamespace(mode=mode, data=dict(data or {}), files=recorded_files, kwargs=kwargs))
        result = self.results[min(len(self.calls), len(self.results)) - 1]
        self.last_error = None if result is True else result or 'ConnectTimeout: no answer'
        return result is True


class Sender(Send):
    """
    The smallest sender: only what the Send base class gives.
    """

    def __init__(self, requests, tmp_dir=None):
        self.requests = requests
        if tmp_dir is not None:
            self.tmp_dir = tmp_dir

    def send(self, *args, **kwargs):
        return super(Sender, self).send(*args, **kwargs)


@pytest.fixture
def stub():
    return StubRequests()


@pytest.fixture
def lines(monkeypatch):
    """
    Records the text of every line that the senders print through TelegramRequests._log, instead of printing it.
    """
    printed = []
    monkeypatch.setattr(TelegramRequests, '_log', staticmethod(lambda text, style='red': printed.append(text)))
    return printed


@pytest.fixture
def system_tmp(tmp_path, monkeypatch):
    """
    Points the system temp dir of the tempfile module to a directory of the test.
    """
    path = tmp_path / 'system_tmp'
    path.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(path))
    return path


def zip_contents(archive_path):
    with zipfile.ZipFile(archive_path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def make_dir(root):
    directory = root / 'reports'
    (directory / 'nested').mkdir(parents=True)
    (directory / 'a.txt').write_bytes(b'first file')
    (directory / 'nested' / 'b.txt').write_bytes(b'second file')
    return directory


def failing(error):
    def _fail(*args, **kwargs):
        raise error

    return _fail


# ---------------------------------------------------------------- Caption

def test_caption_limit_is_read_from_config_when_it_is_used(monkeypatch):
    caption = Caption()

    assert Caption._captcha_length is None
    assert caption.max_length == Config.MAX_CAPTCHA_LENGTH == 1000

    monkeypatch.setattr(Config, 'MAX_CAPTCHA_LENGTH', 5)

    assert caption.max_length == 5
    assert caption.prepare('0123456789') == '01234'
    assert caption.dropped('0123456789') == 5


def test_caption_limit_of_the_class_comes_before_the_config(monkeypatch):
    monkeypatch.setattr(Config, 'MAX_CAPTCHA_LENGTH', 5)
    monkeypatch.setattr(Caption, '_captcha_length', 3)

    assert Caption().max_length == 3
    assert Caption().prepare('0123456789') == '012'


def test_caption_limit_of_zero_is_a_limit(monkeypatch):
    monkeypatch.setattr(Caption, '_captcha_length', 0)

    assert Caption().max_length == 0
    assert Caption().prepare('text') == ''
    assert Caption().dropped('text') == 4


def test_caption_longer_than_limit_is_cut_to_limit():
    caption = ''.join(str(number % 10) for number in range(MAX_CAPTION + 50))

    assert Caption().prepare(caption) == caption[:MAX_CAPTION]


@pytest.mark.parametrize('length', [1, MAX_CAPTION - 1, MAX_CAPTION])
def test_caption_not_longer_than_limit_is_unchanged(length):
    caption = 'c' * length

    assert Caption().prepare(caption) == caption


def test_empty_caption_stays_empty():
    assert Caption().prepare('') == ''


def test_caption_is_cut_by_characters_not_bytes():
    caption = u'я' * (MAX_CAPTION + 1)  # Cyrillic letter, 2 bytes in UTF-8

    assert Caption().prepare(caption) == u'я' * MAX_CAPTION
    assert Caption().dropped(caption) == 1


@pytest.mark.parametrize('length, dropped', [
    (0, 0), (1, 0), (MAX_CAPTION, 0), (MAX_CAPTION + 1, 1), (MAX_CAPTION + 216, 216)
])
def test_caption_tells_how_many_characters_are_dropped(length, dropped):
    assert Caption().dropped('c' * length) == dropped


@pytest.mark.parametrize('caption, text', [
    (None, ''),
    (5, '5'),
    (0, '0'),
    (False, 'False'),
    (b'report \xd0\xb3\xd0\xbe\xd1\x82\xd0\xbe\xd0\xb2', u'report готов'),
    (bytearray(b'bytes'), 'bytes'),
    (ValueError('conversion failed'), 'conversion failed'),
    (pathlib.PurePosixPath('reports/run.log'), 'reports/run.log'),
], ids=['None', 'int', 'zero', 'False', 'bytes', 'bytearray', 'exception', 'path'])
def test_caption_that_is_not_a_str_is_converted(caption, text):
    assert Caption.to_text(caption) == text
    assert Caption().prepare(caption) == text
    assert Caption().dropped(caption) == 0


def test_bytes_that_are_not_utf8_become_backslash_escapes():
    assert Caption.to_text(b'caf\xe9 \xff') == 'caf\\xe9 \\xff'


def test_str_is_returned_as_it_is():
    text = u'Отчёт \ud800 *готов*\r\n'

    assert Caption.to_text(text) is text


def test_caption_that_is_not_a_str_is_cut_as_text():
    assert Caption().prepare(b'c' * (MAX_CAPTION + 7)) == 'c' * MAX_CAPTION
    assert Caption().dropped(b'c' * (MAX_CAPTION + 7)) == 7


# ---------------------------------------------------------------- Document.__init__ and Document._generate_data

def test_document_keeps_requests_and_tmp_dir(stub, tmp_path):
    document = Document(stub, tmp_dir=str(tmp_path))

    assert document.requests is stub
    assert document.tmp_dir == str(tmp_path)
    assert isinstance(document.caption, Caption)


def test_document_default_tmp_dir_is_system_temp_dir(stub):
    assert Document(stub).tmp_dir == gettempdir()


def test_generate_data_has_chat_id_caption_and_parse_mode(stub):
    data = Document(stub)._generate_data('caption text', 'HTML')

    assert data == {'chat_id': CHAT_ID, 'caption': 'caption text', 'parse_mode': 'HTML'}
    assert list(data) == ['chat_id', 'caption', 'parse_mode']


def test_generate_data_cuts_long_caption(stub):
    data = Document(stub)._generate_data('x' * (MAX_CAPTION + 1), 'Markdown')

    assert data['caption'] == 'x' * MAX_CAPTION


def test_generate_data_of_a_cut_caption_has_no_parse_mode(stub):
    """
    The cut can split an entity of the markup, so a caption that had to be cut is plain text.
    """
    assert Document(stub)._generate_data('x' * (MAX_CAPTION + 1), 'Markdown') == {
        'chat_id': CHAT_ID, 'caption': 'x' * MAX_CAPTION
    }
    assert Document(stub)._generate_data('x' * MAX_CAPTION, 'Markdown')['parse_mode'] == 'Markdown'


@pytest.mark.parametrize('parse_mode', [None, '', False])
def test_generate_data_without_a_parse_mode_has_no_such_field(stub, parse_mode):
    assert Document(stub)._generate_data('text', parse_mode) == {'chat_id': CHAT_ID, 'caption': 'text'}


def test_generate_data_reads_chat_id_at_call_time(stub):
    document = Document(stub)
    stub.auth.chat_id = '@other_channel'

    assert document._generate_data('', 'Markdown')['chat_id'] == '@other_channel'


# ---------------------------------------------------------------- Document.prepare

@pytest.fixture
def no_compress(monkeypatch):
    """
    Fails the test if Document.prepare tries to compress something.
    """
    def _compress(*args, **kwargs):
        raise AssertionError('File.compress must not be called, got {}'.format(args))

    monkeypatch.setattr(document_module.File, 'compress', _compress)


def test_prepare_returns_small_file_as_is(stub, tmp_path, no_compress):
    path = tmp_path / 'small.txt'
    path.write_bytes(b'small content')

    assert Document(stub, tmp_dir=str(tmp_path / 'tmp')).prepare(str(path)) == str(path)
    assert path.read_bytes() == b'small content'


def test_prepare_returns_file_of_exactly_max_size_as_is(stub, tmp_path, monkeypatch, no_compress):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 10)
    path = tmp_path / 'limit.bin'
    path.write_bytes(b'0123456789')

    assert Document(stub, tmp_dir=str(tmp_path)).prepare(str(path)) == str(path)


def test_prepare_returns_a_path_that_does_not_exist_as_is(stub, tmp_path, no_compress):
    path = str(tmp_path / 'missing.txt')

    assert Document(stub, tmp_dir=str(tmp_path)).prepare(path) == path


def test_document_size_limit_is_read_from_config_when_it_is_used(stub, tmp_path, monkeypatch):
    path = tmp_path / 'big.log'
    path.write_bytes(b'x' * 100)
    document = Document(stub, tmp_dir=str(tmp_path / 'tmp'))

    assert Document._MAX_DOCUMENT_SIZE is None
    assert document.prepare(str(path)) == str(path)

    monkeypatch.setattr(Config, 'MAX_DOCUMENT_SIZE', 99)

    assert document.prepare(str(path)) == str(tmp_path / 'tmp' / 'big.log.zip')


def test_document_size_limit_of_the_class_comes_before_the_config(stub, tmp_path, monkeypatch, no_compress):
    monkeypatch.setattr(Config, 'MAX_DOCUMENT_SIZE', 10)
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 100)
    path = tmp_path / 'big.log'
    path.write_bytes(b'x' * 100)

    assert Document(stub, tmp_dir=str(tmp_path)).prepare(str(path)) == str(path)


def test_prepare_compresses_file_larger_than_max_size_into_tmp_dir(stub, tmp_path, monkeypatch):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 10)
    path = tmp_path / 'big.log'
    path.write_bytes(b'x' * 100)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()

    result = Document(stub, tmp_dir=str(tmp_dir)).prepare(str(path))

    assert result == str(tmp_dir / 'big.log.zip')
    assert zip_contents(result) == {'big.log': b'x' * 100}
    assert path.read_bytes() == b'x' * 100


def test_prepare_compresses_file_one_byte_over_max_size(stub, tmp_path, monkeypatch):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 10)
    path = tmp_path / 'over.bin'
    path.write_bytes(b'0123456789A')

    result = Document(stub, tmp_dir=str(tmp_path / 'tmp')).prepare(str(path))

    assert result == str(tmp_path / 'tmp' / 'over.bin.zip')
    assert zip_contents(result) == {'over.bin': b'0123456789A'}


def test_prepare_compresses_directory_into_tmp_dir(stub, tmp_path):
    directory = make_dir(tmp_path)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()

    result = Document(stub, tmp_dir=str(tmp_dir)).prepare(str(directory))

    assert result == str(tmp_dir / 'reports.zip')
    assert zip_contents(result) == {'a.txt': b'first file', 'nested/b.txt': b'second file'}


def test_prepare_compresses_directory_whose_size_exceeds_limit(stub, tmp_path, monkeypatch, capsys):
    # os.path.getsize of a directory is >= 0, so a negative limit reaches the compression branch on every OS.
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', -1)
    directory = make_dir(tmp_path)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()

    result = Document(stub, tmp_dir=str(tmp_dir)).prepare(str(directory))

    assert result == str(tmp_dir / 'reports.zip')
    assert zip_contents(result) == {'a.txt': b'first file', 'nested/b.txt': b'second file'}
    assert (directory / 'a.txt').read_bytes() == b'first file'
    assert (directory / 'nested' / 'b.txt').read_bytes() == b'second file'


def test_prepare_passes_path_and_archive_path_to_compress(stub, tmp_path, monkeypatch):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', -1)
    calls = []
    monkeypatch.setattr(document_module.File, 'compress', lambda *args, **kwargs: calls.append((args, kwargs)))
    directory = make_dir(tmp_path)

    result = Document(stub, tmp_dir=str(tmp_path / 'tmp')).prepare(str(directory))

    assert result == os.path.join(str(tmp_path / 'tmp'), 'reports.zip')
    assert calls == [((str(directory), result), {})]


def test_prepare_names_archive_after_directory_with_trailing_separator(stub, tmp_path, monkeypatch):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', -1)
    directory = make_dir(tmp_path)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()

    result = Document(stub, tmp_dir=str(tmp_dir)).prepare(str(directory) + os.sep)

    assert result == str(tmp_dir / 'reports.zip')
    assert zip_contents(result) == {'a.txt': b'first file', 'nested/b.txt': b'second file'}


@pytest.mark.parametrize('path, name', [
    ('big.log', 'big.log.zip'),
    (os.path.join('out', 'reports'), 'reports.zip'),
    (os.path.join('out', 'reports') + os.sep, 'reports.zip'),
    (os.path.abspath(os.sep), 'archive.zip'),
], ids=['file', 'directory', 'separator-at-the-end', 'root'])
def test_archive_is_named_after_the_file_or_the_directory(path, name):
    """
    The root of a drive or of the file system has no name: its archive is archive.zip, not '.zip'.
    Only the name is asked for here: nothing is compressed.
    """
    assert Document._get_archive_name(path) == name


def test_prepare_writes_the_archive_into_the_given_directory(stub, tmp_path):
    directory = make_dir(tmp_path)
    own_dir = tmp_path / 'own'

    result = Document(stub, tmp_dir=str(tmp_path / 'tmp')).prepare(str(directory), str(own_dir))

    assert result == str(own_dir / 'reports.zip')
    assert os.path.isfile(result)
    assert not (tmp_path / 'tmp').exists()


@pytest.mark.parametrize('convert', [os.fsencode, pathlib.Path], ids=['bytes', 'PathLike'])
def test_prepare_takes_bytes_and_path_objects(stub, tmp_path, convert, monkeypatch):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 10)
    small = tmp_path / 'small.txt'
    small.write_bytes(b'small')
    big = tmp_path / 'big.log'
    big.write_bytes(b'x' * 100)
    document = Document(stub, tmp_dir=str(tmp_path / 'tmp'))

    assert document.prepare(convert(str(small))) == str(small)
    assert document.prepare(convert(str(big))) == str(tmp_path / 'tmp' / 'big.log.zip')


# ---------------------------------------------------------------- Document.prepare_file

def test_prepare_file_returns_a_file_as_is_and_makes_no_temp_directory(stub, tmp_path, lines, no_compress):
    path = tmp_path / 'small.txt'
    path.write_bytes(b'small content')
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()
    errors = []

    with TempDir(str(tmp_dir)) as temp_dir:
        assert Document(stub, str(tmp_dir)).prepare_file(str(path), temp_dir, errors) == str(path)
        assert os.listdir(str(tmp_dir)) == []

    assert (errors, lines) == ([], [])


def test_prepare_file_returns_a_path_that_does_not_exist_as_is(stub, tmp_path, lines):
    """
    A missing file is refused when it is opened (open_file), with the reason.
    """
    path = str(tmp_path / 'missing.txt')

    assert Document(stub, str(tmp_path)).prepare_file(path) == path
    assert lines == []


@pytest.mark.parametrize('kind', ['file', 'directory'])
def test_prepare_file_compresses_into_the_private_temp_directory(stub, tmp_path, monkeypatch, lines, kind):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 10)
    if kind == 'file':
        path = tmp_path / 'big.log'
        path.write_bytes(b'x' * 100)
        name, contents = 'big.log.zip', {'big.log': b'x' * 100}
    else:
        path = make_dir(tmp_path)
        name, contents = 'reports.zip', {'a.txt': b'first file', 'nested/b.txt': b'second file'}
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()
    errors = []

    with TempDir(str(tmp_dir)) as temp_dir:
        result = Document(stub, str(tmp_dir)).prepare_file(str(path), temp_dir, errors)

        private = os.listdir(str(tmp_dir))
        assert len(private) == 1 and private[0].startswith('telegram_')
        assert result == os.path.join(str(tmp_dir), private[0], name)
        assert zip_contents(result) == contents

    assert os.listdir(str(tmp_dir)) == []
    assert (errors, lines) == ([], [])


def test_prepare_file_without_a_temp_directory_compresses_into_tmp_dir(stub, tmp_path, monkeypatch):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 10)
    path = tmp_path / 'big.log'
    path.write_bytes(b'x' * 100)

    result = Document(stub, str(tmp_path / 'tmp')).prepare_file(str(path))

    assert result == str(tmp_path / 'tmp' / 'big.log.zip')
    assert zip_contents(result) == {'big.log': b'x' * 100}


def test_prepare_file_gives_two_documents_with_the_same_name_two_archives(stub, tmp_path, monkeypatch, lines):
    """
    A media group may have reports/ of two runs: the second archive must not replace the first one.
    """
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 10)
    paths = []
    for folder in ('first', 'second', 'third'):
        (tmp_path / folder).mkdir()
        paths.append(tmp_path / folder / 'big.log')
        paths[-1].write_bytes(folder.encode('ascii') * 10)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()
    document = Document(stub, str(tmp_dir))

    with TempDir(str(tmp_dir)) as temp_dir:
        archives = [document.prepare_file(str(path), temp_dir) for path in paths]

        assert len(set(archives)) == 3
        assert [os.path.basename(archive) for archive in archives] == ['big.log.zip'] * 3
        assert [zip_contents(archive) for archive in archives] == [
            {'big.log': folder.encode('ascii') * 10} for folder in ('first', 'second', 'third')
        ]
        assert os.path.dirname(archives[0]) == temp_dir.path
        assert all(os.path.dirname(os.path.dirname(archive)) == temp_dir.path for archive in archives[1:])
        assert os.listdir(str(tmp_dir)) == [os.path.basename(temp_dir.path)]

    assert os.listdir(str(tmp_dir)) == []
    assert lines == []


def test_prepare_file_without_a_temp_directory_replaces_the_archive_with_the_same_name(stub, tmp_path, monkeypatch):
    """
    Without a private directory the archive goes to tmp_dir under its name, like the one of prepare().
    """
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 10)
    document = Document(stub, str(tmp_path / 'tmp'))
    archives = []
    for folder in ('first', 'second'):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / 'big.log').write_bytes(folder.encode('ascii') * 10)
        archives.append(document.prepare_file(str(tmp_path / folder / 'big.log')))

    assert archives == [str(tmp_path / 'tmp' / 'big.log.zip')] * 2
    assert zip_contents(archives[0]) == {'big.log': b'second' * 10}
    assert os.listdir(str(tmp_path / 'tmp')) == ['big.log.zip']


@pytest.mark.parametrize('convert', [os.fsencode, pathlib.Path], ids=['bytes', 'PathLike'])
def test_prepare_file_takes_bytes_and_path_objects(stub, tmp_path, lines, convert):
    path = tmp_path / 'small.txt'
    path.write_bytes(b'small')

    assert Document(stub, str(tmp_path)).prepare_file(convert(str(path))) == str(path)
    assert lines == []


@pytest.mark.parametrize('path', [None, 5, 3.5, ['report.csv'], object], ids=['None', 'int', 'float', 'list', 'class'])
def test_prepare_file_skips_what_is_not_a_path(stub, tmp_path, lines, path):
    errors = []

    assert Document(stub, str(tmp_path)).prepare_file(path, None, errors) is None

    reason = 'File skipped: {!r}: the path is not a str, bytes or os.PathLike'.format(path)
    assert errors == [reason]
    assert lines == ['|WARNING| ' + reason]


@pytest.fixture
def undecodable(monkeypatch):
    """
    Returns bytes that are not UTF-8 and makes os.fsdecode() raise UnicodeDecodeError for them on every
    platform, as it does on Windows.
    """
    real_fsdecode = os.fsdecode
    name = b'run_\xff.log'
    monkeypatch.setattr(
        document_module.os, 'fsdecode', lambda path: name.decode('utf-8') if path is name else real_fsdecode(path)
    )
    return name


UNDECODABLE_LINE = (
    "File skipped: b'run_\\xff.log': UnicodeDecodeError: 'utf-8' codec can't decode byte 0xff in position 4: "
    "invalid start byte"
)


def test_prepare_file_skips_bytes_that_are_not_a_path_of_the_file_system(stub, tmp_path, undecodable, lines):
    """
    The line tells what is wrong with the bytes: bytes are a kind of path.
    """
    errors = []

    assert Document(stub, str(tmp_path)).prepare_file(undecodable, None, errors) is None

    assert errors == [UNDECODABLE_LINE]
    assert lines == ['|WARNING| ' + UNDECODABLE_LINE]


def test_check_file_and_open_file_skip_bytes_that_are_not_a_path_of_the_file_system(stub, undecodable, lines):
    errors = []

    assert Document(stub).check_file(undecodable, errors) is False
    assert Document(stub).open_file(undecodable, errors) is None

    assert errors == [UNDECODABLE_LINE] * 2


def test_path_with_a_nul_is_skipped_as_a_file_that_does_not_exist(stub, tmp_path, lines):
    """
    os.path.getsize() and open() raise ValueError for such a path.
    """
    path = str(tmp_path / 'report\x00.csv')
    document = Document(stub, str(tmp_path))
    errors = []

    assert document.prepare(path) == path
    assert document.prepare_file(path, None, errors) == path
    assert document.check_file(path, errors) is False
    assert document.open_file(path, errors) is None

    assert errors == ['File skipped: {}: the file does not exist'.format(path)] * 2
    assert os.listdir(str(tmp_path)) == []


@pytest.mark.parametrize('error', [
    PermissionError(13, 'Permission denied'),
    OSError(28, 'No space left on device'),
    ValueError('ZIP does not support timestamps before 1980'),
    RuntimeError('the archive is closed'),
    zipfile.LargeZipFile('Filesize would require ZIP64 extensions'),
], ids=lambda error: type(error).__name__)
def test_prepare_file_skips_what_cannot_be_compressed(stub, tmp_path, monkeypatch, lines, error):
    monkeypatch.setattr(document_module.File, 'compress', failing(error))
    directory = make_dir(tmp_path)
    errors = []

    with TempDir(str(tmp_path)) as temp_dir:
        assert Document(stub, str(tmp_path)).prepare_file(str(directory), temp_dir, errors) is None

    reason = 'File skipped: {}: unable to compress it: {}: {}'.format(directory, type(error).__name__, error)
    assert errors == [reason]
    assert lines == ['|WARNING| ' + reason]


def test_prepare_file_skips_when_no_temp_directory_can_be_made(stub, tmp_path, monkeypatch, lines):
    monkeypatch.setattr(send_module.tempfile, 'mkdtemp', failing(OSError(28, 'No space left on device')))
    directory = make_dir(tmp_path)
    errors = []

    with TempDir(str(tmp_path)) as temp_dir:
        assert Document(stub, str(tmp_path)).prepare_file(str(directory), temp_dir, errors) is None

    assert errors == [
        'File skipped: {}: unable to compress it: OSError: [Errno 28] No space left on device'.format(directory)
    ]
    assert lines == ['|WARNING| ' + errors[0]]


def test_prepare_file_does_not_swallow_an_interrupt(stub, tmp_path, monkeypatch):
    monkeypatch.setattr(document_module.File, 'compress', failing(KeyboardInterrupt()))

    with pytest.raises(KeyboardInterrupt):
        Document(stub, str(tmp_path)).prepare_file(str(make_dir(tmp_path)))


# ---------------------------------------------------------------- Document.open_file

def test_open_file_opens_a_file_for_reading_bytes(stub, tmp_path, lines):
    path = tmp_path / 'report.csv'
    path.write_bytes(b'a;b\r\n1;2\r\n')
    errors = []

    file = Document(stub).open_file(str(path), errors)

    try:
        assert file.name == str(path)
        assert file.mode == 'rb'
        assert file.read() == b'a;b\r\n1;2\r\n'
    finally:
        file.close()
    assert (errors, lines) == ([], [])


def test_open_file_skips_a_file_that_does_not_exist(stub, tmp_path, lines):
    path = str(tmp_path / 'missing.txt')
    errors = []

    assert Document(stub).open_file(path, errors) is None

    assert errors == ['File skipped: {}: the file does not exist'.format(path)]
    assert lines == ['|WARNING| File skipped: {}: the file does not exist'.format(path)]


def test_open_file_skips_a_directory(stub, tmp_path, lines):
    errors = []

    assert Document(stub).open_file(str(tmp_path), errors) is None

    assert errors == ['File skipped: {}: it is not a file'.format(tmp_path)]
    assert lines == ['|WARNING| ' + errors[0]]


def test_open_file_skips_an_empty_file(stub, tmp_path, monkeypatch, lines):
    path = tmp_path / 'errors.log'
    path.write_bytes(b'')
    monkeypatch.setattr(document_module, 'open', failing(AssertionError('an empty file was opened')), raising=False)
    errors = []

    assert Document(stub).open_file(str(path), errors) is None

    assert errors == ['File skipped: {}: the file is empty'.format(path)]
    assert lines == ['|WARNING| ' + errors[0]]


def test_open_file_takes_a_file_of_one_byte(stub, tmp_path, lines):
    path = tmp_path / 'one.bin'
    path.write_bytes(b'1')

    with Document(stub).open_file(str(path)) as file:
        assert file.read() == b'1'

    assert lines == []


@pytest.mark.parametrize('error, reason', [
    (PermissionError(13, 'Permission denied', 'report.csv'), 'PermissionError: Permission denied'),
    (OSError(24, 'Too many open files'), 'OSError: Too many open files'),
    (OSError('the device is not ready'), 'OSError: the device is not ready'),
    (ValueError('embedded null byte'), 'ValueError: embedded null byte'),
], ids=['locked', 'errno', 'no-errno', 'ValueError'])
def test_open_file_skips_a_file_that_cannot_be_opened(stub, tmp_path, monkeypatch, lines, error, reason):
    path = tmp_path / 'report.csv'
    path.write_bytes(b'a;b\r\n')
    monkeypatch.setattr(document_module, 'open', failing(error), raising=False)
    errors = []

    assert Document(stub).open_file(str(path), errors) is None

    assert errors == ['File skipped: {}: {}'.format(path, reason)]
    assert lines == ['|WARNING| ' + errors[0]]


def test_open_file_skips_a_file_whose_size_cannot_be_read(stub, tmp_path, monkeypatch, lines):
    path = tmp_path / 'report.csv'
    path.write_bytes(b'a;b\r\n')
    monkeypatch.setattr(document_module.os.path, 'getsize', failing(PermissionError(13, 'Permission denied')))

    assert Document(stub).open_file(str(path)) is None

    assert lines == ['|WARNING| File skipped: {}: PermissionError: Permission denied'.format(path)]


def test_open_file_does_not_raise_for_what_is_not_a_path(stub, lines):
    assert Document(stub).open_file(None) is None

    assert len(lines) == 1 and lines[0].startswith('|WARNING| File skipped: None: ')


def test_open_file_without_a_list_of_errors_only_prints(stub, tmp_path, lines):
    assert Document(stub).open_file(str(tmp_path / 'missing.txt')) is None

    assert len(lines) == 1


def test_open_file_shows_the_given_name_instead_of_the_path(stub, tmp_path, lines):
    """
    The file to open may be an archive in the private temp directory: the line names the path of the caller.
    """
    errors = []

    assert Document(stub).open_file(str(tmp_path / 'telegram_x1' / 'reports.zip'), errors, 'C:/out/reports') is None

    assert errors == ['File skipped: C:/out/reports: the file does not exist']
    assert lines == ['|WARNING| ' + errors[0]]


@pytest.mark.parametrize('convert', [os.fsencode, pathlib.Path], ids=['bytes', 'PathLike'])
def test_open_file_takes_bytes_and_path_objects(stub, tmp_path, lines, convert):
    path = tmp_path / 'report.csv'
    path.write_bytes(b'a;b')

    with Document(stub).open_file(convert(str(path))) as file:
        assert file.read() == b'a;b'
        # The name of the opened file is a str: requests takes the name of the upload from it
        assert type(file.name) is str and file.name == str(path)

    assert Document(stub).open_file(convert(str(tmp_path / 'missing.txt'))) is None
    assert lines == ['|WARNING| File skipped: {}: the file does not exist'.format(tmp_path / 'missing.txt')]


def test_open_file_does_not_take_a_number_for_a_file_descriptor(stub, tmp_path, lines):
    """
    os.path.isfile(3) and open(3) work on the file descriptor 3: a number is not a path of a document.
    """
    path = tmp_path / 'report.csv'
    path.write_bytes(b'a;b')
    errors = []

    with open(str(path), 'rb') as opened:
        descriptor = opened.fileno()
        assert os.path.isfile(descriptor)

        assert Document(stub).open_file(descriptor, errors) is None
        assert Document(stub).check_file(descriptor, errors) is False

    assert len(errors) == 2 and errors[0] == errors[1]
    assert errors[0].startswith('File skipped: {}: TypeError: '.format(descriptor))


# ---------------------------------------------------------------- Document.check_file

@pytest.mark.parametrize('size', [1, 1000])
def test_check_file_takes_a_file_that_is_not_empty_and_does_not_open_it(stub, tmp_path, monkeypatch, lines, size):
    path = tmp_path / 'report.csv'
    path.write_bytes(b'x' * size)
    monkeypatch.setattr(document_module, 'open', failing(AssertionError('the file was opened')), raising=False)
    errors = []

    assert Document(stub).check_file(str(path), errors) is True
    assert Document(stub).check_file(path) is True
    assert Document(stub).check_file(os.fsencode(str(path))) is True

    assert (errors, lines) == ([], [])


@pytest.mark.parametrize('kind, reason', [
    ('missing', 'the file does not exist'), ('directory', 'it is not a file'), ('empty', 'the file is empty'),
])
def test_check_file_skips_what_cannot_be_uploaded(stub, tmp_path, lines, kind, reason):
    path = tmp_path / kind
    if kind == 'directory':
        path.mkdir()
    elif kind == 'empty':
        path.write_bytes(b'')
    errors = ['an earlier reason']

    assert Document(stub).check_file(str(path), errors) is False

    assert errors == ['an earlier reason', 'File skipped: {}: {}'.format(path, reason)]
    assert lines == ['|WARNING| ' + errors[1]]


def test_check_file_shows_the_given_name_instead_of_the_path(stub, tmp_path, lines):
    assert Document(stub).check_file(str(tmp_path / 'missing.zip'), None, pathlib.PurePosixPath('out/reports')) is False

    assert lines == ['|WARNING| File skipped: out/reports: the file does not exist']


@pytest.mark.parametrize('path', [None, 5, ['report.csv']], ids=['None', 'int', 'list'])
def test_check_file_does_not_raise_for_what_is_not_a_path(stub, lines, path):
    assert Document(stub).check_file(path) is False

    assert len(lines) == 1 and lines[0].startswith('|WARNING| File skipped: {!r}: TypeError: '.format(path))


def test_check_file_skips_a_file_whose_size_cannot_be_read(stub, tmp_path, monkeypatch, lines):
    path = tmp_path / 'report.csv'
    path.write_bytes(b'a;b')
    monkeypatch.setattr(document_module.os.path, 'getsize', failing(OSError(5, 'Input/output error')))

    assert Document(stub).check_file(str(path)) is False

    assert lines == ['|WARNING| File skipped: {}: OSError: Input/output error'.format(path)]


# ---------------------------------------------------------------- Message.send

def test_message_keeps_requests_and_tmp_dir(stub, tmp_path):
    message = Message(stub, tmp_dir=str(tmp_path))

    assert message.requests is stub
    assert message.tmp_dir == str(tmp_path)
    assert isinstance(message.document, Document)
    assert message.document.requests is stub


def test_message_default_tmp_dir_is_system_temp_dir(stub):
    assert Message(stub).tmp_dir == gettempdir()


def test_short_message_is_one_send_message_post(stub, tmp_path):
    result = Message(stub, tmp_dir=str(tmp_path)).send('Hello')

    assert result is True
    assert len(stub.calls) == 1
    assert stub.calls[0].mode == 'sendMessage'
    assert stub.calls[0].data == {'chat_id': CHAT_ID, 'text': 'Hello', 'parse_mode': Config.DEFAULT_PARSE_MOD}
    assert list(stub.calls[0].data) == ['chat_id', 'text', 'parse_mode']
    assert stub.calls[0].files == {}


@pytest.mark.parametrize('parse_mode, expected', [
    (None, Config.DEFAULT_PARSE_MOD),
    ('HTML', 'HTML'),
    ('MarkdownV2', 'MarkdownV2'),
])
def test_short_message_parse_mode(stub, tmp_path, parse_mode, expected):
    Message(stub, tmp_dir=str(tmp_path)).send('Hello', parse_mode=parse_mode)

    assert stub.calls[0].data['parse_mode'] == expected


@pytest.mark.parametrize('parse_mode', ['', False])
def test_short_message_as_plain_text_has_no_parse_mode_field(stub, tmp_path, parse_mode):
    assert Message(stub, tmp_dir=str(tmp_path)).send('a_b *c', parse_mode=parse_mode) is True

    assert [call.data for call in stub.calls] == [{'chat_id': CHAT_ID, 'text': 'a_b *c'}]


def test_default_parse_mode_is_read_from_config_when_a_message_is_sent(stub, monkeypatch):
    message = Message(stub)
    assert Message._DEFAULT_PARSE_MOD is None

    monkeypatch.setattr(Config, 'DEFAULT_PARSE_MOD', 'HTML')
    message.send('first')
    monkeypatch.setattr(Config, 'DEFAULT_PARSE_MOD', '')
    message.send('second')

    assert [call.data for call in stub.calls] == [
        {'chat_id': CHAT_ID, 'text': 'first', 'parse_mode': 'HTML'}, {'chat_id': CHAT_ID, 'text': 'second'}
    ]


def test_default_parse_mode_of_the_class_comes_before_the_config(stub, monkeypatch):
    monkeypatch.setattr(Message, '_DEFAULT_PARSE_MOD', 'MarkdownV2')

    Message(stub).send('default')
    Message(stub).send('given', parse_mode='HTML')

    assert [call.data.get('parse_mode') for call in stub.calls] == ['MarkdownV2', 'HTML']


def test_message_of_max_length_is_sent_as_text(stub, tmp_path):
    text = 'm' * MAX_MESSAGE

    Message(stub, tmp_dir=str(tmp_path)).send(text)

    assert [call.mode for call in stub.calls] == ['sendMessage']
    assert stub.calls[0].data['text'] == text
    assert os.listdir(str(tmp_path)) == []


def test_message_length_limit_is_read_from_config_when_a_message_is_sent(stub, monkeypatch):
    message = Message(stub)
    assert Message._MAX_MESSAGE_LENGTH is None

    message.send('0123456789')
    monkeypatch.setattr(Config, 'MAX_MESSAGE_LENGTH', 9)
    message.send('0123456789')
    message.send('012345678')

    assert [call.mode for call in stub.calls] == ['sendMessage', 'sendDocument', 'sendMessage']


def test_message_length_limit_of_the_class_comes_before_the_config(stub, monkeypatch):
    monkeypatch.setattr(Config, 'MAX_MESSAGE_LENGTH', 5)
    monkeypatch.setattr(Message, '_MAX_MESSAGE_LENGTH', 10)

    Message(stub).send('0123456789')

    assert [call.mode for call in stub.calls] == ['sendMessage']


def test_message_is_printed_with_out_msg(stub, tmp_path, capsys):
    Message(stub, tmp_dir=str(tmp_path)).send('Printed text', out_msg=True)

    assert capsys.readouterr().out == 'Printed text\n'
    assert stub.calls[0].data['text'] == 'Printed text'


def test_message_is_not_printed_by_default(stub, tmp_path, capsys):
    Message(stub, tmp_dir=str(tmp_path)).send('Silent text')

    assert capsys.readouterr().out == ''


@pytest.mark.parametrize('result', [True, False])
def test_message_result_of_post_is_returned(tmp_path, result):
    requests = StubRequests(result)

    assert Message(requests, tmp_dir=str(tmp_path)).send('Hello') is result
    assert len(requests.calls) == 1


@pytest.mark.parametrize('message, text', [
    (None, ''),
    ('', ''),
    (5, '5'),
    (b'\xd0\xbe\xd1\x82\xd1\x87\xd1\x91\xd1\x82 a_b', u'отчёт a_b'),
    (ValueError('conversion failed: a_b.docx'), 'conversion failed: a_b.docx'),
], ids=['None', 'empty', 'int', 'bytes', 'exception'])
def test_message_that_is_not_a_str_is_converted(stub, capsys, message, text):
    assert Message(stub).send(message, out_msg=True) is True

    assert [(call.mode, call.data['text']) for call in stub.calls] == [('sendMessage', text)]
    assert capsys.readouterr().out == text + '\n'


def test_long_message_that_is_not_a_str_is_sent_as_document(stub):
    message = u'я'.encode('utf-8') * (MAX_MESSAGE + 1)

    assert Message(stub).send(message) is True

    assert [call.mode for call in stub.calls] == ['sendDocument']
    assert stub.calls[0].files['document'].content == message
    assert stub.calls[0].data['caption'] == u'я' * MAX_CAPTION


def test_bytes_message_is_measured_in_characters(stub):
    message = u'я'.encode('utf-8') * MAX_MESSAGE  # Twice as many bytes as characters

    Message(stub).send(message)

    assert [call.mode for call in stub.calls] == ['sendMessage']


def test_long_message_is_sent_as_document_from_memory(stub, tmp_path):
    text = u'Длинный \U0001F600 ' * (MAX_MESSAGE // 5)
    assert len(text) > MAX_MESSAGE

    result = Message(stub, tmp_dir=str(tmp_path)).send(text)

    assert result is True
    assert [call.mode for call in stub.calls] == ['sendDocument']
    assert list(stub.calls[0].files) == ['document']
    sent = stub.calls[0].files['document']
    assert sent.name == 'message.txt'
    assert sent.path is None, 'the message was written to a file'
    assert sent.content == text.encode('utf-8')
    assert os.listdir(str(tmp_path)) == []


def test_long_message_document_caption_is_start_of_message(stub, tmp_path):
    text = ''.join(str(number % 10) for number in range(MAX_MESSAGE + 1))

    Message(stub, tmp_dir=str(tmp_path)).send(text)

    assert stub.calls[0].data == {'chat_id': CHAT_ID, 'caption': text[:MAX_CAPTION]}


@pytest.mark.parametrize('parse_mode', [None, 'HTML', 'Markdown', ''])
def test_long_message_document_caption_is_plain_text_whatever_the_parse_mode(stub, tmp_path, lines, parse_mode):
    """
    The caption is the start of the message cut to the caption limit: the cut can split an entity, so it is
    sent without a parse mode. Nothing is printed about the cut: the whole text is in the document.
    """
    text = '<b>build_1</b> ' * (MAX_MESSAGE // 10)
    assert len(text) > MAX_MESSAGE

    assert Message(stub, tmp_dir=str(tmp_path)).send(text, parse_mode=parse_mode) is True

    assert [call.data for call in stub.calls] == [{'chat_id': CHAT_ID, 'caption': text[:MAX_CAPTION]}]
    assert lines == []


def test_long_message_shorter_than_the_caption_limit_has_a_plain_caption(stub, monkeypatch):
    monkeypatch.setattr(Message, '_MAX_MESSAGE_LENGTH', 10)

    Message(stub).send('*twelve_chars')

    assert [(call.mode, call.data) for call in stub.calls] == [
        ('sendDocument', {'chat_id': CHAT_ID, 'caption': '*twelve_chars'})
    ]


def test_long_message_does_not_use_tmp_dir(stub, tmp_path, monkeypatch):
    """
    tmp_dir does not exist: no file is written, so the message is sent all the same.
    """
    monkeypatch.setattr(Message, 'make_doc', failing(AssertionError('make_doc was called')))
    missing = tmp_path / 'missing' / 'tmp'

    assert Message(stub, tmp_dir=str(missing)).send('L' * (MAX_MESSAGE + 1)) is True

    assert [call.mode for call in stub.calls] == ['sendDocument']
    assert not missing.exists()
    assert os.listdir(str(tmp_path)) == []


@pytest.mark.parametrize('newline', ['\n', '\r\n', '\r'], ids=['LF', 'CRLF', 'CR'])
def test_long_message_document_keeps_the_line_ends_of_the_message(stub, newline):
    text = (u'файл;статус' + newline) * MAX_MESSAGE

    Message(stub).send(text)

    assert stub.calls[0].files['document'].content == text.encode('utf-8')


def test_long_message_with_a_lone_surrogate_is_uploaded_with_a_backslash_escape(stub):
    text = 'm' * MAX_MESSAGE + u'\ud800'

    assert Message(stub).send(text) is True

    assert stub.calls[0].files['document'].content == b'm' * MAX_MESSAGE + b'\\ud800'


@pytest.mark.parametrize('position', [0, 10, MAX_CAPTION - 1], ids=['first', 'eleventh', 'last-of-the-caption'])
def test_long_message_with_a_lone_surrogate_in_its_start_has_the_escape_in_its_caption_too(stub, position):
    """
    The caption is the start of the message, and a request cannot be built with a lone surrogate: the message
    was not sent. The caption has the backslash escape that the document has, and it is cut to the limit after
    the escape, which makes the text longer.
    """
    text = 'm' * position + u'\udc80' + 'm' * MAX_MESSAGE
    escaped = 'm' * position + u'\\udc80' + 'm' * MAX_MESSAGE

    assert Message(stub).send(text) is True

    assert [call.mode for call in stub.calls] == ['sendDocument']
    assert stub.calls[0].data == {'chat_id': CHAT_ID, 'caption': escaped[:MAX_CAPTION]}
    assert len(stub.calls[0].data['caption']) == MAX_CAPTION
    assert stub.calls[0].files['document'].content == escaped.encode('ascii')


def test_long_message_with_a_lone_surrogate_after_its_start_has_the_start_as_its_caption(stub):
    text = 'm' * MAX_CAPTION + u'\udc80' + 'm' * MAX_MESSAGE

    assert Message(stub).send(text) is True

    assert stub.calls[0].data == {'chat_id': CHAT_ID, 'caption': 'm' * MAX_CAPTION}


def test_long_message_caption_with_an_escape_is_cut_to_the_caption_limit_in_use(stub, monkeypatch):
    monkeypatch.setattr(Config, 'MAX_CAPTCHA_LENGTH', 8)

    assert Message(stub).send(u'ab\ud800' + 'm' * MAX_MESSAGE) is True

    assert stub.calls[0].data == {'chat_id': CHAT_ID, 'caption': u'ab\\ud800'}


def test_long_message_caption_keeps_what_utf8_can_encode(stub):
    """
    Only what UTF-8 cannot encode becomes an escape: a backslash, Cyrillic and an emoji stay as they are.
    """
    start = u'C:\\reports\\отчёт \U0001F600 \\udc80 '
    text = start + 'm' * MAX_MESSAGE

    assert Message(stub).send(text) is True

    assert stub.calls[0].data == {'chat_id': CHAT_ID, 'caption': text[:MAX_CAPTION]}
    assert stub.calls[0].data['caption'].startswith(start)


@pytest.mark.parametrize('result', [True, False])
def test_long_message_result_of_post_is_returned(tmp_path, result):
    requests = StubRequests(result)

    assert Message(requests, tmp_dir=str(tmp_path)).send('L' * (MAX_MESSAGE + 1)) is result

    assert len(requests.calls) == 1
    assert os.listdir(str(tmp_path)) == []


def test_long_message_is_printed_with_out_msg(stub, tmp_path, capsys):
    text = 'P' * (MAX_MESSAGE + 1)

    Message(stub, tmp_dir=str(tmp_path)).send(text, out_msg=True)

    assert capsys.readouterr().out == text + '\n'
    assert [call.mode for call in stub.calls] == ['sendDocument']


# ---------------------------------------------------------------- Message.send: the repeat as plain text

def test_message_that_telegram_cannot_parse_is_sent_again_as_plain_text(lines):
    requests = StubRequests(PARSE_ERROR, True)

    assert Message(requests).send('Bug_12345.docx: conversion failed') is True

    assert [(call.mode, call.data) for call in requests.calls] == [
        ('sendMessage', {'chat_id': CHAT_ID, 'text': 'Bug_12345.docx: conversion failed', 'parse_mode': 'Markdown'}),
        ('sendMessage', {'chat_id': CHAT_ID, 'text': 'Bug_12345.docx: conversion failed'}),
    ]
    assert lines == [PLAIN_TEXT_LINE.format('sendMessage')]
    assert requests.last_error is None


def test_message_that_is_refused_as_plain_text_too_is_not_sent_a_third_time(lines):
    requests = StubRequests(PARSE_ERROR, 'HTTP 400: Bad Request: message text is empty')

    assert Message(requests).send('a_b', parse_mode='HTML') is False

    assert [call.data.get('parse_mode') for call in requests.calls] == ['HTML', None]
    assert lines == [PLAIN_TEXT_LINE.format('sendMessage')]
    assert requests.last_error == 'HTTP 400: Bad Request: message text is empty'


def test_plain_text_message_that_is_refused_is_not_sent_again(lines):
    requests = StubRequests(PARSE_ERROR)

    assert Message(requests).send('a_b', parse_mode='') is False

    assert len(requests.calls) == 1
    assert lines == []


@pytest.mark.parametrize('reason', [
    'HTTP 400: Bad Request: chat not found',
    'HTTP 403: Forbidden: bot was blocked by the user',
    "HTTP 500: Internal Server Error: can't parse entities",
    "ConnectionError: can't parse entities",
    False,
], ids=['other-400', '403', '500', 'network', 'no-reason'])
def test_message_that_failed_for_another_reason_is_not_sent_again(lines, reason):
    requests = StubRequests(reason)

    assert Message(requests).send('a_b') is False

    assert len(requests.calls) == 1
    assert lines == []


# ---------------------------------------------------------------- Message.make_doc

def test_make_doc_writes_message_txt_in_tmp_dir(stub, tmp_path):
    path = Message(stub, tmp_dir=str(tmp_path)).make_doc('document text')

    assert path == os.path.join(str(tmp_path), 'message.txt')
    assert (tmp_path / 'message.txt').read_bytes() == b'document text'


def test_make_doc_uses_custom_name(stub, tmp_path):
    path = Message(stub, tmp_dir=str(tmp_path)).make_doc('caption text', 'full_caption.txt')

    assert path == os.path.join(str(tmp_path), 'full_caption.txt')
    assert (tmp_path / 'full_caption.txt').read_bytes() == b'caption text'
    assert not (tmp_path / 'message.txt').exists()


def test_make_doc_accepts_name_as_keyword(stub, tmp_path):
    path = Message(stub, tmp_dir=str(tmp_path)).make_doc(message='text', name='named.txt')

    assert path == os.path.join(str(tmp_path), 'named.txt')


@pytest.mark.parametrize('text', [
    u'Привет, мир',  # Cyrillic
    u'\U0001F680 emoji ✅',
    u'中文 éè €',
])
def test_make_doc_writes_utf8_without_bom(stub, tmp_path, text):
    path = Message(stub, tmp_dir=str(tmp_path)).make_doc(text)

    with open(path, 'rb') as file:
        assert file.read() == text.encode('utf-8')


@pytest.mark.parametrize('encoding', ['cp1251', 'utf-16'])
def test_make_doc_writes_in_given_encoding(stub, tmp_path, encoding):
    text = u'Привет, мир'
    path = Message(stub, tmp_dir=str(tmp_path)).make_doc(text, 'encoded.txt', encoding=encoding)

    with open(path, 'rb') as file:
        assert file.read() == text.encode(encoding)


def test_make_doc_writes_empty_message(stub, tmp_path):
    path = Message(stub, tmp_dir=str(tmp_path)).make_doc('')

    assert os.path.getsize(path) == 0


def test_make_doc_replaces_existing_file(stub, tmp_path):
    (tmp_path / 'message.txt').write_bytes(b'old and much longer content')

    path = Message(stub, tmp_dir=str(tmp_path)).make_doc('new')

    assert (tmp_path / 'message.txt').read_bytes() == b'new'
    assert path == os.path.join(str(tmp_path), 'message.txt')


@pytest.mark.parametrize('newline', ['\n', '\r\n', '\r'], ids=['LF', 'CRLF', 'CR'])
def test_make_doc_writes_the_line_ends_of_the_message(stub, tmp_path, newline):
    """
    The file has the bytes of the text on every platform: on Windows a '\\n' does not become '\\r\\n'.
    """
    text = u'first line' + newline + u'second line' + newline

    path = Message(stub, tmp_dir=str(tmp_path)).make_doc(text)

    with open(path, 'rb') as file:
        assert file.read() == text.encode('utf-8')


@pytest.mark.parametrize('message, content', [
    (None, b''), (5, b'5'), (b'bytes \xd1\x8f', u'bytes я'.encode('utf-8')),
], ids=['None', 'int', 'bytes'])
def test_make_doc_converts_what_is_not_a_str(stub, tmp_path, message, content):
    path = Message(stub, tmp_dir=str(tmp_path)).make_doc(message)

    assert (tmp_path / 'message.txt').read_bytes() == content
    assert path == os.path.join(str(tmp_path), 'message.txt')


@pytest.mark.parametrize('text, encoding, content', [
    (u'text \ud800 end', 'utf-8', b'text \\ud800 end'),
    (u'отчёт ok', 'ascii', b'\\u043e\\u0442\\u0447\\u0451\\u0442 ok'),
], ids=['lone-surrogate', 'ascii'])
def test_make_doc_writes_what_the_encoding_cannot_represent_as_a_backslash_escape(
        stub, tmp_path, text, encoding, content
):
    path = Message(stub, tmp_dir=str(tmp_path)).make_doc(text, encoding=encoding)

    with open(path, 'rb') as file:
        assert file.read() == content


def test_make_doc_does_not_post(stub, tmp_path):
    Message(stub, tmp_dir=str(tmp_path)).make_doc('text')

    assert stub.calls == []


# ---------------------------------------------------------------- Send

def test_send_cannot_be_instantiated():
    with pytest.raises(TypeError):
        Send()


def test_subclass_without_send_cannot_be_instantiated():
    class NoSend(Send):
        pass

    with pytest.raises(TypeError):
        NoSend()


def test_subclass_with_send_can_be_instantiated_and_reach_base_send():
    class Recorder(Send):
        def send(self, *args, **kwargs):
            self.sent = (args, kwargs)
            return super(Recorder, self).send(*args, **kwargs)

    recorder = Recorder()

    assert recorder.send(1, key='value') is False  # The base class sends nothing
    assert recorder.sent == ((1,), {'key': 'value'})


@pytest.mark.parametrize('cls', [Document, Message, MediaGroup])
def test_senders_implement_send(cls):
    assert issubclass(cls, Send)
    assert 'send' not in cls.__abstractmethods__
    assert cls.__abstractmethods__ == frozenset()


# ---------------------------------------------------------------- Send._get_parse_mode

@pytest.mark.parametrize('parse_mode, expected', [
    (None, 'Markdown'), ('', None), (False, None), ('HTML', 'HTML'), ('MarkdownV2', 'MarkdownV2'),
])
def test_parse_mode_of_a_send(stub, parse_mode, expected):
    assert Config.DEFAULT_PARSE_MOD == 'Markdown'
    assert Sender(stub)._get_parse_mode(parse_mode) == expected


@pytest.mark.parametrize('default', ['', None, False])
def test_empty_default_parse_mode_means_plain_text(stub, monkeypatch, default):
    monkeypatch.setattr(Config, 'DEFAULT_PARSE_MOD', default)

    assert Sender(stub)._get_parse_mode(None) is None
    assert Sender(stub)._get_parse_mode('HTML') == 'HTML'


def test_default_parse_mode_is_read_from_config_at_call_time(stub, monkeypatch):
    sender = Sender(stub)
    monkeypatch.setattr(Config, 'DEFAULT_PARSE_MOD', 'HTML')

    assert sender._get_parse_mode(None) == 'HTML'
    assert sender._get_parse_mode('') is None


@pytest.mark.parametrize('override, expected', [('MarkdownV2', 'MarkdownV2'), ('', None)])
def test_parse_mode_of_the_class_comes_before_the_config(stub, monkeypatch, override, expected):
    assert Send._DEFAULT_PARSE_MOD is None
    monkeypatch.setattr(Sender, '_DEFAULT_PARSE_MOD', override)

    assert Sender(stub)._get_parse_mode(None) == expected
    assert Sender(stub)._get_parse_mode('HTML') == 'HTML'


# ---------------------------------------------------------------- Send._post

DATA = {'chat_id': CHAT_ID, 'text': 'a_b', 'parse_mode': 'Markdown'}
PLAIN_DATA = {'chat_id': CHAT_ID, 'text': 'a_b'}


def test_post_that_is_accepted_makes_one_request(stub, lines):
    sender = Sender(stub)

    assert sender._post('sendMessage', DATA, plain_data=PLAIN_DATA) is True

    assert [(call.mode, call.data, call.files) for call in stub.calls] == [('sendMessage', DATA, {})]
    assert stub.calls[0].kwargs == {'max_request_attempts': None}
    assert sender.sent_as_plain_text is False
    assert lines == []


def test_post_passes_files_and_attempts_to_both_requests(lines):
    requests = StubRequests(PARSE_ERROR, True)
    files = {'document': ('report.txt', b'content')}
    sender = Sender(requests)

    assert sender._post('sendDocument', DATA, files, PLAIN_DATA, max_request_attempts=3) is True

    assert [call.data for call in requests.calls] == [DATA, PLAIN_DATA]
    assert [call.files['document'].content for call in requests.calls] == [b'content', b'content']
    assert [call.kwargs for call in requests.calls] == [{'max_request_attempts': 3}] * 2
    assert sender.sent_as_plain_text is True
    assert lines == [PLAIN_TEXT_LINE.format('sendDocument')]


def test_post_returns_the_result_of_the_repeat(lines):
    requests = StubRequests(PARSE_ERROR, False)
    sender = Sender(requests)

    assert sender._post('sendMessage', DATA, plain_data=PLAIN_DATA) is False

    assert len(requests.calls) == 2
    assert sender.sent_as_plain_text is True
    assert requests.last_error == 'ConnectTimeout: no answer'


def test_post_repeats_only_once(lines):
    requests = StubRequests(PARSE_ERROR)

    assert Sender(requests)._post('sendMessage', DATA, plain_data=PLAIN_DATA) is False

    assert [call.data for call in requests.calls] == [DATA, PLAIN_DATA]
    assert lines == [PLAIN_TEXT_LINE.format('sendMessage')]


@pytest.mark.parametrize('plain_data', [None, DATA, dict(DATA)], ids=['None', 'same', 'equal'])
def test_post_of_plain_text_is_not_repeated(lines, plain_data):
    requests = StubRequests(PARSE_ERROR)
    sender = Sender(requests)

    assert sender._post('sendMessage', DATA, plain_data=plain_data) is False

    assert len(requests.calls) == 1
    assert sender.sent_as_plain_text is False
    assert lines == []


def test_post_forgets_the_repeat_of_the_post_before(lines):
    requests = StubRequests(PARSE_ERROR, True, True)
    sender = Sender(requests)

    sender._post('sendMessage', DATA, plain_data=PLAIN_DATA)
    assert sender.sent_as_plain_text is True

    sender._post('sendMessage', DATA, plain_data=PLAIN_DATA)
    assert sender.sent_as_plain_text is False
    assert len(requests.calls) == 3


@pytest.mark.parametrize('reason', [
    PARSE_ERROR,
    "HTTP 400: Bad Request: can't parse entities: Unsupported start tag \"x\" at byte offset 3",
    "HTTP 400: Bad Request: can't parse InputMedia: Can't parse entities: Can't find end of the entity",
    "HTTP 400: Bad Request: can't parse caption entities",
    u"HTTP 400: Bad Request: can’t parse entities",
    "HTTP 400: Bad Request: cant parse entities",
    "HTTP 400: BAD REQUEST: CAN'T PARSE ENTITIES",
    "HTTP 400: Bad Request: can't parse message text: Can't find end of the entity starting at byte offset 3",
])
def test_refusal_of_the_entities_is_recognised(reason):
    requests = StubRequests(reason, True)

    assert Sender(requests)._post('sendMessage', DATA, plain_data=PLAIN_DATA) is True
    assert len(requests.calls) == 2


@pytest.mark.parametrize('reason', [
    'HTTP 400: Bad Request: chat not found',
    "HTTP 400: Bad Request: can't parse reply markup JSON object",
    'HTTP 400: Bad Request: message entities are too long',
    'HTTP 400: Bad Request: unparsed identity',
    "HTTP 401: Unauthorized: can't parse entities",
    "HTTP 4000: can't parse entities",
    "HTTP 500: can't parse entities",
    "Telegram said HTTP 400: Bad Request: can't parse entities",
    "ReadTimeout: can't parse entities",
    "the Telegram token is not set",
])
def test_other_reasons_are_not_a_refusal_of_the_entities(reason):
    requests = StubRequests(reason, True)

    assert Sender(requests)._post('sendMessage', DATA, plain_data=PLAIN_DATA) is False
    assert len(requests.calls) == 1


@pytest.mark.parametrize('last_error', [None, 400, b"HTTP 400: can't parse entities"])
def test_reason_that_is_not_a_text_is_not_a_refusal_of_the_entities(last_error):
    requests = StubRequests(False)
    sender = Sender(requests)
    requests.last_error = last_error

    assert sender._is_parse_error() is False


def test_requests_without_last_error_is_not_asked_again():
    class OldRequests(object):
        def __init__(self):
            self.calls = 0

        def post(self, mode, data=None, files=None, max_request_attempts=None):
            self.calls += 1
            return False

    requests = OldRequests()

    assert Sender(requests)._post('sendMessage', DATA, plain_data=PLAIN_DATA) is False
    assert requests.calls == 1


# ---------------------------------------------------------------- Send: arguments

@pytest.mark.parametrize('value, text', [
    (None, ''), ('text', 'text'), (7, '7'), (b'caf\xc3\xa9', u'café'), (b'\xff', '\\xff'),
], ids=['None', 'str', 'int', 'bytes', 'not-utf8'])
def test_text_argument_becomes_a_str(value, text):
    assert Send._text(value) == text


def test_no_paths_give_an_empty_list():
    assert Send._paths(None) == []


@pytest.mark.parametrize('path', [
    'C:/out/report.zip', b'/tmp/report.zip', pathlib.PurePosixPath('out/report.zip'), '',
], ids=['str', 'bytes', 'PathLike', 'empty-str'])
def test_one_path_is_one_file_and_not_a_list_of_characters(path):
    paths = Send._paths(path)

    assert paths == [path]
    assert paths[0] is path


@pytest.mark.parametrize('make', [
    lambda: ['a.txt', 'b.txt'], lambda: ('a.txt', 'b.txt'), lambda: iter(['a.txt', 'b.txt']),
    lambda: (name for name in ['a.txt', 'b.txt']), lambda: {'a.txt': 1, 'b.txt': 2},
], ids=['list', 'tuple', 'iterator', 'generator', 'dict'])
def test_paths_of_any_iterable_become_a_list(make):
    assert Send._paths(make()) == ['a.txt', 'b.txt']


def test_paths_are_a_new_list():
    given = ['a.txt', None, 5]

    paths = Send._paths(given)

    assert paths == given and paths is not given


@pytest.mark.parametrize('paths', [[], (), iter([])], ids=['list', 'tuple', 'iterator'])
def test_empty_paths_give_an_empty_list(paths):
    assert Send._paths(paths) == []


@pytest.mark.parametrize('value', [5, 0, 2.5, True, object()], ids=['int', 'zero', 'float', 'bool', 'object'])
def test_value_that_is_neither_a_path_nor_an_iterable_is_one_path(value):
    """
    Nothing is raised for it: the sender skips it later with the line of a file that cannot be sent.
    """
    paths = Send._paths(value)

    assert paths == [value] and paths[0] is value


def test_paths_of_a_sequence_without_iter_become_a_list():
    class Reports(object):
        def __getitem__(self, index):
            return ['a.txt', 'b.txt'][index]

    assert Send._paths(Reports()) == ['a.txt', 'b.txt']


def test_error_of_the_iterable_of_paths_is_not_taken_for_one_path():
    """
    A TypeError that the caller's generator raises is the caller's error, not a value that cannot be iterated.
    """
    def found_reports():
        yield 'a.txt'
        raise TypeError('the search of the reports failed')

    with pytest.raises(TypeError, match='the search of the reports failed'):
        Send._paths(found_reports())


# ---------------------------------------------------------------- Send: the name of an uploaded file

@pytest.mark.parametrize('name, escaped', [
    (u'sur\udc80.csv', u'sur\\udc80.csv'),
    (u'\udcee\udcf2\udcf7\udcb8\udcf2.csv', u'\\udcee\\udcf2\\udcf7\\udcb8\\udcf2.csv'),
    (u'half \ud83d emoji.log', u'half \\ud83d emoji.log'),
    (u'отчёт \udcff ✅.csv', u'отчёт \\udcff ✅.csv'),
], ids=['one-byte', 'cp1251-name', 'half-of-an-emoji', 'among-cyrillic'])
def test_file_name_that_utf8_cannot_encode_is_escaped_for_the_upload(name, escaped):
    """
    On Linux a file name with bytes that are not UTF-8 is read as a str with lone surrogates (os.listdir,
    os.fsdecode). A request cannot be built with it: each of them becomes a backslash escape.
    """
    assert Send._escape_name(name) == escaped
    assert Send._escape_name(name).encode('utf-8').decode('utf-8') == escaped
    assert MediaGroup._get_name(os.path.join('reports', name)) == escaped


@pytest.mark.parametrize('name', [
    'report.csv', u'отчёт ✅ 完成.csv', 'back\\slash and "quotes".txt', '\\udc80.csv', '',
], ids=['ascii', 'utf8', 'backslash', 'escape-as-text', 'empty'])
def test_file_name_that_utf8_can_encode_is_uploaded_as_it_is(name):
    assert Send._escape_name(name) == name


def test_opened_document_gets_a_name_for_the_upload_only_when_utf8_cannot_encode_its_own():
    """
    requests names an uploaded file after the opened file. With a name that cannot be encoded the document is given
    to post() as (name, file); any other document is the opened file itself, as before.
    """
    odd = SimpleNamespace(name=os.path.join('reports', u'sur\udc80.csv'))
    usual = SimpleNamespace(name=os.path.join(u'reports\udc80', u'отчёт.csv'))

    assert Document._with_name(odd) == (u'sur\\udc80.csv', odd)
    assert Document._with_name(odd)[1] is odd
    assert Document._with_name(usual) is usual


@pytest.mark.parametrize('name', [None, 7, b'report.csv'], ids=['None', 'int', 'bytes'])
def test_opened_document_whose_name_is_not_a_str_is_given_as_it_is(name):
    document = SimpleNamespace(name=name)

    assert Document._with_name(document) is document


# ---------------------------------------------------------------- Send: a skipped file and the reasons of a failure

def test_skipped_file_is_one_line_and_one_reason(stub, lines):
    errors = ['an earlier reason']

    assert Sender(stub)._skip_file('reports/run.log', 'the file does not exist', errors) is None

    assert lines == ['|WARNING| File skipped: reports/run.log: the file does not exist']
    assert errors == ['an earlier reason', 'File skipped: reports/run.log: the file does not exist']


@pytest.mark.parametrize('path, shown', [
    ('reports/run.log', 'reports/run.log'),
    (b'reports/run.log', 'reports/run.log'),
    (pathlib.PurePosixPath('reports/run.log'), 'reports/run.log'),
    ('', ''),
    (None, 'None'),
    (5, '5'),
    (['a.txt'], "['a.txt']"),
], ids=['str', 'bytes', 'PathLike', 'empty', 'None', 'int', 'list'])
def test_path_of_a_skipped_file_is_shown_as_text(stub, lines, path, shown):
    assert Send._path_text(path) == shown

    Sender(stub)._skip_file(path, 'the file is empty')

    assert lines == ['|WARNING| File skipped: {}: the file is empty'.format(shown)]


def test_path_whose_bytes_cannot_be_decoded_is_shown_and_does_not_raise(stub, lines):
    Sender(stub)._skip_file(b'run_\xff.log', 'the file is empty')

    assert len(lines) == 1
    assert lines[0].startswith('|WARNING| File skipped: ') and lines[0].endswith(': the file is empty')
    assert 'run_' in lines[0]


def test_skipped_file_is_printed_in_red_through_the_log_of_the_package(stub, monkeypatch):
    calls = []
    monkeypatch.setattr(TelegramRequests, '_log', staticmethod(lambda *args, **kwargs: calls.append((args, kwargs))))

    Sender(stub)._skip_file('run.log', 'the file is empty')

    assert calls == [(('|WARNING| File skipped: run.log: the file is empty',), {})]


def test_skipped_file_is_printed_once(stub, capsys):
    Sender(stub)._skip_file('run.log', 'the file is empty')

    assert capsys.readouterr().out.count('File skipped: run.log: the file is empty') == 1


def test_reason_of_a_skipped_file_is_one_line_and_is_cut(stub, lines):
    errors = []

    Sender(stub)._skip_file('run.log', 'first line\r\n  second line\n\n' + 'x' * 2 * MAX_REASON_LENGTH, errors)

    reason = ('first line second line ' + 'x' * MAX_REASON_LENGTH)[:MAX_REASON_LENGTH] + '...'
    assert errors == ['File skipped: run.log: ' + reason]
    assert lines == ['|WARNING| ' + errors[0]]


def test_very_long_path_of_a_skipped_file_is_cut_and_the_reason_is_still_shown(stub, lines):
    errors = []
    path = 'reports/' * 100 + 'run\n.log'

    Sender(stub)._skip_file(path, 'the file does not exist', errors)

    assert errors == ['File skipped: ' + ('reports/' * 100)[:MAX_REASON_LENGTH] + '...: the file does not exist']
    assert lines == ['|WARNING| ' + errors[0]]


def test_line_end_in_the_path_of_a_skipped_file_does_not_split_the_line(stub, lines):
    errors = []

    Sender(stub)._skip_file('run\r\n.log', 'the file does not exist', errors)

    assert errors == ['File skipped: run .log: the file does not exist']
    assert lines == ['|WARNING| ' + errors[0]]


def test_reason_of_exactly_the_limit_is_not_cut():
    text = 'r' * MAX_REASON_LENGTH

    assert MAX_REASON_LENGTH == 500
    assert Send._shorten(text) == text
    assert Send._shorten(text + 'r') == text + '...'


def test_failed_send_leaves_its_reasons_in_last_error(stub):
    stub.last_error = 'the reason of an earlier request'

    assert Sender(stub)._finish(['File skipped: a.txt: the file is empty', 'HTTP 400: Bad Request']) is False

    assert stub.last_error == 'File skipped: a.txt: the file is empty; HTTP 400: Bad Request'


def test_send_without_reasons_is_a_success_and_clears_last_error(stub):
    stub.last_error = 'the reason of an earlier request'

    assert Sender(stub)._finish([]) is True

    assert stub.last_error is None


def test_one_reason_is_left_as_it_is(stub):
    assert Sender(stub)._finish(['File skipped: a.txt: the file is empty']) is False

    assert stub.last_error == 'File skipped: a.txt: the file is empty'


# ---------------------------------------------------------------- Send: the private temp directory

def test_temp_directory_is_made_when_its_path_is_asked_for(tmp_path):
    with TempDir(str(tmp_path)) as temp_dir:
        assert os.listdir(str(tmp_path)) == []

        path = temp_dir.path

        assert os.path.isdir(path)
        assert os.path.dirname(path) == str(tmp_path)
        assert os.path.basename(path).startswith('telegram_')
        assert temp_dir.path == path
        assert os.listdir(str(tmp_path)) == [os.path.basename(path)]


def test_temp_directory_is_removed_with_its_files_when_the_block_ends(tmp_path):
    with TempDir(str(tmp_path)) as temp_dir:
        path = pathlib.Path(temp_dir.path)
        (path / 'nested').mkdir()
        (path / 'nested' / 'archive.zip').write_bytes(b'zip')
        (path / 'report.zip').write_bytes(b'zip')

    assert os.listdir(str(tmp_path)) == []


def test_temp_directory_is_removed_after_an_error(tmp_path):
    with pytest.raises(RuntimeError, match='the send failed'):
        with TempDir(str(tmp_path)) as temp_dir:
            pathlib.Path(temp_dir.path, 'report.zip').write_bytes(b'zip')
            raise RuntimeError('the send failed')

    assert os.listdir(str(tmp_path)) == []


def test_temp_directory_is_removed_after_an_interrupt(tmp_path):
    with pytest.raises(KeyboardInterrupt):
        with TempDir(str(tmp_path)) as temp_dir:
            pathlib.Path(temp_dir.path, 'report.zip').write_bytes(b'zip')
            raise KeyboardInterrupt()

    assert os.listdir(str(tmp_path)) == []


def test_temp_directory_that_was_not_used_makes_and_removes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(send_module.tempfile, 'mkdtemp', failing(AssertionError('a directory was made')))
    monkeypatch.setattr(send_module.shutil, 'rmtree', failing(AssertionError('a directory was removed')))

    with TempDir(str(tmp_path)):
        pass

    assert os.listdir(str(tmp_path)) == []


def test_temp_directory_has_an_absolute_path_for_a_relative_parent(tmp_path, monkeypatch):
    (tmp_path / 'results' / 'tmp').mkdir(parents=True)
    monkeypatch.chdir(tmp_path)

    with TempDir(os.path.join('results', 'tmp')) as temp_dir:
        path = temp_dir.path

        assert os.path.isabs(path)
        assert os.path.samefile(os.path.dirname(path), str(tmp_path / 'results' / 'tmp'))

    assert not os.path.exists(path)


def test_temp_directory_makes_new_directories_inside_itself(tmp_path):
    with TempDir(str(tmp_path)) as temp_dir:
        first, second = temp_dir.make_dir(), temp_dir.make_dir()

        assert first != second
        assert os.path.isdir(first) and os.path.isdir(second)
        assert os.path.dirname(first) == os.path.dirname(second) == temp_dir.path
        assert os.listdir(str(tmp_path)) == [os.path.basename(temp_dir.path)]

    assert os.listdir(str(tmp_path)) == []


def test_two_temp_directories_do_not_share_a_path(tmp_path):
    with TempDir(str(tmp_path)) as first, TempDir(str(tmp_path)) as second:
        assert first.path != second.path
        names = [os.path.basename(first.path), os.path.basename(second.path)]
        assert sorted(os.listdir(str(tmp_path))) == sorted(names)

    assert os.listdir(str(tmp_path)) == []


@pytest.mark.parametrize('convert', [os.fsencode, pathlib.Path], ids=['bytes', 'PathLike'])
def test_temp_directory_takes_a_parent_that_is_not_a_str(tmp_path, system_tmp, convert):
    parent = tmp_path / 'parent'
    parent.mkdir()

    with TempDir(convert(str(parent))) as temp_dir:
        assert isinstance(temp_dir.path, str)
        assert os.path.dirname(temp_dir.path) == str(parent)

    assert os.listdir(str(system_tmp)) == []


@pytest.mark.parametrize('kind', ['None', 'empty', 'missing', 'file', 'number'])
def test_temp_directory_goes_to_the_system_temp_dir_when_the_parent_cannot_be_used(tmp_path, system_tmp, kind):
    """
    A parent that does not exist is not made: the caller did not ask for a directory there.
    """
    (tmp_path / 'file.txt').write_bytes(b'not a directory')
    parent = {
        'None': None, 'empty': '', 'missing': str(tmp_path / 'missing' / 'tmp'), 'file': str(tmp_path / 'file.txt'),
        'number': 5
    }[kind]

    with TempDir(parent) as temp_dir:
        path = temp_dir.path

        assert os.path.isdir(path)
        assert os.path.dirname(path) == str(system_tmp)
        assert os.path.basename(path).startswith('telegram_')

    assert os.listdir(str(system_tmp)) == []
    assert not (tmp_path / 'missing').exists()
    assert sorted(os.listdir(str(tmp_path))) == ['file.txt', 'system_tmp']


def test_temp_directory_that_cannot_be_made_anywhere_raises_os_error(tmp_path, monkeypatch):
    monkeypatch.setattr(send_module.tempfile, 'mkdtemp', failing(OSError(28, 'No space left on device')))

    with TempDir(str(tmp_path)) as temp_dir:
        with pytest.raises(OSError):
            temp_dir.path


def test_temp_directory_that_cannot_be_removed_does_not_raise(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(send_module.shutil, 'rmtree', lambda path, **kwargs: calls.append((path, kwargs)))

    with TempDir(str(tmp_path)) as temp_dir:
        path = temp_dir.path

    assert calls == [(path, {'ignore_errors': True})]


def test_cleanup_twice_removes_once(tmp_path, monkeypatch):
    temp_dir = TempDir(str(tmp_path))
    path = temp_dir.path

    temp_dir.cleanup()
    assert not os.path.exists(path)

    monkeypatch.setattr(send_module.shutil, 'rmtree', failing(AssertionError('removed twice')))
    temp_dir.cleanup()


def test_sender_makes_its_temp_directory_in_its_tmp_dir(stub, tmp_path, system_tmp):
    own = tmp_path / 'own'
    own.mkdir()

    with Sender(stub, str(own))._temp_dir() as temp_dir:
        assert os.path.dirname(temp_dir.path) == str(own)

    with Document(stub, str(own))._temp_dir() as temp_dir:
        assert os.path.dirname(temp_dir.path) == str(own)

    assert os.listdir(str(own)) == [] and os.listdir(str(system_tmp)) == []


def test_sender_without_tmp_dir_makes_its_temp_directory_in_the_system_temp_dir(stub, system_tmp):
    with Sender(stub)._temp_dir() as temp_dir:
        assert isinstance(temp_dir, TempDir)
        assert os.path.dirname(temp_dir.path) == str(system_tmp)

    assert os.listdir(str(system_tmp)) == []
