# -*- coding: utf-8 -*-
"""
Unit tests for telegram/utils: Str.delete_last_slash, Str.strip and the File helpers
(compress, delete, get_paths, read_json, read), and for what the telegram package exports.

Everything works inside tmp_path; archives are checked with zipfile.
The File helpers print through telegram.utils.log.log: the lines of compress and the 'Deleted' line go to
standard output, the warnings of delete to standard error. They are read with capsys.
"""
import dataclasses
import importlib
import inspect
import json
import os
import pathlib
import re
import warnings
import zipfile

import pytest

import telegram
from telegram.config import Config
from telegram.utils import File
from telegram.utils.Str import delete_last_slash, strip

# telegram.utils exports the File class under the module's own name, so the module is taken from importlib
file_module = importlib.import_module('telegram.utils.File')

BACKSLASH = '\\'
TEXT = 'Привет, мир'


@pytest.fixture(autouse=True)
def plain_console(monkeypatch):
    """
    Keeps rich from treating the captured output as a terminal: these variables would add ANSI codes to every line.
    """
    for name in ('FORCE_COLOR', 'TTY_COMPATIBLE', 'TTY_INTERACTIVE'):
        monkeypatch.delenv(name, raising=False)


def make_tree(root):
    """
    Creates root/a.txt, root/sub/b.txt and root/sub/deep/c.txt and returns root.
    """
    (root / 'sub' / 'deep').mkdir(parents=True)
    (root / 'a.txt').write_text('A', encoding='utf-8')
    (root / 'sub' / 'b.txt').write_text('B', encoding='utf-8')
    (root / 'sub' / 'deep' / 'c.txt').write_text('C', encoding='utf-8')
    return root


