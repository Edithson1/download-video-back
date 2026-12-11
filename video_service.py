import json
import math
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import imageio_ffmpeg


MAX_FULL_SECONDS = 600
MAX_CLIP_SECONDS = 180
MAX_SOURCE_BYTES = 160 * 1024 * 1024
MAX_UPLOAD_BYTES = 80 * 1024 * 1024
MAX_OUTPUT_BYTES = 110 * 1024 * 1024
MP4_PROBE_BYTES = 1024 * 1024
INPUT_FORMATS = "mov,matroska,mpegts,aac,mp3,ogg"
MEDIA_TYPES = {"mp4": "video/mp4", "mp3": "audio/mpeg"}
MAX_VIDEO_EDGE = 1920
MAX_VIDEO_QUALITY = 1080
VIDEO_QUALITIES = (144, 240, 360, 480, 720, MAX_VIDEO_QUALITY)
AUDIO_QUALITIES = (32, 48, 64, 96, 128, 160, 192, 224, 256, 320)
WORKER = Path(__file__).with_name("media_worker.py")

PLATFORM_NAMES = {
    "youtube": "YouTube",
    "tiktok": "TikTok",
    "instagram": "Instagram",
    "x": "X",
    "facebook": "Facebook",
}
UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]+')
RESERVED_FILENAME = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", re.IGNORECASE)


class VideoError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class VideoLink:
    platform: str
    url: str
    short: bool = False


def parse_share_link(value):
    if not isinstance(value, str) or not 0 < len(value) <= 2048:
        raise VideoError("invalid_url", "Pega la URL completa del video.")
    value = value.strip()
    if re.search(r"[\s\x00-\x20\x7f\\]", value):
        raise VideoError("invalid_url", "Pega solo el enlace del video.")

    try:
        url = urlsplit(value)
        host = url.hostname
        if (
            url.scheme != "https" or not host or url.port not in (None, 443)
            or url.username is not None or url.password is not None
        ):
            raise ValueError
        query = parse_qs(url.query, max_num_fields=40)
    except ValueError:
        raise VideoError("invalid_url", "Usa un enlace HTTPS válido del video.") from None

    path = url.path.rstrip("/")
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
        if host == "youtu.be":
            video_id = path.removeprefix("/")
        elif path == "/watch":
            video_id = query.get("v", [""])[0]
        else:
            match = re.fullmatch(r"/(?:shorts|live|embed)/([\w-]{11})", path, re.ASCII)
            video_id = match[1] if match else ""
            if re.fullmatch(r"/clip/[A-Za-z0-9_-]{10,100}", path):
                return VideoLink("youtube", f"https://www.youtube.com{path}")
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return VideoLink("youtube", f"https://www.youtube.com/watch?v={video_id}")

    if host in {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}:
        if re.fullmatch(r"/@[A-Za-z0-9_.]+/video/[0-9]+", path):
            return VideoLink("tiktok", f"https://www.tiktok.com{path}")
        if re.fullmatch(r"/t/[A-Za-z0-9_-]+", path):
            return VideoLink("tiktok", f"https://www.tiktok.com{path}/", short=True)
    if host in {"vm.tiktok.com", "vt.tiktok.com"} and re.fullmatch(r"/[A-Za-z0-9_-]+", path):
        return VideoLink("tiktok", f"https://{host}{path}/", short=True)

    if host in {"instagram.com", "www.instagram.com", "m.instagram.com"}:
        match = re.fullmatch(r"/(?:[A-Za-z0-9_.]+/)?(p|reel|reels|tv)/([A-Za-z0-9_-]+)", path)
        if match:
            category = "reel" if match[1] == "reels" else match[1]
            return VideoLink("instagram", f"https://www.instagram.com/{category}/{match[2]}/")

    if host in {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com",
                "mobile.twitter.com"}:
        match = re.fullmatch(r"/(?:[A-Za-z0-9_]+|i/web)/status(?:es)?/([0-9]+)(/video/[0-9]+)?", path)
        if match:
            return VideoLink("x", f"https://x.com/i/web/status/{match[1]}{match[2] or ''}")
    if host == "t.co" and re.fullmatch(r"/[A-Za-z0-9]+", path):
        return VideoLink("x", f"https://t.co{path}", short=True)

    if host in {"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com",
                "fb.watch", "www.fb.watch", "fb.com", "www.fb.com"}:
        if host in {"fb.watch", "www.fb.watch"}:
            if re.fullmatch(r"/[A-Za-z0-9_-]+", path):
                return VideoLink("facebook", f"https://fb.watch{path}/", short=True)
        elif re.fullmatch(r"/share/(?:[rvp]/)?[A-Za-z0-9_-]+", path):
            return VideoLink("facebook", f"https://www.facebook.com{path}/", short=True)
        elif re.fullmatch(r"/(?:reels?|videos)/[0-9]+|/[A-Za-z0-9_.-]+/(?:videos|posts)/[A-Za-z0-9]+", path):
            normalized = re.sub(r"^/reels/", "/reel/", path)
            return VideoLink("facebook", f"https://www.facebook.com{normalized}/")
        elif path in {"", "/watch", "/video.php", "/watch/live"}:
            video_id = query.get("v", [""])[0]
            if re.fullmatch(r"[0-9]+", video_id):
                return VideoLink("facebook", f"https://www.facebook.com/watch/?v={video_id}")
        elif path in {"/permalink.php", "/story.php"}:
            story, owner = (query.get(key, [""])[0] for key in ("story_fbid", "id"))
            if re.fullmatch(r"[A-Za-z0-9]+", story) and re.fullmatch(r"[0-9]+", owner):
                params = urlencode({"story_fbid": story, "id": owner})
                return VideoLink("facebook", f"https://www.facebook.com/permalink.php?{params}")

    raise VideoError("unsupported_url", "Usa el enlace de una publicación de video de una red compatible.")


