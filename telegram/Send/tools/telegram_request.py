# -*- coding: utf-8 -*-
import builtins
import io
import math
import re
import sys
import time
from functools import wraps
from http.client import HTTPException
from os.path import basename
from typing import Optional, Tuple, Union
from urllib.parse import quote, urlsplit

import requests
from requests.exceptions import RequestException
from requests.models import RequestEncodingMixin
from rich.console import Console
from rich.text import Text
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from ...utils import Str
from ...Proxy import Proxy, ProxyFile
from ...Auth import Auth
from ...config import Config

# Errors raised while talking to Telegram. RequestException covers ConnectTimeout, ReadTimeout, ConnectionError,
# ChunkedEncodingError, SSLError and ProxyError; the rest are low-level errors that requests may let through.
# ValueError is caught too but never retried: it fails the same way every time (InvalidURL, MissingSchema, an invalid
# timeout, a proxy url or a redirect Location that urllib cannot parse).
NETWORK_ERRORS = (RequestException, Urllib3HTTPError, HTTPException, OSError, ValueError)
MAX_ERROR_LENGTH = 500


class _LogConsole(Console):
    def on_broken_pipe(self) -> None:
        """
        Ignores a closed stdout. rich would replace stdout with devnull and raise SystemExit(1).
        """


def with_token_only(func):
    @wraps(func)
    def _check(self, *args, **kwargs):
        if self.auth.token:
            return func(self, *args, **kwargs)
        self._log('pls check token')
        return False

    return _check

def with_chat_id_only(func):
    @wraps(func)
    def _check(self, *args, **kwargs):
        if self.auth.chat_id:
            return func(self, *args, **kwargs)
        self._log('pls check chat id')
        return False

    return _check

