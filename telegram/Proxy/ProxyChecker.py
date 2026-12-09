# -*- coding: utf-8 -*-
import time
from http.client import HTTPException

from requests import post
from requests.exceptions import RequestException
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from ..utils import Str
from ..utils.log import log
from ..config import Config

# The errors that fail a check: the same kinds as the transport catches around its requests (NETWORK_ERRORS of
# telegram_request.py, which the Proxy package cannot import). RequestException covers ConnectTimeout, ReadTimeout,
# ConnectionError, SSLError and ProxyError; the rest are errors that requests may let through, e.g. OSError for
# a CA bundle that does not exist and ValueError for a proxy url that urllib cannot parse.
CHECK_ERRORS = (RequestException, Urllib3HTTPError, HTTPException, OSError, ValueError, OverflowError)


class ProxyChecker:
    """
    Utility class to check the validity of HTTP proxies.

    A proxy that passed the check is not checked again in this process. A proxy that failed it is checked
    again when it is asked for after Config.PROXY_RECHECK_TIME seconds, and counts as unreachable until then.
    """
    _checked_proxies = {}  # The proxies that passed the check: {key: True}
    _failed_checks = {}  # The proxies that failed the check: {key: time.monotonic() at the end of the check}

    @staticmethod
    def check(proxies: dict) -> bool:
        """
        Checks if the specified proxy server is reachable: any HTTP answer of the API host through it will do.
        Redirects are not followed and the body of the answer is not read.

        A check that was made and failed prints one line with the kind of the error. An answer that is
        already known is returned without a request and without a line.

        :param proxies: Dictionary containing 'http' and 'https' URLs of the proxy server.
        :return: True if the proxy is reachable, False otherwise.
        """
        proxy_key = frozenset(proxies.items())

        if proxy_key in ProxyChecker._checked_proxies:
            return True

        failed_at = ProxyChecker._failed_checks.get(proxy_key)

        if failed_at is not None and time.monotonic() - failed_at < Config.PROXY_RECHECK_TIME:
            return False

        try:
            response = post(
                f"{Str.delete_last_slash(Config.API_HOST)}/",
                proxies=proxies,
                timeout=Config.PROXY_CHECK_TIMEOUT,
                allow_redirects=False,
                stream=True
            )
        except CHECK_ERRORS as e:
            ProxyChecker._failed_checks[proxy_key] = time.monotonic()
            # Only the kind of the error: its text can hold the proxy url with the password
            log(
                f"|WARNING| Unable to access the proxy server ({type(e).__name__}). "
                f"Requests go without the proxy until it answers."
            )
            return False

        ProxyChecker._close(response)
        ProxyChecker._failed_checks.pop(proxy_key, None)
        ProxyChecker._checked_proxies[proxy_key] = True
        return True

    @staticmethod
    def _close(response) -> None:
        """
        Closes the answer of the check, which is not read, and its connection. Never raises.
        """
        try:
            response.close()
        except Exception:
            pass
