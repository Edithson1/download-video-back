import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import nodejs_wheel
from yt_dlp import YoutubeDL
from yt_dlp.networking import Request
from yt_dlp.networking._urllib import RedirectHandler, UrllibRH
from yt_dlp.networking.exceptions import RequestError
from yt_dlp.utils import DownloadError

from video_service import (
    AUDIO_QUALITIES, MAX_SOURCE_BYTES, MAX_VIDEO_EDGE, MAX_VIDEO_QUALITY,
    PLATFORM_NAMES, VIDEO_QUALITIES, VideoError, media_times, parse_share_link,
)


# The downloader and all redirects use this list, including HLS segments and keys.
MEDIA_HOSTS = (
    "youtube.com", "youtu.be", "youtubei.googleapis.com", "googlevideo.com", "ytimg.com",
    "tiktok.com", "tiktokv.com", "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com",
    "byteoversea.com", "ibytedtos.com", "muscdn.com",
    "instagram.com", "cdninstagram.com", "facebook.com", "fb.watch", "fbcdn.net", "fbsbx.com",
    "x.com", "twitter.com", "twimg.com", "t.co",
)
EXTRACTORS = {
    "youtube": ["youtube:clip", "youtube"],
    "tiktok": ["tiktok"],
    "instagram": ["instagram"],
    "x": ["twitter"],
    "facebook": ["facebook:reel", "facebook"],
}
NATIVE_PROTOCOLS = {"https", "m3u8_native", "http_dash_segments"}
VIDEO_EXTENSIONS = {"mp4", "m4v", "ts", "webm"}
AUDIO_EXTENSIONS = {"m4a", "mp4", "aac", "webm", "weba", "mp3", "opus", "ogg"}
PROBE_BYTES = 1024 * 1024
PUBLIC_HOSTNAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def validate_media_url(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        allowed = (
            parts.scheme == "https" and parts.username is None and parts.password is None
            and parts.port in (None, 443) and not re.search(r"[\x00-\x20\x7f\\]", url)
            and any(host == root or host.endswith(f".{root}") for root in MEDIA_HOSTS)
        )
    except (TypeError, ValueError):
        raise RequestError("Media URL outside the allowed HTTPS hosts") from None
    if allowed:
        return
    if host == "sorry.google.com" or (
        host in {"google.com", "www.google.com"} and (parts.path == "/sorry" or parts.path.startswith("/sorry/"))
    ):
        raise RequestError("YouTube upstream redirected to Google traffic verification")
    if host == "accounts.google.com":
        raise RequestError("YouTube upstream redirected to Google sign-in")
    if host == "consent.google.com":
        raise RequestError("YouTube upstream redirected to Google consent")
    if (
        len(host) <= 253 and PUBLIC_HOSTNAME.fullmatch(host)
        and not host.endswith((".internal", ".local", ".localdomain", ".localhost", ".lan"))
    ):
        # Report only the DNS hostname, never the redirect path, query or credentials.
        raise RequestError(f"Media URL outside the allowed HTTPS hosts [{host}]")
    raise RequestError("Media URL outside the allowed HTTPS hosts")


class SafeRedirect(RedirectHandler):
    handler_order = RedirectHandler.handler_order - 1

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        validate_media_url(newurl)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


class SafeUrllibRH(UrllibRH):
    def _create_instance(self, proxies, cookiejar, legacy_ssl_support=None):
        opener = super()._create_instance({}, cookiejar, legacy_ssl_support)
        opener.add_handler(SafeRedirect())
        return opener

    def _send(self, request):
        validate_media_url(request.url)
        return super()._send(request)


class SafeDownloader(YoutubeDL):
    def build_request_director(self, handlers, preferences=None):
        return super().build_request_director([SafeUrllibRH])


def node_executable():
    root = Path(nodejs_wheel.__file__).parent
    return str(root / ("node.exe" if os.name == "nt" else "bin/node"))


def mp4_movie_duration(data):
    # A ranged response can start inside mdat. Find the moov box in either
    # range and validate the bounds of its movie header before reading it.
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


def probe_duration(downloader, info):
    formats = [
        fmt for fmt in info.get("formats") or [info]
        if fmt.get("protocol") == "https" and fmt.get("ext") in {"mp4", "m4v"}
        and fmt.get("vcodec") != "none" and not fmt.get("has_drm") and fmt.get("url")
    ]
    # Prefer progressive MP4; fragments often have a zero duration in moov.
    formats.sort(key=lambda fmt: fmt.get("acodec") == "none")
    for fmt in formats[:2]:
        headers = {
            **(info.get("http_headers") or {}), **(fmt.get("http_headers") or {}),
            "Accept-Encoding": "identity",
        }
        try:
            for interval in (f"bytes=0-{PROBE_BYTES - 1}", f"bytes=-{PROBE_BYTES}"):
                with downloader.urlopen(Request(fmt["url"], headers={**headers, "Range": interval})) as response:
                    duration = mp4_movie_duration(response.read(PROBE_BYTES))
                    if duration:
                        return duration
        except RequestError:
            continue
    return None


def source_size(fmt, duration):
    return fmt.get("filesize") or fmt.get("filesize_approx") or (fmt.get("tbr") or 0) * duration * 125


def has_watermark(fmt):
    return (
        "watermarked" in (fmt.get("format_note") or "").lower()
        or fmt.get("format_id") == "download"
        or "/logo/" in fmt["url"] or "watermark=1" in fmt["url"]
    )


def available_sources(formats, duration, platform):
    eligible = []
    for fmt in formats:
        if fmt.get("protocol") not in NATIVE_PROTOCOLS or not fmt.get("url") or fmt.get("has_drm"):
            continue
        try:
            validate_media_url(fmt["url"])
        except RequestError:
            continue
        if source_size(fmt, duration) <= MAX_SOURCE_BYTES:
            eligible.append(fmt)

    videos = [
        fmt for fmt in eligible
        if fmt.get("ext") in VIDEO_EXTENSIONS and fmt.get("vcodec") != "none"
        and max(fmt.get("width") or 0, fmt.get("height") or 0) <= MAX_VIDEO_EDGE
    ]
    audio = [
        fmt for fmt in eligible
        if fmt.get("acodec") != "none"
        and fmt.get("ext") in (AUDIO_EXTENSIONS if fmt.get("vcodec") == "none" else VIDEO_EXTENSIONS)
        # TikTok's separate music track may differ from the sound mixed into the video.
        and (platform != "tiktok" or fmt.get("format_id") != "audio")
    ]
    if platform == "tiktok":
        videos = [fmt for fmt in videos if not has_watermark(fmt)] or videos
        audio = [fmt for fmt in audio if fmt.get("vcodec") == "none" or not has_watermark(fmt)] or audio
    return videos, audio


def video_resolution(fmt):
    resolution = int(min(fmt.get("width") or 0, fmt.get("height") or 0))
    # Some TikTok renditions share dimensions in the post metadata even when their streams differ.
    tier = re.search(r"(?:^|[_-])([0-9]{2,4})p(?:[_-]|$)", fmt.get("format_id") or "")
    if tier:
        nominal = int(tier[1])
        resolution = min(resolution, nominal) if resolution else nominal
    return resolution // 2 * 2


def audio_bitrate(fmt):
    return fmt.get("abr") or (fmt.get("tbr") if fmt.get("vcodec") == "none" else 0) or 0


def available_qualities(videos, audio):
    mp4, mp3 = [], []
    if videos:
        resolution = min(MAX_VIDEO_QUALITY, max(map(video_resolution, videos)))
        if resolution:
            mp4 = [resolution, *(level for level in reversed(VIDEO_QUALITIES) if level < resolution)]
        else:
            mp4 = [None]
    if audio:
        bitrate = max(map(audio_bitrate, audio)) or 128
        mp3 = [rate for rate in reversed(AUDIO_QUALITIES) if rate <= bitrate] or [AUDIO_QUALITIES[0]]
    return {"mp4": mp4, "mp3": mp3}


def compatible_audio(audio, quality):
    return max(audio, key=lambda fmt: (
        audio_bitrate(fmt) >= quality, fmt.get("vcodec") == "none",
        fmt.get("protocol") == "https", fmt.get("ext") in {"m4a", "mp4"},
        audio_bitrate(fmt),
    ), default=None)


def select_sources(videos, audio, output_format, quality, duration):
    if output_format == "mp3":
        return (("audio.source", compatible_audio(audio, quality)),)

    pairs = []
    for fmt in videos:
        resolution = video_resolution(fmt)
        if quality is not None and resolution < quality:
            continue
        extra = None
        if fmt.get("acodec") == "none":
            remaining = MAX_SOURCE_BYTES - source_size(fmt, duration)
            extra = compatible_audio([sound for sound in audio if source_size(sound, duration) <= remaining], 96)
        pairs.append((fmt, extra))

    def rank(pair):
        fmt, extra = pair
        resolution = video_resolution(fmt)
        return (
            fmt.get("acodec") != "none" or extra is not None,
            -(resolution - quality) if quality is not None else resolution,
            fmt.get("protocol") == "https",
            fmt.get("acodec") != "none",
            (fmt.get("vcodec") or "").startswith(("avc", "h264")),
            fmt.get("tbr") or 0,
        )

    video, extra = max(pairs, key=rank)
    return (("video.source", video), ("audio.source", extra)) if extra else (("video.source", video),)


def get_public_info(downloader, link):
    if link.short:
        with downloader.urlopen(Request(link.url)) as response:
            try:
                resolved = parse_share_link(response.url)
            except VideoError:
                raise VideoError(
                    "unavailable", "El enlace corto no abrió un video público. Copia un enlace nuevo desde la publicación.", 422,
                ) from None
        if resolved.platform != link.platform or resolved.short:
            raise VideoError("unavailable", "El enlace no abrió un video en esa plataforma.", 422)
        link = resolved

    info = downloader.extract_info(link.url, download=False)
    while info and info.get("_type") in {"playlist", "multi_video"}:
        info = next((entry for entry in info.get("entries", []) if entry), None)
    if not info or info.get("availability") in {"private", "premium_only", "subscriber_only", "needs_auth"}:
        raise VideoError("unavailable", "La publicación no está disponible como video público.", 422)
    return info


def extract(args, link):
    directory = Path(args["directory"])
    prior_bytes = 0

    def enforce_size(stats):
        current_bytes = max(stats.get("downloaded_bytes") or 0, stats.get("total_bytes") or 0)
        if current_bytes + prior_bytes > MAX_SOURCE_BYTES:
            raise VideoError("source_size", "El archivo de origen supera el límite de 160 MB.", 422)

    options = {
        "allowed_extractors": EXTRACTORS[link.platform],
        "quiet": True, "no_warnings": True, "noprogress": True, "cachedir": False,
        "playlist_items": "1", "noplaylist": True, "ignore_no_formats_error": True,
        "socket_timeout": 9, "retries": 0, "extractor_retries": 0, "fragment_retries": 1,
        "skip_unavailable_fragments": False, "max_filesize": MAX_SOURCE_BYTES,
        "hls_prefer_native": True, "fixup": "never", "proxy": "",
        "ffmpeg_location": str(directory / "disabled-during-network-access"),
        "js_runtimes": {"node": {"path": node_executable()}}, "remote_components": set(),
        "progress_hooks": [enforce_size],
    }
    with SafeDownloader(options) as downloader:
        info = get_public_info(downloader, link)
        if not info.get("duration") and not info.get("is_live"):
            info["duration"] = probe_duration(downloader, info)
        duration, interval = media_times(info, args.get("interval"), args["download"])
        title = re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", " ", info.get("title") or "")
        result = {
            "title": title.strip()[:180] or f"Video de {PLATFORM_NAMES[link.platform]}",
            "duration": duration,
            "platform": PLATFORM_NAMES[link.platform],
        }
        videos, audio = available_sources(info.get("formats") or [info], info["duration"], link.platform)
        qualities = available_qualities(videos, audio)
        if not any(qualities.values()):
            raise VideoError("no_format", "La red no entregó un formato disponible dentro del límite.", 422)
        if not args["download"]:
            return {**result, "formats": qualities}

        output_format = args.get("format", "mp4")
        quality = args.get("quality")
        choices = qualities[output_format]
        if not choices:
            message = (
                "Este video no tiene una pista de audio disponible." if output_format == "mp3"
                else "El video no está disponible en MP4."
            )
            raise VideoError("unavailable_format", message, 422)
        if quality is None:
            # Preserve the 720p automatic cap for callers that omit the resolution.
            quality = choices[0]
            if output_format == "mp4" and quality is not None:
                quality = next(level for level in choices if level <= 720)
        elif quality not in choices:
            raise VideoError("unavailable_quality", "Esa calidad ya no está disponible. Vuelve a buscar el video.", 422)

        selected = select_sources(videos, audio, output_format, quality, info["duration"])
        for name, fmt in selected:
            target = directory / name
            source = {
                **fmt, "id": info["id"], "extractor_key": info["extractor_key"],
                "http_headers": {**(info.get("http_headers") or {}), **(fmt.get("http_headers") or {})},
            }
            finished, _ = downloader.dl(str(target), source)
            if not finished or not target.is_file():
                raise VideoError("unavailable", "La plataforma no entregó el archivo de origen completo.", 422)
            prior_bytes += target.stat().st_size
            if prior_bytes > MAX_SOURCE_BYTES:
                raise VideoError("source_size", "El archivo de origen supera el límite de 160 MB.", 422)
        return {
            **result, "interval": interval, "separate_audio": len(selected) > 1,
            "format": output_format, "quality": quality,
        }


def upstream_video_error(platform, error):
    if platform != "youtube":
        return VideoError("unavailable", "La plataforma no entregó un video público accesible desde este servidor.", 422)

    message = str(error).casefold().replace("’", "'")
    if any(text in message for text in (
        "google traffic verification", "confirm you're not a bot", "confirm you are not a bot", "unusual traffic",
    )):
        return VideoError(
            "youtube_verification_required",
            "YouTube pide verificar la conexión del servidor. Esto puede ocurrir con videos públicos.",
            422,
        )
    if "confirm your age" in message or "age restricted" in message:
        return VideoError("youtube_age_restricted", "YouTube requiere verificar la edad para acceder a este video.", 422)
    if "private video" in message or "this video is private" in message:
        return VideoError("youtube_private", "YouTube indicó que este video es privado.", 422)
    if "google sign-in" in message:
        return VideoError("youtube_sign_in_required", "YouTube pide iniciar sesión desde el servidor para acceder a esta solicitud.", 422)
    if "google consent" in message:
        return VideoError("youtube_consent_required", "YouTube pide una confirmación de privacidad en la conexión del servidor.", 422)
    blocked_host = re.search(r"media url outside the allowed https hosts(?: \[([a-z0-9.-]+)\])?", message)
    if blocked_host:
        target = f" ({blocked_host[1]})" if blocked_host[1] else ""
        return VideoError(
            "youtube_redirect_blocked", f"YouTube redirigió la consulta fuera de los dominios permitidos por Recorte{target}.", 422,
        )
    status = re.search(r"\bhttp (?:error|status)\s*:?\s*(401|403|429)\b", message)
    if status:
        return VideoError(
            "youtube_http_rejection",
            f"YouTube rechazó la solicitud del servidor (HTTP {status[1]}). El video puede seguir disponible en YouTube.",
            422,
        )
    return VideoError(
        "youtube_unavailable",
        "YouTube no entregó el video a este servidor. El enlace puede seguir disponible en YouTube.",
        422,
    )


def main():
    try:
        args = json.load(sys.stdin)
        link = parse_share_link(args["url"])
        result = extract(args, link)
        response = {"ok": True, "data": result}
    except (DownloadError, RequestError) as failure:
        error = upstream_video_error(link.platform, failure)
        response = {"ok": False, "error": error.code, "status": error.status, "message": str(error)}
    except VideoError as error:
        response = {"ok": False, "error": error.code, "status": error.status, "message": str(error)}
    print(json.dumps(response, ensure_ascii=True))


if __name__ == "__main__":
    main()
