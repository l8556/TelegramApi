# -*- coding: utf-8 -*-
import os
import json
from os.path import join, isdir

from . import Str
from .log import log

from shutil import rmtree
from zipfile import ZipFile



class File:
    EXCEPTIONS = ['.DS_Store']

    @staticmethod
    def compress(path: str, archive_path: str = None, delete: bool = False, compress_type: int = 8) -> None:
        """
        Compresses a file or a directory into a zip archive. A path that does not exist is reported
        with one line and nothing is written.

        Every file of a directory is packed, except the files named '.DS_Store' and the archive itself
        when it is written inside the directory. A file of the directory that only has the name of
        the archive is packed like the others.

        :param path: Path to the file or the directory to compress.
        :param archive_path: Path to the archive file. Its directory is created if it does not exist.
            Default is None: <name>.zip next to the file, or inside the directory that is compressed.
        :param delete: If True, what was compressed is deleted afterwards: the file, or everything
            in the directory except the archive.
        :param compress_type: ZIP_STORED = 0, ZIP_DEFLATED = 8, ZIP_BZIP2 = 12, ZIP_LZMA = 14
        """
        if not os.path.exists(path):
            return log(f'|COMPRESS WARNING| Path for compression does not exist: {path}', style='bold red')

        _archive_path = archive_path or join(
            os.path.dirname(path) if os.path.isfile(path) else path,
            f"{os.path.basename(Str.delete_last_slash(path))}.zip"
        )

        archive_dir = os.path.dirname(_archive_path)

        if archive_dir:  # An archive in the current directory has no directory part
            os.makedirs(archive_dir, exist_ok=True)

        with ZipFile(_archive_path, 'w') as _zip:
            if os.path.isdir(path):
                log(f'|INFO| Compressing dir: {path}', style='green')
                # Only the archive itself is left out, when it is inside the directory:
                # another file with its name is a file of the directory
                for file in File.get_paths(path):
                    if os.path.basename(file) not in File.EXCEPTIONS and not File._is_same_file(file, _archive_path):
                        _zip.write(file, os.path.relpath(file, path), compress_type=compress_type)

                if delete:
                    for obj in os.listdir(path):
                        if not File._is_same_file(join(path, obj), _archive_path):
                            File._delete_object(join(path, obj))

            else:
                log(f'|INFO| Compressing file: {path}', style='green')
                _zip.write(path, os.path.basename(Str.delete_last_slash(path)), compress_type=compress_type)
                # Not File.delete: a star at the end of the name is a part of the name here
                File._delete_object(path) if delete else ...

    @staticmethod
    def _is_same_file(path: str, other_path: str) -> bool:
        """
        Tells whether two paths are one file. Their real forms are compared first (see _get_real_path),
        and where these differ, the files themselves, as os.path.samefile does it: on a file system that
        does not tell the letter cases apart 'LOGS/a' is the file 'logs/a' on every system, but only
        on Windows the real forms say so. A path that cannot be asked is another file.

        :param path: Path to a file or directory.
        :param other_path: Path to the other one.
        """
        if File._get_real_path(path) == File._get_real_path(other_path):
            return True

        try:
            stat, other_stat = os.stat(path), os.stat(other_path)
        except OSError:
            return False

        # A file system that numbers no files gives 0 for every file: nothing can be told from that
        return bool(stat.st_ino) and os.path.samestat(stat, other_stat)

    @staticmethod
    def _get_real_path(path: str) -> str:
        """
        Returns the path in the form that every way to write it gives: absolute, with its links followed,
        and in lower case on Windows, where the case of a name does not matter. Two paths of one file
        are equal in this form, except where a file has more names than its path shows: a file system
        outside Windows that does not tell the letter cases apart, a hard link.

        :param path: Path to the file or directory.
        """
        return os.path.normcase(os.path.realpath(path))

    @staticmethod
    def delete(path: "str | tuple | list", stdout: bool = False, stderr: bool = False) -> None:
        """
        Deletes the specified file or directory. Supports single or multiple paths.

        Stars at the end of a path are dropped. A directory given as 'dir/*' (the star after a path separator)
        is emptied and kept, a directory given in any other way is deleted with its contents.
        With stars, a directory is deleted only if they follow its name ('dir*'). 'dir/.*', '.*' and '..*'
        delete nothing: without the stars they are the directory itself, the current directory and its parent.
        Neither do 'dir.*' and 'C:*' on Windows, where 'dir.' is the directory dir and 'C:' the current
        directory of the drive C, which can be its root. The same holds for a file: 'file*' deletes it,
        and 'file.*' deletes nothing on Windows, where 'file.' is the file itself.

        :param path: Path(s) to the file(s) or directory(ies) to delete. Can be a string, tuple, or list.
        :param stdout: If True, prints a message to standard output upon successful deletion. Default is False.
        :param stderr: If True, prints an error message to standard error if the path is invalid or the deletion fails. Default is False.
        :return: None
        """
        if not path:
            if stderr:
                log(f"|DELETE ERROR| Path should be string, tuple or list not {path}", stderr=True)
            return

        for _path in [path] if isinstance(path, str) else path:
            object_path = _path.rstrip("*")
            separators = tuple(separator for separator in (os.sep, os.altsep) if separator)
            contents_only = isdir(object_path) and _path != object_path and object_path.endswith(separators)
            # 'dir/.*' or '..*': the stars follow what is not the name of a directory or a file, so there is
            # nothing to delete
            unnamed = _path != object_path and not contents_only and File._is_unnamed(object_path)

            if unnamed or not os.path.exists(object_path):
                if stderr:
                    log(f"|DELETE WARNING| File not exist: {object_path}", style='bold red', stderr=True)
                continue

            if contents_only:
                File._empty_dir(object_path)
            else:
                File._delete_object(object_path)

            if File._exists(object_path, contents_only):
                if stderr:
                    log(f"|DELETE WARNING| Is not deleted: {_path}", style='bold red', stderr=True)
            elif stdout:
                log(f'|INFO| Deleted: {_path}', style='green')

    @staticmethod
    def _is_unnamed(object_path: str) -> bool:
        """
        Tells whether the path does not end with the name of what it leads to: 'dir/.' and '..', which are
        the directory itself and its parent. On Windows also 'dir.', 'dir/...' and 'file.', because the dots
        and the spaces at the end of a name are dropped there, and 'C:', the current directory of the drive:
        that path has no name at all, and the directory can be the root of the drive.
        A path that cannot be made absolute (a relative path when the current directory was deleted)
        counts as such too: there is nothing to delete.

        :param object_path: Path to the file or directory.
        """
        name = os.path.basename(object_path)
        if not name:
            return True

        try:
            return name != os.path.basename(os.path.abspath(object_path))
        except (OSError, ValueError):
            return True

    @staticmethod
    def _delete_object(object_path: str) -> None:
        """
        Deletes a file, or a directory with its contents. The path is taken as it is: a star in it is
        a part of the name. A path that does not exist is left alone.

        :param object_path: Path to the file or directory.
        """
        if isdir(object_path):
            rmtree(object_path, ignore_errors=True)
        elif os.path.exists(object_path):
            os.remove(object_path)

    @staticmethod
    def _empty_dir(dir_path: str) -> None:
        """
        Deletes everything inside the directory and keeps the directory. Like rmtree with ignore_errors,
        it skips what cannot be deleted.

        :param dir_path: Path to the directory.
        """
        try:
            names = os.listdir(dir_path)
        except OSError:
            return

        for name in names:
            object_path = join(dir_path, name)

            if isdir(object_path) and not os.path.islink(object_path):
                rmtree(object_path, ignore_errors=True)
            else:
                try:
                    os.remove(object_path)
                except OSError:
                    pass

    @staticmethod
    def _exists(object_path: str, contents_only: bool) -> bool:
        """
        Tells whether something is left of a deleted object: the object itself, or the contents of a directory
        that was to be emptied.

        :param object_path: Path to the file or directory.
        :param contents_only: True for a directory that was emptied and kept.
        """
        if not contents_only:
            return os.path.exists(object_path)

        try:
            return bool(os.listdir(object_path))
        except OSError:
            return True

    @staticmethod
    def get_paths(dir_path: str) -> list:
        """
        Retrieves all file paths within the specified directory.

        :param dir_path: Path to the directory.
        :return: A list of paths to all files within the directory.
        """
        return [os.path.join(root, filename) for root, _, files in os.walk(dir_path) for filename in files]

    @staticmethod
    def read_json(path_to_json: str, encoding: str = "utf_8_sig") -> json:
        """
        Reads a JSON file and returns its contents.

        :param path_to_json: Path to the JSON file.
        :param encoding: The encoding of the file. Default is "utf_8_sig".
        :return: The contents of the JSON file.
        """
        with open(path_to_json, mode="r", encoding=encoding) as file:
            return json.load(file)

    @staticmethod
    def read(file_path: str, encoding='utf-8') -> str:
        """
        Reads a text file and returns its contents as a string.

        :param file_path: Path to the text file.
        :param encoding: The encoding of the file. Default is 'utf-8'.
        :return: The contents of the file.
        """
        with open(file_path, 'r', encoding=encoding) as file:
            return file.read()
