"""Validate and remove legacy stream duplicates while preserving cached audio."""

import argparse
import hashlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from config import Config
from index import Index


def fingerprint(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def audio_digest(path: Path) -> str:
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
            "0:a:0",
            "-c:a",
            "copy",
            "-f",
            "hash",
            "-hash",
            "SHA256",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    digest = result.stdout.strip().removeprefix("SHA256=")
    if len(digest) != hashlib.sha256().digest_size * 2:
        raise ValueError("ffmpeg did not return an audio hash")
    bytes.fromhex(digest)
    return digest


def verify_pair(pair: tuple[str, Path, Path]) -> dict:
    token, original, archive = pair
    old_stat, new_stat = fingerprint(original), fingerprint(archive)
    if old_stat[2] < 1 or new_stat[2] < 1:
        raise ValueError("empty audio file")
    if not original.samefile(archive) and audio_digest(original) != audio_digest(
        archive
    ):
        raise ValueError("audio packet hashes differ")
    if old_stat != fingerprint(original) or new_stat != fingerprint(archive):
        raise ValueError("file changed while verifying")
    return {"token": token, "original": old_stat, "archive": new_stat}


def verify(index: Index, manifest: Path, workers: int) -> int:
    root = index.root / ".streams"
    if root.is_symlink():
        raise ValueError("refusing to migrate a symbolic .streams directory")
    pairs = []
    failures = []
    for original in sorted(root.iterdir()) if root.is_dir() else ():
        entry = index.by_token(original.name)
        if (
            not original.is_file()
            or original.is_symlink()
            or entry is None
            or not entry.complete
            or entry.path.is_symlink()
            or not entry.path.is_file()
            or not entry.path.resolve().is_relative_to(index.root.resolve())
        ):
            failures.append(original.name)
            continue
        pairs.append((entry.token, original, entry.path))

    verified = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(verify_pair, pair) for pair in pairs]
        for number, (pair, result) in enumerate(
            zip(pairs, futures, strict=True), start=1
        ):
            try:
                verified.append(result.result())
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                failures.append(pair[0])
                print(f"Kept {pair[0]}: {error}", flush=True)
            if number % 100 == 0:
                print(f"Checked {number}/{len(pairs)} pairs", flush=True)

    manifest.write_text(
        json.dumps({
            "root": str(index.root.resolve()),
            "verified": verified,
            "retained": failures,
        }),
        encoding="utf-8",
    )
    print(
        f"Verified {len(verified)} pairs; retained {len(failures)} unverified files",
        flush=True,
    )
    return int(bool(failures))


def apply(index: Index, manifest: Path) -> int:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if data["root"] != str(index.root.resolve()):
        raise ValueError("manifest belongs to another data directory")
    root = index.root / ".streams"
    if root.is_symlink():
        raise ValueError("refusing to migrate a symbolic .streams directory")
    candidates = []
    for pair in data["verified"]:
        entry = index.by_token(pair["token"])
        if (
            entry is None
            or not entry.complete
            or entry.path.is_symlink()
            or not entry.path.resolve().is_relative_to(index.root.resolve())
        ):
            raise ValueError(f"missing or invalid archive for {pair['token']}")
        source = root / entry.token
        if not source.exists() and entry.artwork_checked:
            continue
        if (
            source.is_symlink()
            or not source.is_file()
            or fingerprint(source) != pair["original"]
            or fingerprint(entry.path) != pair["archive"]
        ):
            raise ValueError(f"file changed since verification: {entry.token}")
        candidates.append((entry, source, pair["archive"][2]))

    # Commit every archived size before removing any original file.
    index.finish_artworks((entry.token, size) for entry, _, size in candidates)
    released = 0
    for entry, source, _ in candidates:
        if not entry.path.samefile(source):
            released += source.stat().st_size
        source.unlink()
    if root.is_dir() and not any(root.iterdir()):
        root.rmdir()
    print(
        f"Removed {len(candidates)} verified originals; released {released} bytes",
        flush=True,
    )
    return int(bool(data["retained"]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("verify", "apply"))
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    index = Index(Config.load().data_dir)
    try:
        if args.action == "verify":
            return verify(index, args.manifest, args.workers)
        return apply(index, args.manifest)
    finally:
        index.close()


if __name__ == "__main__":
    raise SystemExit(main())
