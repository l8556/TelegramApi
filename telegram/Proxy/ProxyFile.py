# -*- coding: utf-8 -*-
import os
from json import JSONDecodeError
from os.path import join, expanduser, isfile
from typing import Optional

from .Proxy import Proxy
from ..utils import File, Str
from ..utils.log import log


class ProxyFile:
    """
    Reads the proxy from a JSON file: {"login": "user", "password": "secret", "ip": "10.0.0.1", "port": "3128"}.

    A value that is missing, null or has only whitespace is empty. What the file means:
    all four values empty: no proxy is configured;
    `ip` and `port` set: a proxy, with the login and the password if a login is set (its password may be empty);
    anything else (no `ip` or no `port`, a password without a login): the file is not used.

    A file that is not used, or cannot be read, is reported with one warning line, once per process.
    Nothing is cached: the file is looked for when the object is created and read every time its proxy
    is asked for.

    :param path: Optional. Path to the JSON file: str, bytes or os.PathLike. Without it, or when it is not a file,
        the default file ~/.telegram/proxy.json is used.
    :param use_default: False to leave the default file out: without a path, or when it is not a file,
        there is no proxy. Default is True.
    """

    _default_proxy_file = join(expanduser('~'), '.telegram', 'proxy.json')
    _KEYS = ('login', 'password', 'ip', 'port')
    _reported = set()  # The keys of the warnings that were printed: each one is printed once per process

    def __init__(self, path: "str | bytes | os.PathLike | None" = None, use_default: bool = True):
        self._proxy_file = self._get_proxy_file(path, use_default)

    def _get_proxy_file(
            self, path: "str | bytes | os.PathLike | None" = None, use_default: bool = True
    ) -> Optional[str]:
        """
        Retrieves the path to the proxy configuration JSON file.

        If a specific path is provided and is a file, it is taken. Otherwise the default file is taken,
        after a warning that names the path which was asked for. A value that cannot be a path (on Windows,
        bytes that are not UTF-8; an os.PathLike that gives neither a str nor bytes) is not a file:
        the warning names it by its repr().

        :param path: Optional. Path to the JSON file containing proxy configurations.
        :param use_default: False if the default file must not be taken: it is not looked for.
        :return: Path to the proxy configuration file, or None if not found.
        """
        try:
            path = os.fsdecode(path) if isinstance(path, (str, bytes, os.PathLike)) else ''
            is_file = bool(path) and isfile(path)
        except (TypeError, ValueError):  # ValueError: UnicodeDecodeError
            path, is_file = repr(path), False

        if is_file:
            return path

        default_file = self._default_proxy_file if use_default and isfile(self._default_proxy_file) else None

        if path:
            self._warn(
                ('not found', path, bool(use_default)),
                f"|WARNING| Proxy configuration file not found: {path}. "
                + (f"The default file is used: {default_file}" if default_file else "No proxy is used.")
            )

        return default_file

    def get_proxy(self) -> Optional[Proxy]:
        """
        Reads the file and returns its proxy. No request is made.

        :return: The Proxy of the file. None if there is no file, if no proxy is configured in it,
            or if it cannot be used: then a warning line says why.
        """
        if not self._proxy_file:
            return None

        try:
            config = File.read_json(self._proxy_file)
        except (OSError, ValueError, RecursionError) as e:  # ValueError: JSONDecodeError, UnicodeDecodeError
            return self._skip(self._describe(e))

        if not isinstance(config, dict):
            return self._skip("its content is not a JSON object")

        missing = self._get_missing(config)

        if missing is None:
            return None  # No proxy is configured

        if missing:
            return self._skip(f"empty parameters: {', '.join(missing)}")

        return Proxy(**{key: config.get(key) for key in self._KEYS})

    def get_configs(self) -> dict:
        """
        Retrieves proxy configurations from the JSON file, if its proxy answers (see Proxy.configs).

        :return: Dictionary containing proxy configurations ('http' and 'https' URLs), empty without a usable proxy.
        """
        proxy = self.get_proxy()
        return proxy.configs if proxy else {}

    @classmethod
    def _get_missing(cls, config: dict) -> Optional[list]:
        """
        Tells which of the empty parameters keep the proxy of the file from being used.

        :param config: Dictionary containing proxy configuration parameters.
        :return: The names of these parameters: the empty ones of `ip` and `port`, and `login` when there is
            a password without it. An empty list for a usable proxy. None if all the parameters are empty.
        """
        empty = [key for key in cls._KEYS if not Str.strip(config.get(key))]

        if len(empty) == len(cls._KEYS):
            return None

        needed = ('ip', 'port') if 'password' in empty else ('login', 'ip', 'port')
        return [key for key in empty if key in needed]

    @staticmethod
    def _describe(error: Exception) -> str:
        """
        Returns the kind of the error that the reading of the file raised, without the text of the file.
        """
        if isinstance(error, JSONDecodeError):
            return f"{type(error).__name__} at line {error.lineno} column {error.colno}"

        return type(error).__name__

    def _skip(self, reason: str) -> None:
        """
        Reports once that the file is not used.

        :param reason: Why the file is not used.
        """
        self._warn(
            ('not used', self._proxy_file, reason),
            f"|WARNING| Proxy configuration file {self._proxy_file} is not used: {reason}"
        )

    @staticmethod
    def _warn(key: tuple, line: str) -> None:
        """
        Prints a warning line once per process.

        :param key: What the warning is about: a warning with the same key is not printed again.
        :param line: The line to print.
        """
        if key not in ProxyFile._reported:
            ProxyFile._reported.add(key)
            log(line)
