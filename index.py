import json
import sqlite3
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import date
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

from media import Source, Track


@dataclass(frozen=True)
class Entry:
    token: str
    track: Track
    path: Path
    size: int
    etag: str | None
    content_type: str
    complete: bool

    @property
    def partial_path(self) -> Path:
        return self.path.with_name(self.path.name + ".part")

    @property
    def stream_path(self) -> Path:
        return self.path.parent.parent / ".streams" / self.token

    @property
    def playback_path(self) -> Path:
        return self.stream_path if self.stream_path.is_file() else self.path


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


class Index:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(
            URL.create("sqlite+pysqlite", database=str(root / "library.sqlite3"))
        )

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection: sqlite3.Connection, _record) -> None:
            connection.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY, True)

        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(self.engine)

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
        existing = {path.name.casefold() for path in folder.iterdir()}
        number = 1
        entry = None
        try:
            with self.sessions.begin() as session:
                while True:
                    filepath = folder / track.filename(number)
                    relative = filepath.relative_to(self.root).as_posix()
                    reserved = session.scalar(
                        select(AudioRecord.token).filter_by(path=relative)
                    )
                    if (
                        not reserved
                        and filepath.name.casefold() not in existing
                        and (filepath.name + ".part").casefold() not in existing
                    ):
                        break
                    number += 1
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

    def discard(self, entry: Entry) -> None:
        # Preserve any final file found in an inconsistent index.
        entry.partial_path.unlink(missing_ok=True)
        with self.sessions.begin() as session:
            row = session.get(AudioRecord, entry.token)
            if row is not None:
                session.delete(row)

    def close(self) -> None:
        self.engine.dispose()
