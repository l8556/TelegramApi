# -*- coding: utf-8 -*-
from ipaddress import IPv6Address
from urllib.parse import quote

from .ProxyChecker import ProxyChecker
from ..utils import Str


class Proxy:
    """
    Represents an HTTP proxy, with or without login credentials.

    The login and the password are given as they are: the url gets them percent-encoded.
    A parameter that is None or has only whitespace is empty. With an empty login the url has
    no credentials (a password without a login cannot be sent), a login may have an empty password.

    :param login: Username for proxy authentication, empty or None for a proxy without authentication.
    :param password: Password for proxy authentication.
    :param ip: IP address or host name of the proxy server. An IPv6 address may be given without brackets.
    :param port: Port number of the proxy server.
    """

    def __init__(self, login: "str | None", password: "str | None", ip: str, port: "str | int"):
        self.login = login
        self.password = password
        self.ip = ip
        self.port = port

    @property
    def urls(self) -> dict:
        """
        The proxy urls in the form that requests takes. Nothing is checked and no request is made.

        :return: {'http': url, 'https': url}
        """
        login = self._quote(self.login)
        credentials = f"{login}:{self._quote(self.password)}@" if login else ''
        proxy_url = f"http://{credentials}{self._get_host()}:{Str.strip(self.port)}"
        return {'http': proxy_url, 'https': proxy_url}

    @property
    def configs(self) -> dict:
        """
        The proxy urls, if the proxy answers: ProxyChecker.check makes a request through it,
        unless it knows the answer already.

        :return: The same as urls, or an empty dict when the check fails.
        """
        proxies = self.urls
        return proxies if ProxyChecker.check(proxies) else {}

    def _get_host(self) -> str:
        """
        Returns the address for the url: an IPv6 address is put in brackets, anything else stays as it is.
        """
        host = Str.strip(self.ip)

        try:
            IPv6Address(host)
        except ValueError:
            return host

        return f"[{host}]"

    @staticmethod
    def _quote(value) -> str:
        """
        Percent-encodes a login or a password, so that no character of it can end or split the url.

        :param value: The login or the password as it is.
        :return: The encoded value, an empty string for an empty one.
        """
        # surrogatepass: a lone surrogate (JSON can hold one) must not raise here
        return quote(str(value), safe='', errors='surrogatepass') if Str.strip(value) else ''
