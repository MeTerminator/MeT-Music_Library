import asyncio
import base64
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import httpx
from mutagen import File, MutagenError
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, PictureType
from mutagen.mp4 import MP4
from mutagen.oggflac import OggFLAC
from mutagen.oggopus import OggOpus
from mutagen.oggspeex import OggSpeex
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE

from sqlalchemy.exc import SQLAlchemyError

from index import Entry, Index, file_revision
from media import EMBED_FORMATS

log = logging.getLogger(__name__)
MAX_COVER_BYTES = 8 * 1024 * 1024
QQ_ALBUM_ID = re.compile(r"[A-Za-z0-9_]{1,64}")


@dataclass(frozen=True)
class Cover:
    data: bytes
    extension: str


IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def image_cover(data: bytes) -> Cover | None:
    if not data or len(data) > MAX_COVER_BYTES:
        return None
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return Cover(data, ".jpg")
    if data.startswith(b"\x89PNG\r\n\x1a\n") and b"IEND" in data[-12:]:
        return Cover(data, ".png")
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return Cover(data, ".webp")
    if data.startswith((b"GIF87a", b"GIF89a")) and data.endswith(b";"):
        return Cover(data, ".gif")
    return None


def cover_urls(entry: Entry) -> list[str]:
    album = entry.track.info.get("album")
    if not isinstance(album, dict):
        return []
    if entry.track.platform == "qq":
        ids = (album.get("pmid"), album.get("mid"))
        return [
            f"https://y.qq.com/music/photo_new/T002R800x800M000{value}.jpg"
            for value in dict.fromkeys(
                value
                for value in ids
                if isinstance(value, str) and QQ_ALBUM_ID.fullmatch(value)
            )
        ]

    value = album.get("picUrl")
    if not isinstance(value, str):
        return []
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        return []
    if (
        url.scheme in {"http", "https"}
        and url.host.endswith(".music.126.net")
        and url.port is None
        and not url.userinfo
    ):
        return [str(url.copy_with(scheme="https"))]
    return []


async def fetch_cover(client: httpx.AsyncClient, urls: list[str]) -> Cover | None:
    for url in urls:
        try:
            async with client.stream(
                "GET", url, follow_redirects=False, timeout=8
            ) as response:
                if response.status_code != 200:
                    continue
                buffer = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(buffer) + len(chunk) > MAX_COVER_BYTES:
                        break
                    buffer.extend(chunk)
                else:
                    if cover := image_cover(bytes(buffer)):
                        return cover
        except httpx.HTTPError:
            log.warning("Could not download album artwork from %s", httpx.URL(url).host)
    return None


def embedded_cover(path: Path, extension: str) -> Cover | None:
    try:
        if extension in {"mp3", "mpeg"}:
            pictures = ID3(path).getall("APIC")
        elif extension == "flac":
            pictures = FLAC(path).pictures
        elif extension in {"m4a", "mp4", "m4b"}:
            return next(
                (
                    cover
                    for data in (MP4(path).tags or {}).get("covr", [])
                    if (cover := image_cover(bytes(data))) is not None
                ),
                None,
            )
        elif extension in {"wav", "wave"}:
            tags = WAVE(path).tags
            pictures = tags.getall("APIC") if tags else []
        else:
            audio = File(path, options=[OggVorbis, OggOpus, OggFLAC, OggSpeex])
            pictures = []
            for value in audio.get("metadata_block_picture", []) if audio else ():
                try:
                    pictures.append(Picture(base64.b64decode(value, validate=True)))
                except (MutagenError, ValueError):
                    continue
        return next(
            (
                cover
                for picture in pictures
                if picture.type == PictureType.COVER_FRONT
                and (cover := image_cover(bytes(picture.data))) is not None
            ),
            None,
        )
    except MutagenError:
        return None


def save_cover(entry: Entry, cover: Cover) -> Path:
    target = entry.cover_path(cover.extension)
    fd, temp = tempfile.mkstemp(prefix=".cover-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(cover.data)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temp, entry.path.stat().st_mode & 0o666)
        try:
            os.link(temp, target)
        except FileExistsError:
            pass
    finally:
        Path(temp).unlink(missing_ok=True)
    return target


class Artwork:
    def __init__(self, client: httpx.AsyncClient, index: Index):
        self.client = client
        self.index = index
        self.pending: asyncio.Queue[str] = asyncio.Queue()
        self.queued: set[str] = set()
        self.worker = asyncio.create_task(self.run())

    def enqueue(self, entry: Entry) -> None:
        if (
            entry.track.extension in EMBED_FORMATS
            and not entry.artwork_checked
            and not entry.legacy_stream.is_file()
            and entry.token not in self.queued
        ):
            self.queued.add(entry.token)
            self.pending.put_nowait(entry.token)

    async def add_cover(self, token: str) -> None:
        entry = self.index.by_token(token)
        if entry is None or entry.artwork_checked or entry.legacy_stream.is_file():
            return
        try:
            current = entry.path.stat()
        except FileNotFoundError:
            return
        revision = file_revision(current)
        if current.st_size != entry.size and revision != entry.pending_artwork:
            return

        staged = entry.staged_artwork
        image_path = (
            staged if entry.pending_artwork and staged.is_file() else entry.path
        )
        cover = None
        if not any(entry.cover_path(ext).is_file() for ext in IMAGE_SUFFIXES):
            cover = await asyncio.to_thread(
                embedded_cover, image_path, entry.track.extension
            )
            if cover is None:
                cover = await fetch_cover(self.client, cover_urls(entry))
        if (
            self.index.by_token(token) is None
            or file_revision(entry.path.stat()) != revision
        ):
            return
        if cover is not None:
            save_cover(entry, cover)
        fixed_size = current.st_size if revision == entry.pending_artwork else None
        self.index.finish_artworks([(entry.token, fixed_size)])
        staged.unlink(missing_ok=True)

    async def run(self) -> None:
        while True:
            token = await self.pending.get()
            try:
                await self.add_cover(token)
            except (OSError, SQLAlchemyError, ValueError) as error:
                log.warning(
                    "Could not save artwork for %s (%s)", token, type(error).__name__
                )
            finally:
                self.queued.discard(token)
                self.pending.task_done()

    async def close(self) -> None:
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)
