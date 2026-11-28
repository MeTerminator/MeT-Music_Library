import asyncio
import base64
import filecmp
import logging
import os
import re
import shutil
import tempfile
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

from index import Entry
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


def temp_path(directory: Path) -> Path:
    fd, name = tempfile.mkstemp(dir=directory, prefix=".artwork-")
    os.close(fd)
    return Path(name)


def retain_original(entry: Entry) -> None:
    raw = entry.stream_path
    if raw.is_file():
        return
    raw.parent.mkdir(exist_ok=True)
    try:
        os.link(entry.path, raw)
    except OSError:
        # The cache may be on a filesystem without hard links.
        temp = temp_path(raw.parent)
        try:
            shutil.copyfile(entry.path, temp)
            temp.replace(raw)
        finally:
            temp.unlink(missing_ok=True)


def stage_cover(entry: Entry, cover: Cover) -> Path:
    temp = temp_path(entry.path.parent)
    try:
        shutil.copyfile(entry.path, temp)
        embed_cover(temp, entry.track.extension, cover)
        shutil.copymode(entry.path, temp)
        retain_original(entry)
    except (MutagenError, OSError, ValueError):
        temp.unlink(missing_ok=True)
        raise
    return temp


class Artwork:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.pending: asyncio.Queue[Entry] = asyncio.Queue()
        self.worker = asyncio.create_task(self.run())

    def enqueue(self, entry: Entry) -> None:
        if entry.track.extension in EMBED_FORMATS:
            self.pending.put_nowait(entry)

    async def add_cover(self, entry: Entry) -> None:
        if not entry.path.is_file() or entry.playback_path.stat().st_size != entry.size:
            return
        if entry.stream_path.is_file() and not entry.stream_path.samefile(entry.path):
            same_bytes = await asyncio.to_thread(
                filecmp.cmp, entry.stream_path, entry.path, False
            )
            if not same_bytes:
                return  # The archive already contains a different, tagged representation.
        cover = await fetch_cover(self.client, cover_urls(entry))
        if cover is None:
            return

        stage = asyncio.create_task(asyncio.to_thread(stage_cover, entry, cover))
        try:
            temp = await asyncio.shield(stage)
        except asyncio.CancelledError:
            (result,) = await asyncio.gather(stage, return_exceptions=True)
            if isinstance(result, Path):
                result.unlink(missing_ok=True)
            raise
        try:
            # Publish on the server event loop, after the original is available at stream_path.
            temp.replace(entry.path)
        finally:
            temp.unlink(missing_ok=True)

    async def run(self) -> None:
        while True:
            entry = await self.pending.get()
            try:
                await self.add_cover(entry)
            except (MutagenError, OSError, ValueError) as error:
                log.warning(
                    "Could not save artwork for %s (%s)",
                    entry.track.mid,
                    type(error).__name__,
                )
            finally:
                self.pending.task_done()

    async def close(self) -> None:
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)
