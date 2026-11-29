import json
import sqlite3
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from datetime import date
from os import stat_result
from pathlib import Path

from sqlalchemy import (
    URL,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    select,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    sessionmaker,
)

from contracts import SongPlatform
from media import Source, Track


def file_revision(stat: stat_result) -> str:
    return f"{stat.st_dev:x}-{stat.st_ino:x}"


@dataclass(frozen=True)
class Entry:
    token: str
    track: Track
    path: Path
    size: int
    etag: str | None
    content_type: str
    complete: bool
    artwork_checked: bool = False
    artwork_changed: bool = False
    pending_artwork: str | None = None

    def cover_path(self, extension: str) -> Path:
        stem = self.track.cover_stem(self.path.stem)
        return self.path.with_name(stem + extension)

    @property
    def partial_path(self) -> Path:
        return self.path.with_name(self.path.name + ".part")

    @property
    def staged_artwork(self) -> Path:
        return self.path.with_name(f".artwork-{self.token}.part")

    @property
    def legacy_stream(self) -> Path:
        return self.path.parent.parent / ".streams" / self.token

    @property
    def playback_path(self) -> Path:
        if not self.complete:
            return self.partial_path
        if not self.artwork_checked and self.legacy_stream.is_file():
            return self.legacy_stream
        return self.path


class Base(DeclarativeBase):
    pass


class AudioRecord(Base):
    __tablename__ = "audio"
    __table_args__ = (UniqueConstraint("platform", "mid", "requested_quality"),)

    token: Mapped[str] = mapped_column(Text, primary_key=True)
    platform: Mapped[str] = mapped_column(Text)
    mid: Mapped[str] = mapped_column(Text)
    requested_quality: Mapped[str] = mapped_column(Text)
    track_metadata: Mapped[str] = mapped_column("metadata", Text)
    path: Mapped[str] = mapped_column(Text(collation="NOCASE"), unique=True)
    size: Mapped[int] = mapped_column(Integer)
    etag: Mapped[str | None] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(Text)
    complete: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    artwork: Mapped["ArtworkRecord | None"] = relationship(
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="joined",
    )
    spans: Mapped[list["SpanRecord"]] = relationship(
        cascade="all, delete-orphan",
        order_by="SpanRecord.start",
        passive_deletes=True,
    )


class SpanRecord(Base):
    __tablename__ = "span"

    token: Mapped[str] = mapped_column(
        Text, ForeignKey("audio.token", ondelete="CASCADE"), primary_key=True
    )
    start: Mapped[int] = mapped_column(Integer, primary_key=True)
    stop: Mapped[int] = mapped_column(Integer)


class ArtworkRecord(Base):
    __tablename__ = "artwork"

    token: Mapped[str] = mapped_column(
        Text, ForeignKey("audio.token", ondelete="CASCADE"), primary_key=True
    )
    pending_revision: Mapped[str | None] = mapped_column(Text)
    changed: Mapped[bool] = mapped_column(default=False)


class RetiredAudioRecord(Base):
    __tablename__ = "retired_audio"

    token: Mapped[str] = mapped_column(Text, primary_key=True)
    platform: Mapped[SongPlatform] = mapped_column(Text)
    mid: Mapped[str] = mapped_column(Text)
    extension: Mapped[str] = mapped_column(Text)


