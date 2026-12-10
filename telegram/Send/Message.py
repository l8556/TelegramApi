# -*- coding: utf-8 -*-
import os
from tempfile import gettempdir
from typing import Optional

from ..config import Config

from .Document import Document
from .Send import Send
from .tools import TelegramRequests


class Message(Send):
    """
    Handles sending messages via Telegram.

    :param requests: An instance of TelegramRequests for making API calls.
    :param tmp_dir: The directory where make_doc writes its file. Default is system temporary directory.
        send() does not use it: a long message is uploaded from memory.
    """
    _MAX_MESSAGE_LENGTH: Optional[int] = None  # Set to use this limit instead of Config.MAX_MESSAGE_LENGTH

    def __init__(self, requests: TelegramRequests, tmp_dir: str = gettempdir()):
        self.requests = requests
        self.document = Document(self.requests)
        self.tmp_dir = tmp_dir

    def send(self, message: str, out_msg: bool = False, parse_mode: str = None) -> bool:
        """
        Sends a message. A message that Telegram cannot parse in its parse mode is sent once more as plain text.

        A message longer than Config.MAX_MESSAGE_LENGTH is sent as the document message.txt, which is uploaded
        from memory: no file is written. Its caption is the start of the message, cut to
        Config.MAX_CAPTCHA_LENGTH and sent as plain text whatever parse_mode is: the cut can split an entity
        of the markup, and the whole text is in the document. A character that UTF-8 cannot encode (a lone
        surrogate) is written as a backslash escape, in the document and in its caption.

        :param message: The message to send. None means an empty text, bytes are decoded as UTF-8,
            any other value that is not a str is converted to one. An empty text is sent as it is:
            Telegram refuses it.
        :param out_msg: If True, prints the message to standard output as it is. Default is False.
        :param parse_mode: The parse mode for the message (e.g., 'Markdown', 'HTML').
            Default is None: Config.DEFAULT_PARSE_MOD. An empty string or False means plain text.
        :return: True if the message was delivered. False otherwise: last_error of the TelegramRequests
            keeps the reason.
        """
        message = self._text(message)

        if out_msg:
            TelegramRequests._echo(message)

        max_length = Config.MAX_MESSAGE_LENGTH if self._MAX_MESSAGE_LENGTH is None else self._MAX_MESSAGE_LENGTH

        if len(message) > max_length:
            caption = self._get_caption(message)
            return self.document.send_text(message, 'message.txt', caption=caption, parse_mode='')

        return self._post(
            'sendMessage',
            data=self._generate_data(message, self._get_parse_mode(parse_mode)),
            plain_data=self._generate_data(message, None)
        )

    def make_doc(self, message: str, name: str = 'message.txt', encoding: str = 'utf-8') -> str:
        """
        Creates a text document with the given message in tmp_dir. The line ends of the message are written
        as they are: a '\\n' does not become '\\r\\n' on Windows.

        :param message: The content to write in the document. A value that is not a str is converted
            like the message of send().
        :param name: The name of the document file. Default is 'message.txt'.
        :param encoding: The encoding of the document file. Default is 'utf-8'.
            Characters the encoding cannot represent (e.g. lone surrogates) are written as backslash escapes.
        :return: The path to the created document.
        """
        doc_path = os.path.join(self.tmp_dir, name)

        with open(doc_path, 'w', encoding=encoding, errors='backslashreplace', newline='') as file:
            file.write(self._text(message))

        return doc_path

    def _get_caption(self, message: str) -> str:
        """
        Returns the caption of message.txt: the start of the message as the document has it, cut to
        Config.MAX_CAPTCHA_LENGTH. A character that UTF-8 cannot encode (a lone surrogate) is a backslash
        escape there, and a request cannot be built with the character itself.

        :param message: The text of the message.
        :return: The caption.
        """
        caption = self.document.caption
        # The escape makes the text longer, never shorter: what stands after the limit cannot get into the caption
        start = caption.prepare(message).encode('utf-8', 'backslashreplace').decode('utf-8')
        return caption.prepare(start)

    def _generate_data(self, message: str, parse_mode: Optional[str]) -> dict:
        """
        Generates the data dictionary for the API call.

        :param message: The text of the message.
        :param parse_mode: The parse mode for the message. Without one the data has no parse_mode:
            the message is plain text.
        :return: The data dictionary for the API call.
        """
        data = {
            "chat_id": self.requests.auth.chat_id,
            "text": message
        }

        if parse_mode:
            data["parse_mode"] = parse_mode

        return data
