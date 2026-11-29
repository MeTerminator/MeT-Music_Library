import os
import re
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import APIRouter, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.datastructures import URL

from cache import CHUNK, Library
from config import Config
from contracts import PlaybackRequest, PlaybackResponse
from index import Entry, file_revision
from media import SourceError

BYTE_RANGE = re.compile(r"bytes=([0-9]{0,19})-([0-9]{0,19})", re.I)


def select_range(value: str | None, size: int) -> tuple[int, int, bool]:
    # Ignore unsupported units and multiple-range requests; browsers use a single range for playback.
    if value is None or "," in value or not value.lower().startswith("bytes="):
        return 0, size, False
    match = BYTE_RANGE.fullmatch(value)
    if not match or not any(match.groups()):
        raise ValueError("invalid byte range")
    first, last = match.groups()
    if not first:
        count = int(last)
        if not count:
            raise ValueError("invalid suffix range")
        return max(0, size - count), size, True
    start = int(first)
    stop = min(size, int(last) + 1) if last else size
    if start >= stop:
        raise ValueError("unsatisfiable byte range")
    return start, stop, True


def create_app(
    config: Config, *, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(
            transport=transport,
            follow_redirects=True,
            timeout=httpx.Timeout(15, connect=5),
        ) as client:
            app.state.library = Library(config, client)
            try:
                yield
            finally:
                await app.state.library.close()

    app = FastAPI(title="MeT-Music Library", version="0.1.0", lifespan=lifespan)
    origins = os.environ.get("MET_MUSIC_LIBRARY_CORS_ORIGINS", "*")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            origin.strip() for origin in origins.split(",") if origin.strip()
        ],
        allow_methods=["*"],
        allow_private_network=True,
        allow_headers=["*"],
        expose_headers=["Accept-Ranges", "Content-Range", "ETag"],
    )

    routes = APIRouter(prefix=config.prefix)

    def audio_url(request: Request, entry: Entry) -> URL:
        url = request.url_for(
            "library_audio", token=entry.token, extension=entry.track.extension
        )
        if not entry.complete:
            url = url.include_query_params(v="downloading")
        return url

    def recovery_redirect(request: Request, entry: Entry) -> Response:
        url = audio_url(request, entry).include_query_params(reload="1")
        return RedirectResponse(url, headers={"Cache-Control": "no-store"})

    @routes.post(
        "/playback",
        description="Resolve cached audio by song ID and platform.",
    )
    async def resolve_playback(
        body: PlaybackRequest, request: Request
    ) -> PlaybackResponse:
        library: Library = request.app.state.library
        entry = await library.lookup(body.platform, str(body.id))
        if entry is None:
            return {"use_local": False}
        resource = library.get_audio(entry.token)
        if resource is None:
            return {"use_local": False}
        entry, _ = resource
        url = audio_url(request, entry)
        quality = {
            "level": entry.track.level,
            "label": entry.track.label,
            "format": "m4a"
            if entry.track.extension == "m4b"
            else entry.track.extension,
        }
        return {
            "use_local": True,
            "url": str(url),
            "quality": quality,
        }

    @routes.api_route(
        "/audio/{token}.{extension}", methods=["GET", "HEAD"], include_in_schema=False
    )
    async def library_audio(
        token: str,
        extension: str,
        request: Request,
        range_header: Annotated[str | None, Header(alias="Range")] = None,
        if_range: Annotated[str | None, Header(alias="If-Range")] = None,
    ) -> Response:
        library: Library = request.app.state.library
        if not await library.ensure_storage():
            raise HTTPException(503, "Library storage temporarily unavailable")
        resource = library.get_audio(token)
        if resource is None:
            track = library.index.recovery_track(token, extension)
            if track is None:
                raise HTTPException(404, "Audio not found")
            replacement = await library.lookup(*track)
            resource = library.get_audio(replacement.token) if replacement else None
            if resource is None:
                raise HTTPException(
                    503, "Replacement audio not ready", headers={"Retry-After": "1"}
                )
            if resource[0].token != token:
                return recovery_redirect(request, resource[0])
        if resource[0].track.extension != extension:
            raise HTTPException(404, "Audio not found")
        entry, asset = resource
        path = entry.playback_path
        version = request.query_params.get("v")
        if version is None and not entry.complete:
            raise HTTPException(404, "Archived audio not ready")
        if version is not None:
            try:
                original = library.download_views.get(token)
                if original is None and version == "downloading":
                    if entry.artwork_changed:
                        return recovery_redirect(request, entry)
                if original is not None and (
                    version == "downloading"
                    or version == file_revision(original.stat())
                ):
                    path = original
            except FileNotFoundError as error:
                raise HTTPException(404, "Audio not found") from error
        try:
            stat = path.stat()
        except FileNotFoundError as error:
            raise HTTPException(404, "Audio not found") from error
        revision = file_revision(stat)
        size = entry.size if asset else stat.st_size
        etag = f'"{token}-{revision}"'
        stale = request.query_params.get("reload") == "1" or version not in (
            None,
            "downloading",
            revision,
        )
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-store",
            "Content-Type": entry.content_type,
            "ETag": etag,
        }
        if request.method == "HEAD" or (
            stale if if_range is None else if_range != etag
        ):
            range_header = None
        try:
            start, stop, partial = select_range(range_header, size)
        except ValueError:
            headers["Content-Range"] = f"bytes */{size}"
            return Response(status_code=416, headers=headers)
        headers["Content-Length"] = str(stop - start)
        if partial:
            headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
        status = 206 if partial else 200
        if request.method == "HEAD":
            return Response(status_code=status, headers=headers)

        # Keep one open inode for the entire response, even if the archive path is replaced during maintenance.
        try:
            file = path.open("rb")
        except FileNotFoundError as error:
            raise HTTPException(404, "Audio not found") from error
        try:
            first_available = await asset.readable(start, stop) if asset else stop
        except SourceError as error:
            file.close()
            raise HTTPException(
                502, "Upstream audio temporarily unavailable"
            ) from error
        except BaseException:
            file.close()
            raise

        async def stream():
            available = first_available
            offset = start
            with file:
                file.seek(start)
                while offset < stop:
                    chunk = file.read(min(CHUNK, available - offset))
                    if not chunk:
                        raise OSError("cached audio ended earlier than indexed")
                    yield chunk
                    offset += len(chunk)
                    if asset and offset == available and offset < stop:
                        available = await asset.readable(offset, stop)

        return StreamingResponse(
            stream(),
            status_code=status,
            headers=headers,
            background=BackgroundTask(file.close),
        )

    app.include_router(routes)
    return app


config = Config.load()
app = create_app(config)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=config.port, workers=1)