class Index:
    def __init__(self, root: Path):
        self.root = root
        self.path = root / "library.sqlite3"
        root.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(
            URL.create("sqlite+pysqlite", database=str(self.path))
        )

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection: sqlite3.Connection, _record) -> None:
            connection.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY, True)

        Base.metadata.create_all(self.engine)
        self.revision = file_revision(self.path.stat())
        self.sessions = sessionmaker(self.engine)

    def available(self) -> bool:
        try:
            return file_revision(self.path.stat()) == self.revision
        except FileNotFoundError:
            return False

    def _entry(self, row: AudioRecord) -> Entry:
        metadata = json.loads(row.track_metadata)
        metadata["artists"] = tuple(metadata["artists"])
        return Entry(
            row.token,
            Track(**metadata),
            self.root / row.path,
            row.size,
            row.etag,
            row.content_type,
            bool(row.complete),
            artwork_checked=row.artwork is not None
            and row.artwork.pending_revision is None,
            artwork_changed=bool(row.artwork and row.artwork.changed),
            pending_artwork=row.artwork.pending_revision if row.artwork else None,
        )

    def lookup(self, platform: str, mid: str, quality: str) -> Entry | None:
        with self.sessions() as session:
            row = session.scalars(
                select(AudioRecord).filter_by(
                    platform=platform,
                    mid=mid,
                    requested_quality=quality,
                )
            ).one_or_none()
            return self._entry(row) if row is not None else None

    def completed(self) -> Iterator[Entry]:
        with self.sessions() as session:
            records = session.scalars(select(AudioRecord).filter_by(complete=1))
            for row in records:
                yield self._entry(row)

    def by_token(self, token: str) -> Entry | None:
        with self.sessions() as session:
            row = session.get(AudioRecord, token)
            return self._entry(row) if row is not None else None

    def insert(self, source: Source) -> Entry:
        track = source.track
        folder = self.root / date.today().isoformat()
        folder.mkdir(exist_ok=True)
        existing = {
            Path(path.name.removesuffix(".part")).stem.casefold()
            for path in folder.iterdir()
        }
        number = 1
        entry = None
        try:
            with self.sessions.begin() as session:
                reserved = session.scalars(
                    select(AudioRecord).where(
                        AudioRecord.path.startswith(folder.name + "/", autoescape=True)
                    )
                )
                for row in reserved:
                    reserved_entry = self._entry(row)
                    stem = reserved_entry.path.stem
                    existing.add(stem.casefold())
                    existing.add(reserved_entry.track.cover_stem(stem).casefold())
                while True:
                    filepath = folder / track.filename(number)
                    stem = filepath.stem.casefold()
                    cover_stem = track.cover_stem(filepath.stem).casefold()
                    if stem not in existing and cover_stem not in existing:
                        break
                    number += 1
                relative = filepath.relative_to(self.root).as_posix()
                token = uuid.uuid4().hex
                entry = Entry(
                    token,
                    track,
                    filepath,
                    source.size,
                    source.etag,
                    source.content_type,
                    False,
                )
                entry.partial_path.touch(exist_ok=False)
                session.add(
                    AudioRecord(
                        token=token,
                        platform=track.platform,
                        mid=track.mid,
                        requested_quality=track.requested_quality,
                        track_metadata=json.dumps(asdict(track), ensure_ascii=False),
                        path=relative,
                        size=source.size,
                        etag=source.etag,
                        content_type=source.content_type,
                    )
                )
        except SQLAlchemyError:
            if entry is not None:
                entry.partial_path.unlink(missing_ok=True)
            raise
        return entry

    def spans(self, token: str) -> list[tuple[int, int]]:
        with self.sessions() as session:
            row = session.get(AudioRecord, token)
            return (
                [(span.start, span.stop) for span in row.spans]
                if row is not None
                else []
            )

    def update_spans(self, token: str, spans: list[tuple[int, int]]) -> None:
        with self.sessions.begin() as session:
            row = session.get_one(AudioRecord, token)
            existing = {span.start: span for span in row.spans}
            updated = []
            for start, stop in spans:
                span = existing.get(start)
                if span is None:
                    span = SpanRecord(start=start, stop=stop)
                else:
                    span.stop = stop
                updated.append(span)
            row.spans = updated

    def finish(self, entry: Entry) -> None:
        with self.sessions.begin() as session:
            row = session.get_one(AudioRecord, entry.token)
            row.complete = 1
            row.spans.clear()

    def stage_artworks(self, updates: Iterable[tuple[str, str]]) -> None:
        with self.sessions.begin() as session, session.no_autoflush:
            for token, revision in updates:
                row = session.get_one(AudioRecord, token)
                if row.artwork is None:
                    row.artwork = ArtworkRecord(pending_revision=revision)
                else:
                    row.artwork.pending_revision = revision

    def reconcile_artwork_size(self, token: str, size: int) -> None:
        with self.sessions.begin() as session:
            row = session.get_one(AudioRecord, token)
            row.size = size
            row.etag = None
            row.artwork.changed = True

    def finish_artworks(self, updates: Iterable[tuple[str, int | None]]) -> None:
        with self.sessions.begin() as session, session.no_autoflush:
            for token, archived_size in updates:
                row = session.get_one(AudioRecord, token)
                if row.artwork is None:
                    row.artwork = ArtworkRecord()
                row.artwork.pending_revision = None
                if archived_size is not None:
                    row.size = archived_size
                    row.etag = None
                    row.artwork.changed = True

    def recovery_track(
        self, token: str, extension: str
    ) -> tuple[SongPlatform, str] | None:
        with self.sessions() as session:
            current = session.get(AudioRecord, token)
            if current is not None:
                track = self._entry(current).track
                if track.extension == extension:
                    return track.platform, track.mid
                return None
            retired = session.get(RetiredAudioRecord, token)
            if retired is not None and retired.extension == extension:
                return retired.platform, retired.mid
        return None

    def discard(self, entry: Entry) -> None:
        # Preserve any final file found in an inconsistent index.
        entry.partial_path.unlink(missing_ok=True)
        with self.sessions.begin() as session:
            row = session.get(AudioRecord, entry.token)
            if row is not None:
                session.add(
                    RetiredAudioRecord(
                        token=entry.token,
                        platform=entry.track.platform,
                        mid=entry.track.mid,
                        extension=entry.track.extension,
                    )
                )
                session.delete(row)

    def close(self) -> None:
        self.engine.dispose()
