import re
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

import httpx

from contracts import SongPlatform

UPSTREAM_URL = "https://music.met6.top:444/api/web/song/url/v1"
CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)", re.ASCII)
INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
DEVICE_NAME = re.compile(
    r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.IGNORECASE
)

# Display labels match the download page for the qualities available from v1.
QQ_LABELS = {
    "WEB": "标准 AAC",
    "HQ": "极高 MP3 320",
    "SQ": "无损 FLAC",
    "RS": "Hi-Res",
    "QAI": "臻品母带",
    "Q360V1": "臻品全景声",
    "Q360V2": "臻品全景声 5.1",
    "Q360V3": "臻品全景声 7.1.4",
    "Q360V4": "臻品全景声 4.0",
    "DTSX": "DTS:X",
    "DTS": "DTS 旧版",
    "DA": "杜比全景声 AC4",
    "DA448": "杜比 AJOC 448",
    "DA1500": "杜比 AJOC 1500",
    "DAEAC3": "杜比全景声 EAC3",
    "RA360": "360 Reality Audio",
    "NAC": "NAC 品质",
    "AAC24": "AAC 24",
    "AAC48": "AAC 48",
    "AAC96": "AAC 96",
    "AAC192": "AAC 192",
    "MP3128": "MP3 128",
    "OGG96": "OGG 标准",
    "OGG192": "OGG 高品质",
    "OGG320": "OGG 极高",
}
NETEASE_LABELS = {
    "standard": "标准",
    "higher": "较高",
    "exhigh": "极高",
    "lossless": "无损",
    "hires": "Hi-Res",
    "jyeffect": "高清臻音",
    "dolby": "杜比全景声 AC4",
    "vivid": "臻音全景声",
    "jymaster": "超清母带",
    "sky": "沉浸环绕声",
}
QQ_REQUEST_LEVELS = {
    "standard": "web",
    "higher": "hq",
    "exhigh": "hq",
    "lossless": "sq",
    "hires": "rs",
}
MIME_TYPES = {
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "m4b": "audio/mp4",
    "mp3": "audio/mpeg",
    "mpeg": "audio/mpeg",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "opus": "audio/ogg",
    "wav": "audio/wav",
    "wave": "audio/wav",
}
EMBED_FORMATS = frozenset(MIME_TYPES)
MIME_EXTENSIONS = {
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/ogg": "ogg",
    "application/ogg": "ogg",
    "audio/opus": "opus",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
}


class SourceError(Exception):
    pass


@dataclass(frozen=True)
class Track:
    mid: str
    platform: SongPlatform
    requested_quality: str
    level: str
    label: str
    extension: str
    title: str
    artists: tuple[str, ...]
    info: dict
    duration_ms: int | None

    @property
    def quality_suffix(self) -> str:
        label = truncate(clean_component(self.label, self.level), 40)
        return f" [{label}]"

    def cover_stem(self, audio_stem: str) -> str:
        return audio_stem.removesuffix(self.quality_suffix)

    def filename(self, number: int = 1) -> str:
        title = self.title
        if self.artists:
            title += " - " + "_".join(self.artists)
        if DEVICE_NAME.match(title):
            title = "_" + title
        title = clean_component(title, self.mid)
        collision = f" ({number})" if number > 1 else ""
        suffix = f"{collision}{self.quality_suffix}.{self.extension}"
        return truncate(title, 240 - len(suffix.encode())) + suffix


def clean_component(value: str, default: str) -> str:
    return INVALID_FILENAME.sub("_", value).strip().rstrip(". ") or default


def truncate(value: str, limit: int) -> str:
    return value.encode()[:limit].decode("utf-8", errors="ignore").rstrip(". ")


@dataclass
class Source:
    track: Track
    size: int
    url: str
    etag: str | None
    content_type: str
    supports_range: bool
    initial_response: httpx.Response | None = None
    first_byte: bytes | None = None


def strong_etag(response: httpx.Response) -> str | None:
    value = response.headers.get("etag", "")
    return value if value.startswith('"') and value.endswith('"') else None


def validate_audio_response(response: httpx.Response) -> None:
    if (
        response.headers.get("content-encoding", "identity").strip().lower()
        != "identity"
    ):
        raise SourceError("upstream audio returned a content encoding")
    mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
    if mime.startswith("text/") or mime in {"application/json", "application/xml"}:
        raise SourceError("upstream returned a document instead of audio")


