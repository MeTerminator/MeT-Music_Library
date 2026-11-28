from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

CONFIG_FILE = Path(__file__).with_name("config.json")


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    port: Annotated[int, Field(ge=1, le=65535)] = 8765
    path: Annotated[str, Field(pattern=r"^/[a-zA-Z0-9_/-]*[a-zA-Z0-9_-]$")] = (
        "/api/library/playback"
    )
    quality: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]+$")] = "hires"
    realtime_playback: bool = True
    data_dir: Path = Path("data")

    @classmethod
    def load(cls, path: Path = CONFIG_FILE) -> "Config":
        config = cls.model_validate_json(path.read_bytes())
        config.data_dir = (path.parent / config.data_dir).resolve()
        return config
