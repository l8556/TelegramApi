# -*- coding: utf-8 -*-
from typing import Optional

from ...config import Config


class Caption:
    """
    Prepares the caption of a document or of a media group: Telegram takes a caption of a limited length.
    """
    _captcha_length: Optional[int] = None  # Set to use this limit instead of Config.MAX_CAPTCHA_LENGTH

    @property
    def max_length(self) -> int:
        """
        The longest caption that is sent, in characters: Config.MAX_CAPTCHA_LENGTH, read when it is asked for.
        """
        return Config.MAX_CAPTCHA_LENGTH if self._captcha_length is None else self._captcha_length

    def prepare(self, caption) -> str:
        """
        Returns the caption as text (see to_text), cut to the limit.

        :param caption: The caption.
        :return: The first max_length characters of the caption.
        """
        return self.to_text(caption)[:self.max_length]

    def dropped(self, caption) -> int:
        """
        Tells how many characters of the caption prepare() leaves out.

        :param caption: The caption.
        :return: The number of characters over the limit, 0 for a caption that is sent whole.
        """
        text = self.to_text(caption)
        return len(text) - len(text[:self.max_length])

    @staticmethod
    def to_text(value) -> str:
        """
        Returns a text argument (a message or a caption) as str.

        :param value: The text. None gives an empty text, bytes are decoded as UTF-8 (a byte that is not UTF-8
            becomes a backslash escape), any other value that is not a str goes through str().
        :return: The text.
        """
        if value is None:
            return ''

        if isinstance(value, (bytes, bytearray)):
            return bytes(value).decode('utf-8', 'backslashreplace')

        return value if isinstance(value, str) else str(value)
