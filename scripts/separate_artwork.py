"""Separate covers from existing FLAC and MP3 files while retaining the encoded audio."""

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

from mutagen import File, MutagenError
from mutagen.flac import Picture
from mutagen.id3 import ID3, PictureType
from mutagen.mp4 import MP4
from mutagen.oggflac import OggFLAC
from mutagen.oggopus import OggOpus
from mutagen.oggspeex import OggSpeex
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE

from artwork import embedded_cover, save_cover
from config import Config
from index import Index, file_revision
from .migrate_streams import fingerprint

CHUNK = 1024 * 1024
RAW_FORMATS = {"flac", "mp3", "mpeg"}


def flac_headers(file):
    if file.read(4) != b"fLaC":
        raise ValueError("missing FLAC signature")
    blocks = []
    while True:
        header = file.read(4)
        if len(header) != 4:
            raise ValueError("incomplete FLAC metadata block")
        block_type = header[0] & 0x7F
        size = int.from_bytes(header[1:], "big")
        body = file.read(size)
        if len(body) != size:
            raise ValueError("short FLAC metadata block")
        if block_type != 6 or body[:4] != b"\x00\x00\x00\x03":
            blocks.append((block_type, body))
        if header[0] & 0x80:
            return blocks


def skip_id3(file):
    header = file.read(10)
    if header[:3] != b"ID3":
        file.seek(0)
        return
    size = 0
    for digit in header[6:10]:
        if digit >= 128:
            raise ValueError("invalid ID3 header")
        size = (size << 7) | digit
    file.seek(10 + size + (10 if header[3] == 4 and header[5] & 0x10 else 0))


def payload_digest(path, extension):
    if extension not in RAW_FORMATS:
        result = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-i",
                str(path),
                "-map",
                "0:a",
                "-c:a",
                "copy",
                "-f",
                "streamhash",
                "-hash",
                "sha256",
                "-",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        )
        digest = result.stdout.strip()
        if not digest:
            raise ValueError("FFmpeg did not return an audio hash")
        return digest
    with path.open("rb") as file:
        if extension == "flac":
            flac_headers(file)
        else:
            skip_id3(file)
        return hashlib.file_digest(file, "sha256").hexdigest()


def strip_container_cover(entry, target):
    expected = payload_digest(entry.path, entry.track.extension)
    shutil.copy2(entry.path, target)
    extension = entry.track.extension
    if extension in {"m4a", "mp4", "m4b"}:
        audio = MP4(target)
        audio.tags.pop("covr", None)
    elif extension in {"wav", "wave"}:
        audio = WAVE(target)
        for picture in audio.tags.getall("APIC"):
            if picture.type == PictureType.COVER_FRONT:
                del audio.tags[picture.HashKey]
    else:
        audio = File(target, options=[OggVorbis, OggOpus, OggFLAC, OggSpeex])
        if audio is None:
            raise ValueError("unsupported audio container")
        pictures = []
        for value in audio.get("metadata_block_picture", []):
            try:
                picture = Picture(base64.b64decode(value, validate=True))
                if picture.type == PictureType.COVER_FRONT:
                    continue
            except (ValueError, MutagenError):
                pass
            pictures.append(value)
        if pictures:
            audio["metadata_block_picture"] = pictures
        else:
            del audio["metadata_block_picture"]
    audio.save()
    with target.open("rb") as file:
        os.fsync(file.fileno())
    return expected


def split_audio(entry, target):
    digest = hashlib.sha256()
    with entry.path.open("rb") as source, target.open("xb") as output:
        if entry.track.extension == "flac":
            blocks = flac_headers(source)
            output.write(b"fLaC")
            for i, (kind, body) in enumerate(blocks, start=1):
                output.write(bytes((kind | (0x80 if i == len(blocks) else 0),)))
                output.write(len(body).to_bytes(3, "big"))
                output.write(body)
        else:
            tags = ID3(entry.path, translate=False)
            for picture in tags.getall("APIC"):
                if picture.type == PictureType.COVER_FRONT:
                    del tags[picture.HashKey]
            if tags or tags.unknown_frames:
                metadata = BytesIO()
                tags.save(
                    metadata,
                    v1=0,
                    v2_version=3 if tags.version[1] == 3 else 4,
                    padding=lambda _: 0,
                )
                output.write(metadata.getbuffer())
            skip_id3(source)
        while block := source.read(CHUNK):
            output.write(block)
            digest.update(block)
        output.flush()
        os.fsync(output.fileno())
    shutil.copymode(entry.path, target)
    return digest.hexdigest()


def staged_path(entry):
    return entry.path.with_name(f".separate-{entry.token}.part")


