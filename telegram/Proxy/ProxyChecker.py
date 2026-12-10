# -*- coding: utf-8 -*-
import time
from http.client import HTTPException

from requests import post
from requests.exceptions import InvalidProxyURL, RequestException
from requests.utils import select_proxy
from urllib3.exceptions import HTTPError as Urllib3HTTPError
from urllib3.util import parse_url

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
        Redirects are not followed, and the check reads no body.

        One body is read all the same: requests itself reads the body of a redirect (a 301, 302, 303, 307
        or 308 answer with a Location header) before it returns the answer, whatever its size. Every read
        of it is limited by the read timeout of Config.PROXY_CHECK_TIMEOUT, the whole body by nothing:
        the check lasts as long as such a body keeps coming, and it fails if the body does not come.

        A check that was made and failed prints one line with the kind of the error. An answer that is
        already known is returned without a request and without a line.

        A proxy url with a login and no host fails the check without a request, like any url that
        requests refuses.

        :param proxies: Dictionary containing 'http' and 'https' URLs of the proxy server.
        :return: True if the proxy is reachable, False otherwise.
        """
        proxy_key = frozenset(proxies.items())

        if proxy_key in ProxyChecker._checked_proxies:
            return True

        failed_at = ProxyChecker._failed_checks.get(proxy_key)

        if failed_at is not None and time.monotonic() - failed_at < Config.PROXY_RECHECK_TIME:
            return False

        url = f"{Str.delete_last_slash(Config.API_HOST)}/"

        try:
            ProxyChecker._refuse_proxy_without_host(url, proxies)
            response = post(
                url,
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
    def _refuse_proxy_without_host(url: str, proxies: dict) -> None:
        """
        Refuses the proxy url that requests would take from `proxies` for the url, if it has a login and
        no host, like 'http://login:password@'.

        requests refuses a proxy url without a host with an InvalidProxyURL, which fails the check. With
        a login before the missing host it raises a TypeError instead: that is no error of a check and
        would leave Telegram(). So such a url is refused here, in the way requests refuses the other ones.

        :param url: The url of the request of the check.
        :param proxies: The proxies of the check.
        :raises InvalidProxyURL: If the proxy url has a login and no host.
        """
        try:
            proxy = parse_url(str(select_proxy(url, proxies) or ''))
        except ValueError:  # LocationParseError: requests refuses a url that cannot be parsed itself
            return

        if proxy.auth and not proxy.host:
            raise InvalidProxyURL('The proxy url has a login and no host.')

    @staticmethod
    def _close(response) -> None:
        """
        Closes the answer of the check and its connection. The check has not read its body: only requests
        has, if the answer is a redirect (see check). Never raises.
        """
        try:
            response.close()
        except Exception:
            pass
