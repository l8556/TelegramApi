# -*- coding: utf-8 -*-
"""
Unit tests of telegram/Send outside the send paths of MediaGroup and Document:
Caption.prepare, Document.prepare and Document._generate_data, Message.send and Message.make_doc,
and the abstract Send base class. No network: TelegramRequests is replaced by StubRequests.
"""
import importlib
import os
import zipfile
from tempfile import gettempdir
from types import SimpleNamespace

import pytest

from telegram.config import Config
from telegram.Send import Document, MediaGroup, Message
from telegram.Send.Send import Send
from telegram.Send.tools import Caption

document_module = importlib.import_module('telegram.Send.Document')

CHAT_ID = '-1009876543210'
MAX_CAPTION = Config.MAX_CAPTCHA_LENGTH
MAX_MESSAGE = Config.MAX_MESSAGE_LENGTH


class StubRequests(object):
    """
    Stands in for TelegramRequests: has auth.chat_id and records every post() call.
    For every file it keeps its path, its content and whether it existed on disk at the moment of the call.
    """

    def __init__(self, result=True):
        self.auth = SimpleNamespace(chat_id=CHAT_ID)
        self.result = result
        self.calls = []

    def post(self, mode, data=None, files=None, **kwargs):
        recorded_files = {}

        for key, file in (files or {}).items():
            recorded_files[key] = SimpleNamespace(
                path=file.name, content=file.read(), existed=os.path.exists(file.name)
            )

        self.calls.append(SimpleNamespace(mode=mode, data=dict(data or {}), files=recorded_files, kwargs=kwargs))
        return self.result


@pytest.fixture
def stub():
    return StubRequests()


def zip_contents(archive_path):
    with zipfile.ZipFile(archive_path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def make_dir(root):
    directory = root / 'reports'
    (directory / 'nested').mkdir(parents=True)
    (directory / 'a.txt').write_bytes(b'first file')
    (directory / 'nested' / 'b.txt').write_bytes(b'second file')
    return directory


# ---------------------------------------------------------------- Caption.prepare

def test_caption_limit_comes_from_config():
    assert Caption._captcha_length == Config.MAX_CAPTCHA_LENGTH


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


def test_generate_data_cuts_long_caption(stub):
    data = Document(stub)._generate_data('x' * (MAX_CAPTION + 1), 'Markdown')

    assert data['caption'] == 'x' * MAX_CAPTION


def test_generate_data_passes_parse_mode_as_is(stub):
    assert Document(stub)._generate_data('', None)['parse_mode'] is None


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


def test_document_size_limit_comes_from_config():
    assert Document._MAX_DOCUMENT_SIZE == Config.MAX_DOCUMENT_SIZE


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason='Document.prepare never compresses a file: "not isdir(path) or ..." returns every file as is, '
           'so a file over MAX_DOCUMENT_SIZE is sent uncompressed'
)
def test_prepare_compresses_file_larger_than_max_size_into_tmp_dir(stub, tmp_path, monkeypatch):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', 10)
    path = tmp_path / 'big.log'
    path.write_bytes(b'x' * 100)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()

    result = Document(stub, tmp_dir=str(tmp_dir)).prepare(str(path))

    assert result == str(tmp_dir / 'big.log.zip')
    assert zip_contents(result) == {'big.log': b'x' * 100}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason='Document.prepare returns a directory as is unless os.path.getsize(dir) (0 on Windows, 4096 on Linux) '
           'exceeds MAX_DOCUMENT_SIZE, so the directory is never compressed and cannot be opened for sending'
)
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


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason='Document.prepare names the archive after os.path.basename(path), which is empty for a directory path '
           'with a trailing separator, so the archive is called ".zip"'
)
def test_prepare_names_archive_after_directory_with_trailing_separator(stub, tmp_path, monkeypatch):
    monkeypatch.setattr(Document, '_MAX_DOCUMENT_SIZE', -1)
    directory = make_dir(tmp_path)
    tmp_dir = tmp_path / 'tmp'
    tmp_dir.mkdir()

    result = Document(stub, tmp_dir=str(tmp_dir)).prepare(str(directory) + os.sep)

    assert result == str(tmp_dir / 'reports.zip')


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

    assert result is None
    assert len(stub.calls) == 1
    assert stub.calls[0].mode == 'sendMessage'
    assert stub.calls[0].data == {'chat_id': CHAT_ID, 'text': 'Hello', 'parse_mode': Config.DEFAULT_PARSE_MOD}
    assert stub.calls[0].files == {}


