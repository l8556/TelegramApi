# -*- coding: utf-8 -*-


def delete_last_slash(path: str) -> str:
    """
    Removes the trailing slash or backslash from the given path, if present.

    :param path: The file or directory path.
    :return: The path without the trailing slash or backslash. An empty path stays empty.
    """
    return path.rstrip(path[-1]) if path[-1:] in ('/', '\\') else path


def strip(value) -> str:
    """
    Returns the value as text without the whitespace around it.

    :param value: A str, a number or None.
    :return: str(value) stripped. None gives an empty string.
    """
    return '' if value is None else str(value).strip()