def prepare_file(entry):
    original = fingerprint(entry.path)
    cover = embedded_cover(entry.path, entry.track.extension)
    if cover is None:
        return None
    target = staged_path(entry)
    target.unlink(missing_ok=True)
    try:
        retained = entry.path.parent.parent / ".downloading" / entry.token
        exact = False
        try:
            if (
                retained.is_file()
                and embedded_cover(retained, entry.track.extension) is None
            ):
                expected = payload_digest(entry.path, entry.track.extension)
                if payload_digest(retained, entry.track.extension) == expected:
                    os.link(retained, target)
                    exact = True
        except FileNotFoundError:
            # The old download link can expire while preparing the archive.
            pass
        if not exact:
            if entry.track.extension in RAW_FORMATS:
                expected = split_audio(entry, target)
            else:
                expected = strip_container_cover(entry, target)
        if payload_digest(target, entry.track.extension) != expected:
            raise ValueError("encoded audio bytes do not match")
        if embedded_cover(target, entry.track.extension) is not None:
            raise ValueError("front cover is still embedded")
        if fingerprint(entry.path) != original:
            raise ValueError("archive changed while preparing")
        sidecar = save_cover(entry, cover)
        if sidecar.read_bytes() != cover.data:
            raise ValueError("existing sidecar has different bytes")
        return {
            "token": entry.token,
            "original": original,
            "archive": fingerprint(target),
            "cover": sidecar.name,
            "cover_digest": hashlib.sha256(cover.data).hexdigest(),
            "exact": exact,
        }
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def prepare(index, manifest, workers, resume=False):
    ready = []
    if resume and manifest.is_file():
        previous = json.loads(manifest.read_text(encoding="utf-8"))
        if previous["root"] != str(index.root.resolve()):
            raise ValueError("manifest belongs to another data directory")
        ready = previous["ready"]
    already_staged = {item["token"] for item in ready}
    entries = [
        entry for entry in index.completed() if entry.token not in already_staged
    ]
    failed = []
    total = len(entries) + len(ready)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(prepare_file, entry) for entry in entries]
        for number, (entry, job) in enumerate(zip(entries, jobs, strict=True), start=1):
            try:
                result = job.result()
                if result is not None:
                    ready.append(result)
            except (
                MutagenError,
                OSError,
                ValueError,
                subprocess.SubprocessError,
            ) as error:
                failed.append(entry.token)
                print(f"Kept original {entry.token}: {error}", flush=True)
            if number % 100 == 0:
                print(f"Scanned {number}/{len(entries)}", flush=True)
    manifest.write_text(
        json.dumps({
            "root": str(index.root.resolve()),
            "ready": ready,
            "failed": failed,
        }),
        encoding="utf-8",
    )
    print(
        f"Ready {len(ready)}, exact originals {sum(item['exact'] for item in ready)}, "
        f"without a front cover {total - len(ready) - len(failed)}, failed {len(failed)}",
        flush=True,
    )
    return int(bool(failed))


def apply(index, manifest):
    plan = json.loads(manifest.read_text(encoding="utf-8"))
    if plan["root"] != str(index.root.resolve()):
        raise ValueError("manifest belongs to another data directory")
    jobs = []
    for item in plan["ready"]:
        entry = index.by_token(item["token"])
        if entry is None or not entry.complete:
            raise ValueError(f"missing archive: {item['token']}")
        cover = entry.path.parent / item["cover"]
        if hashlib.sha256(cover.read_bytes()).hexdigest() != item["cover_digest"]:
            raise ValueError(f"the cover changed: {entry.token}")
        target = staged_path(entry)
        current_stat = fingerprint(entry.path)
        if current_stat == item["archive"]:
            jobs.append((entry, None))
        elif (
            current_stat == item["original"] and fingerprint(target) == item["archive"]
        ):
            jobs.append((entry, target))
        else:
            raise ValueError(f"the audio changed: {entry.token}")

    index.stage_artworks(
        (entry.token, file_revision(target.stat()))
        for entry, target in jobs
        if target is not None
    )
    for entry, target in jobs:
        if target is not None:
            target.replace(entry.path)
    if hasattr(os, "O_DIRECTORY"):
        for directory in {
            entry.path.parent for entry, target in jobs if target is not None
        }:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    index.finish_artworks((entry.token, entry.path.stat().st_size) for entry, _ in jobs)
    print(
        f"Separated {len(jobs)} archives, retained {len(plan['failed'])} unverified originals",
        flush=True,
    )
    return int(bool(plan["failed"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "apply"))
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    index = Index(Config.load(args.config).data_dir)
    try:
        if args.action == "prepare":
            return prepare(index, args.manifest, args.workers, args.resume)
        return apply(index, args.manifest)
    finally:
        index.close()


if __name__ == "__main__":
    raise SystemExit(main())