class TelegramRequests:
    """
    Sends requests to the Telegram Bot API with timeouts and retries.

    :param token: Telegram bot token.
    :param chat_id: ID of the chat where messages are sent.
    :param proxy: Proxy instance for HTTP connections.
    :param proxy_file: Path to a file containing proxy settings.
    :param max_request_attempts: Maximum number of attempts of one post() call. Default is 10.
    :param interval: Pause between attempts in seconds. Default is 5.
    :param timeout: Timeout of one request: (connect, read) in seconds or one number for both.
        Files are uploaded in 16 KB blocks and the connect timeout limits each block,
        so it is also the longest time an upload may go without progress. Default is Config.REQUEST_TIMEOUT.
    :param max_send_time: Time limit of one post() call with all its retries, in seconds. It is checked between
        attempts, and the timeouts of an attempt are cut to the time left. Default is Config.MAX_SEND_TIME.
    """
    _API_HOST = Config.API_HOST
    _BOT_PATH = re.compile(r'/bot[^/\s]+')

    def __init__(
            self,
            token: str = None,
            chat_id: str = None,
            proxy: Proxy = None,
            proxy_file: str = None,
            max_request_attempts: int = 10,
            interval: int = 5,
            timeout: Union[tuple, float, None] = None,
            max_send_time: Optional[float] = None
        ):
        self.auth = Auth(token=token, chat_id=chat_id)
        self.interval = interval
        self.max_request_attempts = max_request_attempts
        self.timeout = Config.REQUEST_TIMEOUT if timeout is None else timeout
        self.max_send_time = Config.MAX_SEND_TIME if max_send_time is None else max_send_time
        self.tg_host = Str.delete_last_slash(self._API_HOST)
        self.proxies: dict = self._get_proxies(proxy, proxy_file)

    @with_chat_id_only
    @with_token_only
    def post(self, mode: str, data: dict, files: dict = None, max_request_attempts: Optional[int] = None) -> bool:
        """
        Sends a request to the Telegram Bot API. Never raises on network errors or error responses.

        Network errors, 429 and 5xx responses are retried until the attempts run out or max_send_time passes.
        Other 4xx responses are not retried. Files are read from the start, once, and the same body is sent
        by every attempt.

        :param mode: Bot API method, e.g. 'sendMessage'.
        :param data: Form fields of the request.
        :param files: Files of the request: {field: file object} or {field: (filename, file object, ...)}.
        :param max_request_attempts: Maximum number of attempts for this call, at least one attempt is made.
            Default is the instance value.
        :return: True if Telegram accepted the request, False otherwise.
        """
        attempts = self.max_request_attempts if max_request_attempts is None else max_request_attempts
        max_attempts = max(1, attempts or 1)
        start = time.monotonic()
        deadline = start + self.max_send_time
        attempt, last_error = 0, 'no attempts were made'

        try:
            body, headers = self._encode_body(data, files)
        except (OSError, ValueError, TypeError) as e:
            self._log(f"|WARNING| Unable to prepare {self._describe(mode, files)}: {self._error_text(e)}")
            return False

        while attempt < max_attempts:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            attempt += 1
            if self.proxies:
                self._log("|INFO| The message to Telegram will be sent via proxy")

            if isinstance(body, io.BytesIO):
                body.seek(0)

            try:
                response = requests.post(
                    self._get_url(mode),
                    data=body,
                    headers=headers,
                    proxies=self.proxies,
                    timeout=self._get_timeout(remaining),
                    allow_redirects=False
                )
            except NETWORK_ERRORS as e:
                last_error = self._error_text(e)

                if isinstance(e, ValueError):
                    self._log(f"|WARNING| Unable to send {self._describe(mode, files)}: {last_error}")
                    return False

                pause = self.interval
            else:
                if response.status_code == 200:
                    return True

                body_json = self._parse_body(response)
                last_error = self._shorten(
                    self._hide_secrets(f"HTTP {response.status_code}: {body_json.get('description', body_json)}")
                )

                if response.status_code == 429:
                    pause = self._get_retry_after(body_json) + 2
                elif response.status_code < 500:
                    self._log(f"|WARNING| Telegram rejected {self._describe(mode, files)}: {last_error}")
                    return False
                else:
                    pause = self.interval

            self._log(f"|WARNING| Attempt {attempt}/{max_attempts} to send {self._describe(mode, files)} failed: {last_error}")

            if attempt >= max_attempts or time.monotonic() + pause >= deadline:
                break

            time.sleep(pause)

        self._log(
            f"|WARNING| Telegram send failed after {attempt} attempts / {time.monotonic() - start:.0f} s: {last_error}"
        )
        return False

    def _get_url(self, mode: str) -> str:
        return f"{self.tg_host}/bot{self.auth.token}/{mode}"

    def _get_timeout(self, remaining: float) -> Union[tuple, float, None]:
        """
        Returns the request timeout, with every part cut down to the time left before the deadline (at least 1 s).
        """
        limit = max(remaining, 1)

        if isinstance(self.timeout, (tuple, list)):
            return tuple(None if part is None else min(part, limit) for part in self.timeout)

        return None if self.timeout is None else min(self.timeout, limit)

    def _error_text(self, error: BaseException) -> str:
        return self._shorten(self._hide_secrets(f"{type(error).__name__}: {error}"))

    def _hide_secrets(self, text: str) -> str:
        """
        Masks the bot token and proxy passwords: the texts of requests errors contain the request url.
        """
        secrets = []

        if self.auth.token:
            secrets.extend([str(self.auth.token), quote(str(self.auth.token), safe='')])

        for proxy_url in (self.proxies or {}).values():
            try:
                password = urlsplit(proxy_url).password
            except ValueError:
                password = None
            if password:
                secrets.extend([password, quote(password, safe='')])

        for secret in sorted(set(secrets), key=len, reverse=True):
            text = text.replace(secret, '***')

        return self._BOT_PATH.sub('/bot***', text)

    @staticmethod
    def _shorten(text: str) -> str:
        return text if len(text) <= MAX_ERROR_LENGTH else f"{text[:MAX_ERROR_LENGTH]}..."

    @staticmethod
    def _log(text: str, style: Optional[str] = 'red') -> None:
        """
        Prints a line to stdout. The text is printed as is (no rich markup or emoji codes), characters that stdout
        cannot encode are backslash-escaped, and a failed print never breaks the send.

        :param text: The line to print.
        :param style: rich style of the line, None for no style.
        """
        text = str(text)

        try:
            encoding = getattr(sys.stdout, 'encoding', None) or 'utf-8'
            text = text.encode(encoding, 'backslashreplace').decode(encoding)

            if getattr(sys.stdout, 'rich_proxied_file', None) is not None:
                # A rich Live/Progress display owns stdout: its proxy prints the line above the display
                builtins.print(text)
            else:
                _LogConsole(soft_wrap=True).print(Text(text, style=style or ''))
        except Exception:
            try:
                builtins.print(text.encode('ascii', 'backslashreplace').decode('ascii'))
            except Exception:
                pass

    @staticmethod
    def _parse_body(response: requests.Response) -> dict:
        """
        Parses the response body. Non-JSON bodies, e.g. an HTML 502 page of a proxy, become {'description': text}.
        So do bodies nested too deep: json may still parse a nesting that str() cannot print.
        """
        try:
            body = response.json()
            text = str(body)
        except (ValueError, RecursionError):
            return {'description': response.text}

        return body if isinstance(body, dict) else {'description': text}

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
    def _encode_body(cls, data: Optional[dict], files: Optional[dict]) -> Tuple[object, Optional[dict]]:
        """
        Builds the request body. With files, it is a multipart body in a BytesIO: requests and urllib3 then send it
        in 16 KB blocks, and the connect timeout limits each block instead of the whole upload.

        Text that cannot be encoded (e.g. lone surrogates) raises here, before any request is made.

        :return: The body for requests' data argument and the headers to send with it.
        """
        if not files:
            RequestEncodingMixin._encode_params(data)
            return data, None

        cls._rewind(files)
        content, content_type = RequestEncodingMixin._encode_files(files, data)
        return io.BytesIO(content), {'Content-Type': content_type}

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

    @staticmethod
    def _get_proxies(proxy: Proxy = None, proxy_file: "True | str" = None) -> dict:
        if isinstance(proxy, Proxy):
            return proxy.configs
        return ProxyFile(proxy_file).get_configs()
