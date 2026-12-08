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

pip does not reinstall a package whose version number has not changed.
To put the current code over an installed copy with the same version,
add `--force-reinstall`.

## Usage

Before using the utilities,
initialize the `Telegram` class with your bot's authentication information.

Mandatory parameters token and chat_id can be specified during initialization
of Telegram class or create `~/.telegram/token` and `~/.telegram/chat`
files with token and chat ID.
Parameters specified at initialization in priority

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
telegram.send_media_group(document_paths, caption="Check out these photos!", media_type='photo')
```

### Proxy Configuration

The library supports proxy configuration using the Proxy class:

```python
from telegram import Telegram, Proxy

# Initialize a Proxy instance
proxy = Proxy(login='your_login', password='your_password', ip='proxy_ip', port='proxy_port')

# Initialize Telegram via proxy
telegram = Telegram(token='YOUR_BOT_TOKEN', chat_id='YOUR_CHAT_ID', proxy=proxy)
```

Or you can use the `~/.telegram/proxy.json` file with the configuration:

```json
{
  "login": "your_login",
  "password": "your_password",
  "ip": "proxy_ip",
  "port": "proxy_port"
}
```

### Timeouts and retries

A send does not hang and does not raise on network errors
or error answers of Telegram: it returns after a limited time
and prints what went wrong.
The limits are parameters of `Telegram`:

- `timeout`: connect and read timeouts of one request in seconds,
  a `(connect, read)` pair or one number for both. Default is `(30, 180)`.
- `max_request_attempts`: attempts to send one request. Default is `10`.
- `interval`: pause between attempts in seconds. Default is `5`.
- `max_send_time`: time limit of one request with all its retries
  in seconds. Default is `600`. A retry is started only if at least
  10 seconds (or the read timeout, if it is shorter) are left for it
  after the pause.
- `unconfirmed_retries`: how many times a request is sent again
  after it was sent in full and no answer came. Default is `1`.

```python
telegram = Telegram(timeout=(10, 60), max_send_time=120)
```

A message or a document is one request.
A media group is one request for every 10 files,
and each of them has its own attempts and its own `max_send_time`.

What is sent again:

- errors before the request is sent in full, for example a connect timeout
  or a connection reset in the middle of an upload;
- the answer `429`, after the pause that Telegram asks for;
- the answers `500` and above.

Other answers below `500` are final: the request is not sent again.

A request that was sent in full and got no answer is a special case:
Telegram may have accepted it, and the Bot API cannot tell a repeat
from a new message. Every repeat can post one more copy,
so there is only one by default.
Set `unconfirmed_retries=0` if a copy is worse than a lost message,
or a larger number if a lost message is worse than a copy.

A value that is not a number raises `ValueError` when `Telegram`
is created. So does a negative `interval`, a `timeout` or
`max_send_time` that is not above zero, and a `max_request_attempts`
or `unconfirmed_retries` that is not a whole number.
`max_request_attempts` below 1 means 1,
`unconfirmed_retries` below 0 means 0.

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
