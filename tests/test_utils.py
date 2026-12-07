# -*- coding: utf-8 -*-
"""
Unit tests for telegram/utils: Str.delete_last_slash and the File helpers
(compress, delete, get_paths, read_json, read).

Everything works inside tmp_path; archives are checked with zipfile.
The File helpers print with the built-in print, so their messages are read with capsys.
"""
import importlib
import json
import os
import zipfile

import pytest

from telegram.utils import File
from telegram.utils.Str import delete_last_slash

# telegram.utils exports the File class under the module's own name, so the module is taken from importlib
file_module = importlib.import_module('telegram.utils.File')

BACKSLASH = '\\'
TEXT = 'Привет, мир'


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


@pytest.mark.xfail(strict=True, raises=IndexError, reason='delete_last_slash reads path[-1] and crashes on an empty string')
def test_delete_last_slash_returns_empty_string_for_empty_string():
    assert delete_last_slash('') == ''


# ---------------------------------------------------------------- File.compress: file

def test_compress_file_creates_zip_next_to_file(tmp_path, capsys):
    src = make_file(tmp_path / 'report.txt', 'hello')

    assert File.compress(str(src)) is None

    archive = tmp_path / 'report.txt.zip'
    with zipfile.ZipFile(str(archive)) as zf:
        assert zf.namelist() == ['report.txt']
        assert zf.read('report.txt') == b'hello'
    assert src.is_file()
    assert 'Compressing file: ' + str(src) in output(capsys)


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


@pytest.mark.xfail(strict=True, raises=FileNotFoundError,
                   reason="os.makedirs('') is called when the default archive dir is the current directory")
def test_compress_relative_file_in_current_dir_creates_zip_next_to_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    make_file(tmp_path / 'report.txt')

    File.compress('report.txt')

    assert zip_names(tmp_path / 'report.txt.zip') == ['report.txt']


@pytest.mark.xfail(strict=True, raises=FileNotFoundError,
                   reason="os.makedirs('') is called for an archive_path without a directory part")
def test_compress_to_archive_name_without_dir_creates_zip_in_current_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    src = make_file(tmp_path / 'data' / 'report.txt')

    File.compress(str(src), 'out.zip')

    assert zip_names(tmp_path / 'out.zip') == ['report.txt']


# ---------------------------------------------------------------- File.compress: directory

def test_compress_dir_creates_zip_inside_dir_with_relative_names(tmp_path, capsys):
    src = make_tree(tmp_path / 'logs')

    assert File.compress(str(src)) is None

    archive = src / 'logs.zip'
    assert zip_names(archive) == ['a.txt', 'sub/b.txt', 'sub/deep/c.txt']
    with zipfile.ZipFile(str(archive)) as zf:
        assert zf.read('sub/deep/c.txt') == b'C'
    assert (src / 'a.txt').is_file() and (src / 'sub' / 'deep' / 'c.txt').is_file()
    assert 'Compressing dir: ' + str(src) in output(capsys)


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

    assert 'COMPRESS WARNING| Path for compression does not exist: ' + str(missing) in output(capsys)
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


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="for a dir path ending with '*' rmtree gets the path with the '*' and deletes nothing")
def test_delete_dir_with_trailing_star_removes_its_files(tmp_path):
    src = make_tree(tmp_path / 'logs')

    File.delete(str(src) + os.sep + '*')

    assert not (src / 'a.txt').exists()
    assert not (src / 'sub').exists()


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


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason='with stderr=False a failed delete is still reported as "Deleted"')
def test_delete_with_stdout_does_not_report_dir_that_was_not_deleted(tmp_path, monkeypatch, capsys):
    src = make_tree(tmp_path / 'logs')
    monkeypatch.setattr(file_module, 'rmtree', lambda path, ignore_errors=False: None)

    File.delete(str(src), stdout=True)

    assert src.is_dir()
    assert 'Deleted: ' not in output(capsys)


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason='stderr=True messages are printed to standard output, not to standard error')
def test_delete_with_stderr_prints_warning_to_standard_error(tmp_path, capsys):
    File.delete(str(tmp_path / 'missing.txt'), stderr=True)

    assert 'File not exist' in capsys.readouterr().err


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
