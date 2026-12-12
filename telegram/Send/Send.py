# -*- coding: utf-8 -*-
import os
import re
import shutil
import tempfile
from abc import abstractmethod, ABC
from typing import Optional

from .tools import Caption, TelegramRequests
from ..config import Config

# A reason that a sender puts into last_error itself is cut to this many characters, like the ones of post()
MAX_REASON_LENGTH = 500


class TempDir:
    """
    A private directory for the files that one send writes, for example the archive of a big document.

    The directory is made when its path is first asked for, so a send that writes nothing makes none.
    It is removed with everything in it when the `with` block ends, also after an error.

    :param parent: The directory to make it in. Without one, or when nothing can be made there
        (it does not exist, is not a directory, cannot be written to), it is made in the system temp dir.
        A parent that does not exist is not made.
    """

    PREFIX = 'telegram_'

    def __init__(self, parent=None):
        self._parent = parent
        self._path: Optional[str] = None

    @property
    def path(self) -> str:
        """
        The absolute path of the directory, which is made by the first call.

        :raises OSError: If the directory can be made neither in the parent nor in the system temp dir.
        """
        if self._path is None:
            self._path = os.path.abspath(self._make_in(self._parent) or tempfile.mkdtemp(prefix=self.PREFIX))

        return self._path

    def make_dir(self) -> str:
        """
        Makes a new directory inside the private one: for a file whose name another file of the send
        has taken already.

        :return: The path of the new directory.
        :raises OSError: If the directory cannot be made.
        """
        return tempfile.mkdtemp(dir=self.path)

    @classmethod
    def _make_in(cls, parent) -> Optional[str]:
        """
        Makes the directory inside the parent.

        :return: Its path. None if there is no parent or the directory cannot be made there.
        """
        if not parent:
            return None

        try:
            return tempfile.mkdtemp(prefix=cls.PREFIX, dir=os.fsdecode(parent))
        except (OSError, TypeError, ValueError):
            return None

    def cleanup(self) -> None:
        """
        Removes the directory, if it was made. Never raises: what cannot be removed is left.
        """
        path, self._path = self._path, None

        if path is not None:
            shutil.rmtree(path, ignore_errors=True)

    def __enter__(self) -> "TempDir":
        return self

    def __exit__(self, *error) -> None:
        self.cleanup()


