import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from anyio import CapacityLimiter, WouldBlock, open_file, to_thread
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect

from video_service import (
    MEDIA_TYPES, VideoError, download_disposition, parse_share_link,
    requested_export, requested_interval, run_worker, transcode,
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


async def read_payload(request):
    origin = request.headers.get("origin")
    cross_site = request.headers.get("sec-fetch-site") == "cross-site"
    if (origin is not None or cross_site) and origin not in FRONTEND_ORIGINS:
        raise VideoError("origin_not_allowed", "Este dominio no está autorizado para usar Recorte.", 403)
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
        path, size, disposition = await to_thread.run_sync(
            prepare_video, link, Path(temporary.name), interval, output_format, quality,
        )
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
    allow_headers=["Content-Type"],
    expose_headers=["Content-Disposition", "X-Video-Length"],
)
