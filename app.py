import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

from anyio import CapacityLimiter, WouldBlock, fail_after, open_file, to_thread
from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect

from video_service import (
    MAX_UPLOAD_BYTES, MEDIA_TYPES, VideoError, download_disposition, media_times, parse_share_link,
    requested_export, requested_interval, run_worker, transcode, uploaded_mp4_duration, valid_media_header,
)


def configured_origins():
    local = "http://127.0.0.1:4173,http://localhost:4173"
    raw = os.environ.get("FRONTEND_ORIGINS", "" if os.environ.get("RENDER") else local)
    origins = []
    for value in raw.split(","):
        origin = value.strip().rstrip("/")
        if not origin:
            continue
        parts = urlsplit(origin)
        local_http = not os.environ.get("RENDER") and parts.scheme == "http" and parts.hostname in {
            "127.0.0.1", "localhost",
        }
        if (
            (parts.scheme != "https" and not local_http) or not parts.hostname
            or parts.username is not None or parts.password is not None
            or origin != f"{parts.scheme}://{parts.netloc}" or "*" in origin
        ):
            raise ValueError("FRONTEND_ORIGINS debe contener URLs de origen completas, separadas por comas.")
        origins.append(origin)
    return origins


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
FRONTEND_ORIGINS = configured_origins()
inspect_slots = CapacityLimiter(3)
download_slots = CapacityLimiter(1)
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
DOWNLOAD_HEADERS = {"Cache-Control": "no-store"}


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    if request.url.path.startswith("/api/"):
        response.headers.update(DOWNLOAD_HEADERS)
    return response


@app.exception_handler(VideoError)
async def report_video_error(request, error):
    return JSONResponse({"error": error.code, "message": str(error)}, status_code=error.status)


def require_frontend_origin(request):
    origin = request.headers.get("origin")
    cross_site = request.headers.get("sec-fetch-site") == "cross-site"
    if (origin is not None or cross_site) and origin not in FRONTEND_ORIGINS:
        raise VideoError("origin_not_allowed", "Este dominio no está autorizado para usar Recorte.", 403)


async def read_payload(request):
    require_frontend_origin(request)
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != "application/json":
        raise VideoError("invalid_request", "Envía la solicitud desde la página.")
    body = bytearray()
    try:
        async for part in request.stream():
            if len(body) + len(part) > 4096:
                raise VideoError("invalid_request", "El enlace es demasiado largo.")
            body.extend(part)
        payload = json.loads(body)
    except (ValueError, ClientDisconnect):
        raise VideoError("invalid_request", "La solicitud no tiene un formato válido.") from None
    if not isinstance(payload, dict):
        raise VideoError("invalid_request", "La solicitud no tiene un formato válido.")
    return payload


def claim_slot(limiter, borrower=None):
    try:
        if borrower is None:
            limiter.acquire_nowait()
        else:
            limiter.acquire_on_behalf_of_nowait(borrower)
    except WouldBlock:
        raise VideoError("busy", "Hay otra solicitud en curso. Intenta nuevamente en unos segundos.", 503) from None


@app.get("/health")
async def health():
    headers = dict(DOWNLOAD_HEADERS)
    revision = os.environ.get("RENDER_GIT_COMMIT", "")
    if re.fullmatch(r"[0-9a-f]{40}", revision):
        headers["X-Recorte-Revision"] = revision[:12]
    return JSONResponse({"status": "ok"}, headers=headers)


@app.post("/api/inspect")
async def inspect_video(request: Request):
    payload = await read_payload(request)
    link = parse_share_link(payload.get("url"))
    claim_slot(inspect_slots)
    try:
        with TemporaryDirectory(prefix="recorte-") as directory:
            return await to_thread.run_sync(run_worker, link, Path(directory))
    finally:
        inspect_slots.release()


def prepare_video(link, directory, interval, output_format, quality):
    metadata = run_worker(
        link, directory, interval, download=True, output_format=output_format, quality=quality,
    )
    path, size = transcode(directory, metadata)
    return path, size, download_disposition(metadata["title"], output_format)


