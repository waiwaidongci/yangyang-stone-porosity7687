from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.domain.contract import Observation, Parameters


class LibraryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    code: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    name: str = Field(min_length=2, max_length=120)
    kind: Literal["candidate", "original"] = "candidate"
    dataset_id: UUID | None = None
    meta_alpha: float = Field(default=2.0, ge=0.01, le=30)
    rows: list[Observation] = Field(min_length=5, max_length=5000)


class SelectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_id: UUID
    parameters: Parameters = Parameters()
    library_ids: list[UUID] | None = Field(default=None, max_length=50)


class OrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    code: str | None = Field(default=None, min_length=3, max_length=64,
                             pattern=r"^[A-Za-z0-9._-]+$")
    dataset_id: UUID
    library_id: UUID | None = None


class InstallInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    library_id: UUID
    parameters: Parameters = Parameters()


class CapacityInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    capacity: int = Field(ge=1, le=100000)
