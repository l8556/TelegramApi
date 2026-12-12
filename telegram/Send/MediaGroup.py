# -*- coding: utf-8 -*-
import os
from contextlib import ExitStack
from json import dumps
from tempfile import gettempdir
from typing import Any, NamedTuple, Optional, Tuple

from .Document import Document
from .Message import Message
from .Send import Send, TempDir
from .tools import TelegramRequests, Caption
from ..config import Config


class _GroupFile(NamedTuple):
    """
    One file of a media group: a file on disk that passed the check, or a text that is sent from memory.
    """
    name: str  # The name it is uploaded with
    size: int  # In bytes: for the size limit of a chunk
    path: Optional[str] = None  # The prepared file on disk
    source: Any = None  # The path that the caller gave: it is shown in the line about a skipped file
    content: Optional[bytes] = None  # Set for a file that is sent from memory


class MediaGroup(Send):
    """
    Handles sending media groups via Telegram.

    :param requests: An instance of TelegramRequests for making API calls.
    :param tmp_dir: Temporary directory for the archives of the files that have to be compressed.
        Default is system temporary directory.
    """
    MEDIA_TYPES = ('photo', 'video', 'audio', 'document')  # What the Bot API takes in sendMediaGroup
    FULL_CAPTION_NAME = 'full_caption.txt'
    _MAX_CAPTCHA_LENGTH: Optional[int] = None  # Set to use this limit instead of Config.MAX_CAPTCHA_LENGTH
    _MAX_LENGTH: Optional[int] = None  # Set to use this limit instead of Config.MAX_MEDIA_GROUP_LENGTH
    _MAX_SIZE: Optional[int] = None  # Set to use this limit instead of Config.MAX_MEDIA_GROUP_SIZE

    def __init__(self, requests: TelegramRequests, tmp_dir: str = gettempdir()):
        self.requests = requests
        self.tmp_dir = tmp_dir
        self.message = Message(self.requests, tmp_dir)
        self.document = Document(self.requests, tmp_dir)
        self.caption = Caption()

    def send(
        self,
        document_paths: list,
        caption: str = None,
        media_type: str = 'document',
        parse_mode: str = None,
        max_request_attempts: Optional[int] = None
    ) -> bool:
        """
        Sends a media group.

        Every path is checked before the first request. With the media type 'document' a directory is
        compressed, and so is a file larger than Config.MAX_DOCUMENT_SIZE: the archives are written into
        a private directory inside tmp_dir (inside the system temp dir if tmp_dir cannot be used), which is
        removed after the send. With the media type 'photo', 'video' or 'audio' no archive is made, because
        an archive is none of them: such a path is skipped. A path that cannot be sent (no such file, an empty
        file, a file that cannot be opened or compressed) is skipped: one line names it, the other files are
        sent and nothing is raised.

        A file is uploaded under its own name. A character of the name that UTF-8 cannot encode (on Linux:
        a byte of the name that is not UTF-8) is written as a backslash escape.

        Files are sent in chunks: a chunk has at most Config.MAX_MEDIA_GROUP_LENGTH files, and its files take
        at most Config.MAX_MEDIA_GROUP_SIZE bytes together (a bigger file is sent alone). Every chunk is sent
        with one TelegramRequests.post() call, which does all the retries within its own time limit
        (max_send_time). A chunk that fails is skipped and the next one is sent. Opened files are closed after
        every chunk.

        The caption is put on the last file of every chunk. A caption longer than Config.MAX_CAPTCHA_LENGTH
        is cut to it and sent as plain text (the cut can split an entity of the markup), and the whole caption
        is sent as the document full_caption.txt, from memory: no file is written. With the media type
        'document' it is the last file of the group, with any other media type it is sent after the group with
        a sendDocument request of its own. A caption that Telegram cannot parse in its parse mode is sent once
        more as plain text, with its chunk, and the chunks after it are sent as plain text at once.

        :param document_paths: Paths to the files to be sent: a list or any other iterable of str, bytes or
            os.PathLike. One path is one file. Without paths, and when no file can be sent, a message that
            there are no files is sent instead, with the caption, and printed to standard output.
        :param caption: The caption for the media group. Default is None: no caption. Bytes are decoded as
            UTF-8, any other value that is not a str is converted to one.
        :param media_type: The type of media: 'photo', 'video', 'audio' or 'document'. Default is 'document'.
            Any other value is refused before a file is opened: one line says so and nothing is sent.
            Without paths the media type is not looked at.
        :param parse_mode: The parse mode for the caption (e.g., 'Markdown', 'HTML').
            Default is None: Config.DEFAULT_PARSE_MOD. An empty string or False means plain text.
            A value that cannot be written into the JSON of the request with the caption (bytes, a set)
            is refused when it would be written: there is a caption that was not cut, and a file to send
            with it. One line says so and nothing is sent; the paths have been looked at by then, and
            the ones that cannot be sent have their lines. Without a caption, with one that was cut and
            when the message that there are no files is sent, the value is not refused.
        :param max_request_attempts: Maximum number of attempts to send each chunk.
            Default is None: the max_request_attempts of the TelegramRequests instance.
        :return: True if every chunk was sent, no file was skipped and the full caption, when there was one
            to send, was delivered. Without paths: True if the message was delivered. False otherwise:
            last_error of the TelegramRequests keeps the reasons, joined with '; '.
        :raises ValueError: If max_request_attempts is given and is not a whole number: post() checks it like
            the one of the constructor of TelegramRequests, when the first chunk is sent.
        """
        # A value that is not true means no paths, as before: an empty str is not a path
        paths = self._paths(document_paths or None)
        caption = self._text(caption)
        errors = []

        if not paths:
            return self._send_no_files(caption, parse_mode, errors)

        if media_type not in self.MEDIA_TYPES:
            reason = (
                f"Media group was not sent: the media type must be 'photo', 'video', 'audio' or 'document', "
                f"not {self._shorten(repr(media_type))}"
            )
            TelegramRequests._log(f"|WARNING| {reason}")
            return self._finish([reason])

        cut = len(caption) > self._get_caption_limit()
        # A caption that had to be cut is plain text: the cut can split an entity of its markup
        mode = None if cut else self._get_parse_mode(parse_mode)

        with self._temp_dir() as temp_dir:
            files = self._get_files(paths, temp_dir, errors, media_type)

            if not files:
                return self._send_no_files(caption, parse_mode, errors)

            if caption and not self._is_json(mode):
                # The parse mode goes into the JSON of the media items with the caption. It is looked at
                # only here, where there are files for it: the message above takes any parse mode
                reason = f"Media group was not sent: the parse mode must be a str, not {self._shorten(repr(mode))}"
                TelegramRequests._log(f"|WARNING| {reason}")
                return self._finish(errors + [reason])

            short_caption = self._cut(caption)
            in_group = cut and media_type == 'document'

            if in_group:
                content = self._encode(caption)
                files.append(_GroupFile(self.FULL_CAPTION_NAME, len(content), content=content))

            chunks = self._get_group_chunks(files)
            posted = False

            for number, chunk in enumerate(chunks, start=1):
                with ExitStack() as opened_files:
                    chunk_files, data, plain_data = self._get_data(
                        chunk, media_type, short_caption, mode, opened_files, errors
                    )

                    if not chunk_files:  # Not one file of the chunk could be opened: each has its line
                        continue

                    posted = True

                    if not self._post(
                            'sendMediaGroup',
                            data=data,
                            files=chunk_files,
                            plain_data=plain_data,
                            max_request_attempts=max_request_attempts
                    ):
                        errors.append(f"Media group chunk {number}/{len(chunks)} was not sent: {self._get_reason()}")
                        TelegramRequests._log(f"|WARNING| Media group chunk {number}/{len(chunks)} was not sent")

                    if self.sent_as_plain_text:
                        # Telegram cannot parse this caption: the next chunks do not ask it to
                        mode = None

            if not posted:
                return self._send_no_files(caption, parse_mode, errors)

            if cut and not in_group and not self.document.send_text(
                    caption, self.FULL_CAPTION_NAME, parse_mode='', max_request_attempts=max_request_attempts
            ):
                errors.append(f"The full caption of the media group was not sent: {self._get_reason()}")
                TelegramRequests._log("|WARNING| The full caption of the media group was not sent")

            return self._finish(errors)

    def _send_no_files(self, caption: str, parse_mode, errors: list) -> bool:
        """
        Sends the message that there are no files, with the caption, and ends the send.

        :param caption: The caption of the media group.
        :param parse_mode: The parse mode of the caption, as the caller gave it.
        :param errors: The reasons why files were skipped. The reason of a message that fails is added.
        :return: True if the message was delivered and no file was skipped.
        """
        if not self.message.send(f"No files to send. {caption}", out_msg=True, parse_mode=parse_mode):
            errors.append(self._get_reason())

        return self._finish(errors)

    def _get_files(self, paths: list, temp_dir: TempDir, errors: list, media_type: str = 'document') -> list:
        """
        Prepares and checks every path before the first request. A path that cannot be sent is skipped
        with one line (see Document.prepare_file and Document.check_file).

        :param paths: The paths that the caller gave.
        :param temp_dir: The private temp directory of the send: the archives are written into it.
        :param errors: The list that gets the reason of every skipped path.
        :param media_type: The type of media. Only a group of the type 'document' can have an archive:
            for any other type a path that would be compressed is skipped (see _get_archive_error).
        :return: The files to send, in the order of the paths.
        """
        files = []

        for source in paths:
            reason = None if media_type == 'document' else self._get_archive_error(source, media_type)

            if reason is not None:
                self._skip_file(source, reason, errors)
                continue

            path = self.document.prepare_file(source, temp_dir, errors)

            if path is not None and self.document.check_file(path, errors, source):
                files.append(_GroupFile(self._get_name(path), self._get_size(path), path, source))

        return files

    def _get_archive_error(self, source, media_type: str) -> Optional[str]:
        """
        Returns the reason why a path cannot be sent in a group of photos, videos or audios: it is a directory
        or a file larger than Config.MAX_DOCUMENT_SIZE, which Document.prepare compresses, and an archive
        is none of them: Telegram refuses the group that has one. None for any other path.

        :param source: The path that the caller gave.
        :param media_type: The type of media of the group.
        """
        try:
            path = os.fsdecode(source)
        except (TypeError, ValueError):  # Not a path: prepare_file skips it with its own line
            return None

        if not self.document._needs_archive(path):
            return None

        kind = 'it is a directory' if os.path.isdir(path) else 'the file is larger than Config.MAX_DOCUMENT_SIZE'
        return f"{kind}: its archive cannot be sent in a media group of the type '{media_type}'"

    def _get_data(
            self,
            chunk: list,
            media_type: str,
            caption: str,
            parse_mode: Optional[str],
            opened_files: ExitStack,
            errors: Optional[list] = None
    ) -> Tuple[dict, dict, dict]:
        """
        Prepares the files and the data for sending one chunk of a media group. The files are keyed by their
        position in the chunk, so two files with the same name are two files of the request:
        {'file0': (name, file), ...} with 'attach://file0' in the media item. A file that cannot be opened
        is skipped with one line.

        :param chunk: The files of the chunk (see _get_files).
        :param media_type: The type of media (e.g., 'document', 'photo').
        :param caption: The caption of the last file of the chunk, cut to the limit already.
        :param parse_mode: The parse mode for the caption. Without one, and without a caption, the media items
            have no parse_mode: the caption is plain text.
        :param opened_files: ExitStack that closes the opened files.
        :param errors: The list that gets the reason of every skipped file.
        :return: A tuple containing the files, the data to be sent and the same data without the parse mode
            (equal to the data when it has none). Without files there is no data.
        """
        files, media = {}, []

        for file in chunk:
            content = file.content

            if content is None:
                content = self.document.open_file(file.path, errors, file.source)

                if content is None:
                    continue

                opened_files.enter_context(content)

            field = f"file{len(media)}"
            files[field] = (file.name, content)
            media.append({'type': media_type, 'media': f"attach://{field}"})

        if not media:
            return files, {}, {}

        if caption:
            media[-1]['caption'] = caption

        plain_data = self._generate_data(media)

        if caption and parse_mode:
            media[-1]['parse_mode'] = parse_mode

        return files, self._generate_data(media), plain_data

    def _generate_data(self, media: list) -> dict:
        """
        Generates the data dictionary for the API call.

        :param media: The media items of the chunk.
        :return: The data dictionary for the API call.
        """
        return {'chat_id': self.requests.auth.chat_id, 'media': dumps(media)}

    def _get_group_chunks(self, files: list) -> list:
        """
        Splits the files into chunks by count and by size: a chunk is closed when it has
        Config.MAX_MEDIA_GROUP_LENGTH files, and before the sum of the sizes of its files passes
        Config.MAX_MEDIA_GROUP_SIZE. A file that is bigger than that is a chunk of its own: it is not refused
        here, a local Bot API server takes more.

        :param files: The files to be sent (see _get_files).
        :return: A list of chunks, each a list of files.
        """
        max_length = Config.MAX_MEDIA_GROUP_LENGTH if self._MAX_LENGTH is None else self._MAX_LENGTH
        max_size = Config.MAX_MEDIA_GROUP_SIZE if self._MAX_SIZE is None else self._MAX_SIZE
        chunks, chunk, size = [], [], 0

        for file in files:
            if chunk and (len(chunk) >= max_length or size + file.size > max_size):
                chunks.append(chunk)
                chunk, size = [], 0

            chunk.append(file)
            size += file.size

        if chunk:
            chunks.append(chunk)

        return chunks

    def _get_caption_limit(self) -> int:
        """
        Returns the longest caption that is sent, in characters.
        """
        return self.caption.max_length if self._MAX_CAPTCHA_LENGTH is None else self._MAX_CAPTCHA_LENGTH

    def _cut(self, caption: str) -> str:
        """
        Returns the caption cut to the limit.
        """
        return caption[:self._get_caption_limit()]

    def _get_reason(self) -> str:
        """
        Returns the reason why the last request failed: the last_error that post() left.
        """
        return getattr(self.requests, 'last_error', None) or 'the request failed'

    @staticmethod
    def _is_json(value) -> bool:
        """
        Tells whether json.dumps can write the value. It cannot write bytes, a set or an object
        of a class of the caller.
        """
        try:
            dumps(value)
        except (TypeError, ValueError):
            return False

        return True

    @staticmethod
    def _encode(text: str) -> bytes:
        """
        Returns a text as the content of a document: UTF-8, and a character that UTF-8 cannot represent
        (a lone surrogate) as a backslash escape, like Document.send_text.
        """
        return text.encode('utf-8', 'backslashreplace')

    @staticmethod
    def _get_name(path: str) -> str:
        """
        Returns the name a file is uploaded with: the name of the file itself, with a backslash escape
        for what UTF-8 cannot encode (see Send._escape_name).
        """
        # abspath drops what is not a part of the name: a '/.' at the end of the path
        return Send._escape_name(os.path.basename(os.path.abspath(path)) or 'file')

    @staticmethod
    def _get_size(path: str) -> int:
        """
        Returns the size of a file in bytes, 0 if it cannot be read.
        """
        try:
            return os.path.getsize(path)
        except (OSError, ValueError):
            return 0
