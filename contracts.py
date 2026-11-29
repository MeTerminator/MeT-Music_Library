from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_validator


SongPlatform = Literal["qq", "netease"]


class PlaybackRequest(BaseModel):
    # The deployed UI sends a wider request body. Only the ID and platform are used.
    model_config = ConfigDict(strict=True, extra="ignore")

    id: (
        Annotated[str, Field(pattern=r"^[A-Za-z0-9]{1,64}$")]
        | Annotated[int, Field(ge=0, lt=10**64)]
    )
    platform: SongPlatform

    @model_validator(mode="after")
    def validate_netease_id(self) -> "PlaybackRequest":
        if self.platform == "netease" and not str(self.id).isdecimal():
            raise ValueError("NetEase song IDs must be numeric")
        return self


NonBlankString = Annotated[str, Field(min_length=1, pattern=r"\S")]
AudioFormat = Literal[
    "mp3",
    "mpeg",
    "m4a",
    "mp4",
    "ogg",
    "oga",
    "opus",
    "wav",
    "wave",
    "flac",
]


class PlaybackMiss(TypedDict):
    use_local: Literal[False]


class LocalQuality(TypedDict, total=False):
    level: NonBlankString
    label: NonBlankString
    format: AudioFormat


class PlaybackHit(TypedDict):
    use_local: Literal[True]
    url: NonBlankString
    quality: NotRequired[LocalQuality]


PlaybackResponse = Annotated[
    PlaybackMiss | PlaybackHit, Field(discriminator="use_local")
]