def requested_interval(data):
    start, end = data.get("start"), data.get("end")
    if start is None and end is None:
        return None
    if (
        type(start) not in (float, int) or type(end) not in (float, int)
        or not 0 <= start < end <= 1_000_000
    ):
        raise VideoError("invalid_interval", "Indica un inicio y un fin válidos. El fragmento puede durar hasta 3 minutos.")
    start, end = round(start, 3), round(end, 3)
    if start >= end or round(end - start, 3) > MAX_CLIP_SECONDS:
        raise VideoError("invalid_interval", "Indica un inicio y un fin válidos. El fragmento puede durar hasta 3 minutos.")
    return start, end


def requested_export(data):
    output_format = data.get("format", "mp4")
    quality = data.get("quality")
    if not isinstance(output_format, str) or output_format not in MEDIA_TYPES:
        raise VideoError("invalid_format", "Elige MP4 o MP3.")
    if quality is not None and (
        type(quality) is not int
        or (output_format == "mp4" and not 2 <= quality <= MAX_VIDEO_QUALITY)
        or (output_format == "mp3" and quality not in AUDIO_QUALITIES)
    ):
        raise VideoError("invalid_quality", "Elige una de las calidades disponibles para el video.")
    return output_format, quality


def download_disposition(title, output_format):
    def valid_stem(text):
        clean = UNSAFE_FILENAME.sub(" ", text)
        if clean != text:
            clean = " ".join(clean.split())
        text = clean.strip(" .")
        text = text.encode("utf-8", errors="ignore")[:180].decode("utf-8", errors="ignore").rstrip(" .")
        if RESERVED_FILENAME.fullmatch(text.partition(".")[0].rstrip()):
            text = "_" + text
        return text or "Video"

    title = unicodedata.normalize("NFC", title)
    utf8_name = quote(f"{valid_stem(title)}.{output_format}", safe="")
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", errors="ignore").decode("ascii")
    ascii_name = f"{valid_stem(ascii_title)}.{output_format}"
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}'


def run_worker(link, directory, interval=None, *, download=False, output_format="mp4", quality=None):
    args = {
        "url": link.url,
        "directory": str(directory),
        "interval": interval,
        "download": download,
        "format": output_format,
        "quality": quality,
    }
    try:
        result = subprocess.run(
            [sys.executable, str(WORKER)],
            input=json.dumps(args),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            timeout=120 if download else 30,
            check=True,
        )
        response = json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        raise VideoError("timeout", "La red tardó demasiado en entregar el video.", 504) from None
    except (OSError, subprocess.CalledProcessError, ValueError):
        raise VideoError("processing_error", "El servidor no pudo preparar el video.", 500) from None
    if not response.get("ok"):
        raise VideoError(response["error"], response["message"], response["status"])
    return response["data"]


def video_output_arguments(quality, duration, separate_audio):
    quality = quality or MAX_VIDEO_QUALITY
    # Bound the possible output for long exports, including audio, muxing and encoder overhead.
    budget = int(MAX_OUTPUT_BYTES * 8 * 0.94 / duration / 1000) - 96
    rate = min(max(350, quality * 3), budget)
    scale = (
        f"scale=w='min(iw,if(gte(iw,ih),{MAX_VIDEO_EDGE},{quality}))'"
        f":h='min(ih,if(gte(iw,ih),{quality},{MAX_VIDEO_EDGE}))'"
        ":force_original_aspect_ratio=decrease:force_divisible_by=2"
    )
    return [
        "-map", "0:V:0", "-map", "1:a:0" if separate_audio else "0:a:0?",
        "-vf", scale, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-threads", "2", "-r", "30", "-crf", "24",
        "-maxrate", f"{rate}k", "-bufsize", f"{2 * rate}k",
        "-c:a", "aac", "-b:a", "96k", "-ac", "2",
        "-movflags", "+faststart", "-f", "mp4",
    ]


def valid_media_header(header, output_format):
    if output_format == "mp4":
        return header[4:8] == b"ftyp"
    return (
        len(header) >= 4 and header[0] == 0xFF
        and (header[1] & 0xE6) == 0xE2 and header[2] >> 4 not in (0, 15)
    )


