# -*- coding: utf-8 -*-
"""
The output of the package: every line it prints goes through log(), the echo of a message through echo().
"""
import builtins
import sys
from typing import Callable, Optional

from rich.console import Console
from rich.text import Text

_handler: Optional[Callable[[str], object]] = None


class _LogConsole(Console):
    def on_broken_pipe(self) -> None:
        """
        Ignores a closed stdout. rich would replace stdout with devnull and raise SystemExit(1).
        """


def set_log_handler(handler: Optional[Callable[[str], object]]) -> None:
    """
    Sets where the lines of the package go, for the whole process.

    With a handler set, log() gives every line to it instead of printing it: for example
    logging.getLogger('telegram').warning to write the lines into a log, or `lambda line: None` to drop
    them. An exception of the handler is swallowed and its line is lost: it is not printed instead.
    The echo of a message (out_msg=True) is not a line of the package and is still printed. So is the message
    that a media group sends when it has no files to send: it is always sent with its echo.

    :param handler: A callable that takes the line as a str, or None for the default output.
    :raises TypeError: If the handler is neither a callable nor None.
    """
    global _handler

    if handler is not None and not callable(handler):
        raise TypeError(f"handler must be a callable or None, got {handler!r}")

    _handler = handler


def log(text: str, style: Optional[str] = 'red', stderr: bool = False) -> None:
    """
    Prints a line to stdout, or gives it to the handler of set_log_handler. The text is printed as is
    (no rich markup or emoji codes), characters that the stream cannot encode are backslash-escaped,
    and a failed print never raises.

    :param text: The line to print.
    :param style: rich style of the line, None for no style.
    :param stderr: If True, the line is printed to stderr instead of stdout.
    """
    text = str(text)
    handler = _handler

    if handler is not None:
        try:
            handler(text)
        except Exception:
            pass
        return

    try:
        stream = sys.stderr if stderr else sys.stdout
        encoding = getattr(stream, 'encoding', None) or 'utf-8'
        text = text.encode(encoding, 'backslashreplace').decode(encoding)

        if getattr(stream, 'rich_proxied_file', None) is not None:
            # A rich Live/Progress display owns the stream: its proxy prints the line above the display.
            # The proxy keeps of a line only what follows its last carriage return, so they are removed
            _print(text.replace('\r', ''), stderr)
        else:
            _LogConsole(soft_wrap=True, stderr=stderr).print(Text(text, style=style or ''))
    except Exception:
        try:
            _print(text.encode('ascii', 'backslashreplace').decode('ascii'), stderr)
        except Exception:
            pass


def echo(text: str) -> None:
    """
    Prints the text to stdout as it is, with its tabs, carriage returns and control characters.
    Like log(), it backslash-escapes the characters that stdout cannot encode and never raises.
    The handler of set_log_handler does not get it.

    :param text: The text to print.
    """
    text = str(text)

    try:
        encoding = getattr(sys.stdout, 'encoding', None) or 'utf-8'
        builtins.print(text.encode(encoding, 'backslashreplace').decode(encoding))
    except OSError:
        pass  # Nobody reads stdout, or it failed with the text in its buffer: a second print could repeat it
    except Exception:
        try:
            builtins.print(text.encode('ascii', 'backslashreplace').decode('ascii'))
        except Exception:
            pass


def _print(text: str, stderr: bool) -> None:
    """
    The builtin print, to stdout or to stderr. Like print, it does nothing when the stream is None.
    """
    if not stderr:
        builtins.print(text)
    elif sys.stderr is not None:
        builtins.print(text, file=sys.stderr)