def make_file(path, text='hello'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def zip_names(archive):
    with zipfile.ZipFile(str(archive)) as zf:
        return sorted(zf.namelist())


def output(capsys):
    captured = capsys.readouterr()
    return captured.out + captured.err


# ---------------------------------------------------------------- Str.delete_last_slash

def test_delete_last_slash_keeps_path_without_trailing_slash():
    assert delete_last_slash('dir/sub/file.txt') == 'dir/sub/file.txt'


def test_delete_last_slash_removes_one_trailing_slash():
    assert delete_last_slash('https://api.telegram.org/') == 'https://api.telegram.org'


def test_delete_last_slash_removes_all_trailing_slashes():
    assert delete_last_slash('dir///') == 'dir'


@pytest.mark.parametrize('path, expected', [
    ('dir' + BACKSLASH, 'dir'),
    ('C:' + BACKSLASH + 'dir' + BACKSLASH * 2, 'C:' + BACKSLASH + 'dir'),
])
def test_delete_last_slash_removes_trailing_backslashes(path, expected):
    assert delete_last_slash(path) == expected


def test_delete_last_slash_turns_single_slash_into_empty_string():
    assert delete_last_slash('/') == ''


def test_delete_last_slash_returns_empty_string_for_empty_string():
    assert delete_last_slash('') == ''


# ---------------------------------------------------------------- Str.strip

@pytest.mark.parametrize('value, expected', [
    (None, ''),
    ('', ''),
    ('  ', ''),
    ('\t\r\n', ''),
    (' 10.0.0.1\n', '10.0.0.1'),
    ('a b', 'a b'),
    (3128, '3128'),
    (0, '0'),
    (False, 'False'),
])
def test_strip_returns_text_without_whitespace_around_it(value, expected):
    assert strip(value) == expected


# ---------------------------------------------------------------- File.compress: file

def test_compress_file_creates_zip_next_to_file(tmp_path, capsys):
    src = make_file(tmp_path / 'report.txt', 'hello')

    assert File.compress(str(src)) is None

    archive = tmp_path / 'report.txt.zip'
    with zipfile.ZipFile(str(archive)) as zf:
        assert zf.namelist() == ['report.txt']
        assert zf.read('report.txt') == b'hello'
    assert src.is_file()
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('|INFO| Compressing file: {}\n'.format(src), '')


def test_compress_file_to_explicit_archive_path_creates_missing_dirs(tmp_path):
    src = make_file(tmp_path / 'data' / 'report.txt')
    archive = tmp_path / 'out' / 'nested' / 'custom.zip'

    File.compress(str(src), str(archive))

    assert zip_names(archive) == ['report.txt']
    assert not (tmp_path / 'data' / 'report.txt.zip').exists()


def test_compress_file_with_delete_removes_source_file(tmp_path):
    src = make_file(tmp_path / 'report.txt', 'hello')

    File.compress(str(src), delete=True)

    assert not src.exists()
    with zipfile.ZipFile(str(tmp_path / 'report.txt.zip')) as zf:
        assert zf.read('report.txt') == b'hello'


def test_compress_default_compress_type_is_deflated(tmp_path):
    src = make_file(tmp_path / 'report.txt')

    File.compress(str(src))

    with zipfile.ZipFile(str(tmp_path / 'report.txt.zip')) as zf:
        assert zf.getinfo('report.txt').compress_type == zipfile.ZIP_DEFLATED


@pytest.mark.parametrize('compress_type', [
    zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA
])
def test_compress_file_uses_given_compress_type(tmp_path, compress_type):
    src = make_file(tmp_path / 'report.txt', 'hello ' * 100)

    File.compress(str(src), compress_type=compress_type)

    with zipfile.ZipFile(str(tmp_path / 'report.txt.zip')) as zf:
        assert zf.getinfo('report.txt').compress_type == compress_type
        assert zf.read('report.txt') == b'hello ' * 100


def test_compress_relative_file_in_current_dir_creates_zip_next_to_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    make_file(tmp_path / 'report.txt')

    File.compress('report.txt')

    assert zip_names(tmp_path / 'report.txt.zip') == ['report.txt']
    assert sorted(os.listdir(str(tmp_path))) == ['report.txt', 'report.txt.zip']


def test_compress_to_archive_name_without_dir_creates_zip_in_current_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    src = make_file(tmp_path / 'data' / 'report.txt')

    File.compress(str(src), 'out.zip')

    assert zip_names(tmp_path / 'out.zip') == ['report.txt']
    assert sorted(os.listdir(str(tmp_path))) == ['data', 'out.zip']


def test_compress_relative_dir_to_archive_name_without_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    make_tree(tmp_path / 'logs')

    File.compress('logs', 'logs.zip')

    assert zip_names(tmp_path / 'logs.zip') == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']


# ---------------------------------------------------------------- File.compress: directory

def test_compress_dir_creates_zip_inside_dir_with_relative_names(tmp_path, capsys):
    src = make_tree(tmp_path / 'logs')

    assert File.compress(str(src)) is None

    archive = src / 'logs.zip'
    assert zip_names(archive) == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']
    with zipfile.ZipFile(str(archive)) as zf:
        assert zf.read('sub/deep/c.txt') == b'C'
    assert (src / 'a.txt').is_file() and (src / 'sub' / 'deep' / 'c.txt').is_file()
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('|INFO| Compressing dir: {}\n'.format(src), '')


def test_compress_dir_with_trailing_slash_names_archive_after_dir(tmp_path):
    src = make_tree(tmp_path / 'logs')

    File.compress(str(src) + os.sep)

    assert zip_names(src / 'logs.zip') == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']


def test_compress_dir_skips_ds_store_files_at_any_depth(tmp_path):
    src = make_tree(tmp_path / 'logs')
    make_file(src / '.DS_Store')
    make_file(src / 'sub' / '.DS_Store')

    File.compress(str(src))

    assert zip_names(src / 'logs.zip') == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']


def test_compress_dir_replaces_old_archive_instead_of_packing_it(tmp_path):
    src = make_tree(tmp_path / 'logs')
    make_file(src / 'logs.zip', 'old archive')

    File.compress(str(src))

    assert zip_names(src / 'logs.zip') == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']


def test_compress_dir_to_explicit_archive_path_outside_dir(tmp_path):
    src = make_tree(tmp_path / 'logs')
    archive = tmp_path / 'out' / 'custom.zip'

    File.compress(str(src), str(archive))

    assert zip_names(archive) == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']
    assert not (src / 'logs.zip').exists()


def test_compress_dir_with_delete_leaves_only_archive(tmp_path):
    src = make_tree(tmp_path / 'logs')

    File.compress(str(src), delete=True)

    assert os.listdir(str(src)) == ['logs.zip']
    assert zip_names(src / 'logs.zip') == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']


def test_compress_dir_with_delete_and_outside_archive_empties_dir_but_keeps_it(tmp_path):
    src = make_tree(tmp_path / 'logs')
    archive = tmp_path / 'custom.zip'

    File.compress(str(src), str(archive), delete=True)

    assert src.is_dir()
    assert os.listdir(str(src)) == []
    assert zip_names(archive) == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']


def test_compress_dir_uses_given_compress_type_for_every_file(tmp_path):
    src = make_tree(tmp_path / 'logs')

    File.compress(str(src), compress_type=zipfile.ZIP_STORED)

    with zipfile.ZipFile(str(src / 'logs.zip')) as zf:
        assert {info.compress_type for info in zf.infolist()} == {zipfile.ZIP_STORED}


# ---------------------------------------------------------------- File.compress: missing path

def test_compress_missing_path_prints_warning_and_creates_nothing(tmp_path, capsys):
    missing = tmp_path / 'missing'
    archive = tmp_path / 'out' / 'custom.zip'

    assert File.compress(str(missing), str(archive)) is None

    captured = capsys.readouterr()
    assert captured.out == '|COMPRESS WARNING| Path for compression does not exist: {}\n'.format(missing)
    assert captured.err == ''
    assert not (tmp_path / 'out').exists()
    assert list(tmp_path.rglob('*.zip')) == []


# ---------------------------------------------------------------- File.delete

def test_delete_removes_single_file_silently(tmp_path, capsys):
    src = make_file(tmp_path / 'a.txt')

    assert File.delete(str(src)) is None

    assert not src.exists()
    assert output(capsys) == ''


def test_delete_removes_directory_with_contents(tmp_path):
    src = make_tree(tmp_path / 'logs')

    File.delete(str(src))

    assert not src.exists()


@pytest.mark.parametrize('container', [list, tuple])
def test_delete_accepts_list_and_tuple_of_paths(tmp_path, container):
    first = make_file(tmp_path / 'a.txt')
    second = make_file(tmp_path / 'b.txt')
    folder = make_tree(tmp_path / 'logs')
    keep = make_file(tmp_path / 'keep.txt')

    File.delete(container([str(first), str(second), str(folder)]))

    assert not first.exists() and not second.exists() and not folder.exists()
    assert keep.exists()


def test_delete_removes_file_given_with_trailing_star(tmp_path):
    src = make_file(tmp_path / 'a.txt')

    File.delete(str(src) + '*')

    assert not src.exists()


@pytest.mark.parametrize('tail', [os.sep + '*', '/*', os.sep + '**'], ids=['sep', 'slash', 'two-stars'])
def test_delete_dir_with_trailing_star_removes_its_files(tmp_path, capsys, tail):
    """
    'dir/*' means what is inside the directory: the directory itself stays.
    """
    src = make_tree(tmp_path / 'logs')
    keep = make_file(tmp_path / 'logs.txt')

    File.delete(str(src) + tail, stdout=True, stderr=True)

    assert not (src / 'a.txt').exists()
    assert not (src / 'sub').exists()
    assert src.is_dir() and os.listdir(str(src)) == []
    assert keep.is_file()
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('|INFO| Deleted: {}\n'.format(str(src) + tail), '')


def test_delete_dir_with_star_right_after_its_name_removes_the_dir(tmp_path):
    src = make_tree(tmp_path / 'logs')
    keep = make_file(tmp_path / 'logs.txt')

    File.delete(str(src) + '*')

    assert not src.exists()
    assert keep.is_file()


def test_delete_empty_dir_with_trailing_star_keeps_it(tmp_path, capsys):
    src = tmp_path / 'logs'
    src.mkdir()

    File.delete(str(src) + os.sep + '*', stderr=True)

    assert src.is_dir()
    assert output(capsys) == ''


def test_delete_dir_with_trailing_star_reports_what_was_left(tmp_path, monkeypatch, capsys):
    src = make_tree(tmp_path / 'logs')
    monkeypatch.setattr(file_module, 'rmtree', lambda path, ignore_errors=False: None)

    File.delete(str(src) + os.sep + '*', stdout=True, stderr=True)

    assert not (src / 'a.txt').exists()
    assert (src / 'sub' / 'b.txt').is_file()
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == '|DELETE WARNING| Is not deleted: {}\n'.format(str(src) + os.sep + '*')


def test_delete_dir_with_trailing_star_goes_on_after_a_file_that_cannot_be_deleted(tmp_path, monkeypatch, capsys):
    src = make_tree(tmp_path / 'logs')
    make_file(src / 'b.txt')
    real_remove = os.remove

    def _remove(path):
        if os.path.basename(path) == 'a.txt':
            raise PermissionError(13, 'Permission denied')
        real_remove(path)

    monkeypatch.setattr(file_module.os, 'remove', _remove)

    File.delete(str(src) + os.sep + '*', stdout=True, stderr=True)

    assert os.listdir(str(src)) == ['a.txt']
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == '|DELETE WARNING| Is not deleted: {}\n'.format(str(src) + os.sep + '*')


def test_delete_missing_path_is_silent_by_default(tmp_path, capsys):
    File.delete(str(tmp_path / 'missing.txt'))

    assert output(capsys) == ''


def test_delete_missing_path_with_stderr_prints_warning(tmp_path, capsys):
    missing = tmp_path / 'missing.txt'

    File.delete(str(missing), stderr=True)

    assert 'DELETE WARNING| File not exist: ' + str(missing) in output(capsys)


def test_delete_continues_after_missing_path(tmp_path):
    src = make_file(tmp_path / 'a.txt')

    File.delete([str(tmp_path / 'missing.txt'), str(src)])

    assert not src.exists()


def test_delete_with_stdout_reports_each_deleted_path(tmp_path, capsys):
    first = make_file(tmp_path / 'a.txt')
    folder = make_tree(tmp_path / 'logs')

    File.delete([str(first), str(folder)], stdout=True)

    out = output(capsys)
    assert '|INFO| Deleted: ' + str(first) in out
    assert '|INFO| Deleted: ' + str(folder) in out


def test_delete_with_stderr_prints_nothing_on_success(tmp_path, capsys):
    src = make_file(tmp_path / 'a.txt')

    File.delete(str(src), stderr=True)

    assert not src.exists()
    assert output(capsys) == ''


def test_delete_with_stdout_and_stderr_reports_success_once(tmp_path, capsys):
    src = make_file(tmp_path / 'a.txt')

    File.delete(str(src), stdout=True, stderr=True)

    out = output(capsys)
    assert 'Deleted: ' + str(src) in out
    assert 'WARNING' not in out


def test_delete_with_stderr_reports_dir_that_was_not_deleted(tmp_path, monkeypatch, capsys):
    src = make_tree(tmp_path / 'logs')
    monkeypatch.setattr(file_module, 'rmtree', lambda path, ignore_errors=False: None)

    File.delete(str(src), stdout=True, stderr=True)

    out = output(capsys)
    assert src.is_dir()
    assert 'DELETE WARNING| Is not deleted: ' + str(src) in out
    assert 'Deleted: ' not in out


def test_delete_with_stdout_does_not_report_dir_that_was_not_deleted(tmp_path, monkeypatch, capsys):
    src = make_tree(tmp_path / 'logs')
    monkeypatch.setattr(file_module, 'rmtree', lambda path, ignore_errors=False: None)

    File.delete(str(src), stdout=True)

    assert src.is_dir()
    assert output(capsys) == ''


def test_delete_with_stderr_prints_warning_to_standard_error(tmp_path, capsys):
    missing = tmp_path / 'missing.txt'

    File.delete(str(missing), stderr=True)

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('', '|DELETE WARNING| File not exist: {}\n'.format(missing))


def test_delete_prints_its_warnings_to_standard_error_and_the_rest_to_standard_output(tmp_path, monkeypatch, capsys):
    deleted = make_file(tmp_path / 'a.txt')
    kept = make_tree(tmp_path / 'logs')
    missing = tmp_path / 'missing.txt'
    monkeypatch.setattr(file_module, 'rmtree', lambda path, ignore_errors=False: None)

    File.delete([str(deleted), str(kept), str(missing)], stdout=True, stderr=True)
    File.delete([], stdout=True, stderr=True)

    captured = capsys.readouterr()
    assert captured.out.splitlines() == ['|INFO| Deleted: {}'.format(deleted)]
    assert captured.err.splitlines() == [
        '|DELETE WARNING| Is not deleted: {}'.format(kept),
        '|DELETE WARNING| File not exist: {}'.format(missing),
        '|DELETE ERROR| Path should be string, tuple or list not []',
    ]


def test_file_lines_have_no_markup_in_their_text(tmp_path, capsys):
    """
    The lines were printed with the builtin print: their rich markup, '[green]' or '[bold red]', came out as text.
    """
    src = make_tree(tmp_path / 'logs')

    File.compress(str(src))
    File.compress(str(src / 'a.txt'))
    File.compress(str(tmp_path / 'missing'))
    File.delete([str(src), str(tmp_path / 'missing')], stdout=True, stderr=True)
    File.delete(None, stderr=True)

    out = output(capsys).replace(str(tmp_path), '')
    assert len(out.splitlines()) == 6
    assert '[' not in out and ']' not in out


@pytest.mark.parametrize('path', ['', [], (), None])
def test_delete_empty_path_with_stderr_prints_error(path, capsys):
    assert File.delete(path, stderr=True) is None

    assert 'DELETE ERROR| Path should be string, tuple or list not ' + str(path) in output(capsys)


@pytest.mark.parametrize('path', ['', [], (), None])
def test_delete_empty_path_is_silent_by_default(path, capsys):
    assert File.delete(path) is None

    assert output(capsys) == ''


# ---------------------------------------------------------------- File.get_paths

def test_get_paths_returns_all_nested_files(tmp_path):
    src = make_tree(tmp_path / 'logs')

    paths = File.get_paths(str(src))

    assert isinstance(paths, list)
    assert sorted(paths) == sorted([
        os.path.join(str(src), 'a.txt'),
        os.path.join(str(src / 'sub'), 'b.txt'),
        os.path.join(str(src / 'sub' / 'deep'), 'c.txt'),
    ])


def test_get_paths_skips_directories(tmp_path):
    src = tmp_path / 'logs'
    (src / 'empty' / 'deeper').mkdir(parents=True)

    assert File.get_paths(str(src)) == []


def test_get_paths_of_missing_dir_is_empty(tmp_path):
    assert File.get_paths(str(tmp_path / 'missing')) == []


# ---------------------------------------------------------------- File.read_json

def test_read_json_reads_utf8_with_bom(tmp_path):
    src = tmp_path / 'proxy.json'
    src.write_bytes(b'\xef\xbb\xbf' + json.dumps({'name': TEXT, 'port': 8080}, ensure_ascii=False).encode('utf-8'))

    assert File.read_json(str(src)) == {'name': TEXT, 'port': 8080}


def test_read_json_reads_utf8_without_bom(tmp_path):
    src = tmp_path / 'list.json'
    src.write_bytes(json.dumps([1, TEXT], ensure_ascii=False).encode('utf-8'))

    assert File.read_json(str(src)) == [1, TEXT]


def test_read_json_uses_given_encoding(tmp_path):
    src = tmp_path / 'cp1251.json'
    src.write_bytes(json.dumps({'name': TEXT}, ensure_ascii=False).encode('cp1251'))

    assert File.read_json(str(src), encoding='cp1251') == {'name': TEXT}


def test_read_json_raises_on_invalid_json(tmp_path):
    src = make_file(tmp_path / 'broken.json', '{"name": ')

    with pytest.raises(json.JSONDecodeError):
        File.read_json(str(src))


# ---------------------------------------------------------------- File.read

def test_read_returns_utf8_text_by_default(tmp_path):
    src = tmp_path / 'token'
    src.write_bytes(TEXT.encode('utf-8'))

    assert File.read(str(src)) == TEXT


def test_read_uses_given_encoding(tmp_path):
    src = tmp_path / 'cp1251.txt'
    src.write_bytes(TEXT.encode('cp1251'))

    assert File.read(str(src), encoding='cp1251') == TEXT


def test_read_default_encoding_rejects_cp1251_bytes(tmp_path):
    src = tmp_path / 'cp1251.txt'
    src.write_bytes(TEXT.encode('cp1251'))

    with pytest.raises(UnicodeDecodeError):
        File.read(str(src))


def test_read_translates_windows_newlines(tmp_path):
    src = tmp_path / 'lines.txt'
    src.write_bytes(b'first\r\nsecond\r\n')

    assert File.read(str(src)) == 'first\nsecond\n'


def test_read_keeps_utf8_bom_with_default_encoding(tmp_path):
    src = tmp_path / 'token'
    src.write_bytes(b'\xef\xbb\xbf' + b'123:abc')

    assert File.read(str(src)) == '﻿123:abc'


@pytest.mark.parametrize('read', [File.read_json, File.read], ids=['read_json', 'read'])
def test_reading_raises_no_warning(tmp_path, read):
    """
    codecs.open, which read_json used, is deprecated since Python 3.14.
    """
    src = make_file(tmp_path / 'proxy.json', '{}')

    with warnings.catch_warnings():
        warnings.simplefilter('error')
        assert read(str(src)) in ({}, '{}')


# ---------------------------------------------------------------- the lines of File go through log()

def test_file_lines_go_to_the_log_handler(tmp_path, capsys):
    received = []
    telegram.set_log_handler(received.append)
    src = make_tree(tmp_path / 'logs')
    missing = str(tmp_path / 'missing')

    File.compress(str(src))
    File.compress(missing)
    File.delete([str(src), missing], stdout=True, stderr=True)

    assert received == [
        '|INFO| Compressing dir: {}'.format(src),
        '|COMPRESS WARNING| Path for compression does not exist: {}'.format(missing),
        '|INFO| Deleted: {}'.format(src),
        '|DELETE WARNING| File not exist: {}'.format(missing),
    ]
    assert output(capsys) == ''


# ---------------------------------------------------------------- the telegram package

@pytest.mark.parametrize('name, module', [
    ('Telegram', 'telegram.telegram'),
    ('Proxy', 'telegram.Proxy.Proxy'),
    ('ProxyFile', 'telegram.Proxy.ProxyFile'),
    ('Config', 'telegram.config'),
    ('TelegramRequests', 'telegram.Send.tools.telegram_request'),
    ('set_log_handler', 'telegram.utils.log'),
])
def test_package_exports_name_of_its_module(name, module):
    assert getattr(telegram, name) is getattr(importlib.import_module(module), name)


def test_names_can_be_imported_from_the_package():
    from telegram import Telegram, Proxy, ProxyFile, Config, TelegramRequests, set_log_handler

    assert all(callable(name) for name in (Telegram, Proxy, ProxyFile, Config, TelegramRequests, set_log_handler))


@pytest.mark.parametrize('name, value', [('MAX_MEDIA_GROUP_SIZE', 45000000), ('PROXY_RECHECK_TIME', 60)])
def test_config_value(name, value):
    assert getattr(Config, name) == value
    assert getattr(Config(), name) == value


# The values that Config had before MAX_MEDIA_GROUP_SIZE and PROXY_RECHECK_TIME were added, in their order
OLD_CONFIG_FIELDS = (
    'API_HOST', 'MAX_DOCUMENT_SIZE', 'MAX_CAPTCHA_LENGTH', 'MAX_MESSAGE_LENGTH', 'DEFAULT_PARSE_MOD',
    'MAX_MEDIA_GROUP_LENGTH', 'REQUEST_TIMEOUT', 'MAX_SEND_TIME', 'PROXY_CHECK_TIMEOUT',
)


def test_config_keeps_the_positional_order_of_its_old_values():
    """
    Config is a dataclass: the order of its fields is the order of the arguments of Config(...).
    A new value is added after the old ones, so that a positional call sets what it set before.
    """
    names = tuple(field.name for field in dataclasses.fields(Config))
    values = tuple('value of {}'.format(name) for name in OLD_CONFIG_FIELDS)

    config = Config(*values)

    assert names[:len(OLD_CONFIG_FIELDS)] == OLD_CONFIG_FIELDS
    assert tuple(getattr(config, name) for name in OLD_CONFIG_FIELDS) == values
    assert {'MAX_MEDIA_GROUP_SIZE', 'PROXY_RECHECK_TIME'} <= set(names[len(OLD_CONFIG_FIELDS):])
    assert (config.MAX_MEDIA_GROUP_SIZE, config.PROXY_RECHECK_TIME) == (45000000, 60)


def test_config_called_with_the_timeouts_in_their_old_place_sets_the_timeouts():
    """
    MAX_MEDIA_GROUP_SIZE stood before REQUEST_TIMEOUT: the seventh positional value, which was the timeouts
    of a request, became the size limit of a media group.
    """
    config = Config('https://x', 50000000, 1000, 4096, 'Markdown', 10, (5, 6))

    assert config.REQUEST_TIMEOUT == (5, 6)
    assert config.MAX_MEDIA_GROUP_SIZE == 45000000


PACKAGE_DIR = os.path.dirname(telegram.__file__)
# The modules of Proxy, Auth and utils, and config.py and __init__.py of the package itself
OWN_SOURCES = sorted(
    str(path) for path in pathlib.Path(PACKAGE_DIR).glob('**/*.py')
    if path.parent.name in ('Proxy', 'Auth', 'utils')
    or (str(path.parent) == PACKAGE_DIR and path.name in ('__init__.py', 'config.py'))
)


def test_own_sources_are_found():
    names = {os.path.basename(path) for path in OWN_SOURCES}

    assert names >= {
        '__init__.py', 'config.py', 'Proxy.py', 'ProxyFile.py', 'ProxyChecker.py', 'Auth.py', 'File.py', 'Str.py',
        'log.py',
    }
    assert names.isdisjoint({'telegram.py', 'telegram_request.py', 'Message.py', 'Document.py', 'MediaGroup.py'})


@pytest.mark.parametrize('path', OWN_SOURCES, ids=lambda path: os.path.relpath(path, PACKAGE_DIR))
def test_module_imports_the_package_relatively(path):
    """
    File.py imported its own package by its name: 'from telegram.utils import Str'.
    """
    source = pathlib.Path(path).read_text(encoding='utf-8')

    assert re.findall(r'^\s*(?:from|import)\s+telegram\b.*$', source, flags=re.MULTILINE) == []


@pytest.mark.parametrize('module', [
    'telegram.Proxy.Proxy', 'telegram.Proxy.ProxyFile', 'telegram.Proxy.ProxyChecker', 'telegram.Auth.Auth',
    'telegram.utils.File',
])
def test_module_prints_only_through_log(module):
    """
    No builtin print, no rich print and no rich markup in a text: every line goes through telegram.utils.log.log.
    """
    source = inspect.getsource(importlib.import_module(module))

    assert re.findall(r'\bprint\s*\(|\bimport\s+print\b', source) == []
    assert re.findall(r'\[/?(?:bold |italic )?(?:red|green|cyan|yellow|blue|magenta|bold|italic)\]', source) == []
    assert 'log(' in source or module.endswith('.Proxy')


# ---------------------------------------------------------------- File: more of delete and the styles of the lines

@pytest.mark.parametrize('separator', [os.sep, '/'], ids=['sep', 'slash'])
def test_delete_dir_with_trailing_separator_and_no_star_removes_the_dir(tmp_path, separator):
    src = make_tree(tmp_path / 'logs')

    File.delete(str(src) + separator)

    assert not src.exists()


def test_file_lines_have_their_styles(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(file_module, 'log', lambda text, **kwargs: calls.append((text.split('|')[1], kwargs)))
    src = make_tree(tmp_path / 'logs')

    File.compress(str(src))
    File.compress(str(src / 'a.txt'))
    File.compress(str(tmp_path / 'missing'))
    File.delete([str(src), str(tmp_path / 'missing')], stdout=True, stderr=True)
    File.delete(None, stderr=True)

    assert calls == [
        ('INFO', {'style': 'green'}),
        ('INFO', {'style': 'green'}),
        ('COMPRESS WARNING', {'style': 'bold red'}),
        ('INFO', {'style': 'green'}),
        ('DELETE WARNING', {'style': 'bold red', 'stderr': True}),
        ('DELETE ERROR', {'stderr': True}),
    ]


# ---------------------------------------------------------------- File.delete: stars after what is not a name

@pytest.fixture
def deletions(monkeypatch):
    """
    Replaces the calls File deletes with by a recorder and returns the list of the paths they were given.
    Nothing is deleted: a test of a path that must be kept fails without any loss when the code is wrong.
    """
    asked = []
    monkeypatch.setattr(file_module, 'rmtree', lambda path, ignore_errors=False: asked.append(path))
    monkeypatch.setattr(file_module.os, 'remove', lambda path: asked.append(path))
    return asked


def tree(root):
    """
    Everything under root, as sorted relative paths.
    """
    return sorted(path.relative_to(root).as_posix() for path in root.rglob('*'))


@pytest.mark.parametrize('tail', [
    os.sep + '.*', '/.*', os.sep + '.**', os.sep + 'sub' + os.sep + '.*', os.sep + 'sub' + os.sep + '..*',
], ids=['dot', 'dot-after-slash', 'dot-and-two-stars', 'dot-of-subdir', 'two-dots-of-subdir'])
def test_delete_with_star_after_dot_or_two_dots_deletes_nothing(tmp_path, capsys, deletions, tail):
    """
    Without its stars 'dir/.*' is 'dir/.', the directory itself, and 'dir/sub/..*' is the parent of sub.
    Neither is a name that the stars follow, so nothing is deleted.
    """
    src = make_tree(tmp_path / 'logs')
    make_file(src / '.hidden')
    before = tree(tmp_path)

    File.delete(str(src) + tail, stdout=True, stderr=True)

    assert deletions == []
    assert tree(tmp_path) == before
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == '|DELETE WARNING| File not exist: {}\n'.format((str(src) + tail).rstrip('*'))


@pytest.mark.parametrize('path, cwd', [
    ('.*', 'logs'), ('..*', 'logs/sub'), ('./.*', 'logs'), ('sub/..*', 'logs'), ('../.*', 'logs/sub'),
], ids=['dot', 'two-dots', 'dot-of-dot', 'two-dots-of-subdir', 'dot-of-parent'])
def test_delete_with_star_after_dot_keeps_the_current_dir_and_its_parent(
        tmp_path, monkeypatch, capsys, deletions, path, cwd
):
    """
    '.*' in the current directory was the current directory with everything in it, and '..*' its parent.
    """
    make_tree(tmp_path / 'logs')
    before = tree(tmp_path)
    monkeypatch.chdir(tmp_path / cwd)

    File.delete(path, stdout=True, stderr=True)

    assert deletions == []
    assert tree(tmp_path) == before
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('', '|DELETE WARNING| File not exist: {}\n'.format(path.rstrip('*')))


@pytest.mark.parametrize('tail', [
    '.*', '..*', ' *', os.sep + '...*', os.sep + ' *',
], ids=['dot', 'two-dots', 'space', 'three-dots-inside', 'space-inside'])
def test_delete_with_star_after_another_spelling_of_a_dir_deletes_nothing(tmp_path, capsys, deletions, tail):
    """
    Windows drops the dots and the spaces at the end of a name: 'logs.' and 'logs/...' are the directory logs there.
    'logs.*' is not the directory, so nothing is deleted. On other systems there is no such path at all.
    """
    src = make_tree(tmp_path / 'logs')
    make_file(tmp_path / 'logs.txt')
    before = tree(tmp_path)

    File.delete(str(src) + tail, stdout=True, stderr=True)

    assert deletions == []
    assert tree(tmp_path) == before
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == '|DELETE WARNING| File not exist: {}\n'.format((str(src) + tail).rstrip('*'))


@pytest.mark.parametrize('tail', ['.*', '..*', ' *'], ids=['dot', 'two-dots', 'space'])
def test_delete_with_star_after_another_spelling_of_a_file_deletes_nothing(tmp_path, capsys, deletions, tail):
    """
    The rule of the directories holds for a file. On Windows 'a.txt.' is the file a.txt, and 'a.txt.*' deleted it:
    the stars do not follow the name of the file. On other systems there is no such path at all.
    """
    src = make_file(tmp_path / 'logs' / 'a.txt')
    make_file(tmp_path / 'logs' / 'a.txt.bak')
    before = tree(tmp_path)

    File.delete(str(src) + tail, stdout=True, stderr=True)

    assert deletions == []
    assert tree(tmp_path) == before
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == '|DELETE WARNING| File not exist: {}\n'.format((str(src) + tail).rstrip('*'))


def test_delete_with_star_after_a_path_that_is_a_file_under_another_name_deletes_nothing(
        tmp_path, monkeypatch, capsys, deletions
):
    """
    The same on every system: os.path answers for 'a.txt.' as Windows does, where it is the file a.txt.
    """
    src = make_file(tmp_path / 'logs' / 'a.txt')
    spelled = str(src) + '.'
    real_exists, real_abspath = os.path.exists, os.path.abspath
    monkeypatch.setattr(file_module.os.path, 'exists', lambda path: path == spelled or real_exists(path))
    monkeypatch.setattr(
        file_module.os.path, 'abspath', lambda path: str(src) if path == spelled else real_abspath(path)
    )

    File.delete(spelled + '*', stdout=True, stderr=True)

    assert deletions == []
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('', '|DELETE WARNING| File not exist: {}\n'.format(spelled))


def test_delete_with_star_after_a_drive_keeps_the_current_dir(tmp_path, monkeypatch, capsys, deletions):
    """
    On Windows 'C:' is the current directory of the drive C. Where paths have no drive the path is a lone star.
    """
    src = make_tree(tmp_path / 'logs')
    before = tree(tmp_path)
    monkeypatch.chdir(src)
    drive = os.path.splitdrive(os.getcwd())[0]
    drive = drive if drive.endswith(':') else ''  # Not the name of a network share

    File.delete(drive + '*', stdout=True, stderr=True)

    assert deletions == []
    assert tree(tmp_path) == before
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err.strip() == ('|DELETE WARNING| File not exist: ' + drive).strip()


def test_delete_with_star_after_a_drive_whose_current_dir_is_its_root_deletes_nothing(monkeypatch, capsys, deletions):
    """
    The current directory of a drive is its root until a directory of the drive is entered: 'Q:' is then
    the whole drive, and without the star the path has no name at all. The drive is made up: os.path answers
    for it as Windows does, and nothing but the recorder can be asked to delete it.
    """
    drive, root = 'Q:', 'Q:' + BACKSLASH
    real_isdir, real_exists = os.path.isdir, os.path.exists
    real_abspath, real_basename = os.path.abspath, os.path.basename
    monkeypatch.setattr(file_module, 'isdir', lambda path: path == drive or real_isdir(path))
    monkeypatch.setattr(file_module.os.path, 'exists', lambda path: path == drive or real_exists(path))
    monkeypatch.setattr(file_module.os.path, 'abspath', lambda path: root if path == drive else real_abspath(path))
    monkeypatch.setattr(
        file_module.os.path, 'basename', lambda path: '' if path in (drive, root) else real_basename(path)
    )

    File.delete(drive + '*', stdout=True, stderr=True)

    assert deletions == []
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('', '|DELETE WARNING| File not exist: Q:\n')


@pytest.mark.parametrize('error', [FileNotFoundError(2, 'No such file or directory'), ValueError('bad path')],
                         ids=['no-current-dir', 'value-error'])
@pytest.mark.parametrize('as_list', [False, True], ids=['one-path', 'list'])
def test_delete_with_star_does_not_raise_when_the_path_cannot_be_made_absolute(
        tmp_path, monkeypatch, capsys, deletions, error, as_list
):
    """
    Outside Windows a relative path cannot be made absolute when the current directory was deleted:
    os.path.abspath raises there. Nothing is deleted, the usual line is printed, and the paths
    after it in a list are still handled.
    """
    make_file(tmp_path / 'logs' / 'a.txt')
    kept = tmp_path / 'kept.txt'
    make_file(kept)
    monkeypatch.chdir(tmp_path)
    real_abspath = os.path.abspath

    def abspath(path):
        if path == 'logs':
            raise error
        return real_abspath(path)

    monkeypatch.setattr(file_module.os.path, 'abspath', abspath)

    File.delete(['logs*', str(kept)] if as_list else 'logs*', stdout=True, stderr=True)

    assert deletions == ([str(kept)] if as_list else [])
    captured = capsys.readouterr()
    assert captured.err.splitlines()[0] == '|DELETE WARNING| File not exist: logs'


@pytest.mark.parametrize('name', ['.cache', '..data', 'logs.d'], ids=['hidden', 'two-dots', 'dot-inside'])
def test_delete_dir_with_dots_in_its_name_and_star_after_it_removes_the_dir(tmp_path, deletions, name):
    """
    A name that starts with a dot, or has one inside, is a name: the star after it still means the directory.
    """
    src = tmp_path / 'logs' / name
    make_file(src / 'a.txt')

    File.delete(str(src) + '*')

    assert deletions == [str(src)]


def test_delete_hidden_file_given_with_trailing_star_removes_the_file(tmp_path, deletions):
    src = make_file(tmp_path / 'logs' / '.hidden')

    File.delete(str(src) + '*')

    assert deletions == [str(src)]


def test_delete_relative_dir_with_star_right_after_its_name_removes_the_dir(tmp_path, monkeypatch, deletions):
    make_tree(tmp_path / 'logs')
    monkeypatch.chdir(tmp_path / 'logs')

    File.delete('sub*')

    assert deletions == ['sub']


def test_delete_with_star_after_separator_that_follows_a_dot_removes_the_files_of_the_dir(tmp_path, deletions):
    """
    'dir/./*' is 'dir/*': the star follows a separator, so it means what is inside the directory.
    """
    src = make_tree(tmp_path / 'logs')
    inside = str(src) + os.sep + '.' + os.sep

    File.delete(inside + '*')

    assert sorted(deletions) == [inside + 'a.txt', inside + 'sub']


# ---------------------------------------------------------------- File.compress with delete: names with a star

@pytest.mark.parametrize('name', ['*', 'logs.zip*'], ids=['star', 'archive-and-star'])
def test_compress_dir_with_delete_takes_a_star_in_a_name_as_a_part_of_the_name(tmp_path, monkeypatch, deletions, name):
    """
    A file named '*' was taken for everything in the directory, and one named 'logs.zip*' for the archive,
    which is still open then. Such a name cannot be created on Windows, so the listing of the directory is given
    one here: there is no file with it, and nothing but the files that were compressed is asked to be deleted.
    """
    src = make_tree(tmp_path / 'logs')
    real_listdir = os.listdir

    def _listdir(path='.'):
        return real_listdir(path) + ([name] if os.path.samefile(path, str(src)) else [])

    monkeypatch.setattr(file_module.os, 'listdir', _listdir)

    File.compress(str(src), delete=True)

    assert sorted(deletions) == [str(src / 'a.txt'), str(src / 'sub')]
    assert zip_names(src / 'logs.zip') == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']


def test_compress_file_with_delete_takes_a_star_in_its_name_as_a_part_of_the_name(tmp_path, monkeypatch, deletions):
    """
    A file named 'x*' was deleted without its star: the file or the directory 'x' next to it was deleted,
    and the file that was compressed stayed. Such a name cannot be created on Windows, so os.path and
    the archive are told that the file is there, and the file 'x' is a real one.
    """
    neighbour = make_file(tmp_path / 'logs' / 'x')
    starred = str(neighbour) + '*'
    written = []
    real_exists, real_isfile = os.path.exists, os.path.isfile
    monkeypatch.setattr(file_module.os.path, 'exists', lambda path: path == starred or real_exists(path))
    monkeypatch.setattr(file_module.os.path, 'isfile', lambda path: path == starred or real_isfile(path))
    monkeypatch.setattr(
        zipfile.ZipFile, 'write', lambda self, filename, arcname=None, compress_type=None: written.append(filename)
    )

    File.compress(starred, str(tmp_path / 'out.zip'), delete=True)

    assert written == [starred]
    assert deletions == [starred]


# ---------------------------------------------------------------- File.compress: files named like the archive

def test_compress_dir_packs_its_files_named_like_an_archive_that_is_outside_it(tmp_path):
    """
    Only the archive itself is left out. Every file with the name of the archive was left out, at any depth:
    a directory 'logs' whose archive is written elsewhere lost the files 'logs.zip' that a run had put into it.
    """
    src = make_tree(tmp_path / 'logs')
    make_file(src / 'logs.zip', 'an archive of the run')
    make_file(src / 'sub' / 'logs.zip', 'a deeper one')
    archive = tmp_path / 'out' / 'logs.zip'

    File.compress(str(src), str(archive))

    assert zip_names(archive) == ['a.txt', 'logs.zip', 'sub/b.txt', 'sub/deep/c.txt', 'sub/logs.zip']
    with zipfile.ZipFile(str(archive)) as zf:
        assert zf.read('logs.zip') == b'an archive of the run'
        assert zf.read('sub/logs.zip') == b'a deeper one'


def test_compress_dir_packs_a_deeper_file_named_like_the_archive_that_is_inside_it(tmp_path):
    src = make_tree(tmp_path / 'logs')
    make_file(src / 'sub' / 'logs.zip', 'an archive of the run')

    File.compress(str(src))

    assert zip_names(src / 'logs.zip') == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt', 'sub/logs.zip']
    with zipfile.ZipFile(str(src / 'logs.zip')) as zf:
        assert zf.read('sub/logs.zip') == b'an archive of the run'


@pytest.mark.parametrize('relative', ['dir', 'archive'])
def test_compress_dir_does_not_pack_the_archive_inside_it_that_is_given_by_another_form_of_its_path(
        tmp_path, monkeypatch, relative
):
    """
    The archive is told from the files of the directory by where it is, not by how its path is written:
    one of the two paths is relative here, the other one absolute.
    """
    monkeypatch.chdir(tmp_path)
    src = make_tree(tmp_path / 'logs')
    archive = src / 'sub' / 'out.zip'

    if relative == 'dir':
        File.compress('logs', str(archive))
    else:
        File.compress(str(src), os.path.join('logs', 'sub', 'deep', os.pardir, 'out.zip'))

    assert zip_names(archive) == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']


def test_compress_dir_with_delete_and_outside_archive_deletes_its_file_named_like_the_archive(tmp_path, deletions):
    """
    The file is packed like the other files of the directory, so it is deleted like them.
    """
    src = make_tree(tmp_path / 'logs')
    make_file(src / 'custom.zip', 'an archive of the run')
    archive = tmp_path / 'custom.zip'

    File.compress(str(src), str(archive), delete=True)

    assert sorted(deletions) == [str(src / 'a.txt'), str(src / 'custom.zip'), str(src / 'sub')]
    assert zip_names(archive) == ['a.txt', 'custom.zip', 'sub/b.txt', 'sub/deep/c.txt']


def test_compress_dir_with_delete_keeps_the_archive_inside_it_that_is_given_by_another_form_of_its_path(
        tmp_path, monkeypatch, deletions
):
    monkeypatch.chdir(tmp_path)
    src = make_tree(tmp_path / 'logs')

    File.compress('logs', str(src / 'out.zip'), delete=True)

    assert sorted(deletions) == [os.path.join('logs', 'a.txt'), os.path.join('logs', 'sub')]
    assert zip_names(src / 'out.zip') == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']


def link_to_archive(archive, link):
    """
    Gives the archive a second name before it is written: writing it anew keeps the file, so the link is
    the archive itself under another name. A file system without such links cannot show the case.
    """
    make_file(archive, 'an old archive')

    try:
        os.link(str(archive), str(link))
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip('the file system of tmp_path has no hard links')


def test_compress_dir_does_not_pack_the_archive_inside_it_under_another_name_of_the_file(tmp_path):
    """
    The archive is told from the files of the directory by the file itself, where the two paths cannot tell:
    on a file system that does not tell the letter cases apart 'LOGS/out.zip' is the archive of 'logs' on
    every system, but only on Windows the paths say so. A second name of the file stands in for that here,
    because it is there on every system: the archive was packed into itself under it.
    """
    src = make_tree(tmp_path / 'logs')
    link_to_archive(src / 'out.zip', src / 'same.zip')

    File.compress(str(src), str(src / 'out.zip'))

    assert zip_names(src / 'out.zip') == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']


def test_compress_dir_with_delete_keeps_the_archive_inside_it_under_another_name_of_the_file(tmp_path, deletions):
    src = make_tree(tmp_path / 'logs')
    link_to_archive(src / 'out.zip', src / 'same.zip')

    File.compress(str(src), str(src / 'out.zip'), delete=True)

    assert sorted(deletions) == [str(src / 'a.txt'), str(src / 'sub')]


def test_compress_dir_packs_every_file_where_the_file_system_numbers_no_files(tmp_path, monkeypatch):
    """
    Some file systems give every file the number 0. Nothing can be told from that: the files are then told
    from the archive by their paths alone, and all of them are packed.
    """
    src = make_tree(tmp_path / 'logs')
    real_stat = os.stat

    def _stat(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        return os.stat_result(result[:1] + (0,) + result[2:])

    monkeypatch.setattr(file_module.os, 'stat', _stat)

    File.compress(str(src), str(src / 'out.zip'))

    assert zip_names(src / 'out.zip') == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']
