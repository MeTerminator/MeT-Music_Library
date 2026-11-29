import asyncio
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, replace

import httpx
from sqlalchemy.exc import SQLAlchemyError

from artwork import Artwork
from config import Config
from contracts import SongPlatform
from download_views import DownloadViews
from index import Entry, Index, file_revision
from media import (
    CONTENT_RANGE,
    EMBED_FORMATS,
    Source,
    SourceError,
    resolve_source,
    strong_etag,
    validate_audio_response,
)

log = logging.getLogger(__name__)
SEGMENT = 1024 * 1024
CHUNK = 64 * 1024
FAILURES = (SourceError, httpx.HTTPError, OSError, SQLAlchemyError, ValueError)


@dataclass
class Transfer:
    start: int
    stop: int
    position: int
    task: asyncio.Task | None = None


def merge_spans(
    spans: list[tuple[int, int]], start: int, stop: int
) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for left, right in sorted([*spans, (start, stop)]):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
        else:
            merged.append((left, right))
    return merged


class Asset:
    def __init__(
        self,
        index: Index,
        entry: Entry,
        source: Source,
        client: httpx.AsyncClient,
        slots: asyncio.Semaphore,
        on_complete: Callable[[Entry], None],
    ):
        self.index = index
        self.entry = entry
        self.source = source
        self.client = client
        self.slots = slots
        self.on_complete = on_complete
        self.spans = index.spans(entry.token)
        self.transfers: list[Transfer] = []
        self.changed = asyncio.Event()
        self.error: Exception | None = None
        self.background: asyncio.Task | None = None

    def notify(self) -> None:
        changed, self.changed = self.changed, asyncio.Event()
        changed.set()

    def checkpoint(self, start: int, stop: int) -> None:
        with self.entry.partial_path.open("r+b") as file:
            os.fsync(file.fileno())
        spans = merge_spans(self.spans, start, stop)
        self.index.update_spans(self.entry.token, spans)
        self.spans = spans
        if spans == [(0, self.entry.size)]:
            self.entry.partial_path.replace(self.entry.path)
            self.entry = replace(self.entry, complete=True)
            self.index.finish(self.entry)
            self.on_complete(self.entry)

    def write(self, offset: int, chunk: bytes) -> None:
        with self.entry.partial_path.open("r+b") as file:
            file.seek(offset)
            file.write(chunk)

    async def receive(self, transfer: Transfer, response: httpx.Response) -> None:
        response.raise_for_status()
        validate_audio_response(response)
        if self.source.supports_range:
            match = CONTENT_RANGE.fullmatch(response.headers.get("content-range", ""))
            expected = (transfer.start, transfer.stop - 1, self.entry.size)
            if (
                response.status_code != 206
                or not match
                or tuple(map(int, match.groups())) != expected
            ):
                raise SourceError("upstream returned a different byte range")
            if self.source.etag and strong_etag(response) != self.source.etag:
                raise SourceError("upstream audio changed during download")
        elif response.status_code != 200:
            raise SourceError("upstream failed to serve the full audio file")

        written_until = transfer.position
        async for chunk in response.aiter_raw(CHUNK):
            stop = written_until + len(chunk)
            if stop > transfer.stop:
                raise SourceError("upstream returned more audio bytes than expected")
            self.write(written_until, chunk)
            written_until = stop
            # Publish the final chunk only after the response and its length are verified.
            if written_until < transfer.stop:
                transfer.position = written_until
                self.notify()
        if written_until != transfer.stop:
            raise SourceError("upstream audio ended before the requested range")
        self.checkpoint(transfer.start, transfer.stop)

    async def fetch(self, transfer: Transfer, response: httpx.Response | None) -> None:
        try:
            async with self.slots:
                if response is not None:
                    await self.receive(transfer, response)
                else:
                    headers = {
                        "Range": f"bytes={transfer.start}-{transfer.stop - 1}",
                        "Accept-Encoding": "identity",
                    }
                    if self.source.etag:
                        headers["If-Range"] = self.source.etag
                    async with self.client.stream(
                        "GET", self.source.url, headers=headers
                    ) as stream:
                        await self.receive(transfer, stream)
        except FAILURES as error:
            self.error = error
            log.warning(
                "Audio transfer failed for %s (%s)",
                self.entry.track.mid,
                type(error).__name__,
            )
        finally:
            self.transfers.remove(transfer)
            self.notify()
            if response is not None:
                await response.aclose()

    def start_transfer(
        self, start: int, stop: int, response: httpx.Response | None = None
    ) -> None:
        transfer = Transfer(start, stop, start)
        self.transfers.append(transfer)
        transfer.task = asyncio.create_task(self.fetch(transfer, response))

    async def readable(self, offset: int, stop: int) -> int:
        while True:
            if self.entry.complete:
                return stop
            next_start = min(stop, offset + SEGMENT)
            for start, end in self.spans:
                if start <= offset < end:
                    return min(stop, end)
                if offset < start:
                    next_start = min(next_start, start)
                    break
            if self.error:
                raise SourceError("audio transfer failed") from self.error
            for transfer in self.transfers:
                if transfer.start <= offset < transfer.stop:
                    if offset < transfer.position:
                        return min(stop, transfer.position)
                    break
                if offset < transfer.start:
                    next_start = min(next_start, transfer.start)
            else:
                self.start_transfer(offset, next_start)
            await self.changed.wait()

    async def download(self) -> None:
        position = 0
        try:
            while position < self.entry.size:
                position = await self.readable(position, self.entry.size)
        except SourceError:
            # The lookup for this song will try to resolve a fresh source on its next call.
            return

    async def stop(self) -> None:
        self.error = SourceError("audio transfer stopped")
        self.notify()
        tasks = [
            transfer.task for transfer in self.transfers if transfer.task is not None
        ]
        if self.background:
            tasks.append(self.background)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.source.initial_response is not None:
            await self.source.initial_response.aclose()


