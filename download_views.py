import asyncio
import logging
import os
import re
import time
from pathlib import Path

IDLE_SECONDS = 3600
CLEANUP_SECONDS = 300
TOKEN = re.compile(r"[0-9a-f]{32}")
log = logging.getLogger(__name__)


class DownloadViews:
    """Keep the original bytes reachable for previously issued downloading URLs."""

    def __init__(self, data_dir: Path):
        self.root = data_dir / ".downloading"
        self.worker = asyncio.create_task(self.clean_periodically())

    def retain(self, token: str, source: Path) -> None:
        destination = self.root / token
        self.root.mkdir(exist_ok=True)
        try:
            os.link(source, destination)
        except FileExistsError:
            if not source.samefile(destination):
                raise OSError("download version no longer matches the retained file")
        stat = destination.stat()
        os.utime(destination, ns=(time.time_ns(), stat.st_mtime_ns))

    def get(self, token: str) -> Path | None:
        path = self.root / token
        try:
            stat = path.stat()
            now = time.time_ns()
            if now - stat.st_atime_ns > IDLE_SECONDS * 1_000_000_000:
                path.unlink()
                return None
            os.utime(path, ns=(now, stat.st_mtime_ns))
        except FileNotFoundError:
            return None
        return path

    def clean(self) -> None:
        if not self.root.is_dir():
            return
        cutoff = time.time() - IDLE_SECONDS
        for path in self.root.iterdir():
            if (
                TOKEN.fullmatch(path.name)
                and path.is_file()
                and path.stat().st_atime < cutoff
            ):
                path.unlink(missing_ok=True)
        if not any(self.root.iterdir()):
            self.root.rmdir()

    async def clean_periodically(self) -> None:
        while True:
            try:
                self.clean()
            except OSError as error:
                log.warning("Could not clean downloading audio links: %s", error)
            await asyncio.sleep(CLEANUP_SECONDS)

    async def close(self) -> None:
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)
