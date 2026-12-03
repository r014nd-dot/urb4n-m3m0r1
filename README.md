# urb4n-m3m0r1

A small Telegram bot for managing torrents on a [SonicBit](https://sonicbit.net) seedbox: add magnets or `.torrent` files, list transfers, inspect and remove them.

> **Status:** the SonicBit endpoint paths in `boto.py` are best guesses. Run `--probe` against your account (see below) and adjust `SONICBIT_BASE` / the paths before relying on it.

## Requirements

- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- A SonicBit API key
- Docker, or Python 3.10+ (the image uses 3.13)

## Configuration

`.env` in the repo is a template. Copy it to a git-ignored file and fill it in:

```sh
cp .env .env.local
```

| Variable | Required | Default | Description |
|---|---|---|---|
| `TG_TOKEN` | yes | — | Telegram bot token. |
| `SONICBIT_KEY` | yes | — | SonicBit API key, sent as `Authorization: Bearer <key>`. |
| `SONICBIT_BASE` | in practice | `https://sonicbit.example.invalid/api` | SonicBit API root, no trailing slash. The default does not resolve. |
| `TG_ALLOWED_IDS` | strongly recommended | empty (anyone) | Comma-separated numeric Telegram user ids allowed to use the bot. |
| `HTTP_TIMEOUT` | no | `30` | SonicBit request timeout in seconds. |
| `HTTP_RETRIES` | no | `3` | Attempts per SonicBit request (retries on network errors, 429 and 5xx). |
| `LOG_LEVEL` | no | `INFO` | `CRITICAL`, `ERROR`, `WARNING`, `INFO` or `DEBUG`. |

To find your Telegram id, set `TG_ALLOWED_IDS` to any other number, message the bot, and it replies `Not allowed (your id: …)`.

## Running

### Docker

```sh
docker build -t urb4n-m3m0r1 .
docker run -d --name urb4n-m3m0r1 --restart unless-stopped \
  --env-file .env.local urb4n-m3m0r1
docker logs -f urb4n-m3m0r1
```

The bot uses long polling, so no port needs to be published.

### Python

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
set -a && . ./.env.local && set +a
python3 boto.py          # add -v for debug logging
```

### Checking the API (`--probe`)

```sh
python3 boto.py --probe
# or: docker run --rm --env-file .env.local urb4n-m3m0r1 python boto.py --probe
```

Calls `GET /torrents`, `/me` and `/account` on `SONICBIT_BASE` and prints whether each answered and the shape of the JSON. It does not contact Telegram, but `TG_TOKEN` must still be set (any placeholder works).

## Using the bot

| Action | What it does |
|---|---|
| `/start` | Help text and a list button. |
| `/list` | All torrents with progress, size, ratio and state, plus buttons to open or remove each. |
| `/info <id>` | Details for one torrent. |
| `/remove <id>` | Asks for confirmation, then deletes the torrent and its files. |
| `/probe` | Runs the API probe; results go to the bot log. |
| Send a `magnet:` link | Adds it. The message can contain other text around the link. |
| Send a `.torrent` file | Uploads it (max 5 MB). |

## License

[GNU GPLv3](LICENSE)
