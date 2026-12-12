# -*- coding: utf-8 -*-
import bisect
import io
import json
import logging
import math
import re
import threading
import time
import uuid
from http.client import HTTPException
from ipaddress import ip_address, ip_network
from os.path import basename
from typing import Iterator, Optional, Tuple, Union
from urllib.parse import quote, unquote
from urllib.request import getproxies

import requests
from requests.exceptions import RequestException
from requests.utils import (
    get_environ_proxies, guess_filename, guess_json_utf, requote_uri, select_proxy, to_key_val_list
)
from urllib3.exceptions import HTTPError as Urllib3HTTPError
from urllib3.util import parse_url

from ...utils import Str
from ...utils.log import echo, log
from ...Proxy import Proxy, ProxyFile
from ...Auth import Auth
from ...config import Config

# Errors raised while talking to Telegram. RequestException covers ConnectTimeout, ReadTimeout, ConnectionError,
# ChunkedEncodingError, SSLError and ProxyError; the rest are low-level errors that requests may let through.
# ValueError and OverflowError are caught too but never retried: they fail the same way every time (InvalidURL,
# MissingSchema, an invalid timeout, a proxy url that urllib cannot parse).
# A RuntimeError of requests.post is not one of them: post() catches it on its own and never retries it.
NETWORK_ERRORS = (RequestException, Urllib3HTTPError, HTTPException, OSError, ValueError, OverflowError)
MAX_ERROR_LENGTH = 500
# A retry is not started when less time than this is left (or less than the read timeout, if that is shorter):
# its request would be sent, but the attempt could not wait for the answer.
MIN_ATTEMPT_TIME = 10
# The longest timeout that a socket takes on every platform: 2 ** 31 - 1 ms on Windows, about 24.8 days.
# A longer one is cut to it: socket.settimeout would raise OverflowError, for the read timeout after
# the request was sent.
MAX_SOCKET_TIMEOUT = (2 ** 31 - 1) // 1000
# The part of the token after the colon and a proxy password are masked wherever they stand only if they have
# at least this many characters: masking a short word would replace parts of ordinary text and show the word.
MIN_SECRET_LENGTH = 8
# The body of an answer is read in blocks of this size and up to MAX_ANSWER_SIZE bytes. An answer of the Bot API
# to a send has a few kilobytes: a longer body is not an answer of it and is not read further.
ANSWER_BLOCK_SIZE = 16384
MAX_ANSWER_SIZE = 2 ** 20
# The addresses of this machine. An api_host with one of them, or with the name localhost, is a local Bot API
# server: the proxy of the default proxy file is not used for it.
LOOPBACK_NETWORKS = (ip_network('127.0.0.0/8'), ip_network('::1/128'))


class _TokenFilter(logging.Filter):
    """
    Masks bot tokens in the records of urllib3, which logs every request at DEBUG level with its path:
    'POST /bot<token>/sendMessage'. A caller that turns DEBUG on for the root logger would get the token
    in its log. At WARNING level urllib3 logs the whole url of a request whose answer has headers that
    cannot be parsed, 'Failed to parse headers (url=...)': any handler of the root logger gets that record.

    Only the exact tokens that were added are masked, as they are and percent-encoded, and a record without
    one of them is left as it is. A token shorter than MIN_SECRET_LENGTH is masked only where it stands
    in a path, as '/bot<token>/': on its own it could be a part of any other text. Never raises.

    There is one filter for the process, _TOKEN_FILTER: every TelegramRequests adds its token to it.
    """
    # The loggers of the two records: a filter of a logger does not get the records of the loggers under it,
    # so one filter on 'urllib3' would not do
    LOGGERS = ('urllib3.connectionpool', 'urllib3.connection')

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._tokens = set()
        self._masks = ()  # (text to find, text to put in its place), the longest text first

    def add(self, token) -> None:
        """
        Adds a token to mask and puts the filter on the loggers of urllib3, where it is not there yet.

        :param token: The token. Nothing is added for an empty one.
        """
        try:
            token = str(token) if token else ''

            if not token:
                return

            for name in self.LOGGERS:
                logging.getLogger(name).addFilter(self)

            if token in self._tokens:
                return

            masks = {}

            for form in self._forms(token):
                if len(form) >= MIN_SECRET_LENGTH:
                    masks[form] = '***'
                else:
                    masks[f"/bot{form}/"] = '/bot***/'

            with self._lock:
                masks.update(self._masks)
                self._tokens.add(token)
                self._masks = tuple(sorted(masks.items(), key=lambda mask: len(mask[0]), reverse=True))
        except Exception:
            pass

    @staticmethod
    def _forms(token: str) -> list:
        """
        Returns the token as it is and the ways it is written in the path of a url.
        A way that cannot be built for this token is left out.
        """
        forms = [token]

        for encode in (lambda: quote(token, safe='', errors='surrogatepass'), lambda: requote_uri(token)):
            try:
                forms.append(encode())
            except Exception:
                pass

        return forms

    def clear(self) -> None:
        """
        Forgets the tokens and takes the filter off the loggers: for tests.
        """
        with self._lock:
            self._tokens = set()
            self._masks = ()

        for name in self.LOGGERS:
            logging.getLogger(name).removeFilter(self)

    def filter(self, record: logging.LogRecord) -> bool:
        """
        Masks the tokens in the text of the record. The record is always let through.
        """
        masks = self._masks

        if masks:
            try:
                text = masked = record.getMessage()

                for secret, mask in masks:
                    masked = masked.replace(secret, mask)

                if masked != text:
                    record.msg, record.args = masked, ()
            except Exception:
                pass

        return True


_TOKEN_FILTER = _TokenFilter()


class _TimeIsOver(Exception):
    """
    The time of a post() has passed inside one block of its answer: raised by _AnswerReader.
    It is not an OSError: urllib3 would turn that into an error of its own, and the reason would be lost.
    """


