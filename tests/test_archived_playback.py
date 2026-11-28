import asyncio
import base64
import json
from urllib.parse import urlsplit

import httpx
import pytest
from mutagen.flac import FLAC

import main
from artwork import Cover, stage_cover
from config import Config
from index import Index
from media import Source, Track
from migrate_streams import apply, fingerprint

FLAC_AUDIO = base64.b64decode(
    "ZkxhQwAAACICQAJAAAAAAASVAfQA8AAAAAAAAAAAAAAAAAAAAAAAAAAAhAAALg0AAABMYXZmNjIuMTIuMTAy"
    "AQAAABUAAABlbmNvZGVyPUxhdmY2Mi4xMi4xMDL/+CQIAMoAAADOdv/4dAgBAb/fAAAAKOc="
)
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jfR0A"
    "AAAASUVORK5CYII="
)
PAYLOAD = {"id": "aa1234", "platform": "qq"}


def seed(index):
    track = Track(PAYLOAD["id"], PAYLOAD["platform"], "hires", "SQ", "无损 FLAC", "flac",
                  "Example Song", (), {"album": {"pmid": "example_album"}}, 1000)
    entry = index.insert(Source(track, len(FLAC_AUDIO), "https://source.example/song.flac",
                                '"upstream"', "audio/flac", True))
    entry.partial_path.write_bytes(FLAC_AUDIO)
    entry.partial_path.replace(entry.path)
    index.finish(entry)
    return index.by_token(entry.token)


@pytest.mark.anyio
async def test_cover_replaces_archive_without_changing_an_open_response(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "CHUNK", 12)
    config = Config(data_dir=tmp_path, prefix="/music")
    fetch_cover = asyncio.Event()

    async def upstream(request):
        await fetch_cover.wait()
        return httpx.Response(200, content=PNG)

    app = main.create_app(config, transport=httpx.MockTransport(upstream))
    async with app.router.lifespan_context(app):
        library = app.state.library
        entry = seed(library.index)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            before = (await client.post("/music/playback", json=PAYLOAD)).json()["url"]
            old_etag = (await client.head(before)).headers["ETag"]
            old = urlsplit(before)
            sent_first, resume = asyncio.Event(), asyncio.Event()
            chunks = []

            async def send(message):
                if message["type"] == "http.response.body" and message.get("body"):
                    chunks.append(message["body"])
                    if len(chunks) == 1:
                        sent_first.set()
                        await resume.wait()

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            stream = asyncio.create_task(app({
                "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1", "method": "GET", "scheme": "http",
                "path": old.path, "root_path": "", "query_string": old.query.encode(),
                "headers": [(b"range", b"bytes=0-50"), (b"host", b"test")],
                "server": ("test", 80), "client": ("test", 123),
            }, receive, send))
            try:
                await asyncio.wait_for(sent_first.wait(), 3)
                fetch_cover.set()
                await asyncio.wait_for(library.artwork.pending.join(), 3)
            finally:
                resume.set()
                await asyncio.wait_for(stream, 3)
            assert b"".join(chunks) == FLAC_AUDIO[:51]

            archived = entry.path.read_bytes()
            assert [pic.data for pic in FLAC(entry.path).pictures] == [PNG]
            assert archived != FLAC_AUDIO and not entry.legacy_stream.exists()
            assert not entry.staged_artwork.exists()
            assert library.index.by_token(entry.token).size == len(archived)

            after = (await client.post("/music/playback", json=PAYLOAD)).json()["url"]
            assert after != before
            response = await client.get(after, headers={"Range": "bytes=-10"})
            assert response.status_code == 206
            assert response.content == archived[-10:]
            assert response.headers["Content-Range"] == f"bytes {len(archived)-10}-{len(archived)-1}/{len(archived)}"
            assert response.headers["ETag"] != old_etag
            for url, headers in ((before, {}), (after, {"If-Range": old_etag})):
                stale = await client.get(url, headers={"Range": "bytes=10-19", **headers})
                assert stale.status_code == 200 and stale.content == archived


