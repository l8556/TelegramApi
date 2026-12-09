# -*- coding: utf-8 -*-
from dataclasses import dataclass

@dataclass(frozen=True)
class Config:
    API_HOST: str = 'https://api.telegram.org' # Without last slash
    MAX_DOCUMENT_SIZE: int = 50_000_000
    MAX_CAPTCHA_LENGTH: int = 1000
    MAX_MESSAGE_LENGTH: int = 4096
    DEFAULT_PARSE_MOD: str = 'Markdown'
    MAX_MEDIA_GROUP_LENGTH: int = 10
    # The files of one media group request take at most this many bytes together: Telegram refuses a request
    # over 50 MB. A file bigger than that is sent alone.
    MAX_MEDIA_GROUP_SIZE: int = 45_000_000
    # (connect, read) timeouts of one request, in seconds. Files are uploaded in 16 KB blocks and the connect
    # timeout limits each block: an upload without progress for that long is aborted.
    REQUEST_TIMEOUT: tuple = (30, 180)
    # Time limit of one TelegramRequests.post() call with all retries, in seconds. It is checked between attempts:
    # the timeouts of an attempt are cut to the time left, and a retry needs enough time left to get its answer.
    MAX_SEND_TIME: int = 600
    PROXY_CHECK_TIMEOUT: tuple = (10, 10) # (connect, read) timeouts of the proxy check, in seconds
    # A proxy that failed its check is not checked again for this many seconds: requests go without it meanwhile.
    # A proxy that passed the check is not checked again at all.
    PROXY_RECHECK_TIME: int = 60