class Send(ABC):
    """
    Abstract base class of the senders. Subclasses must implement the send method.

    It also holds what the senders share: the parse mode of a text, the repeat of a request as plain text,
    the conversion of the arguments, the name a file is uploaded with, the line about a file that is not sent,
    the private temp directory and the result of a send that fails for a reason of its own. A sender keeps
    its TelegramRequests in `requests`; `tmp_dir`, if it has one, is where its private temp directory is made.
    """
    _DEFAULT_PARSE_MOD: Optional[str] = None  # Set to use this parse mode instead of Config.DEFAULT_PARSE_MOD
    # The description of the 400 that the Bot API gives to a text whose entities it cannot parse:
    # "Bad Request: can't parse entities: Can't find end of the entity starting at byte offset 5"
    _PARSE_ERROR = re.compile(r"can.?t parse\b.*\bentit", re.IGNORECASE)
    # True after a _post() that sent its request again as plain text
    sent_as_plain_text: bool = False

    @abstractmethod
    def send(self, *args, **kwargs) -> bool:
        """
        Abstract method to send data. Must be implemented by subclasses.

        :param args: Positional arguments.
        :param kwargs: Keyword arguments.
        :return: True if everything that was asked was delivered.
        """
        return False

    def _get_parse_mode(self, parse_mode) -> Optional[str]:
        """
        Returns the parse mode to send a text with.

        :param parse_mode: The parse mode that the caller gave. None means the default one:
            Config.DEFAULT_PARSE_MOD, read now. An empty string or False means plain text.
        :return: The parse mode, or None for plain text: the request then has no parse_mode field.
            A default parse mode that is empty means plain text too.
        """
        if parse_mode is None:
            default = self._DEFAULT_PARSE_MOD
            parse_mode = Config.DEFAULT_PARSE_MOD if default is None else default

        return parse_mode or None

    def _post(
            self,
            mode: str,
            data: dict,
            files: Optional[dict] = None,
            plain_data: Optional[dict] = None,
            max_request_attempts: Optional[int] = None
    ) -> bool:
        """
        Sends a request with TelegramRequests.post(). When Telegram refuses it because it cannot parse
        the entities of the text (HTTP 400 "can't parse entities": for example a '_' or a '*' without its pair
        in Markdown), the request is sent once more as plain text, after a line that says so. A 400 is a final
        refusal, so the repeat cannot post the text twice.

        After the call `sent_as_plain_text` tells whether the request was sent again as plain text.

        :param mode: Bot API method, e.g. 'sendMessage'.
        :param data: Form fields of the request.
        :param files: Files of the request. They are sent again with the repeat: post() reads every file
            from its start.
        :param plain_data: The form fields of the same request without its parse mode. None, or fields equal
            to `data`, when the request is plain text already: it is then not sent again.
        :param max_request_attempts: Maximum number of attempts of each request. Default is the one of
            the TelegramRequests instance.
        :return: True if Telegram accepted the request, as it was or as plain text.
        """
        self.sent_as_plain_text = False

        if self.requests.post(mode, data=data, files=files, max_request_attempts=max_request_attempts):
            return True

        if plain_data is None or plain_data == data or not self._is_parse_error():
            return False

        TelegramRequests._log(
            f"|WARNING| Telegram could not parse the markup of the text: '{mode}' is sent again as plain text"
        )
        self.sent_as_plain_text = True
        return self.requests.post(mode, data=plain_data, files=files, max_request_attempts=max_request_attempts)

    def _is_parse_error(self) -> bool:
        """
        Tells whether the last request was refused because Telegram could not parse the entities of its text:
        last_error of the TelegramRequests starts with 'HTTP 400: ' and names the entities.
        """
        reason = getattr(self.requests, 'last_error', None)
        return isinstance(reason, str) and reason.startswith('HTTP 400: ') and bool(self._PARSE_ERROR.search(reason))

    @staticmethod
    def _text(value) -> str:
        """
        Returns a message or a caption as str: None gives an empty text, bytes are decoded as UTF-8,
        any other value that is not a str goes through str(). See Caption.to_text.
        """
        return Caption.to_text(value)

    @staticmethod
    def _paths(paths) -> list:
        """
        Returns the paths of the files to send as a list.

        :param paths: A list or any other iterable of paths, one path (str, bytes or os.PathLike: it is
            one file, not a sequence of characters) or None. A value that is neither a path nor an iterable
            is taken for one path as well: it is skipped later as a file that cannot be sent.
        :return: The paths as they were given, in a new list. None gives an empty list.
        """
        if paths is None:
            return []

        if isinstance(paths, (str, bytes, os.PathLike)):
            return [paths]

        try:
            iterator = iter(paths)
        except TypeError:
            return [paths]

        return list(iterator)

    @staticmethod
    def _path_text(path) -> str:
        """
        Returns a path as it is shown in a line: a str, bytes or os.PathLike path as text,
        any other value as its repr().
        """
        try:
            return os.fsdecode(path)
        except (TypeError, ValueError):
            return repr(path)

    @staticmethod
    def _escape_name(name: str) -> str:
        """
        Returns the name of a file as it can be written into a request. A character that UTF-8 cannot encode
        becomes a backslash escape: a lone surrogate, which is how a byte that is not UTF-8 in a file name
        is read on Linux. A request cannot be built with such a name. Any other name is returned unchanged.

        :param name: The name of the file, without its directory.
        """
        return name.encode('utf-8', 'backslashreplace').decode('utf-8')

    def _temp_dir(self) -> TempDir:
        """
        Returns the private temp directory of one send, to be used in a `with` block: it is made inside
        tmp_dir of the sender when its path is first asked for and removed when the block ends.
        """
        return TempDir(getattr(self, 'tmp_dir', None))

    def _skip_file(self, path, reason: str, errors: Optional[list] = None) -> None:
        """
        Prints the line about a file that is not sent: '|WARNING| File skipped: <path>: <reason>'.

        :param path: The path of the file, as the caller gave it, or its name.
        :param reason: Why the file cannot be sent.
        :param errors: The list that gets the line without its '|WARNING| ' as one more reason of a failed
            send (see _finish).
        """
        # The path and the reason are cut one by one: a very long path does not push the reason out of the line
        error = f"File skipped: {self._shorten(self._path_text(path))}: {self._shorten(reason)}"
        TelegramRequests._log(f"|WARNING| {error}")

        if errors is not None:
            errors.append(error)

    def _finish(self, errors: list) -> bool:
        """
        Ends a send that failed for reasons of its own (a file that was skipped) or made several requests:
        leaves the reasons in last_error of the TelegramRequests, joined with '; ', or None when there are none.

        :param errors: The reasons why the send did not deliver everything. For a request that failed
            the reason is the last_error that post() left.
        :return: True if there are no reasons: the result of the send.
        """
        self.requests.last_error = '; '.join(str(error) for error in errors) if errors else None
        return not errors

    @staticmethod
    def _shorten(text: str) -> str:
        """
        Makes one line of a reason and cuts it to MAX_REASON_LENGTH characters.
        """
        text = ' '.join(part.strip() for part in str(text).splitlines() if part.strip())
        return text if len(text) <= MAX_REASON_LENGTH else f"{text[:MAX_REASON_LENGTH]}..."
