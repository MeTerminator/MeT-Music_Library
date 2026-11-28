import re
from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator


class PlaybackRequest(BaseModel):
    # The deployed UI sends a wider request body. Only the song identifier is used.
    model_config = ConfigDict(strict=True, extra="ignore")
    mid: str = Field(validation_alias=AliasChoices("mid", "id"))

    @field_validator("mid", mode="before")
    @classmethod
    def normalize_mid(cls, value: object) -> str:
        if type(value) is int:
            value = str(value)
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", value):
            raise ValueError("mid must be an alphanumeric song identifier")
        return value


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
