import asyncio
import base64
import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import httpx
from mutagen import File, MutagenError
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, ID3NoHeaderError, PictureType
from mutagen.mp4 import MP4, MP4Cover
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
    mime: str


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
                    data = bytes(buffer)
                    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
                        return Cover(data, "image/jpeg")
                    if data.startswith(b"\x89PNG\r\n\x1a\n") and b"IEND" in data[-12:]:
                        return Cover(data, "image/png")
        except httpx.HTTPError:
            log.warning("Could not download album artwork from %s", httpx.URL(url).host)
    return None


def front_picture(cover: Cover) -> Picture:
    picture = Picture()
    picture.type = PictureType.COVER_FRONT
    picture.desc = "Cover"
    picture.mime = cover.mime
    picture.data = cover.data
    return picture


def set_id3_cover(tags: ID3, cover: Cover) -> None:
    for key in list(tags):
        if isinstance(tags[key], APIC) and tags[key].type == PictureType.COVER_FRONT:
            del tags[key]
    description = "Cover"
    while f"APIC:{description}" in tags:
        description += " "
    tags.add(
        APIC(
            encoding=3,
            mime=cover.mime,
            type=PictureType.COVER_FRONT,
            desc=description,
            data=cover.data,
        )
    )


def embed_cover(path: Path, extension: str, cover: Cover) -> None:
    if extension in {"mp3", "mpeg"}:
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        set_id3_cover(tags, cover)
        tags.save(path)
    elif extension == "flac":
        audio = FLAC(path)
        other_pictures = [
            picture
            for picture in audio.pictures
            if picture.type != PictureType.COVER_FRONT
        ]
        audio.clear_pictures()
        for picture in other_pictures:
            audio.add_picture(picture)
        audio.add_picture(front_picture(cover))
        audio.save()
    elif extension in {"m4a", "mp4", "m4b"}:
        audio = MP4(path)
        if audio.tags is None:
            audio.add_tags()
        image_format = (
            MP4Cover.FORMAT_PNG if cover.mime == "image/png" else MP4Cover.FORMAT_JPEG
        )
        audio["covr"] = [MP4Cover(cover.data, imageformat=image_format)]
        audio.save()
    elif extension in {"wav", "wave"}:
        audio = WAVE(path)
        if audio.tags is None:
            audio.add_tags()
        set_id3_cover(audio.tags, cover)
        audio.save()
    else:
        audio = File(path, options=[OggVorbis, OggOpus, OggFLAC, OggSpeex])
        if audio is None:
            raise MutagenError("unrecognized Ogg stream")
        other_pictures = []
        for value in audio.get("metadata_block_picture", []):
            try:
                if (
                    Picture(base64.b64decode(value, validate=True)).type
                    == PictureType.COVER_FRONT
                ):
                    continue
            except (MutagenError, ValueError):
                pass
            other_pictures.append(value)
        picture = base64.b64encode(front_picture(cover).write()).decode("ascii")
        audio["metadata_block_picture"] = [picture, *other_pictures]
        audio.save()


def has_front_cover(entry: Entry) -> bool:
    path, extension = entry.path, entry.track.extension
    try:
        if extension in {"mp3", "mpeg"}:
            pictures = ID3(path).getall("APIC")
        elif extension == "flac":
            pictures = FLAC(path).pictures
        elif extension in {"m4a", "mp4", "m4b"}:
            return bool((MP4(path).tags or {}).get("covr"))
        elif extension in {"wav", "wave"}:
            tags = WAVE(path).tags
            pictures = tags.getall("APIC") if tags is not None else []
        else:
            audio = File(path, options=[OggVorbis, OggOpus, OggFLAC, OggSpeex])
            for value in audio.get("metadata_block_picture", []) if audio else ():
                try:
                    picture = Picture(base64.b64decode(value, validate=True))
                    if picture.type == PictureType.COVER_FRONT:
                        return True
                except (MutagenError, ValueError):
                    continue
            return False
        return any(picture.type == PictureType.COVER_FRONT for picture in pictures)
    except MutagenError:
        return False


def stage_cover(entry: Entry, cover: Cover) -> str:
    temp = entry.staged_artwork
    try:
        shutil.copyfile(entry.path, temp)
        embed_cover(temp, entry.track.extension, cover)
        shutil.copymode(entry.path, temp)
        with temp.open("rb") as file:
            os.fsync(file.fileno())
            return file_revision(os.fstat(file.fileno()))
    except (MutagenError, OSError, ValueError):
        temp.unlink(missing_ok=True)
        raise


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

    def publish(self, entry: Entry, revision: str) -> None:
        staged = entry.staged_artwork
        if staged.is_file() and file_revision(staged.stat()) == revision:
            staged.replace(entry.path)
            # Persist the rename before committing the corresponding SQLite size.
            if hasattr(os, "O_DIRECTORY"):
                fd = os.open(entry.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        archived = entry.path.stat()
        if file_revision(archived) == revision:
            self.index.finish_artworks([(entry.token, archived.st_size)])
        elif archived.st_size == entry.size:
            # A lost staging file leaves the original audio valid.
            self.index.finish_artworks([(entry.token, None)])
        else:
            raise OSError("artwork publication cannot be recovered")

    async def add_cover(self, token: str) -> None:
        entry = self.index.by_token(token)
        if entry is None or entry.artwork_checked or entry.legacy_stream.is_file():
            return
        if entry.pending_artwork is not None:
            self.publish(entry, entry.pending_artwork)
            return
        if not entry.path.is_file() or entry.path.stat().st_size != entry.size:
            return

        entry.staged_artwork.unlink(missing_ok=True)
        urls = cover_urls(entry)
        if not urls or await asyncio.to_thread(has_front_cover, entry):
            self.index.finish_artworks([(entry.token, None)])
            return
        cover = await fetch_cover(self.client, urls)
        if cover is None:
            self.index.finish_artworks([(entry.token, None)])
            return

        stage = asyncio.create_task(asyncio.to_thread(stage_cover, entry, cover))
        try:
            revision = await asyncio.shield(stage)
        except asyncio.CancelledError:
            await asyncio.gather(stage, return_exceptions=True)
            entry.staged_artwork.unlink(missing_ok=True)
            raise
        except (MutagenError, ValueError):
            self.index.finish_artworks([(entry.token, None)])
            return
        try:
            self.index.stage_artwork(entry.token, revision)
        except SQLAlchemyError:
            entry.staged_artwork.unlink(missing_ok=True)
            raise
        # No await between publishing the replacement and updating the index.
        self.publish(entry, revision)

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
