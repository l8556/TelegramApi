# -*- coding: utf-8 -*-
from dataclasses import dataclass

@dataclass(frozen=True)
class Config:
    """
    The defaults and the limits of the package.

    A value is read when it is used, so a script can set it on the class: Config.MAX_MEDIA_GROUP_SIZE = 20_000_000.
    API_HOST, REQUEST_TIMEOUT and MAX_SEND_TIME are the defaults of api_host, timeout and max_send_time
    of Telegram: they are read when a Telegram object is created.
    """
    API_HOST: str = 'https://api.telegram.org' # A slash at its end is dropped
    # In bytes. A document bigger than this is sent as a zip archive
    MAX_DOCUMENT_SIZE: int = 50_000_000
    # The longest caption that is sent, in characters: a longer one is cut to it
    MAX_CAPTCHA_LENGTH: int = 1000
    # In characters. A longer message is sent as the document message.txt
    MAX_MESSAGE_LENGTH: int = 4096
    # The parse mode of a text that is sent with parse_mode=None. An empty string means plain text
    DEFAULT_PARSE_MOD: str = 'Markdown'
    # The files of one media group request: Telegram takes at most 10
    MAX_MEDIA_GROUP_LENGTH: int = 10
    # (connect, read) timeouts of one request, in seconds. Files are uploaded in 16 KB blocks and the connect
    # timeout limits each block: an upload without progress for that long is aborted.
    REQUEST_TIMEOUT: tuple = (30, 180)
    # Time limit of one TelegramRequests.post() call with all retries, in seconds. It is checked between attempts
    # (the timeouts of an attempt are cut to the time left, and a retry needs enough time left to get its answer),
    # before every block of an upload (an upload that is still going on when the time has passed is stopped)
    # and while the body of the answer is read. The check of a proxy that did not answer, which post() may make
    # first, is not a part of it: the limit starts after the check.
    MAX_SEND_TIME: int = 600
    PROXY_CHECK_TIMEOUT: tuple = (10, 10) # (connect, read) timeouts of the proxy check, in seconds
    # The values below were added later. A new value goes to the end: the order of the values is the order
    # of the positional arguments of Config(...).

    # A proxy that failed its check is not checked again for this many seconds: requests go without it meanwhile.
    # A proxy that passed the check is not checked again at all.
    PROXY_RECHECK_TIME: int = 60
    # The files of one media group request take at most this many bytes together: Telegram refuses a request
    # over 50 MB. A file bigger than that is sent alone.
    MAX_MEDIA_GROUP_SIZE: int = 45_000_000