class _AnswerReader(io.RawIOBase):
    """
    Stands between http.client and the buffered reader of the socket it reads an answer from
    (see TelegramRequests._limit_reads) and ends a block of the body that does not come.

    For one block urllib3 and http.client may read the socket many times: compressed bytes that give
    no output, a chunk-size line or trailers that come byte by byte. Every read brings its bytes within
    the timeout of the socket, so no timeout ends such a block. Here the first read of a block is always
    made, so an answer that has arrived is not lost, and a later one raises _TimeIsOver once the deadline
    has passed.

    :param reader: The buffered reader of the socket, the one http.client had.
    :param deadline: The time.monotonic() value at which the time of the post() is over.
    :param cut_timeout: Called before every read of a block but the first: it sets the timeout of the socket
        to the time left, as it is set before the first one.
    """

    def __init__(self, reader: io.BufferedReader, deadline: float, cut_timeout):
        super().__init__()
        self._reader = reader
        self._deadline = deadline
        self._cut_timeout = cut_timeout
        self.reads = 0  # Reads made for the current block: set to 0 before every block

    def readable(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._reader.fileno()

    def readinto(self, buffer) -> int:
        if self.reads:
            if time.monotonic() >= self._deadline:
                raise _TimeIsOver('the time limit has passed')

            self._cut_timeout()

        self.reads += 1
        # read1 gives the bytes that the reader holds already and does not read the socket then:
        # readinto1 may read it for the rest of the buffer, and a whole answer has no more bytes to wait for
        block = self._reader.read1(len(buffer))
        buffer[:len(block)] = block
        return len(block)

    def close(self) -> None:
        try:
            self._reader.close()
        finally:
            super().close()


class _FilePart:
    """
    A file of a request body that is read from disk while the body is sent, not before.

    :param file: Binary file object with seek() and read().
    :param size: How many bytes of the file belong to the body, counted from its start.
    :param name: Name of the file for error texts.
    """

    def __init__(self, file, size: int, name: str):
        self.file = file
        self.size = size
        self.name = name

    def read(self, offset: int, size: int) -> bytes:
        """
        Reads at most `size` bytes of the file at `offset`. The file is moved there first, so it does not
        matter where the last read or the caller left it.

        :raises OSError: If the file cannot be read or has no bytes at the offset. The error has no errno:
            urllib3 takes some errnos of an error raised while a request is sent (a reset, a broken pipe)
            for an error of the connection and goes on to wait for the answer.
        """
        try:
            self.file.seek(offset)
            block = bytes(self.file.read(size))[:size]
        except Exception as e:
            raise OSError(f"Unable to read the file {self.name}: {type(e).__name__}: {e}") from e

        if not block:
            raise OSError(
                f"The file {self.name} ended after {offset} bytes, it had {self.size} bytes when the request "
                f"was prepared"
            )

        return block


class _Body(io.BufferedIOBase):
    """
    The body of a request: a read-only stream over its parts. A part is bytes kept in memory or a _FilePart,
    a file that is read from disk block by block as the body is read, so a big file is never held in memory.
    The length is fixed when the body is built (the attribute `len`, where requests looks for the length of
    a stream): the body is sent with Content-Length, and seek(0) starts it again for the next attempt.

    The body tells whether the whole of it was written to the socket. requests reads a block, writes it to
    the socket and only then reads the next one. Until that next read the write of the block may still fail:
    in_flight is True. The read that finds nothing left means that every block was written. A body read
    in another way counts as written once its end is reached.

    The body also keeps the time limit of the upload. Once `deadline` (a time.monotonic() value, None for
    no limit) has passed, handing out more bytes raises TimeoutError and sets `expired`. The read that only
    finds the end of the body never raises: all of the request was written by then.

    :param parts: The parts in the order of the body: bytes and _FilePart objects.
    """
    in_flight = False
    expired = False
    deadline = None

    def __init__(self, *parts):
        super().__init__()
        self.len = 0
        self._parts = []
        self._starts = []
        self._position = 0

        for part in parts:
            size = part.size if isinstance(part, _FilePart) else len(part)

            if size:
                self._parts.append((part, size))
                self._starts.append(self.len)
                self.len += size

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_CUR:
            offset += self._position
        elif whence == io.SEEK_END:
            offset += self.len
        elif whence != io.SEEK_SET:
            raise ValueError(f"invalid whence ({whence}, should be 0, 1 or 2)")

        if offset < 0:
            raise ValueError(f"negative seek value {offset}")

        self.in_flight = False
        self._position = offset
        return offset

    def read(self, size: Optional[int] = -1) -> bytes:
        """
        Hands out the next block of the body: `size` bytes, fewer at its end, all that is left for None or
        a negative size.

        :raises TimeoutError: If the deadline has passed and bytes of the body are left.
        :raises OSError: If a file of the body cannot be read or has become shorter than it was.
        """
        self.in_flight = False
        block = self._take(size)
        self.in_flight = bool(block)
        return block

    def readinto(self, buffer) -> int:
        """
        Like read(), but in_flight is left as it is: only read() is known to be followed by a write of
        the block to the socket.
        """
        view = memoryview(buffer).cast('B')
        block = self._take(len(view))
        view[:len(block)] = block
        return len(block)

    def getvalue(self) -> bytes:
        """
        Returns the whole body as bytes, with its files read into memory: for tests. It does not move
        the position, does not change in_flight and is not stopped by the time limit.
        """
        position = self._position
        self._position = 0

        try:
            return self._take(-1, limited=False)
        finally:
            self._position = position

    def _take(self, size: Optional[int], limited: bool = True) -> bytes:
        """
        Takes the next `size` bytes of the body, as read() counts them, and moves the position behind them.
        A call that fails moves nothing.

        :param limited: False to take the bytes whatever the deadline is.
        """
        left = self.len - self._position
        size = left if size is None or size < 0 else min(size, left)

        if size <= 0:
            return b''

        if limited and self.deadline is not None and time.monotonic() >= self.deadline:
            self.expired = True
            raise TimeoutError('the time limit of the upload has passed')

        blocks = []
        position = self._position
        end = position + size
        index = bisect.bisect_right(self._starts, position) - 1

        while position < end:
            part, part_size = self._parts[index]
            offset = position - self._starts[index]
            count = min(end - position, part_size - offset)
            block = part.read(offset, count) if isinstance(part, _FilePart) else part[offset:offset + count]
            blocks.append(block)
            position += len(block)

            if offset + len(block) >= part_size:
                index += 1

        self._position = position
        return blocks[0] if len(blocks) == 1 else b''.join(blocks)


class TelegramRequests:
    """
    Sends requests to the Telegram Bot API with timeouts and retries.

    After a post() call the attribute `last_error` tells why it returned False: the reason as one line,
    with the token and the proxy passwords masked. It is None after a post() that returned True and before
    the first call.

    urllib3 logs the path of every request, which has the token, at DEBUG level, and the url of a request
    whose answer has headers that cannot be parsed at WARNING level. Creating an object adds its token to
    the filter that masks it in those records (see _TokenFilter).

    :param token: Telegram bot token.
    :param chat_id: ID of the chat where messages are sent.
    :param proxy: Proxy instance for HTTP connections.
    :param proxy_file: Path to a file containing proxy settings.
    :param max_request_attempts: Maximum number of attempts of one post() call, at least one attempt is made.
        Default is 10.
    :param interval: Pause between attempts in seconds. Default is 5.
    :param timeout: Timeout of one request: (connect, read) in seconds or one number for both.
        Files are uploaded in 16 KB blocks and the connect timeout limits each block,
        so it is also the longest time an upload may go without progress. Default is Config.REQUEST_TIMEOUT.
        On Windows Ctrl+C during a request takes effect when the current socket wait ends, at most
        the timeout later; Ctrl+Break stops the process at once.
    :param max_send_time: Time limit of one post() call with all its retries, in seconds. It is checked between
        attempts: the timeouts of an attempt are cut to the time left, and a retry is not started when less than
        MIN_ATTEMPT_TIME seconds are left (less than the read timeout, if it is shorter). It is checked during
        an upload too, before every block: an upload that is not finished when the time has passed is stopped
        and post() returns False, so a big file on a slow connection needs a longer limit. The body of
        the answer is read in blocks, and the reading stops when the time has passed. A socket wait that
        has begun is not cut short: it ends by its timeout, so post() can return later than the limit by
        one connect and one read timeout. The time to resolve the host name is not limited at all:
        the system does it, before the connect timeout starts. A peer that sends its status line and
        headers byte by byte is limited only by the read timeout of every read.
        The check of a proxy that post() may make first (see post()) is not a part of the limit:
        it has its own timeouts, and the limit starts after it.
        Default is Config.MAX_SEND_TIME.
    :param unconfirmed_retries: How many times a request is sent again after it was sent in full and no answer
        came (a read timeout, a connection closed without an answer). Telegram may have accepted such a request,
        so every repeat can post the message once more. Default is 1.
    :param api_host: Address of the Bot API server, for example of a local one: 'http://127.0.0.1:8081'.
        Default is Config.API_HOST, read when the object is created. For an address of this machine
        (localhost, 127.0.0.0/8 or ::1) the proxy of the default file ~/.telegram/proxy.json is not used:
        it is there to reach Telegram. That holds for the address the requests go to, also when it is
        the one of Config.API_HOST. A proxy and a proxy_file that is a file are used for any address.
    :raises ValueError: If one of the five settings from max_request_attempts to unconfirmed_retries is not
        a number (a whole number for max_request_attempts and unconfirmed_retries), if interval is negative,
        or if timeout or max_send_time is not above zero.
        max_request_attempts below 1 means 1, unconfirmed_retries below 0 means 0, None means the default.
    """
    _API_HOST = None  # Set to use this address instead of Config.API_HOST: for tests
    _BOT_PATH = re.compile(r'/bot[^/\s]+')
    _URL_PASSWORD = re.compile(r'(://[^/\s:]*):[^/\s]*@')
    _URL_CUT = re.compile(r'[/?#\\]')
    _URL_START = re.compile(r'(?:[a-zA-Z][a-zA-Z0-9+.-]*:)?//')
    _DEFAULT_ATTEMPTS = 10
    _DEFAULT_INTERVAL = 5
    _DEFAULT_UNCONFIRMED_RETRIES = 1

    def __init__(
            self,
            token: str = None,
            chat_id: str = None,
            proxy: Proxy = None,
            proxy_file: str = None,
            max_request_attempts: Optional[int] = 10,
            interval: Optional[float] = 5,
            timeout: Union[tuple, float, None] = None,
            max_send_time: Optional[float] = None,
            unconfirmed_retries: Optional[int] = 1,
            api_host: Optional[str] = None
        ):
        self.max_request_attempts = self._count('max_request_attempts', max_request_attempts, self._DEFAULT_ATTEMPTS, 1)
        self.interval = self._number('interval', interval, self._DEFAULT_INTERVAL)
        self.timeout = self._check_timeout(timeout)
        self.max_send_time = self._number('max_send_time', max_send_time, Config.MAX_SEND_TIME, positive=True)
        self.unconfirmed_retries = self._count(
            'unconfirmed_retries', unconfirmed_retries, self._DEFAULT_UNCONFIRMED_RETRIES, 0
        )
        self.last_error: Optional[str] = None
        self.auth = Auth(token=token, chat_id=chat_id)
        self.tg_host = Str.delete_last_slash(str(api_host or self._API_HOST or Config.API_HOST))
        # The proxy of the default proxy file is there to reach Telegram: it is not used when the requests
        # go to this machine, where a local Bot API server listens. The address they go to is looked at,
        # whether it comes from api_host or from Config.API_HOST
        self._use_default_proxy_file = not self._is_local(self.tg_host)
        self._proxy_source = (proxy, proxy_file)
        self.proxies: dict = self._get_proxies(proxy, proxy_file)
        _TOKEN_FILTER.add(self.auth.token)

    def post(self, mode: str, data: dict, files: dict = None, max_request_attempts: Optional[int] = None) -> bool:
        """
        Sends a request to the Telegram Bot API. Never raises on network errors or error responses.

        Errors before and during the upload, 429 and 5xx responses are retried until the attempts run out or
        max_send_time passes. Other responses below 500 are not retried. A request whose body was sent in full and
        that got no answer may have been accepted by Telegram, so it is sent again only unconfirmed_retries times
        (a request without a body is not counted). An upload that is still going on when max_send_time has
        passed is stopped, and no further attempt is made.

        A redirect is not followed: a 3xx answer is not retried either. Its Location header is taken from
        the answer before requests looks at it (see _drop_location), so its body is read like any other one.

        The request is accepted when the answer has the status 200 and its body is a JSON object with
        "ok": true. A 200 with any other body (a page of a gateway, "ok": false, a body over
        MAX_ANSWER_SIZE bytes) is a failure and is not retried. A 200 whose body could not be read to its end
        (the connection broke, max_send_time passed) counts as accepted: the request must not be sent again.

        The body is prepared once and every attempt sends the same body. A file on disk (a binary file object
        with a file descriptor) is not loaded into memory: it is read in blocks while it is sent, on every
        attempt from its start and up to the size it had when the body was prepared. If it has become shorter
        by then, the attempt fails like an upload that broke off. Other file values are read once, from their
        start, and kept in memory.

        Without a proxy, the proxy that the object was created with is asked for again: one that did not
        answer then is used once it does. This check is made before the time limit of the request starts:
        max_send_time limits the send itself. The check makes a request at most once per
        Config.PROXY_RECHECK_TIME seconds, with its own timeouts, Config.PROXY_CHECK_TIMEOUT.

        :param mode: Bot API method, e.g. 'sendMessage'.
        :param data: Form fields of the request.
        :param files: Files of the request: {field: file object} or {field: (filename, file object, ...)}.
        :param max_request_attempts: Maximum number of attempts for this call, at least one attempt is made.
            Default is the instance value.
        :return: True if Telegram accepted the request. False otherwise: one line says why, and last_error
            keeps the reason. Without the token or the chat id nothing is sent.
        :raises ValueError: If max_request_attempts is given and is not a whole number: it is checked like
            the one of the constructor, after the token and the chat id and before the request is prepared.
        """
        target = self._describe(mode, files)
        missing = [
            name for name, value in (('Telegram token', self.auth.token), ('chat id', self.auth.chat_id))
            if not value
        ]

        if missing:
            reason = f"the {' and the '.join(missing)} {'are' if len(missing) > 1 else 'is'} not set"
            return self._fail(f"|WARNING| Unable to send {target}: {reason}", reason)

        _TOKEN_FILTER.add(self.auth.token)
        attempts = self.max_request_attempts if max_request_attempts is None else max_request_attempts
        max_attempts = self._count('max_request_attempts', attempts, self._DEFAULT_ATTEMPTS, 1)
        min_attempt_time = self._get_min_attempt_time()
        attempt, unconfirmed, last_error = 0, 0, 'no attempts were made'

        try:
            body, headers = self._encode_body(data, files)
            size = body.len
        except Exception as e:
            error = self._error_text(e)
            return self._fail(
                f"|WARNING| Unable to prepare {target}: {error}", f"the request was not prepared: {error}"
            )

        self._recheck_proxy()
        # The time limit starts after the proxy check, which has its own timeouts: a check that waits
        # for a silent proxy longer than max_send_time must not leave the send without an attempt
        start = time.monotonic()
        deadline = start + self.max_send_time
        body.deadline = deadline
        url = self._get_url(mode)

        if self._proxy_url_is_cut(url):
            reason = (
                "the proxy url is not valid. A '/', '?', '#' or '\\' in its login or password must be "
                "percent-encoded (%2F, %3F, %23, %5C)"
            )
            return self._fail(f"|WARNING| Unable to send {target}: {reason}", reason)

        if self._proxy_url_has_no_host(url):
            reason = "the proxy url is not valid: it has a login and no host"
            return self._fail(f"|WARNING| Unable to send {target}: {reason}", reason)

        while attempt < max_attempts:
            remaining = deadline - time.monotonic()
            # The pause before a retry may have taken longer than asked (a busy or suspended computer)
            if remaining <= 0 or (attempt and remaining < min_attempt_time):
                break

            attempt += 1
            if self.proxies:
                self._log("|INFO| The message to Telegram will be sent via proxy")

            body.seek(0)
            note = ''

            try:
                response = requests.post(
                    url,
                    data=body if size else None,
                    headers=headers,
                    proxies=self.proxies,
                    timeout=self._get_timeout(remaining),
                    allow_redirects=False,
                    stream=True,
                    hooks={'response': self._drop_location}
                )
            except RuntimeError as e:
                # Not an error of the network, and not expected. requests raised it for a redirect whose
                # compressed body broke off, when it still read the body of a redirect itself (see
                # _drop_location). Whatever raises it now must not leave post(). An answer may have come,
                # so the request is not sent again
                last_error = self._error_text(e)
                return self._fail(f"|WARNING| Unable to send {target}: {last_error}", last_error)
            except NETWORK_ERRORS as e:
                last_error = self._error_text(e)
                uploaded = body.tell()

                if body.expired:
                    # The body refused to hand out its next block. The time is over, so no retry follows
                    last_error = (
                        f"the upload was stopped by the time limit (max_send_time is {self.max_send_time:g} s) "
                        f"at {uploaded:,} of {size:,} bytes"
                    )
                elif isinstance(e, (ValueError, OverflowError)):
                    return self._fail(f"|WARNING| Unable to send {target}: {last_error}", last_error)
                elif size and uploaded >= size and not body.in_flight:
                    unconfirmed += 1
                    note = '. The request was sent in full: the message may have been delivered'
                elif uploaded and size > Config.MAX_DOCUMENT_SIZE:
                    note = (
                        f". The upload stopped at {uploaded // 10 ** 6} of {size // 10 ** 6} MB: "
                        f"the Bot API accepts files up to {Config.MAX_DOCUMENT_SIZE // 10 ** 6} MB"
                    )

                pause = self.interval
            else:
                status_code = response.status_code
                body_json, complete = self._read_body(response, deadline)

                if status_code == 200 and (not complete or body_json.get('ok') is True):
                    # Without the end of the body the status has to be enough: an answer that breaks off
                    # after a 200 must not send the request again
                    self.last_error = None
                    return True

                description = body_json.get('description', body_json)

                if status_code == 200:
                    status = 'HTTP 200 without "ok": true'
                    description = 'an empty body' if body_json == {'description': ''} else description
                else:
                    status = f"HTTP {status_code}"

                last_error = self._shorten(self._hide_secrets(f"{status}: {description}"))

                if status_code == 429:
                    pause = self._get_retry_after(body_json) + 2
                elif status_code < 500:
                    return self._fail(f"|WARNING| Telegram rejected {target}: {last_error}", last_error)
                else:
                    pause = self.interval

            self._log(f"|WARNING| Attempt {attempt}/{max_attempts} to send {target} failed: {last_error}{note}")

            if unconfirmed > self.unconfirmed_retries:
                break

            # Not enough also when the pause is endless: the difference is then -inf or nan
            enough_time = deadline - (time.monotonic() + pause) >= min_attempt_time

            if attempt >= max_attempts or not enough_time:
                break

            try:
                time.sleep(pause)
            except (OverflowError, ValueError):  # A pause too long for the platform: an endless wait, so give up
                break

        elapsed = f"{attempt} attempts / {time.monotonic() - start:.0f} s"

        if unconfirmed:
            last_error = (
                f"{last_error}. Attempts that sent the request in full and got no answer: {unconfirmed}, "
                f"the message may have been delivered"
            )
            return self._fail(f"|WARNING| Telegram send was not confirmed after {elapsed}: {last_error}", last_error)

        return self._fail(f"|WARNING| Telegram send failed after {elapsed}: {last_error}", last_error)

    @staticmethod
    def _drop_location(response, *args, **kwargs) -> None:
        """
        A response hook of requests: takes the Location header away from the answer. Never raises.

        requests reads the whole body of a redirect (a 3xx answer with a Location header) before it returns
        the answer, also with allow_redirects=False and stream=True: it prepares the request that would
        follow. No limit of post() holds for that reading, and it raises what is no error of the network:
        a RuntimeError for a compressed body that breaks off, a ValueError for a Location that cannot be
        parsed. The hook is called before requests looks at the header. Without it the answer is no redirect
        for requests, and post() reads its body itself: in blocks, up to MAX_ANSWER_SIZE and max_send_time.

        :param response: The answer, as requests gives it to a hook together with the arguments of the send.
        """
        try:
            response.headers.pop('Location', None)
        except Exception:
            pass

    def _fail(self, line: str, reason: str) -> bool:
        """
        Ends a post() that failed: prints its line and keeps the reason in last_error, as one line.

        :param line: The line to print.
        :param reason: Why the request was not sent or not accepted, with its secrets masked already.
        :return: False, the result of the post().
        """
        self._log(line)
        self.last_error = ' '.join(part.strip() for part in str(reason).splitlines() if part.strip())
        return False

    def _recheck_proxy(self) -> None:
        """
        Asks again for the proxy that the object was created with, if it has none now: a proxy that did not
        answer then is taken once it does. A request is made only when the checker does not know the answer:
        it keeps a failed check for Config.PROXY_RECHECK_TIME seconds. Never raises: without a proxy
        the proxies stay as they are.

        post() calls it before its time limit starts: the request of the check has its own timeouts,
        Config.PROXY_CHECK_TIMEOUT, whatever max_send_time is.
        """
        if self.proxies:
            return

        try:
            proxies = self._get_proxies(*self._proxy_source)
        except Exception:
            return

        if proxies:
            self.proxies = proxies

    def _get_url(self, mode: str) -> str:
        return f"{self.tg_host}/bot{self.auth.token}/{mode}"

    def _get_timeout(self, remaining: float) -> Union[tuple, float, None]:
        """
        Returns the request timeout, with every part cut down to the time left before the deadline (at least 1 s)
        and to MAX_SOCKET_TIMEOUT. A part that is endless even with the time left means no limit, like None:
        a socket takes no infinite timeout.
        """
        limit = max(remaining, 1)

        def cut(part: Optional[float]) -> Optional[float]:
            if part is None or min(part, limit) == math.inf:
                return None

            return min(part, limit, MAX_SOCKET_TIMEOUT)

        if isinstance(self.timeout, (tuple, list)):
            return tuple(cut(part) for part in self.timeout)

        return cut(self.timeout)

    def _get_min_attempt_time(self) -> float:
        """
        Returns the least time that must be left to start a retry: MIN_ATTEMPT_TIME or the read timeout,
        whichever is shorter. With less time the read timeout would be cut so much that the request is sent,
        but its answer is not waited for.
        """
        read_timeout = self.timeout[-1] if isinstance(self.timeout, (tuple, list)) else self.timeout
        return MIN_ATTEMPT_TIME if read_timeout is None else min(read_timeout, MIN_ATTEMPT_TIME)

    @staticmethod
    def _number(name: str, value, default: Optional[float], positive: bool = False) -> Optional[float]:
        """
        Checks a setting that is a number of seconds. None means the default, a numeric string is converted.

        :raises ValueError: If the value is not a number, is negative, or is zero where it must be positive.
        """
        if value is None:
            return default

        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):  # OverflowError: an int too big for a number of seconds
            number = float('nan')

        if number != number or number < 0 or (positive and number == 0):
            kind = 'positive' if positive else 'non-negative'
            raise ValueError(f"{name} must be a {kind} number, got {value!r}")

        return value if isinstance(value, (int, float)) else number

    @staticmethod
    def _count(name: str, value, default: int, minimum: int) -> int:
        """
        Checks a setting that is a number of times. None means the default, a value below the minimum means
        the minimum, a numeric string is converted.

        :raises ValueError: If the value is not a whole number.
        """
        if value is None:
            return default

        try:
            number = float(value)
            count = int(number)
        except (TypeError, ValueError, OverflowError):
            number = count = None

        if count is None or count != number:
            raise ValueError(f"{name} must be a whole number, got {value!r}")

        return max(count, minimum)

    @classmethod
    def _check_timeout(cls, timeout) -> Union[tuple, float, None]:
        """
        Checks the timeout setting. None means Config.REQUEST_TIMEOUT. In a (connect, read) pair None means
        no limit for that part.

        :raises ValueError: If the timeout is not a positive number or a pair of them.
        """
        if timeout is None:
            return Config.REQUEST_TIMEOUT

        if isinstance(timeout, (tuple, list)):
            if len(timeout) != 2:
                raise ValueError(f"timeout must be a number or a (connect, read) pair, got {timeout!r}")

            return tuple(None if part is None else cls._number('timeout', part, None, positive=True) for part in timeout)

        return cls._number('timeout', timeout, None, positive=True)

    def _error_text(self, error: BaseException) -> str:
        return self._shorten(self._hide_secrets(f"{type(error).__name__}: {error}"))

    def _hide_secrets(self, text: str) -> str:
        """
        Masks the bot token and proxy passwords: the texts of requests errors contain the request url.
        Never raises: a text whose secrets cannot be masked is replaced as a whole.
        """
        try:
            return self._BOT_PATH.sub('/bot***', self._mask_secrets(str(text)))
        except Exception:
            return 'the text is hidden: its secrets could not be masked'

    def _mask_secrets(self, text: str) -> str:
        """
        Masks the token in the forms it can take in a text and the proxy passwords.

        The token is masked as it is and percent-encoded. Its part after the colon has only letters, digits,
        '_' and '-', so it looks the same in any encoding of the url and is masked on its own, ignoring case.

        A proxy password is masked by its place, 'login:password@', in the proxy urls of the instance and
        of the environment (requests uses those too) and in any other url. urllib3 cuts a url at a '/', '?',
        '#' or '\\' that the password has unescaped and prints the part before it, so 'login:' with that part
        of the password is masked as well (post() does not give such a proxy url to requests at all, see
        _proxy_url_is_cut). On its own a password is masked only if it is long and is not a part of the API host:
        masking a short word that the text has anyway would show what the password is.

        A proxy url holds its login and password percent-encoded. The password is masked in that form and
        in the one it was given in, unquoted: by its place after the unquoted login and, if it is long, on its own.

        NUL characters are removed first: a page in UTF-16 that requests reads as Latin-1 has one after every
        character, and no secret would be found in it.
        """
        text = text.replace('\x00', '')
        secrets = []
        token = str(self.auth.token) if self.auth.token else ''
        token_secret = token.partition(':')[2]
        host = str(self.tg_host).lower()

        if token:
            secrets.extend([token, quote(token, safe='', errors='surrogatepass')])

        for proxy_url in self._get_proxy_urls():
            credentials = (proxy_url.partition('://')[2] or proxy_url).rpartition('@')[0]
            login, _, password = credentials.partition(':')

            if password:
                text = text.replace(f"{credentials}@", f"{login}:***@")
                cut_password = self._URL_CUT.split(password)[0]

                if cut_password and cut_password != password:
                    text = text.replace(f"{login}:{cut_password}", f"{login}:***")

                raw_login, raw_password = self._unquote(login), self._unquote(password)

                if (raw_login, raw_password) != (login, password):
                    text = text.replace(f"{raw_login}:{raw_password}@", f"{raw_login}:***@")

                for form in (password, raw_password):
                    if len(form) >= MIN_SECRET_LENGTH and form.lower() not in host:
                        secrets.extend([form, quote(form, safe='', errors='surrogatepass')])

        for secret in sorted(set(secrets), key=len, reverse=True):
            text = text.replace(secret, '***')

        if len(token_secret) >= MIN_SECRET_LENGTH:
            text = re.sub(re.escape(token_secret), '***', text, flags=re.IGNORECASE)

        return self._URL_PASSWORD.sub(r'\1:***@', text)

    @staticmethod
    def _unquote(value: str) -> str:
        """
        Returns the login or the password of a proxy url as it was before it was percent-encoded.
        Proxy encodes a lone surrogate too, so it is decoded here; bytes that are not UTF-8 are replaced.
        """
        try:
            return unquote(value, errors='surrogatepass')
        except UnicodeError:
            return unquote(value)

    def _get_proxy_urls(self) -> list:
        """
        Returns the proxy urls whose passwords may be in an error text: the ones of the instance and the ones of
        the environment, which requests uses for the schemes that the instance has no proxy for.
        """
        urls = list((self.proxies or {}).values())

        try:
            urls.extend(getproxies().values())
        except Exception:
            pass

        return [str(url) for url in urls]

    def _proxy_url_is_cut(self, url: str) -> bool:
        """
        Tells whether the proxy that requests would take for the url, of the instance or of the environment,
        has an unescaped '/', '?', '#' or '\\' in its login or password: an '@' follows the character.

        urllib3 cuts such a url at the character and takes what stands before it for the address of the proxy.
        The request cannot reach the proxy, and the start of the password would be printed in the error as
        a host or a port and looked up as a host name. A proxy url with an '@' in its path looks the same.
        The address starts where it does for urllib3: after 'scheme://', or after '//' at the start of the url.
        """
        proxy_url = self._get_proxy_url(url)
        start = self._URL_START.match(proxy_url)
        address = proxy_url[start.end():] if start else proxy_url
        cut = self._URL_CUT.search(address)
        return bool(cut) and '@' in address[cut.start():]

    def _proxy_url_has_no_host(self, url: str) -> bool:
        """
        Tells whether the proxy that requests would take for the url, of the instance or of the environment,
        has a login and no host, like 'http://login:password@'.

        requests refuses a proxy url without a host with an InvalidProxyURL, which post() takes like any
        other url that is not valid. With a login before the missing host it raises a TypeError instead:
        that is no error of the network and would leave post(). So such a url is not given to requests.
        """
        try:
            proxy = parse_url(self._get_proxy_url(url))
        except ValueError:  # LocationParseError: requests refuses a url that cannot be parsed itself
            return False

        return bool(proxy.auth) and not proxy.host

    def _get_proxy_url(self, url: str) -> str:
        """
        Returns the url of the proxy that requests would take for the url: the one of the instance, or
        the one of the environment for a scheme that the instance has no proxy for. An empty string when
        there is no proxy or the proxies cannot be read.
        """
        try:
            own_proxies = dict(self.proxies or {})
            proxies = {**get_environ_proxies(url, no_proxy=own_proxies.get('no_proxy')), **own_proxies}
            # requests drops the proxies whose value is None before it selects one
            proxies = {key: value for key, value in proxies.items() if value is not None}
            return str(select_proxy(url, proxies) or '')
        except Exception:
            return ''

    @staticmethod
    def _shorten(text: str) -> str:
        return text if len(text) <= MAX_ERROR_LENGTH else f"{text[:MAX_ERROR_LENGTH]}..."

    @staticmethod
    def _log(text: str, style: Optional[str] = 'red') -> None:
        """
        Prints a line of the package: see telegram.utils.log.log. A failed print never breaks the send,
        and a handler set with set_log_handler gets the line instead of stdout.

        :param text: The line to print.
        :param style: rich style of the line, None for no style.
        """
        log(text, style)

    @staticmethod
    def _echo(text: str) -> None:
        """
        Prints the text to stdout as it is: see telegram.utils.log.echo. A failed print never breaks the send.

        :param text: The text to print.
        """
        echo(text)

    def _read_body(self, response: requests.Response, deadline: float) -> Tuple[dict, bool]:
        """
        Reads the body of the answer within its limits (see _read_content), closes the answer and parses
        the body. Never raises.

        :param response: The answer, taken with stream=True.
        :param deadline: The time.monotonic() value at which the time of the post() is over.
        :return: The body and whether it was read to its end. A body that was not gives False and
            a description of the reason. A body longer than MAX_ANSWER_SIZE gives True and a description
            with its start: nothing more of it is needed to tell that it is not an answer of the Bot API.
        """
        content, problem = self._read_content(response, deadline)

        if problem:
            return {'description': f"the body of the answer was not read ({problem})"}, False

        encoding = getattr(response, 'encoding', None)

        if len(content) > MAX_ANSWER_SIZE:
            start = self._decode(content[:4 * MAX_ERROR_LENGTH], encoding)
            return {'description': f"the answer is longer than {MAX_ANSWER_SIZE:,} bytes: {start}"}, True

        return self._parse_body(self._decode(content, encoding)), True

    def _read_content(self, response: requests.Response, deadline: float) -> Tuple[bytes, Optional[str]]:
        """
        Reads the body of the answer in blocks and closes the answer. Errors of the reading are not raised.

        The reading stops after MAX_ANSWER_SIZE bytes: what is returned is then longer than that.
        It also stops when the time is over. The first block is always taken, and after the deadline one more
        read is made, which may find the end of the body: an answer that has arrived by then is not lost.
        A block that still brings bytes then is not taken. A block that does not come, because the socket
        brings only bytes that give no byte of the body, is not waited for past the deadline either.

        :return: The bytes that were read and why the body was not read to its end: the name of the error
            class or a note about the time. None when the end was reached or the size was passed.
        """
        blocks, size, problem, expired = [], 0, None, False

        try:
            for block in self._iter_content(response, deadline):
                if expired:
                    problem = 'the time limit has passed'
                    break

                blocks.append(block)
                size += len(block)

                if size > MAX_ANSWER_SIZE:
                    break

                expired = time.monotonic() >= deadline
        except _TimeIsOver:
            problem = 'the time limit has passed'
        except Exception as e:
            problem = type(e).__name__
        finally:
            self._close(response)

        return b''.join(blocks), problem

    def _iter_content(self, response: requests.Response, deadline: float) -> Iterator[bytes]:
        """
        Yields the body of the answer in blocks of at most ANSWER_BLOCK_SIZE bytes, decoded if it is compressed.

        A block is what one read of the socket brings (read1 of urllib3 2.2 and newer): a body that arrives
        byte by byte gives many small blocks, so the caller can stop between them. Before every read
        the timeout of the socket is cut to the time left. A block that takes more reads, because they bring
        no byte of the body, is ended at the deadline by an _AnswerReader.

        An answer whose body is in memory already is cut into blocks. With an older urllib3 the body is read
        as requests does it: there a block is waited for until it is full.

        :raises _TimeIsOver: If the deadline has passed inside a block.
        """
        raw = getattr(response, 'raw', None)
        read1 = getattr(raw, 'read1', None)

        if getattr(response, '_content_consumed', False) or not callable(read1):
            yield from response.iter_content(ANSWER_BLOCK_SIZE)
            return

        reader = self._limit_reads(raw, deadline)

        while True:
            self._cut_read_timeout(raw, deadline)

            if reader is not None:
                reader.reads = 0

            block = read1(ANSWER_BLOCK_SIZE, decode_content=True)

            if not block:
                return

            yield block

    def _limit_reads(self, raw, deadline: float) -> Optional[_AnswerReader]:
        """
        Puts an _AnswerReader in the place of the reader that http.client takes the answer from, so that
        a block of the body is not read past the deadline.

        :param raw: The urllib3 response of the answer.
        :return: The reader, or None when the reader of the answer cannot be reached or is not the one that
            http.client makes for a socket (an answer of another library): the answer is then read as it is,
            and a block is limited only by the timeout of every read of the socket.
        """
        try:
            answer = raw._fp
            reader = answer.fp

            if not isinstance(reader, io.BufferedReader):
                return None

            limited = _AnswerReader(reader, deadline, lambda: self._cut_read_timeout(raw, deadline))
            answer.fp = io.BufferedReader(limited)
            return limited
        except Exception:
            return None

    def _cut_read_timeout(self, raw, deadline: float) -> None:
        """
        Sets the timeout of the socket of the answer to the read timeout cut to the time left before
        the deadline (at least 1 s): a body that stops arriving is then not waited for much longer than
        the deadline. Does nothing when the socket cannot be reached: it keeps the timeout of the request.
        """
        try:
            timeout = self._get_timeout(deadline - time.monotonic())
            raw.connection.sock.settimeout(timeout[-1] if isinstance(timeout, tuple) else timeout)
        except Exception:
            pass

    @staticmethod
    def _decode(content: bytes, encoding: Optional[str]) -> str:
        """
        Decodes the body of an answer with the encoding that its headers name, as requests does. Without one
        the encoding is told from the first bytes, as for JSON (UTF-8, UTF-16 or UTF-32): requests would
        guess it from the whole body. Bytes that cannot be decoded are replaced.
        """
        try:
            return str(content, encoding or guess_json_utf(content) or 'utf-8', errors='replace')
        except Exception:  # An encoding that Python does not know, or one that does not take these bytes
            return str(content, 'utf-8', errors='replace')

    @staticmethod
    def _parse_body(text: str) -> dict:
        """
        Parses the body of an answer. A body that is not a JSON object becomes {'description': text}:
        an HTML page of a proxy, or JSON of another kind. So does a body nested too deep: json may still
        parse a nesting that str() cannot print.
        """
        try:
            body = json.loads(text)
            printed = str(body)
        except (ValueError, RecursionError):
            return {'description': text}

        return body if isinstance(body, dict) else {'description': printed}

    @staticmethod
    def _close(response: requests.Response) -> None:
        """
        Closes the response and its connection. Never raises.
        """
        try:
            response.close()
        except Exception:
            pass

    @staticmethod
    def _get_retry_after(body: dict, default: int = 10) -> float:
        parameters = body.get('parameters')
        retry_after = parameters.get('retry_after', default) if isinstance(parameters, dict) else default

        try:
            retry_after = float(retry_after)
        except OverflowError: # An int too big for float: an endless wait, so give up
            return float('inf') if retry_after > 0 else 0
        except (TypeError, ValueError):
            return default

        return default if math.isnan(retry_after) else max(retry_after, 0)

    @classmethod
    def _encode_body(cls, data: Optional[dict], files: Optional[dict]) -> Tuple[_Body, Optional[dict]]:
        """
        Builds the request body, urlencoded or multipart with files, once for all attempts. It is kept in a _Body:
        requests and urllib3 then send it in 16 KB blocks, so the connect timeout limits each block instead of
        the whole upload, and the body tells after a failed attempt whether it was sent in full.

        The bytes are the ones requests builds. A binary file with a file descriptor and seek() (a file on disk)
        is not read here: requests gets a marker in its place, and the body is cut at the markers into bytes
        and files that are read while they are sent. Other values (bytes, str, BytesIO, files opened as text)
        are read into memory once.

        Text that cannot be encoded (e.g. lone surrogates) raises here, before any request is made.

        :return: The body and the headers to send with it.
        """
        cls._rewind(files)
        streamed = []
        request = requests.PreparedRequest()
        request.prepare_headers(None)
        request.prepare_body(data, cls._mark_streamed(files, streamed) or None)
        content = request.body

        if hasattr(content, 'read'):
            content = content.read()
        if isinstance(content, str):
            content = content.encode('utf-8')

        parts, start = [], 0
        content = content or b''

        for marker, part in streamed:
            position = content.find(marker, start)
            if position < 0:
                raise ValueError(f"the place of the file {part.name} was not found in the request body")

            parts.extend([content[start:position], part])
            start = position + len(marker)

        parts.append(content[start:])
        content_type = request.headers.get('Content-Type')
        return _Body(*parts), {'Content-Type': content_type} if content_type else None

    @classmethod
    def _mark_streamed(cls, files, streamed: list):
        """
        Replaces every file that can be read while it is sent with a marker and adds (marker, _FilePart)
        to `streamed`, in the order of the body. The marker has a random part: it cannot be met in the fields
        or in the files kept in memory. Values that requests would not take are left for it to refuse.

        A file object given twice is read from disk once: where it is met again it gives no bytes, as it does
        when requests reads it for the second time.

        :return: The files as a list of (field, value), or what was given if it is empty.
        """
        if not files:
            return files

        token = uuid.uuid4().hex
        seen = set()
        marked = []

        for item in to_key_val_list(files):
            if isinstance(item, (tuple, list)) and len(item) == 2:
                field, value = item

                # requests takes a file object or (filename, file object[, content type[, headers]])
                if not isinstance(value, (tuple, list)):
                    value = (guess_filename(value) or field, value)

                if 2 <= len(value) <= 4:
                    name, file = value[:2]
                    content = None

                    if id(file) in seen:
                        content = b''
                    else:
                        part = cls._get_file_part(file, str(name or field))

                        if part is not None:
                            seen.add(id(file))
                            content = f"<file {len(streamed)} of the request {token}>".encode('ascii')
                            streamed.append((content, part))

                    if content is not None:
                        item = (field, (name, content) + tuple(value[2:]))

            marked.append(item)

        return marked

    @classmethod
    def _get_file_part(cls, file, name: str) -> Optional[_FilePart]:
        """
        Returns the file as a part of the body that is read from disk while it is sent, or None for a value
        that is read into memory as before: one without a file descriptor or seek() (bytes, str, BytesIO),
        a file whose read gives text, and a file whose size and first byte do not agree or cannot be taken.

        The size is taken now and the first byte is read: a file that cannot be read is found before any
        request is made.
        """
        try:
            file.fileno()

            if not file.seekable():
                return None

            file.seek(0, io.SEEK_END)
            size = file.tell()
            file.seek(0)
            first = file.read(1)
            file.seek(0)
        except Exception:
            cls._rewind({name: file})
            return None

        if not isinstance(first, bytes) or bool(first) != bool(size):
            return None

        return _FilePart(file, size, name)

    @staticmethod
    def _rewind(files: Optional[dict]) -> None:
        """
        Moves every file object back to its start, so a retry does not upload empty files.
        """
        if not files:
            return

        values = files.values() if isinstance(files, dict) else [item[1] for item in files if len(item) > 1]

        for value in values:
            file = value[1] if isinstance(value, (tuple, list)) and len(value) > 1 else value
            seek = getattr(file, 'seek', None)

            if callable(seek):
                try:
                    seek(0)
                except (OSError, ValueError):
                    pass

    @staticmethod
    def _describe(mode: str, files: Optional[dict]) -> str:
        if not files or not isinstance(files, dict):
            return f"'{mode}'"

        names = []
        for field, value in files.items():
            if isinstance(value, (tuple, list)) and value and isinstance(value[0], str):
                names.append(value[0])
            elif isinstance(getattr(value, 'name', None), str):
                names.append(basename(value.name))
            else:
                names.append(str(field))

        return f"'{mode}' with files: {', '.join(names)}"

    def _get_proxies(self, proxy: Proxy = None, proxy_file: "True | str" = None) -> dict:
        """
        Returns the proxies of `proxy` or, without it, of the proxy file, if the proxy answers.

        When the requests go to this machine (tg_host, see _is_local) the default proxy file is left out:
        only `proxy` and a `proxy_file` that is a file give a proxy then. The constructor and every later
        post() ask here, so the proxy of the default file does not come back with a re-check.
        """
        if isinstance(proxy, Proxy):
            return proxy.configs
        return ProxyFile(proxy_file, self._use_default_proxy_file).get_configs()

    @staticmethod
    def _is_local(api_host) -> bool:
        """
        Tells whether an address of a Bot API server is one of this machine: its host is localhost,
        an address of 127.0.0.0/8 or ::1.

        :param api_host: The address: the one the requests of the object go to, or None.
        :return: True for such an address. False for any other value, also for one that is not a url.
        """
        try:
            host = (parse_url(str(api_host or '')).host or '').strip('[]').lower()
        except ValueError:  # LocationParseError
            return False

        if host == 'localhost':
            return True

        try:
            address = ip_address(host)
        except ValueError:
            return False

        return any(address in network for network in LOOPBACK_NETWORKS)
