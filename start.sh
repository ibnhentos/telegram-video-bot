#!/bin/sh
# Render free web services get a fresh container on every wake, so refresh the
# extractors here: sites change their players and a stale yt-dlp stops working.
if [ "${UPDATE_YTDLP:-1}" = "1" ]; then
  echo "updating yt-dlp..."
  pip install --no-cache-dir --disable-pip-version-check -U yt-dlp >/tmp/pip.log 2>&1 || echo "yt-dlp update skipped"
  tail -n 2 /tmp/pip.log || true
fi
exec python -u bot.py
