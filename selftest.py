"""Standalone check of the downloader without Telegram: python3 selftest.py URL [--audio]"""
import sys, time
from downloader import DownloadError, download_media

url = sys.argv[1]
audio = "--audio" in sys.argv
start = time.time()
try:
    media = download_media(url, lambda s: print("  |", s, flush=True), audio)
    mb = media.path.stat().st_size / 1048576
    print(f"OK  title={media.title!r} dur={media.duration} size={mb:.2f}MB "
          f"h={media.height} compressed={media.compressed} note={media.note!r} "
          f"secs={time.time()-start:.0f} file={media.path.name}")
    media.cleanup()
except DownloadError as exc:
    print("FAIL:", exc)
    sys.exit(1)
