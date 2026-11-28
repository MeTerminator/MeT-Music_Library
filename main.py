import os
import re
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from cache import CHUNK, Library
from config import Config
from contracts import PlaybackRequest, PlaybackResponse
from media import SourceError

DEFAULT_CORS_ORIGINS = (
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "https://music.met6.top:444",
)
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
    origins = os.environ.get(
        "MET_MUSIC_LIBRARY_CORS_ORIGINS", ",".join(DEFAULT_CORS_ORIGINS)
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            origin.strip() for origin in origins.split(",") if origin.strip()
        ],
        allow_methods=["POST", "GET", "HEAD"],
        allow_private_network=True,
        allow_headers=["Content-Type", "Range", "If-Range"],
        expose_headers=["Accept-Ranges", "Content-Range"],
    )

    @app.post(
        config.path,
        description="Resolve cached audio using a song mid and the library configuration.",
    )
    async def resolve_playback(
        body: PlaybackRequest, request: Request
    ) -> PlaybackResponse:
        library: Library = request.app.state.library
        entry = await library.lookup(body.mid)
        if entry is None:
            return {"use_local": False}
        quality = {
            "level": entry.track.level,
            "label": entry.track.label,
            "format": "m4a"
            if entry.track.extension == "m4b"
            else entry.track.extension,
        }
        return {
            "use_local": True,
            "url": str(
                request.url_for(
                    "library_audio", token=entry.token, extension=entry.track.extension
                )
            ),
            "quality": quality,
        }

    @app.api_route(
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
        resource = library.get_audio(token)
        if resource is None or resource[0].track.extension != extension:
            raise HTTPException(404, "Audio not found")
        entry, asset = resource
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-store",
            "Content-Type": entry.content_type,
        }
        if entry.etag:
            headers["ETag"] = entry.etag
        if request.method == "HEAD" or (
            if_range is not None and if_range != entry.etag
        ):
            range_header = None
        try:
            start, stop, partial = select_range(range_header, entry.size)
        except ValueError:
            headers["Content-Range"] = f"bytes */{entry.size}"
            return Response(status_code=416, headers=headers)
        headers["Content-Length"] = str(stop - start)
        if partial:
            headers["Content-Range"] = f"bytes {start}-{stop - 1}/{entry.size}"
        status = 206 if partial else 200
        if request.method == "HEAD":
            return Response(status_code=status, headers=headers)

        # Check the first byte before committing the HTTP status and range headers.
        try:
            first_available = await asset.readable(start, stop) if asset else stop
        except SourceError as error:
            raise HTTPException(
                502, "Upstream audio temporarily unavailable"
            ) from error

        async def stream():
            available = first_available
            offset = start
            while offset < stop:
                current = asset.entry if asset else entry
                path = (
                    current.playback_path if current.complete else current.partial_path
                )
                with path.open("rb") as file:
                    file.seek(offset)
                    chunk = file.read(min(CHUNK, available - offset))
                if not chunk:
                    raise OSError("cached audio ended earlier than indexed")
                yield chunk
                offset += len(chunk)
                if asset and offset == available and offset < stop:
                    available = await asset.readable(offset, stop)

        return StreamingResponse(stream(), status_code=status, headers=headers)

    return app


config = Config.load()
app = create_app(config)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=config.port, workers=1)
