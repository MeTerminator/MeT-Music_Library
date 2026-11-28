import re
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

CONFIG_FILE = Path(__file__).with_name("config.json")


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    port: Annotated[int, Field(ge=1, le=65535)] = 8765
    prefix: str = ""
    quality: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]+$")] = "hires"
    realtime_playback: bool = True
    data_dir: Path = Path("data")

    @field_validator("prefix")
    @classmethod
    def normalize_prefix(cls, value: str) -> str:
        prefix = value.strip().strip("/")
        if not prefix:
            return ""
        if not re.fullmatch(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*", prefix):
            raise ValueError("prefix must contain URL path segments")
        return "/" + prefix

    @classmethod
    def load(cls, path: Path = CONFIG_FILE) -> "Config":
        config = cls.model_validate_json(path.read_bytes())
        config.data_dir = (path.parent / config.data_dir).resolve()
        return config