@pytest.mark.parametrize('parse_mode, expected', [
    (None, Config.DEFAULT_PARSE_MOD),
    ('', Config.DEFAULT_PARSE_MOD),
    ('HTML', 'HTML'),
    ('MarkdownV2', 'MarkdownV2'),
])
def test_short_message_parse_mode(stub, tmp_path, parse_mode, expected):
    Message(stub, tmp_dir=str(tmp_path)).send('Hello', parse_mode=parse_mode)

    assert stub.calls[0].data['parse_mode'] == expected


def test_message_of_max_length_is_sent_as_text(stub, tmp_path):
    text = 'm' * MAX_MESSAGE

    Message(stub, tmp_dir=str(tmp_path)).send(text)

    assert [call.mode for call in stub.calls] == ['sendMessage']
    assert stub.calls[0].data['text'] == text
    assert os.listdir(str(tmp_path)) == []


def test_message_is_printed_with_out_msg(stub, tmp_path, capsys):
    Message(stub, tmp_dir=str(tmp_path)).send('Printed text', out_msg=True)

    assert capsys.readouterr().out == 'Printed text\n'
    assert stub.calls[0].data['text'] == 'Printed text'


def test_message_is_not_printed_by_default(stub, tmp_path, capsys):
    Message(stub, tmp_dir=str(tmp_path)).send('Silent text')

    assert capsys.readouterr().out == ''


def test_message_result_of_post_is_not_returned(tmp_path):
    requests = StubRequests(result=False)

    assert Message(requests, tmp_dir=str(tmp_path)).send('Hello') is None
    assert len(requests.calls) == 1


def test_long_message_is_sent_as_document_from_tmp_dir(stub, tmp_path):
    text = u'Длинный \U0001F600 ' * (MAX_MESSAGE // 5)
    assert len(text) > MAX_MESSAGE

    result = Message(stub, tmp_dir=str(tmp_path)).send(text)

    assert result is None
    assert [call.mode for call in stub.calls] == ['sendDocument']
    sent = stub.calls[0].files['document']
    assert sent.path == os.path.join(str(tmp_path), 'message.txt')
    assert sent.existed
    assert sent.content.decode('utf-8') == text


def test_long_message_document_caption_is_start_of_message(stub, tmp_path):
    text = ''.join(str(number % 10) for number in range(MAX_MESSAGE + 1))

    Message(stub, tmp_dir=str(tmp_path)).send(text)

    assert stub.calls[0].data == {
        'chat_id': CHAT_ID, 'caption': text[:MAX_CAPTION], 'parse_mode': Config.DEFAULT_PARSE_MOD
    }


def test_long_message_temp_file_is_deleted_after_sending(stub, tmp_path):
    Message(stub, tmp_dir=str(tmp_path)).send('L' * (MAX_MESSAGE + 1))

    assert stub.calls[0].files['document'].existed
    assert not (tmp_path / 'message.txt').exists()
    assert os.listdir(str(tmp_path)) == []


def test_long_message_temp_file_is_deleted_when_post_fails(tmp_path):
    requests = StubRequests(result=False)

    Message(requests, tmp_dir=str(tmp_path)).send('L' * (MAX_MESSAGE + 1))

    assert len(requests.calls) == 1
    assert os.listdir(str(tmp_path)) == []


def test_long_message_is_printed_with_out_msg(stub, tmp_path, capsys):
    text = 'P' * (MAX_MESSAGE + 1)

    Message(stub, tmp_dir=str(tmp_path)).send(text, out_msg=True)

    assert capsys.readouterr().out == text + '\n'
    assert [call.mode for call in stub.calls] == ['sendDocument']


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason='Message.send drops parse_mode for a long message: the document caption is always sent '
           'with Config.DEFAULT_PARSE_MOD'
)
def test_long_message_document_caption_uses_given_parse_mode(stub, tmp_path):
    text = '<b>build_1</b> ' * (MAX_MESSAGE // 10)
    assert len(text) > MAX_MESSAGE

    Message(stub, tmp_dir=str(tmp_path)).send(text, parse_mode='HTML')

    assert stub.calls[0].data['parse_mode'] == 'HTML'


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


def test_make_doc_keeps_line_breaks(stub, tmp_path):
    text = u'first line\nsecond line\n'

    path = Message(stub, tmp_dir=str(tmp_path)).make_doc(text)

    with open(path, 'r', encoding='utf-8') as file:
        assert file.read() == text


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

    assert recorder.send(1, key='value') is None
    assert recorder.sent == ((1,), {'key': 'value'})


@pytest.mark.parametrize('cls', [Document, Message, MediaGroup])
def test_senders_implement_send(cls):
    assert issubclass(cls, Send)
    assert 'send' not in cls.__abstractmethods__
    assert cls.__abstractmethods__ == frozenset()