@pytest.mark.anyio
async def test_missing_cover_is_recorded_once(tmp_path):
    attempts = []

    def upstream(request):
        attempts.append(request.url)
        return httpx.Response(404)

    app = main.create_app(Config(data_dir=tmp_path), transport=httpx.MockTransport(upstream))
    async with app.router.lifespan_context(app):
        library = app.state.library
        entry = seed(library.index)
        library.artwork.enqueue(entry)
        library.artwork.enqueue(entry)
        await asyncio.wait_for(library.artwork.pending.join(), 3)
        assert library.index.by_token(entry.token).artwork_checked
        assert entry.path.read_bytes() == FLAC_AUDIO
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(app.state.library.artwork.pending.join(), 3)
    assert len(attempts) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("already_replaced", [True, False])
async def test_pending_artwork_is_recovered_after_restart(tmp_path, already_replaced):
    index = Index(tmp_path)
    entry = seed(index)
    revision = stage_cover(entry, Cover(PNG, "image/png"))
    index.stage_artwork(entry.token, revision)
    if already_replaced:
        entry.staged_artwork.replace(entry.path)
    index.close()

    app = main.create_app(Config(data_dir=tmp_path))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            url = (await client.post("/playback", json=PAYLOAD)).json()["url"]
            response = await client.get(url, headers={"Range": "bytes=0-7"})
            assert response.status_code == 206 and response.content == entry.path.read_bytes()[:8]
            indexed = app.state.library.index.by_token(entry.token)
            assert indexed.artwork_checked and indexed.pending_artwork is None
            assert indexed.size == entry.path.stat().st_size


def test_migration_updates_size_before_removing_original(tmp_path):
    index = Index(tmp_path)
    entry = seed(index)
    entry.legacy_stream.parent.mkdir()
    entry.legacy_stream.write_bytes(FLAC_AUDIO)
    stage_cover(entry, Cover(PNG, "image/png"))
    entry.staged_artwork.replace(entry.path)
    manifest = tmp_path / "verified.json"
    manifest.write_text(json.dumps({
        "root": str(tmp_path.resolve()),
        "verified": [{
            "token": entry.token,
            "original": fingerprint(entry.legacy_stream),
            "archive": fingerprint(entry.path),
        }],
        "retained": [],
    }))
    assert apply(index, manifest) == 0
    assert apply(index, manifest) == 0
    result = index.by_token(entry.token)
    assert not entry.legacy_stream.parent.exists()
    assert result.playback_path == result.path and result.size == result.path.stat().st_size
    assert result.artwork_checked and result.artwork_changed
    index.close()


@pytest.mark.anyio
async def test_non_realtime_waits_until_cover_is_resolved(tmp_path):
    waiting, resume = asyncio.Event(), asyncio.Event()

    async def upstream(request):
        waiting.set()
        await resume.wait()
        return httpx.Response(404)

    config = Config(data_dir=tmp_path, realtime_playback=False)
    app = main.create_app(config, transport=httpx.MockTransport(upstream))
    async with app.router.lifespan_context(app):
        library = app.state.library
        entry = seed(library.index)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post("/playback", json=PAYLOAD)).json() == {"use_local": False}
            await asyncio.wait_for(waiting.wait(), 3)
            assert (await client.post("/playback", json=PAYLOAD)).json() == {"use_local": False}
            resume.set()
            await asyncio.wait_for(library.artwork.pending.join(), 3)
            response = await client.post("/playback", json=PAYLOAD)
            assert response.json()["use_local"]
            assert library.index.by_token(entry.token).artwork_checked


def test_migration_retains_original_if_archive_changes(tmp_path):
    index = Index(tmp_path)
    entry = seed(index)
    entry.legacy_stream.parent.mkdir()
    entry.legacy_stream.write_bytes(FLAC_AUDIO)
    manifest = tmp_path / "verified.json"
    manifest.write_text(json.dumps({
        "root": str(tmp_path.resolve()),
        "verified": [{
            "token": entry.token,
            "original": fingerprint(entry.legacy_stream),
            "archive": fingerprint(entry.path),
        }],
        "retained": [],
    }))
    entry.path.write_bytes(b"unexpected replacement")
    with pytest.raises(ValueError, match="file changed"):
        apply(index, manifest)
    assert entry.legacy_stream.read_bytes() == FLAC_AUDIO
    assert not index.by_token(entry.token).artwork_checked
    index.close()


@pytest.fixture
def anyio_backend():
    return "asyncio"