class Library:
    def __init__(self, config: Config, client: httpx.AsyncClient):
        self.config = config
        self.client = client
        self.index = Index(config.data_dir)
        self.storage_lock = asyncio.Lock()
        self.slots = asyncio.Semaphore(8)
        self.assets: dict[str, Asset] = {}
        self.resolving: dict[tuple[SongPlatform, str], asyncio.Task[Entry | None]] = {}
        self.download_views = DownloadViews(config.data_dir)
        self.artwork = Artwork(client, self.index)
        for entry in self.index.completed():
            self.artwork.enqueue(entry)

    async def ensure_storage(self) -> bool:
        if self.index.available():
            return True
        async with self.storage_lock:
            if self.index.available():
                return True
            await self.stop_cache_workers()
            self.index.close()
            try:
                self.index = Index(self.config.data_dir)
            except (OSError, SQLAlchemyError) as error:
                log.warning("Could not reopen the Library cache: %s", error)
                return False
            self.artwork = Artwork(self.client, self.index)
            for entry in self.index.completed():
                self.artwork.enqueue(entry)
            return True

    def complete_file(self, entry: Entry) -> Entry | None:
        if entry.pending_artwork is not None:
            try:
                stat = entry.path.stat()
            except FileNotFoundError:
                return None
            if file_revision(stat) == entry.pending_artwork and (
                stat.st_size != entry.size or not entry.artwork_changed
            ):
                # An older release already replaced the archive before updating SQLite.
                self.index.reconcile_artwork_size(entry.token, stat.st_size)
                entry = replace(
                    entry,
                    size=stat.st_size,
                    etag=None,
                    artwork_changed=True,
                )
        candidate = replace(entry, complete=True)
        try:
            if (
                not candidate.path.is_file()
                or candidate.playback_path.stat().st_size != entry.size
            ):
                return None
        except FileNotFoundError:
            return None
        if not entry.complete:
            if self.index.spans(entry.token) != [(0, entry.size)]:
                return None
            self.index.finish(entry)
            self.artwork.enqueue(candidate)
        return candidate

    async def prepare(
        self, platform: SongPlatform, song_id: str, previous: Entry | None
    ) -> Entry | None:
        source = None
        adopted = False
        try:
            if previous:
                if old := self.assets.pop(previous.token, None):
                    await old.stop()
                if previous.complete or not previous.partial_path.is_file():
                    self.index.discard(previous)
                    previous = None
            source = await resolve_source(
                self.client, platform, song_id, self.config.quality
            )
            reusable = (
                previous
                and source.etag
                and previous.etag == source.etag
                and previous.size == source.size
                and previous.track.level == source.track.level
                and previous.track.extension == source.track.extension
                and not previous.complete
                and previous.partial_path.is_file()
                and source.supports_range
            )
            if reusable:
                spans = self.index.spans(previous.token)
                reusable = (
                    not spans or spans[-1][1] <= previous.partial_path.stat().st_size
                )
            if reusable:
                entry = previous
            else:
                if previous:
                    self.index.discard(previous)
                entry = self.index.insert(source)
            asset = Asset(
                self.index, entry, source, self.client, self.slots, self.artwork.enqueue
            )
            if source.first_byte is not None and not asset.spans:
                asset.write(0, source.first_byte)
                asset.checkpoint(0, 1)
            if source.initial_response is not None:
                asset.start_transfer(0, entry.size, source.initial_response)
            adopted = True
            if not asset.entry.complete:
                self.assets[entry.token] = asset
                asset.background = asyncio.create_task(asset.download())
                asset.background.add_done_callback(
                    lambda _: self.release_complete(asset)
                )
            return asset.entry
        except (AttributeError, TypeError, *FAILURES) as error:
            log.warning(
                "Could not resolve audio for %s:%s (%s)",
                platform,
                song_id,
                type(error).__name__,
            )
            return None
        finally:
            if (
                source is not None
                and source.initial_response is not None
                and not adopted
            ):
                await source.initial_response.aclose()
            self.resolving.pop((platform, song_id), None)

    def release_complete(self, asset: Asset) -> None:
        if asset.entry.complete and self.assets.get(asset.entry.token) is asset:
            self.assets.pop(asset.entry.token, None)

    async def lookup(self, platform: SongPlatform, song_id: str) -> Entry | None:
        if not await self.ensure_storage():
            return None
        entry = self.index.lookup(platform, song_id, self.config.quality.lower())
        if entry is not None and entry.track.extension in EMBED_FORMATS:
            complete = self.complete_file(entry)
            if complete is not None:
                self.artwork.enqueue(complete)
                return complete
            asset = self.assets.get(entry.token)
            if asset and asset.error is None and entry.partial_path.is_file():
                return entry if self.config.realtime_playback else None

        key = (platform, song_id)
        task = self.resolving.get(key)
        if task is None:
            task = asyncio.create_task(self.prepare(platform, song_id, entry))
            self.resolving[key] = task
        if self.config.realtime_playback:
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
        return None

    def get_audio(self, token: str) -> tuple[Entry, Asset | None] | None:
        asset = self.assets.get(token)
        if (
            asset
            and not asset.entry.complete
            and asset.error is None
            and asset.entry.partial_path.is_file()
            and self.config.realtime_playback
        ):
            return asset.entry, asset
        entry = self.index.by_token(token)
        if (
            entry
            and entry.track.extension in EMBED_FORMATS
            and (complete := self.complete_file(entry))
        ):
            return complete, None
        return None

    async def stop_cache_workers(self) -> None:
        tasks = list(self.resolving.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for asset in list(self.assets.values()):
            await asset.stop()
        self.resolving.clear()
        self.assets.clear()
        await self.artwork.close()

    async def close(self) -> None:
        await self.stop_cache_workers()
        await self.download_views.close()
        self.index.close()
