#!/bin/sh
# Pull the newest yt-dlp on every start so YouTube changes don't break playback.
pip install --no-cache-dir --disable-pip-version-check -q -U "yt-dlp[default]" \
  || echo "yt-dlp update failed, carrying on with installed version"
exec python bot.py
