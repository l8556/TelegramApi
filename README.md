# Telegram

This Python library provides utility classes and methods
for interacting with the Telegram Bot API.
It simplifies sending messages, documents, and media groups,
as well as handling proxy configurations and authentication.

## Installation

Python 3.10 or newer is required.

```bash
pip install git+https://github.com/l8556/TelegramApi.git
```

In a project that is managed by [uv](https://docs.astral.sh/uv/):

```bash
uv add git+https://github.com/l8556/TelegramApi.git
```

pip does not reinstall a package whose version number has not changed.
To put the current code over an installed copy with the same version,
add `--force-reinstall`.

The library is imported as `telegram`.
`python-telegram-bot` uses the same import name,
so the two cannot be installed into one environment.

## Usage

```python
from telegram import Telegram

# Initialize Telegram
telegram = Telegram(token='YOUR_BOT_TOKEN', chat_id='YOUR_CHAT_ID')

# Sending a text message
telegram.send_message("Hello, World!")

# Sending a document
telegram.send_document('path/to/document.pdf', caption="Here is the document.")

# Sending a media group
document_paths = ['path/to/photo1.jpg', 'path/to/photo2.jpg']
telegram.send_media_group(
    document_paths, caption="Check out these photos!", media_type='photo'
)
```

All parameters of `Telegram` are optional:

```python
Telegram(
    token=None,              # see "Token and chat id"
    chat_id=None,
    tmp_dir=gettempdir(),    # the system temp directory, see "Files"
    proxy=None,              # see "Proxy Configuration"
    proxy_file=None,         # ~/.telegram/proxy.json
    max_request_attempts=10,
    interval=5,
    timeout=None,            # (30, 180)
    max_send_time=None,      # 600
    unconfirmed_retries=1,
    api_host=None            # 'https://api.telegram.org'
)
```

The last six are described in "Timeouts and retries".

### Token and chat id

Each of the two values is taken from the first place that has it:

1. the argument of `Telegram`: `token`, `chat_id`;
2. the file `~/.telegram/token`, `~/.telegram/chat`;
3. the environment variable `TELEGRAM_TOKEN`, `CHANNEL_ID`.

A file may be in UTF-8 or, with a byte order mark, in UTF-16
(Windows PowerShell 5.1 writes such files).
The whitespace around the value is dropped.
An empty file and a file that cannot be read count as missing.

`Telegram()` does not raise when a value is missing:
for each missing value it prints one line that names the three places.
Every send then prints a line and returns `False` without a request.
`is_configured` tells whether both values are set:

```python
telegram = Telegram()

if not telegram.is_configured:
    raise SystemExit('The Telegram token or the chat id is not set')
```

### Results and output

`send_message`, `send_document` and `send_media_group` return `True`
if everything was delivered and `False` otherwise.
They do not raise on network errors or when Telegram refuses a request.
After a `False`, `last_error` has the reason as one line,
with the token and the proxy passwords masked
(several reasons are joined with a semicolon).
After a `True` it is `None`.

```python
if not telegram.send_document('report.zip', caption='Nightly run'):
    print(telegram.last_error)
```

The library prints its `|WARNING|` and `|INFO|` lines to stdout.
`set_log_handler` gives them to a function instead,
for the whole process:

```python
import logging
from telegram import set_log_handler

set_log_handler(logging.getLogger('telegram').warning)  # to a log
set_log_handler(lambda line: None)  # the lines are dropped
set_log_handler(None)  # stdout again
```

The text that `send_message(..., out_msg=True)` prints
is not one of these lines: it always goes to stdout.
So does the message `No files to send.` of `send_media_group`
(see "Files"): it is printed as well as sent.

### Markdown and plain text

Messages and captions are sent with `parse_mode='Markdown'` by default:
the legacy Markdown of the Bot API.
Pass another mode of the Bot API, for example `parse_mode='HTML'`,
or `parse_mode=''` for plain text.

When Telegram cannot parse a text
(HTTP 400 "can't parse entities": for example,
Markdown with a `_` that has no pair),
the same request is sent once more as plain text and one line says so.

Long texts:

- A message longer than 4096 characters is sent as the document
  `message.txt`, with its first 1000 characters as a plain text caption.
- A caption longer than 1000 characters is cut to them and sent
  as plain text. `send_document` prints how many characters were dropped.
  `send_media_group` sends the whole caption as well, as the document
  `full_caption.txt`: the last file of the group when `media_type`
  is `'document'`, a request of its own after the group
  for the other media types.

### Files

A path is a `str`, `bytes` or `os.PathLike`.

- A directory is sent as a zip archive, and so is a file larger than
  50 MB. The archive is written into a private directory inside `tmp_dir`,
  which is removed after the send. An archive that is still larger
  than 50 MB is sent anyway: a local Bot API server takes more.
- `send_media_group` makes an archive only for the media type
  `'document'`: an archive is no photo, video or audio.
  With the other media types a directory and a file larger than 50 MB
  are skipped like a path that cannot be sent.
- A path that cannot be sent (no such file, an empty file, a file
  that cannot be opened or compressed) is skipped with one line:
  `|WARNING| File skipped: <path>: <reason>`.
  `send_document` then makes no request and returns `False`.
  `send_media_group` sends the other files and returns `False`.
- A file is uploaded under its own name. A byte of the name
  that is not UTF-8 (Linux allows such names) is written
  as a backslash escape: `report\udcff.csv` for the byte `FF`.
- Files are uploaded from disk block by block:
  a big file is not loaded into memory.

`send_media_group` takes the media types `'photo'`, `'video'`, `'audio'`
and `'document'` (the default). Any other value is refused with one line
before a file is opened, when there are paths.
A `parse_mode` that cannot be written as JSON, for example `bytes`,
is refused with one line too, and nothing is sent. It is refused
only where it is written: when there is a caption that was not cut
and a file to send with it, after the paths were looked at.
The files are sent in chunks, one request for each:
a chunk has at most 10 files and at most 45 MB,
and a file bigger than that is sent alone.
A chunk that fails does not stop the next ones.
The caption is put on the last file of every chunk.
Without paths, and when no file can be sent,
the message `No files to send.` is sent with the caption.

The limits are attributes of `telegram.Config`
(`MAX_MESSAGE_LENGTH`, `MAX_CAPTCHA_LENGTH`, `MAX_DOCUMENT_SIZE`,
`MAX_MEDIA_GROUP_LENGTH`, `MAX_MEDIA_GROUP_SIZE`).
They are read when they are used, so a script can change them:
`Config.MAX_MEDIA_GROUP_SIZE = 20_000_000`.

### Proxy Configuration

The library supports an HTTP proxy, given as a `Proxy` object:

```python
from telegram import Telegram, Proxy

# Initialize a Proxy instance
proxy = Proxy(
    login='your_login', password='your_password', ip='proxy_ip', port='3128'
)

# Initialize Telegram via proxy
telegram = Telegram(token='YOUR_BOT_TOKEN', chat_id='YOUR_CHAT_ID', proxy=proxy)
```

Or you can use the `~/.telegram/proxy.json` file,
or another file given as `Telegram(proxy_file='path/to/proxy.json')`,
with the configuration:

```json
{
  "login": "your_login",
  "password": "your_password",
  "ip": "proxy_ip",
  "port": "3128"
}
```

The login and the password are given as they are, in the file as well.
The library percent-encodes them for the proxy url,
so an `@`, `/`, `#` or `%` in them needs no escaping.

A value of the file that is missing, `null` or has only whitespace
is empty. What the file means with empty values:

- all four are empty: no proxy is configured and nothing is printed;
- `ip` and `port` are set, `login` and `password` are empty:
  a proxy without authentication;
- `ip`, `port` and `login` are set, `password` is empty:
  a login with an empty password;
- anything else (no `ip` or no `port`, a password without a login):
  the file is not used, and one line names it and the empty parameters.

`Proxy` takes an empty or `None` login too:
its url then has no credentials.
A password without a login is not refused there, unlike in the file:
it is not sent. A login may have an empty password.

A file that cannot be read or is not a JSON object is not used either,
with one line. A `proxy_file` that does not exist is reported
with one line, and `~/.telegram/proxy.json` is used if it exists.

When `Telegram` is created with a proxy, it checks the proxy:
one request through it to `https://api.telegram.org`,
with timeouts of 10 seconds.
If the proxy does not answer, one line says so
and the requests are sent **without the proxy**.
Every send then asks for the proxy again and uses it once it answers;
a check that failed is repeated at most once in 60 seconds.
The check is made before the send, with its own timeouts:
its time is not a part of `max_send_time`.
A proxy that has answered is not checked again in the process.

Without a proxy of its own the library leaves the choice to `requests`,
which uses the proxy variables of the environment, such as `HTTPS_PROXY`.

A proxy is used for any `api_host`, with one exception.
With an `api_host` on this machine (`localhost`, `127.x.x.x` or `::1`),
such as a local Bot API server, `~/.telegram/proxy.json` is not used,
also not in place of a `proxy_file` that does not exist:
its proxy is there to reach Telegram.
The address the requests go to decides: the `api_host` parameter,
or `telegram.Config.API_HOST` when the parameter is not given.
A `Proxy` object and an existing `proxy_file` are used
for a local `api_host` too.

### Timeouts and retries

A send does not hang and does not raise on network errors
or error answers of Telegram: it returns `False` after a limited time
and prints what went wrong.
The limits are parameters of `Telegram`:

- `timeout`: connect and read timeouts of one request in seconds,
  a `(connect, read)` pair or one number for both. Default is `(30, 180)`.
- `max_request_attempts`: attempts to send one request. Default is `10`.
- `interval`: pause between attempts in seconds. Default is `5`.
- `max_send_time`: time limit of one request with all its retries
  in seconds. Default is `600`. When it has passed, no attempt is started,
  an upload that is still going on is stopped
  and the answer is not read further. A retry is started only if at least
  10 seconds (or the read timeout, if it is shorter) are left for it
  after the pause.
- `unconfirmed_retries`: how many times a request is sent again
  after it was sent in full and no answer came. Default is `1`.
- `api_host`: address of the Bot API server, for example of a local one:
  `'http://127.0.0.1:8081'`. Default is `'https://api.telegram.org'`.
  For a local address see the end of "Proxy Configuration".

```python
telegram = Telegram(timeout=(10, 60), max_send_time=120)
```

A message or a document is one request.
A media group is one request for every chunk of its files.
One more request is made when a text is sent again as plain text,
and when the full caption of a media group is sent after the group.
Each request has its own attempts and its own `max_send_time`.

A socket wait that has begun is not cut short by `max_send_time`,
so a request can end later than it by one connect timeout
and one read timeout at most:
with the defaults a request returns within 600 + 30 + 180 seconds,
and a call takes at most that long for each of its requests.
A big file on a slow connection needs a longer `max_send_time`.
Outside these limits are the time the system takes to resolve
the host name, the compression of a file,
and an answer whose headers arrive byte by byte.
`max_send_time` limits the send itself: the check of a proxy
that did not answer before (see "Proxy Configuration")
comes before the send and is not counted either.

What is sent again:

- errors before the request is sent in full, for example a connect timeout
  or a connection reset in the middle of an upload;
- the answer `429`, after the pause that Telegram asks for;
- the answers `500` and above.

Other answers below `500` are final: the request is not sent again.
The answer `200` means delivered when its body has `"ok": true`.
A `200` with any other body, for example a page of a gateway,
is a failure, and it is final too.
A `200` whose body breaks off counts as delivered:
the request must not be sent again.

A request that was sent in full and got no answer is a special case:
Telegram may have accepted it, and the Bot API cannot tell a repeat
from a new message. Every repeat can post one more copy,
so there is only one by default.
Set `unconfirmed_retries=0` if a copy is worse than a lost message,
or a larger number if a lost message is worse than a copy.

A value of the first five that is not a number raises `ValueError`
when `Telegram` is created. So does a negative `interval`, a `timeout` or
`max_send_time` that is not above zero, and a `max_request_attempts`
or `unconfirmed_retries` that is not a whole number.
`max_request_attempts` below 1 means 1,
`unconfirmed_retries` below 0 means 0.
The `max_request_attempts` that `send_media_group` takes for its own
requests is checked in the same way: a value that is not a whole number
raises `ValueError` out of that call.

On Windows, Ctrl+C during a request takes effect only when
the current socket wait ends: at most the timeout later,
which is 30 seconds while the request is sent and 180 seconds
while the answer is waited for, with the defaults.
Ctrl+Break stops the process at once.

## Development

The project uses [uv](https://docs.astral.sh/uv/).
Install the dependencies, including the dev group with pytest:

```bash
uv sync
```

Run the tests:

```bash
uv run pytest
```

The black-hole network tests take about 30 seconds.
Set `TELEGRAM_SKIP_BLACKHOLE=1` to skip them.
