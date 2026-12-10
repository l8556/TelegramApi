# -*- coding: utf-8 -*-
from tempfile import gettempdir
from typing import Optional, Union

from .Proxy import Proxy
from .Send import TelegramRequests, Message, MediaGroup, Document


class Telegram:
    """
    Provides methods to interact with the Telegram Bot API for sending messages, documents, and media groups.

    The send methods do not raise on network errors or on a refusal of Telegram: they return True if
    everything was delivered and False otherwise, and `last_error` then tells why.

    :param token: Telegram bot token. Default is None: the content of the file ~/.telegram/token or,
        without it, the environment variable TELEGRAM_TOKEN.
    :param chat_id: ID of the chat where messages are sent. Default is None: the content of the file
        ~/.telegram/chat or, without it, the environment variable CHANNEL_ID.
        Without the token or the chat id nothing is raised and nothing can be sent: see is_configured.
    :param tmp_dir: Temporary directory for storing files: the archive of a document that has to be compressed
        is written into a private directory inside it, which is removed after the send.
        Default is system temporary directory.
    :param proxy: Proxy settings for HTTP connections: a Proxy object. The proxy is checked with one request
        when the object is created. While it does not answer, requests are sent without it, and every send
        asks for it again: the check is repeated before a send, at most once per Config.PROXY_RECHECK_TIME
        seconds, with its own timeouts (Config.PROXY_CHECK_TIMEOUT).
    :param proxy_file: Path to a JSON file containing proxy settings (see ProxyFile). It is used when no proxy
        is given. Default is None: ~/.telegram/proxy.json, which is also used when the path is not a file.
        When the requests go to this machine ~/.telegram/proxy.json is not used in either case: see api_host.
    :param max_request_attempts: Maximum number of attempts to send one request. Default is 10.
    :param interval: Interval between retries in seconds. Default is 5 seconds.
    :param timeout: Timeout of one request: (connect, read) in seconds or one number for both.
        Default is Config.REQUEST_TIMEOUT. On Windows Ctrl+C during a request takes effect when the current
        socket wait ends, at most the timeout later; Ctrl+Break stops the process at once.
    :param max_send_time: Time limit of one request with all its retries, in seconds. An upload that is still
        going on when the time has passed is stopped. A message or a document is one request (one more if
        Telegram cannot parse its text and it is sent again as plain text), a media group is one request
        for every chunk of its files and one more for its full caption when that is sent after the group
        (see send_media_group), each with its own limit. A socket wait that has begun is not cut short:
        a request can end later than the limit by one connect and one read timeout.
        The check of a proxy that did not answer (see proxy) comes before a request and is not a part of
        the limit. Default is Config.MAX_SEND_TIME.
    :param unconfirmed_retries: How many times a request is sent again after it was sent in full and no answer
        came. Telegram may have accepted such a request, so every repeat can post the message once more.
        Default is 1.
    :param api_host: Address of the Bot API server, for example of a local one: 'http://127.0.0.1:8081'.
        Default is Config.API_HOST. For an address of this machine (localhost, 127.0.0.0/8 or ::1)
        the proxy of the default file ~/.telegram/proxy.json is not used: it is there to reach Telegram.
        That holds for the address the requests go to, also when it is the one of Config.API_HOST.
        A proxy and a proxy_file that is a file are used for any address.
    :raises ValueError: If one of the five settings from max_request_attempts to unconfirmed_retries is not
        a number (a whole number for max_request_attempts and unconfirmed_retries), if interval is negative,
        or if timeout or max_send_time is not above zero.
        max_request_attempts below 1 means 1, unconfirmed_retries below 0 means 0, None means the default.
    """

    def __init__(
            self,
            token: str = None,
            chat_id: str = None,
            tmp_dir: str = gettempdir(),
            proxy: Proxy = None,
            proxy_file:  str = None,
            max_request_attempts: Optional[int] = 10,
            interval: Optional[float] = 5,
            timeout: Union[tuple, float, None] = None,
            max_send_time: Optional[float] = None,
            unconfirmed_retries: Optional[int] = 1,
            api_host: Optional[str] = None
    ):
        self.tmp_dir = tmp_dir
        self.requests = TelegramRequests(
            token, chat_id, proxy, proxy_file, max_request_attempts, interval, timeout, max_send_time,
            unconfirmed_retries, api_host
        )

    @property
    def last_error(self) -> Optional[str]:
        """
        Why the last send returned False: the reason as one line, with the token and the proxy passwords
        masked (several reasons are joined with '; '). None after a send that returned True and before
        the first send.
        """
        return self.requests.last_error

    @property
    def is_configured(self) -> bool:
        """
        True if both the token and the chat id are set. Without one of them nothing can be sent:
        every send prints a line and returns False.
        """
        return bool(self.requests.auth.token and self.requests.auth.chat_id)

    def send_message(self, message: str, out_msg: bool = False, parse_mode: str = None) -> bool:
        """
        Sends a text message to the specified chat.

        A message longer than Config.MAX_MESSAGE_LENGTH is sent as the document message.txt with the start
        of the message as a plain text caption. A message that Telegram cannot parse in its parse mode
        (for example a '_' without its pair in Markdown) is sent once more as plain text.

        :param message: The message to send. None means an empty text, bytes are decoded as UTF-8,
            any other value that is not a str is converted to one.
        :param out_msg: If True, prints the message to standard output. Default is False.
        :param parse_mode: The parse mode for the message (e.g., 'Markdown', 'HTML').
            Default is None: Config.DEFAULT_PARSE_MOD, which is 'Markdown'.
            An empty string or False means plain text.
        :return: True if the message was delivered. False otherwise: see last_error.
        """
        return Message(self.requests, self.tmp_dir).send(message=message, out_msg=out_msg, parse_mode=parse_mode)

    def send_document(self, document_path: str, caption: str = '', parse_mode: str = None) -> bool:
        """
        Sends a document to the specified chat.

        A directory is sent as a zip archive, and so is a file larger than Config.MAX_DOCUMENT_SIZE.
        A path that cannot be sent (no such file, a file that cannot be opened, an empty file) is skipped:
        one line names it, no request is made and the result is False. The document is uploaded under the name
        of its file, with a backslash escape for what UTF-8 cannot encode in it.

        :param document_path: Path to the document to send: str, bytes or os.PathLike.
        :param caption: Caption for the document. Default is an empty string. None means no caption,
            a value that is not a str is converted to one. A caption longer than Config.MAX_CAPTCHA_LENGTH
            is cut to it and sent as plain text, and one line tells how many characters were dropped.
        :param parse_mode: The parse mode for the caption (e.g., 'Markdown', 'HTML').
            Default is None: Config.DEFAULT_PARSE_MOD, which is 'Markdown'.
            An empty string or False means plain text. A caption that Telegram cannot parse in its parse mode
            is sent once more as plain text.
        :return: True if the document was delivered. False otherwise: see last_error.
        """
        return Document(self.requests, self.tmp_dir).send(document_path, caption, parse_mode)

    def send_media_group(self,
            document_paths: list,
            caption: str = None,
            media_type: str = 'document',
            parse_mode: str = None,
            max_request_attempts: Optional[int] = None

    ) -> bool:
        """
        Sends a media group to the specified chat.

        The files are sent in chunks of at most Config.MAX_MEDIA_GROUP_LENGTH files and
        Config.MAX_MEDIA_GROUP_SIZE bytes, one request for a chunk; a chunk that fails is skipped and the next
        one is sent. With the media type 'document' a directory is sent as a zip archive, and so is a file
        larger than Config.MAX_DOCUMENT_SIZE. With any other media type no archive is made: such a path
        is skipped. A path that cannot be sent (no such file, a file that cannot be opened, an empty file)
        is skipped: one line names it, the other files are sent and the result is False. A file is uploaded
        under its own name, with a backslash escape for what UTF-8 cannot encode in it.

        :param document_paths: Paths to the media files to send: a list or any other iterable of str, bytes or
            os.PathLike. One path is one file. Without paths, and when no file can be sent, the message
            'No files to send.' is sent instead, with the caption, and printed to standard output.
        :param caption: Caption for the media group: it is put on the last file of every chunk.
            Default is None: no caption. A value that is not a str is converted to one. A caption longer than
            Config.MAX_CAPTCHA_LENGTH is cut to it and sent as plain text, and the whole caption is sent as
            the document full_caption.txt: as the last file of the group when media_type is 'document',
            with a request of its own after the group for any other media type.
        :param media_type: Type of media: 'photo', 'video', 'audio' or 'document'. Default is 'document'.
            With any other value one line says so, nothing is sent and the result is False.
            Without paths the media type is not looked at.
        :param parse_mode: The parse mode for the caption (e.g., 'Markdown', 'HTML').
            Default is None: Config.DEFAULT_PARSE_MOD, which is 'Markdown'.
            An empty string or False means plain text. A caption that Telegram cannot parse in its parse mode
            is sent once more as plain text. A value that cannot be written into the JSON of the request
            (bytes, a set) is refused when there is a caption that was not cut and a file to send with it:
            one line says so, after the lines of the paths that cannot be sent, nothing is sent and
            the result is False. Without a caption, with one that was cut and when the message
            'No files to send.' is sent, the value is not refused.
        :param max_request_attempts: Maximum number of attempts to send each chunk of the media group.
            Default is None: the max_request_attempts given to the constructor.
        :return: True if every file was delivered, and the full caption when there was one to send.
            Without paths: True if the message was delivered. False otherwise: see last_error.
        :raises ValueError: If max_request_attempts is given and is not a whole number: it is checked like
            the one of the constructor, when the first chunk is sent.
        """
        return MediaGroup(self.requests, self.tmp_dir).send(
            document_paths=document_paths,
            caption=caption,
            media_type=media_type,
            parse_mode=parse_mode,
            max_request_attempts=max_request_attempts
        )
