"""yt-dlp wrapper for the Telegram video downloader bot.

Telegram's cloud Bot API refuses bot uploads bigger than 50 MB, so every
download is steered to a format that fits, and (when needed) re-encoded once.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import yt_dlp

MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "48"))
MAX_BYTES = MAX_FILE_MB * 1024 * 1024
MAX_DOWNLOAD_MB = int(os.getenv("MAX_DOWNLOAD_MB", "400"))
MAX_DURATION = int(os.getenv("MAX_DURATION_SECONDS", "3600"))
COMPRESS = os.getenv("COMPRESS", "1").lower() not in ("0", "false", "no")
COMPRESS_MAX_DURATION = int(os.getenv("COMPRESS_MAX_SECONDS", "900"))
COOKIES_FILE = os.getenv("COOKIES_FILE", "")
PROXY_URL = os.getenv("PROXY_URL", "")
FFMPEG = os.getenv("FFMPEG_PATH", "ffmpeg")

Progress = Optional[Callable[[str], None]]


class DownloadError(Exception):
    """Error whose message is already user facing (Arabic)."""


@dataclass
class Media:
    path: Path
    title: str
    duration: int
    width: Optional[int] = None
    height: Optional[int] = None
    source: str = ""
    is_audio: bool = False
    compressed: bool = False
    note: str = ""
    workdir: Path = field(default_factory=Path)

    def cleanup(self) -> None:
        shutil.rmtree(self.workdir, ignore_errors=True)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _size(fmt: dict) -> Optional[int]:
    for key in ("filesize", "filesize_approx"):
        value = fmt.get(key)
        if value:
            return int(value)
    return None


def _is_video(fmt: dict) -> bool:
    return fmt.get("vcodec") not in (None, "none")


def _is_audio(fmt: dict) -> bool:
    return fmt.get("acodec") not in (None, "none") and not _is_video(fmt)


def _hms(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _mb(num: float) -> str:
    return f"{num / (1024 * 1024):.1f}"


def _base_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 3,
        "ignoreerrors": False,
        "no_color": True,
        "cachedir": False,
    }
    if COOKIES_FILE and Path(COOKIES_FILE).exists():
        opts["cookiefile"] = COOKIES_FILE
    if PROXY_URL:
        opts["proxy"] = PROXY_URL
    return opts


def _friendly_error(exc: Exception) -> str:
    text = str(exc)
    low = text.lower()
    if "unsupported url" in low or "is not a valid url" in low:
        return "الرابط غير مدعوم. جرّب رابط فيديو من يوتيوب أو تيك توك أو فيسبوك أو إنستغرام."
    if "not a bot" in low or "confirm you" in low:
        return (
            "الموقع طلب تأكيد إن السيرفر مو بوت (يصير مع يوتيوب كثير). "
            "أعد المحاولة بعد دقيقة، وإذا تكرر لازم نضيف كوكيز الحساب للسيرفر."
        )
    if "private" in low or "login" in low or "sign in" in low or "cookies" in low:
        return "الفيديو يحتاج تسجيل دخول أو خاص. البوت ما يقدر يوصله بدون كوكيز الحساب."
    if "not available in your country" in low or "geo" in low and "block" in low:
        return "الفيديو محجوب جغرافياً عن سيرفر البوت."
    if "video unavailable" in low or "removed" in low or "does not exist" in low:
        return "الفيديو غير موجود أو محذوف."
    if "timed out" in low or "timeout" in low:
        return "انتهت مدة الاتصال بالموقع. جرّب مرة ثانية."
    if "ffmpeg" in low:
        return "صار خطأ في معالجة الفيديو (ffmpeg) على السيرفر."
    if "requested format" in low:
        return "ما لقيت صيغة مناسبة لهذا الرابط."
    return "تعذّر تحميل الفيديو. جرّب رابط ثاني أو حاول بعد قليل."


# --------------------------------------------------------------------------- #
# format picking
# --------------------------------------------------------------------------- #

def _pick(info: dict, limit: int) -> tuple[str, str]:
    """Return (yt-dlp format selector, mode) where mode is fit|maybe|big."""
    formats = [
        f for f in (info.get("formats") or [])
        if f.get("url") and str(f.get("protocol", "")).startswith("http")
    ]
    if not formats:
        # Sites that only expose one stream (m3u8) still work through 'best'.
        return "bv*+ba/b", "maybe"

    safe = int(limit * 0.95)

    audio = [f for f in formats if _is_audio(f)]
    audio.sort(key=lambda f: (f.get("ext") == "m4a", f.get("abr") or f.get("tbr") or 0), reverse=True)
    best_audio = audio[0] if audio else None

    # 1) single-file (video+audio) mp4 that fits
    progressive = [f for f in formats if _is_video(f) and not _is_audio(f) and f.get("acodec") not in (None, "none")]
    progressive.sort(key=lambda f: ((f.get("height") or 0), (f.get("tbr") or 0)), reverse=True)
    for fmt in progressive:
        size = _size(fmt)
        if size and size <= safe:
            return fmt["format_id"], "fit"

    # 2) video-only + best audio that fits together
    video_only = [f for f in formats if _is_video(f) and _is_audio(f) is False and f.get("acodec") in (None, "none")]
    video_only.sort(key=lambda f: ((f.get("height") or 0), (f.get("tbr") or 0)), reverse=True)
    if best_audio:
        audio_size = _size(best_audio) or 0
        for fmt in video_only:
            size = _size(fmt)
            if size and size + audio_size <= safe:
                return f"{fmt['format_id']}+{best_audio['format_id']}", "fit"
    if video_only:
        for fmt in video_only:
            size = _size(fmt)
            if size and size <= safe:
                return f"{fmt['format_id']}+ba/b", "fit"

    # 3) nothing measurable fits: try the smallest reasonable stream and check after
    if progressive:
        smallest = min(progressive, key=lambda f: _size(f) or 10**12)
        if _size(smallest):
            return smallest["format_id"], "maybe"
    if video_only:
        smallest = min(video_only, key=lambda f: _size(f) or 10**12)
        if _size(smallest):
            return f"{smallest['format_id']}+ba/b", "maybe"
    return "bv*+ba/b", "big"


# --------------------------------------------------------------------------- #
# ffmpeg re-encode
# --------------------------------------------------------------------------- #

def _probe_duration(path: Path) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return float((out.stdout or "0").strip() or 0)
    except Exception:
        return 0.0


def _compress(src: Path, duration: float, progress: Progress) -> Path:
    """Re-encode src to fit MAX_BYTES, dropping resolution and bitrate per try."""
    duration = duration or _probe_duration(src)
    if duration <= 0:
        raise DownloadError("ما قدرت أضغط الفيديو (مدة غير معروفة).")
    out = src.with_name(src.stem + "-tg.mp4")
    audio_kbps = 64
    total_kbps = (MAX_BYTES * 0.92 * 8) / duration / 1000
    video_kbps = max(50, int(total_kbps - audio_kbps))
    if video_kbps >= 900:
        height = 720
    elif video_kbps >= 350:
        height = 480
    elif video_kbps >= 150:
        height = 360
    else:
        height = 240

    for attempt in range(4):
        cmd = [
            FFMPEG, "-y", "-loglevel", "error", "-i", str(src),
            "-vf", f"scale=-2:'min({height},ih)'",
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{video_kbps}k",
            "-maxrate", f"{int(video_kbps * 1.2)}k",
            "-bufsize", f"{video_kbps * 2}k",
            "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ac", "2",
            "-movflags", "+faststart",
            "-nostats",
            str(out),
        ]
        if progress:
            progress(
                "🗜️ أضغط الفيديو عشان يوصل تحت حد تيليجرام… "
                f"(محاولة {attempt + 1}: {height}p, {video_kbps}k)"
            )
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=max(900, int(duration * 8)))
        if proc.returncode != 0 or not out.exists():
            raise DownloadError("فشل ضغط الفيديو على السيرفر.")
        if out.stat().st_size <= MAX_BYTES:
            return out
        video_kbps = max(40, int(video_kbps * 0.6))
        height = max(240, int(height * 0.75))
    raise DownloadError(
        f"الفيديو كبير حتى بعد الضغط (أكبر من {MAX_FILE_MB} ميجا). جرّب مقطع أقصر أو اطلب الصوت فقط."
    )


# --------------------------------------------------------------------------- #
# main entry
# --------------------------------------------------------------------------- #

def download_media(url: str, progress: Progress = None, audio_only: bool = False) -> Media:
    workdir = Path(tempfile.mkdtemp(prefix="tgdl-"))
    opts = _base_opts()
    opts.update({
        "paths": {"home": str(workdir)},
        "outtmpl": {"default": "%(title).80B [%(id)s].%(ext)s"},
        "windowsfilenames": False,
        "restrictfilenames": False,
    })

    last_emit = [0.0]

    def hook(data: dict) -> None:
        if not progress or data.get("status") != "downloading":
            return
        now = time.time()
        if now - last_emit[0] < 4:
            return
        last_emit[0] = now
        done = data.get("downloaded_bytes") or 0
        total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
        speed = data.get("speed") or 0
        eta = data.get("eta")
        if total:
            pct = min(100, int(done * 100 / total))
            line = f"⬇️ التحميل {pct}% • {_mb(done)} من {_mb(total)} ميجا"
        else:
            line = f"⬇️ التحميل {_mb(done)} ميجا"
        if speed:
            line += f" • {speed / 1024 / 1024:.1f} ميجا/ث"
        if eta:
            line += f" • باقي {_hms(eta)}"
        progress(line)

    try:
        if progress:
            progress("🔎 أفحص الرابط…")
        with yt_dlp.YoutubeDL({**opts, "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        if info and info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise DownloadError("الرابط ما فيه فيديو.")
            info = entries[0]

        duration = int(info.get("duration") or 0)
        if duration and duration > MAX_DURATION:
            raise DownloadError(
                f"الفيديو أطول من الحد ({MAX_DURATION // 60} دقيقة). جرّب مقطع أقصر."
            )

        if audio_only:
            selector, mode = "bestaudio/best", "fit"
        else:
            selector, mode = _pick(info, MAX_BYTES)

        opts.update({
            "format": selector,
            "merge_output_format": "mp4",
            "progress_hooks": [hook],
            "max_filesize": MAX_DOWNLOAD_MB * 1024 * 1024,
        })
        if audio_only:
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "128",
            }]
        if progress:
            progress("⬇️ أبدأ التحميل…")

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        files = [p for p in workdir.rglob("*") if p.is_file() and p.suffix.lower() in (".mp4", ".mkv", ".webm", ".m4a", ".mp3", ".mov", ".flv")]
        if not files:
            raise DownloadError("ما نزل أي ملف من هذا الرابط.")
        path = max(files, key=lambda p: p.stat().st_size)

        compressed = False
        if path.stat().st_size > MAX_BYTES:
            if audio_only:
                raise DownloadError("ملف الصوت أكبر من حد تيليجرام.")
            if not COMPRESS:
                raise DownloadError(
                    f"الفيديو {_mb(path.stat().st_size)} ميجا، أكبر من حد تيليجرام ({MAX_FILE_MB} ميجا)."
                )
            if duration and duration > COMPRESS_MAX_DURATION:
                raise DownloadError(
                    f"الفيديو {_mb(path.stat().st_size)} ميجا وأطول من {COMPRESS_MAX_DURATION // 60} دقيقة، "
                    "فضغطه على السيرفر المجاني غير عملي. اطلب الصوت فقط أو مقطع أقصر."
                )
            path = _compress(path, duration, progress)
            compressed = True

        media = Media(
            path=path,
            title=(info.get("title") or "فيديو").strip(),
            duration=duration,
            width=info.get("width"),
            height=info.get("height"),
            source=(info.get("extractor_key") or info.get("extractor") or "").lower(),
            is_audio=audio_only,
            compressed=compressed,
            workdir=workdir,
        )
        if mode == "big" and not compressed:
            media.note = f"أرسلت أقل جودة متاحة لأن الأعلى أكبر من {MAX_FILE_MB} ميجا."
        if media.compressed:
            media.note = "ضغطت الجودة عشان يوصل تحت حد تيليجرام."
        return media
    except DownloadError:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except Exception as exc:  # noqa: BLE001 - mapped to a friendly message
        shutil.rmtree(workdir, ignore_errors=True)
        raise DownloadError(_friendly_error(exc)) from exc
