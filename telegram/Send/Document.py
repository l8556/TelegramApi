# -*- coding: utf-8 -*-
import os
from tempfile import gettempdir
from typing import BinaryIO, Optional

from .Send import Send, TempDir
from .tools import TelegramRequests, Caption
from ..config import Config
from ..utils import File


class Document(Send):
    """
    Handles sending documents via Telegram.

    :param requests: An instance of TelegramRequests for making API calls.
    :param tmp_dir: Temporary directory for the archive of a document that has to be compressed.
        Default is system temporary directory.
    """
    _MAX_DOCUMENT_SIZE: Optional[int] = None  # Set to use this limit instead of Config.MAX_DOCUMENT_SIZE

    def __init__(self, requests: TelegramRequests, tmp_dir: str = gettempdir()):
        self.requests = requests
        self.caption = Caption()
        self.tmp_dir = tmp_dir

    def send(self, document_path: str, caption: str = '', parse_mode: str = None) -> bool:
        """
        Sends a document. A directory is compressed before sending, and so is a file larger than
        Config.MAX_DOCUMENT_SIZE: the archive is written into a private directory inside tmp_dir (inside
        the system temp dir if tmp_dir cannot be used), which is removed after the send.

        A path that cannot be sent (no such file, a file that cannot be opened or compressed, an empty file)
        is skipped: one line names it, no request is made and nothing is raised.

        The document is uploaded under the name of its file. A character of the name that UTF-8 cannot encode
        (on Linux: a byte of the name that is not UTF-8) is written as a backslash escape.

        A caption longer than Config.MAX_CAPTCHA_LENGTH is cut to it and one line tells how many characters
        were dropped. A cut caption is sent as plain text: the cut can split an entity of its markup.
        A caption that Telegram cannot parse in its parse mode is sent once more as plain text.

        :param document_path: Path to the document to be sent: str, bytes or os.PathLike.
        :param caption: The caption for the document. Default is an empty string. None means no caption,
            bytes are decoded as UTF-8, any other value that is not a str is converted to one.
        :param parse_mode: The parse mode for the caption (e.g., 'Markdown', 'HTML').
            Default is None: Config.DEFAULT_PARSE_MOD. An empty string or False means plain text.
        :return: True if the document was delivered. False otherwise: last_error of the TelegramRequests
            keeps the reason.
        """
        errors = []

        with self._temp_dir() as temp_dir:
            path = self.prepare_file(document_path, temp_dir, errors)
            document = None if path is None else self.open_file(path, errors, document_path)

            if document is None:
                return self._finish(errors)

            with document:
                return self._send(self._with_name(document), caption, parse_mode)

    def send_text(
            self,
            text: str,
            name: str = 'message.txt',
            caption: str = '',
            parse_mode: str = None,
            max_request_attempts: Optional[int] = None
    ) -> bool:
        """
        Sends a text as a document, from memory: no file is written.

        :param text: The content of the document. It is encoded as UTF-8; a character that UTF-8 cannot
            represent (a lone surrogate) is written as a backslash escape. An empty text is skipped like
            an empty file.
        :param name: The name of the document. Default is 'message.txt'.
        :param caption: The caption for the document, as in send().
        :param parse_mode: The parse mode for the caption, as in send().
        :param max_request_attempts: Maximum number of attempts to send the request.
            Default is None: the max_request_attempts of the TelegramRequests instance.
        :return: True if the document was delivered. False otherwise: last_error of the TelegramRequests
            keeps the reason.
        :raises ValueError: If max_request_attempts is given and is not a whole number: post() checks it like
            the one of the constructor of TelegramRequests, when the document is sent.
        """
        errors = []
        content = self._text(text).encode('utf-8', 'backslashreplace')

        if not content:
            self._skip_file(name, 'the text is empty', errors)
            return self._finish(errors)

        return self._send((str(name), content), caption, parse_mode, max_request_attempts)

    def _send(self, document, caption, parse_mode, max_request_attempts: Optional[int] = None) -> bool:
        """
        Makes the sendDocument request.

        :param document: The document as post() takes it: an opened file or (name, content).
        :param caption: The caption, as the caller gave it.
        :param parse_mode: The parse mode, as the caller gave it.
        :param max_request_attempts: Maximum number of attempts to send the request.
        :return: True if the document was delivered.
        """
        caption = self._text(caption)
        parse_mode = self._get_parse_mode(parse_mode)
        dropped = self.caption.dropped(caption)

        if dropped:
            TelegramRequests._log(
                f"|WARNING| The caption is longer than {self.caption.max_length} characters: its last {dropped} "
                f"characters are not sent{', and it is sent as plain text' if parse_mode else ''}"
            )

        return self._post(
            'sendDocument',
            data=self._generate_data(caption, parse_mode),
            files={"document": document},
            plain_data=self._generate_data(caption, None),
            max_request_attempts=max_request_attempts
        )

    def prepare(self, doc_path: str, tmp_dir: str = None) -> str:
        """
        Prepares the document for sending. A directory is compressed to <name>.zip, and so is a file whose
        size exceeds Config.MAX_DOCUMENT_SIZE. Any other path is returned as it is.

        An error of the compression is raised here, and the archive stays in the directory: the caller
        deletes it. send() calls prepare_file() instead, which never raises, with a private directory
        that is removed after the send.

        :param doc_path: Path to the document to be prepared: str, bytes or os.PathLike.
        :param tmp_dir: The directory for the archive. Default is tmp_dir of the object.
        :return: Path to the prepared document.
        """
        doc_path = os.fsdecode(doc_path)

        if not self._needs_archive(doc_path):
            return doc_path

        return self._compress(doc_path, tmp_dir or self.tmp_dir)

    def prepare_file(self, document_path, temp_dir: TempDir = None, errors: list = None) -> Optional[str]:
        """
        Prepares a document like prepare(), and never raises: a path that cannot be prepared is skipped
        with one '|WARNING| File skipped: <path>: <reason>' line.

        :param document_path: Path to the document: str, bytes or os.PathLike.
        :param temp_dir: The private temp directory of the send (see Send._temp_dir): the archive is written
            into it, and it is made only when there is something to compress. Two documents with the same name
            get two archives there. Default is None: the archive is written into tmp_dir of the object.
        :param errors: The list that gets the reason when the path is skipped.
        :return: Path to the file to upload. None if the path was skipped.
        """
        try:
            path = os.fsdecode(document_path)
        except TypeError:
            return self._skip_file(document_path, 'the path is not a str, bytes or os.PathLike', errors)
        except ValueError as e:  # On Windows: bytes that are not UTF-8
            return self._skip_file(document_path, self._get_error_text(e), errors)

        try:
            if self._needs_archive(path):
                directory = self.tmp_dir if temp_dir is None else self._get_archive_dir(path, temp_dir)
                return self._compress(path, directory)
        except Exception as e:
            return self._skip_file(path, f"unable to compress it: {type(e).__name__}: {e}", errors)

        return path

    def check_file(self, path, errors: list = None, name=None) -> bool:
        """
        Tells whether a prepared document can be uploaded: it is a file and is not empty. Never raises:
        any other path is skipped with one '|WARNING| File skipped: <path>: <reason>' line.

        :param path: Path to the file, as prepare_file() returned it.
        :param errors: The list that gets the reason when the file is skipped.
        :param name: The path to show in the line: the one the caller gave. Default is `path`.
        :return: True if the file can be uploaded. False if it was skipped.
        """
        reason = self._get_file_error(path)

        if reason is None:
            return True

        self._skip_file(path if name is None else name, reason, errors)
        return False

    def open_file(self, path, errors: list = None, name=None) -> Optional[BinaryIO]:
        """
        Opens a prepared document for the upload, and never raises: a path that is not a file, an empty file
        and a file that cannot be opened are skipped with one '|WARNING| File skipped: <path>: <reason>' line.

        :param path: Path to the file, as prepare_file() returned it.
        :param errors: The list that gets the reason when the file is skipped.
        :param name: The path to show in the line: the one the caller gave. Default is `path`.
        :return: The file opened for reading bytes: the caller closes it. None if the file was skipped.
        """
        reason = self._get_file_error(path)

        if reason is None:
            try:
                return open(os.fsdecode(path), 'rb')
            except (OSError, ValueError, TypeError) as e:
                reason = self._get_error_text(e)

        return self._skip_file(path if name is None else name, reason, errors)

    @classmethod
    def _with_name(cls, document: BinaryIO):
        """
        Returns an opened document as post() takes it: the file itself, which is uploaded under its own name.
        A file whose name UTF-8 cannot encode is given with the name to upload it under (see _escape_name),
        as (name, file): the request cannot be built with its own name.

        :param document: The file, as open_file() returned it.
        """
        name = getattr(document, 'name', None)

        if not isinstance(name, str):
            return document

        name = os.path.basename(name)
        escaped = cls._escape_name(name)
        return document if escaped == name else (escaped, document)

    @classmethod
    def _get_file_error(cls, path) -> Optional[str]:
        """
        Returns the reason why the path cannot be uploaded, without opening it. None for a file that
        is not empty.
        """
        try:
            path = os.fsdecode(path)  # Not a number: os.path and open() would take it for a file descriptor

            if not os.path.isfile(path):
                return 'it is not a file' if os.path.exists(path) else 'the file does not exist'

            if os.path.getsize(path) == 0:
                return 'the file is empty'
        except (OSError, ValueError, TypeError) as e:
            return cls._get_error_text(e)

        return None

    @staticmethod
    def _get_error_text(error: BaseException) -> str:
        """
        Returns an error of a file as '<class>: <text>'. For an error of the system the text is its
        message without the number and the path: the line names the path already.
        """
        return f"{type(error).__name__}: {getattr(error, 'strerror', None) or error}"

    def _needs_archive(self, path: str) -> bool:
        """
        Tells whether the path is compressed before it is sent: a directory, or a file larger than the limit.
        """
        if os.path.isdir(path):
            return True

        limit = Config.MAX_DOCUMENT_SIZE if self._MAX_DOCUMENT_SIZE is None else self._MAX_DOCUMENT_SIZE

        try:
            return os.path.getsize(path) > limit
        except (OSError, ValueError):  # No such file: it is returned as it is
            return False

    @classmethod
    def _get_archive_dir(cls, path: str, temp_dir: TempDir) -> str:
        """
        Returns the directory for the archive of the path inside the private temp directory: the directory
        itself, or a new one inside it when it has an archive with the same name already.
        """
        directory = temp_dir.path
        taken = os.path.exists(os.path.join(directory, cls._get_archive_name(path)))
        return temp_dir.make_dir() if taken else directory

    @staticmethod
    def _get_archive_name(path: str) -> str:
        """
        Returns the name of the archive of a file or a directory: <name>.zip.
        """
        # abspath drops a separator at the end of the path: basename would give an empty name for it
        return f"{os.path.basename(os.path.abspath(path)) or 'archive'}.zip"

    @classmethod
    def _compress(cls, path: str, directory: str) -> str:
        """
        Compresses a file or a directory to <name>.zip in the given directory.

        :return: Path to the archive.
        """
        archive_path = os.path.join(directory, cls._get_archive_name(path))
        File.compress(path, archive_path)
        return archive_path

    def _generate_data(self, caption: str, parse_mode: Optional[str]) -> dict:
        """
        Generates the data dictionary for the API call.

        :param caption: The caption for the document. It is cut to Config.MAX_CAPTCHA_LENGTH.
        :param parse_mode: The parse mode for the caption (e.g., 'Markdown', 'HTML'). Without one,
            and for a caption that had to be cut, the data has no parse_mode: the caption is plain text.
        :return: The data dictionary for the API call.
        """
        data = {
            "chat_id": self.requests.auth.chat_id,
            "caption": self.caption.prepare(caption)
        }

        if parse_mode and not self.caption.dropped(caption):
            data["parse_mode"] = parse_mode

        return data
