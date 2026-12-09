# -*- coding: utf-8 -*-
import codecs
from os import environ
from os.path import isfile, join, expanduser
from typing import Optional

from ..utils.log import log


class Auth:
    """
    Manages authentication credentials for interacting with the Telegram API.

    Each value is taken from the first source that has it: the argument, the file in ~/.telegram
    ('token', 'chat'), the environment variable ('TELEGRAM_TOKEN', 'CHANNEL_ID'). A file may be in UTF-8 or,
    with a byte order mark, in UTF-16; its value is stripped. An empty or unreadable file counts as missing.
    A value that no source has is None, and one line says where it can be set.

    :param token: Telegram bot token. If not provided, attempts to retrieve from the 'token' file or environment variable 'TELEGRAM_TOKEN'.
    :param chat_id: ID of the chat or channel. If not provided, attempts to retrieve from the 'chat' file or environment variable 'CHANNEL_ID'.
    """
    _UTF16_BOMS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)

    def __init__(self, token: str = None, chat_id: str = None):
        self._telegram_dir = join(expanduser('~'), '.telegram')
        self.token = token if token else self._get_token()
        self.chat_id = chat_id if chat_id else self._get_chat_id()

    def _get_token(self) -> "str | None":
        """
        Retrieves the Telegram bot token from the 'token' file or environment variable 'TELEGRAM_TOKEN'.

        :return: Telegram bot token, or None if neither has it.
        """
        return self._get_value('token', 'token', 'token', 'TELEGRAM_TOKEN')

    def _get_chat_id(self) -> "str | None":
        """
        Retrieves the chat or channel ID from the 'chat' file or environment variable 'CHANNEL_ID'.

        :return: Chat ID, or None if neither has it.
        """
        return self._get_value('chat id', 'chat_id', 'chat', 'CHANNEL_ID')

    def _get_value(self, name: str, argument: str, file_name: str, variable: str) -> Optional[str]:
        """
        Retrieves a value from its file in the .telegram directory or from its environment variable.

        :param name: What the value is, for the line that is printed when it is not found.
        :param argument: Name of the argument that sets the value.
        :param file_name: Name of the file in the .telegram directory.
        :param variable: Name of the environment variable.
        :return: The value, or None if neither source has it.
        """
        file_path = join(self._telegram_dir, file_name)
        value = self._read(file_path) or environ.get(variable)

        if value:
            return value

        log(
            f"|INFO| Telegram {name} is not set: pass {argument}=..., "
            f"or use the file {file_path} or the variable {variable}",
            style='cyan'
        )
        return None

    def _read(self, file_path: str) -> Optional[str]:
        """
        Reads a value from a text file: UTF-16 if the file starts with its byte order mark, else UTF-8
        with or without the mark.

        :param file_path: Path to the file.
        :return: The stripped text. None if there is no such file, if it is empty or cannot be read:
            the last case prints a line.
        """
        if not isfile(file_path):
            return None

        try:
            with open(file_path, 'rb') as file:
                raw = file.read()

            text = raw.decode('utf-16' if raw.startswith(self._UTF16_BOMS) else 'utf-8-sig')
        except (OSError, UnicodeError) as e:
            log(f"|WARNING| Unable to read the file {file_path}: {type(e).__name__}")
            return None

        return text.strip() or None
