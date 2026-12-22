FROM python:3.15.3-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# The bot upgrades yt-dlp with pip on every start and once a day, so its
# packages live in a virtualenv that the unprivileged user owns.
RUN useradd --uid 1000 --create-home bot \
    && install -d -o bot -g bot /app /venv
USER bot
ENV PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN python -m venv /venv && pip install --no-cache-dir -r requirements.txt

COPY bot.py entrypoint.sh ./

CMD ["./entrypoint.sh"]
