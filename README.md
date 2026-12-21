# DJ Cammy

[![Video](https://img.youtube.com/vi/sYIlrHJiEtg/0.jpg)](https://www.youtube.com/watch?v=sYIlrHJiEtg)

A discord music bot that plays audio from YouTube using `yt-dlp` and `discord.py`. It's also Scottish.

## Features

- `/play <query>` — play a song from YouTube (URL/search)
- `/pause` / `/resume` — control playback
- `/skip` — skip the current song
- `/queue` — view the queue
- `/clear` — clear the queue
- `/leave` — make the bot leave the voice channel
- **Auto-leave** — the bot leaves when it's alone in a voice channel
- **Per-server log relay** — warnings and errors are forwarded to the text channel where the last command was issued, per guild

## Requirements

- Python 3.12+
- FFmpeg installed and on `PATH` (only needed for the non-Docker path)
- A Discord bot token

## Discord Setup

In the [Discord Developer Portal](https://discord.com/developers/applications):

**OAuth2 scopes**
- `bot`
- `applications.commands`

**Bot permissions**
- General: `View Channels`
- Text: `Send Messages`, `Embed Links`, `Read Message History`
- Voice: `Connect`, `Speak`

**Privileged Gateway Intents** (under the Bot tab)
- **Voice State Intent** — for the auto-leave feature
- **Message Content Intent** — enabled in code, toggle it on here

## Setup

1. Clone the repository.
2. Create a `.env` file in the project root:
   ```env
   DISCORD_TOKEN=your_token_here
   ```
   `.env` is gitignored — do not commit it.

### Run with Docker Compose (recommended)

```bash
docker compose up -d --build
```

To refresh dependencies in an existing image after a YouTube change:

```bash
docker compose build --no-cache
docker compose up -d
```

Logs:

```bash
docker compose logs -f
```

Stop:

```bash
docker compose down
```

The compose file reads `DISCORD_TOKEN` from `.env` and restarts the container unless stopped manually.

### Run locally

```bash
cd dj-cammy
python -m venv venv
(linux/macos) source venv/bin/activate
(windows) venv\Scripts\activate
pip install -r requirements.txt
python bot.py
```
Make sure `ffmpeg` is installed on your system and in your path (`brew install ffmpeg`, `apt install ffmpeg`, etc.).
