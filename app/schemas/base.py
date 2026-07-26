"""Shared Pydantic base classes."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class Schema(BaseModel):
    """Base for every request/response model.

    ``extra="forbid"`` makes typos in client payloads a 422 instead of a
    silently ignored field.
    """

    model_config = ConfigDict(extra="forbid", from_attributes=True, frozen=True)