async def resolve_source(
    client: httpx.AsyncClient, platform: SongPlatform, song_id: str, quality: str
) -> Source:
    requested = quality.lower()
    level = (
        QQ_REQUEST_LEVELS.get(requested, requested) if platform == "qq" else requested
    )
    params = {
        "platform": platform,
        "id": song_id,
        "level": level,
        "audio_api": 2,
        "timestamp": time.time_ns() // 1_000_000,
    }
    if platform == "qq":
        params["codecs"] = "mp3,aac,flac,ogg"
        if level == "q360v4":
            params["codecs"] += ",vorbis-16ch"
    response = await client.get(UPSTREAM_URL, params=params)
    response.raise_for_status()
    body = response.json()
    if body.get("code") != 200 or not isinstance(body.get("data"), list):
        raise SourceError("invalid v1 response")
    for item in body["data"]:
        info = item.get("track_info") or {}
        identities = (item.get("id"), info.get("mid"), info.get("id"))
        url = item.get("url")
        level = info.get("file_quality") or item.get("level")
        if (
            song_id in map(str, identities)
            and not item.get("isTrial")
            and item.get("code") == 200
            and isinstance(url, str)
            and isinstance(level, str)
            and level.strip()
        ):
            break
    else:
        raise SourceError(
            "v1 did not return a full playback source for the requested song ID"
        )

    url_parts = urlsplit(url)
    if url_parts.scheme not in {"http", "https"} or not url_parts.hostname:
        raise SourceError("v1 returned a non-HTTP audio URL")
    file_hint = info.get("file_name") or unquote(url_parts.path)
    path_extension = PurePosixPath(unquote(url_parts.path)).suffix.lower().lstrip(".")
    extension = PurePosixPath(file_hint).suffix.lower().lstrip(".") or path_extension
    if (
        level.strip().lower() == "nac"
        or path_extension == "nac"
        or (extension and extension not in EMBED_FORMATS)
    ):
        raise SourceError("audio format does not support embedded artwork")
    title = info.get("name") or info.get("title") or song_id
    artists = tuple(
        singer["name"]
        for singer in info.get("singer") or []
        if isinstance(singer, dict)
        and isinstance(singer.get("name"), str)
        and singer["name"]
    )
    label = (
        QQ_LABELS.get(level.upper())
        if platform == "qq"
        else NETEASE_LABELS.get(level.lower())
    ) or level
    reported_size = info.get("file_size") or item.get("size")

    probe = await client.send(
        client.build_request(
            "GET",
            url,
            headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"},
        ),
        stream=True,
    )
    retain = False
    try:
        probe.raise_for_status()
        validate_audio_response(probe)
        etag = strong_etag(probe)
        mime = probe.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        extension = extension or MIME_EXTENSIONS.get(mime)
        if extension not in EMBED_FORMATS:
            raise SourceError(
                "could not identify a format that supports embedded artwork"
            )
        track = Track(
            song_id,
            platform,
            requested,
            level,
            label,
            extension,
            title,
            artists,
            info,
            item.get("time"),
        )
        content_type = MIME_TYPES[extension]
        if probe.status_code == 206:
            match = CONTENT_RANGE.fullmatch(probe.headers.get("content-range", ""))
            if not match or match.group(1, 2) != ("0", "0"):
                raise SourceError("upstream returned an invalid audio probe range")
            size = int(match[3])
            first_byte = b""
            async for chunk in probe.aiter_raw():
                if len(first_byte) + len(chunk) > 1:
                    raise SourceError("upstream returned too many bytes for the probe")
                first_byte += chunk
            if not 0 < size < 2**63 or len(first_byte) != 1:
                raise SourceError("upstream returned an invalid audio probe body")
            return Source(
                track, size, url, etag, content_type, True, first_byte=first_byte
            )
        if probe.status_code != 200:
            raise SourceError("upstream returned an unexpected probe status")
        length = probe.headers.get("content-length")
        size = int(length) if length is not None else reported_size
        if type(size) is not int or not 0 < size < 2**63:
            raise SourceError("upstream audio size is unavailable")
        retain = True
        return Source(
            track, size, url, etag, content_type, False, initial_response=probe
        )
    finally:
        if not retain:
            await probe.aclose()