def mp4_movie_duration(data):
    # A tail read can start inside mdat. Locate moov and bound the movie header fields.
    cursor = 4
    while (tag := data.find(b"moov", cursor)) >= 0:
        cursor = tag + 4
        length = int.from_bytes(data[tag - 4:tag], "big")
        if length == 1 and cursor + 8 <= len(data):
            length = int.from_bytes(data[cursor:cursor + 8], "big")
            cursor += 8
        limit = min(len(data), tag - 4 + length)
        child = cursor
        while child + 8 <= limit:
            size = int.from_bytes(data[child:child + 4], "big")
            if size < 8:
                break
            body = child + 8
            if data[child + 4:body] == b"mvhd" and body + 32 <= limit and size >= 40:
                version = data[body]
                if version not in (0, 1):
                    break
                rate_at = body + (12 if version == 0 else 20)
                scale = int.from_bytes(data[rate_at:rate_at + 4], "big")
                ticks_at = rate_at + 4
                ticks = int.from_bytes(data[ticks_at:ticks_at + (4 if version == 0 else 8)], "big")
                if scale and 0 < ticks / scale <= 1_000_000:
                    return round(ticks / scale, 3)
            child += size
    return None


def uploaded_mp4_duration(path):
    with path.open("rb") as source:
        head = source.read(MP4_PROBE_BYTES)
        if not valid_media_header(head, "mp4"):
            raise VideoError("invalid_upload", "Selecciona un archivo MP4 válido.", 422)
        duration = mp4_movie_duration(head)
        if not duration and source.seek(0, 2) > len(head):
            source.seek(-MP4_PROBE_BYTES, 2)
            duration = mp4_movie_duration(source.read(MP4_PROBE_BYTES))
    if not duration:
        raise VideoError("no_duration", "No se pudo leer la duración del MP4 seleccionado.", 422)
    return duration


def transcode(directory, info, *, uploaded_mp4=False):
    output_format = info.get("format", "mp4")
    quality = info.get("quality")
    output = directory / f"export.{output_format}"
    clip_start, clip_end = info["interval"]
    duration = clip_end - clip_start
    if output_format == "mp3":
        source_inputs = ("audio.source",)
        output_arguments = [
            "-map", "0:a:0", "-vn", "-c:a", "libmp3lame",
            "-b:a", f"{quality or 96}k", "-ar", "44100", "-ac", "2",
            "-id3v2_version", "0", "-write_id3v1", "0", "-f", "mp3",
        ]
    else:
        separate_audio = info["separate_audio"]
        source_inputs = ("video.source", "audio.source") if separate_audio else ("video.source",)
        output_arguments = video_output_arguments(quality, duration, separate_audio)

    command = [
        imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
        "-nostdin", "-xerror", "-max_alloc", "134217728", "-filter_threads", "1",
    ]
    input_formats = "mov" if uploaded_mp4 else INPUT_FORMATS
    input_options = ["-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0"] if uploaded_mp4 else []
    for source in source_inputs:
        command.extend([
            "-ss", f"{clip_start:.3f}",
            "-protocol_whitelist", "file", "-format_whitelist", input_formats, *input_options,
            "-threads", "2", "-i", str(directory / source),
        ])
    command.extend([
        "-t", f"{duration:.3f}",
        "-map_metadata", "-1", "-map_chapters", "-1", "-sn", "-dn",
        *output_arguments, str(output),
    ])
    try:
        subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=125)
    except subprocess.TimeoutExpired:
        raise VideoError("timeout", "El video tardó demasiado en convertirse. Prueba con un fragmento más corto.", 504) from None
    except (OSError, subprocess.CalledProcessError):
        raise VideoError("invalid_media", f"El contenido recibido no se pudo convertir a {output_format.upper()}.", 422) from None

    with output.open("rb") as file:
        size = file.seek(0, 2)
        file.seek(0)
        minimum = 4 if output_format == "mp3" else 1024
        if not minimum <= size <= MAX_OUTPUT_BYTES or not valid_media_header(file.read(12), output_format):
            raise VideoError("invalid_media", "El archivo generado no es válido dentro del límite de tamaño.", 422)
    return output, size


def media_times(info, interval, download):
    duration = info.get("duration")
    if (
        info.get("live_status") in {"is_live", "is_upcoming", "post_live"}
        or info.get("is_live") or not isinstance(duration, (int, float))
        or not math.isfinite(duration) or duration <= 0
    ):
        raise VideoError("no_duration", "El enlace debe corresponder a un video publicado con duración conocida.", 422)

    source_start = info.get("section_start") or 0
    source_end = info.get("section_end") or duration
    visible_duration = round(source_end - source_start, 3)
    if visible_duration <= 0:
        raise VideoError("no_duration", "El video no tiene un intervalo válido.", 422)
    if not download:
        return visible_duration, None
    if interval and interval[1] > visible_duration:
        raise VideoError("invalid_interval", "El fin del fragmento supera la duración del video.")
    if not interval and visible_duration > MAX_FULL_SECONDS:
        raise VideoError("duration_limit", "El video completo supera 10 minutos. Selecciona un fragmento.", 422)
    clip_start, clip_end = interval or (0, visible_duration)
    return visible_duration, (source_start + clip_start, source_start + clip_end)