@app.post("/api/download")
async def download_video(request: Request):
    payload = await read_payload(request)
    link = parse_share_link(payload.get("url"))
    interval = requested_interval(payload)
    output_format, quality = requested_export(payload)

    async def prepare(directory):
        return await to_thread.run_sync(prepare_video, link, directory, interval, output_format, quality)

    return await stream_export(prepare, output_format)


async def receive_mp4(request, path):
    total = 0
    header = b""
    try:
        with fail_after(120):
            async with await open_file(path, "wb") as file:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES:
                        raise VideoError("upload_too_large", "El archivo MP4 puede pesar hasta 80 MB.", 413)
                    if len(header) < 8:
                        header += chunk[:8 - len(header)]
                        if len(header) == 8 and not valid_media_header(header, "mp4"):
                            raise VideoError("invalid_upload", "Selecciona un archivo MP4 válido.", 422)
                    await file.write(chunk)
    except TimeoutError:
        raise VideoError("upload_timeout", "El archivo tardó demasiado en llegar a Render.", 408) from None
    except ClientDisconnect:
        raise VideoError("upload_interrupted", "La carga del archivo se interrumpió.", 400) from None
    if len(header) < 8:
        raise VideoError("invalid_upload", "Selecciona un archivo MP4 válido.", 422)


def prepare_uploaded_video(path, title, interval, output_format, quality):
    duration = uploaded_mp4_duration(path)
    _, times = media_times({"duration": duration}, interval, download=True)
    metadata = {"interval": times, "format": output_format, "quality": quality, "separate_audio": False}
    result, size = transcode(path.parent, metadata, uploaded_mp4=True)
    return result, size, download_disposition(title, output_format)


@app.post("/api/convert-file")
async def convert_file(
    request: Request,
    output_format: str = Query("mp4", alias="format"),
    quality: int | None = None,
    start: float | None = None,
    end: float | None = None,
):
    require_frontend_origin(request)
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/octet-stream":
        raise VideoError("invalid_upload", "Envía el archivo MP4 desde la página.")
    length = request.headers.get("content-length")
    if length is not None and (len(length) > 12 or not length.isascii() or not length.isdecimal()):
        raise VideoError("invalid_upload", "El tamaño indicado para el archivo no es válido.")
    if length is not None and int(length) > MAX_UPLOAD_BYTES:
        raise VideoError("upload_too_large", "El archivo MP4 puede pesar hasta 80 MB.", 413)
    interval = requested_interval({"start": start, "end": end})
    output_format, quality = requested_export({"format": output_format, "quality": quality})
    title = unquote(request.headers.get("x-recorte-filename", "")[:2048])
    if title.lower().endswith((".mp4", ".m4v")):
        title = title[:-4]

    async def prepare(directory):
        path = directory / ("audio.source" if output_format == "mp3" else "video.source")
        await receive_mp4(request, path)
        return await to_thread.run_sync(prepare_uploaded_video, path, title, interval, output_format, quality)

    return await stream_export(prepare, output_format)


async def stream_export(prepare, output_format):
    lease = object()
    claim_slot(download_slots, lease)
    temporary = None

    async def cleanup():
        nonlocal temporary
        if temporary is None:
            return
        work, temporary = temporary, None
        try:
            work.cleanup()
        finally:
            download_slots.release_on_behalf_of(lease)

    try:
        temporary = TemporaryDirectory(prefix="recorte-")
        path, size, disposition = await prepare(Path(temporary.name))
    except BaseException:
        if temporary is None:
            download_slots.release_on_behalf_of(lease)
        else:
            await cleanup()
        raise

    async def chunks():
        try:
            async with await open_file(path, "rb") as video:
                while block := await video.read(256 * 1024):
                    yield block
        finally:
            await cleanup()

    return StreamingResponse(chunks(), media_type=MEDIA_TYPES[output_format], background=BackgroundTask(cleanup), headers={
        "Content-Disposition": disposition,
        "X-Video-Length": str(size),
    })


app.add_middleware(
    CORSMiddleware,
    allow_origins=FRONTEND_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Recorte-Filename"],
    expose_headers=["Content-Disposition", "X-Video-Length"],
)
