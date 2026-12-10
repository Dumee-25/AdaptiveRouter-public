"""Pieces shared by the management API's routers."""

import re
from typing import Annotated

from fastapi import Query
from pydantic import BaseModel, ConfigDict

from app.errors import ApiError, ErrorCode


class StrictModel(BaseModel):
    """Request bodies: unknown fields are rejected, not dropped."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# Bounded offset pagination (SPEC.md section 11.2).
Limit = Annotated[int, Query(ge=1, le=100, description="Page size")]
Offset = Annotated[int, Query(ge=0, description="Items to skip")]
DEFAULT_LIMIT = 50

_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,63}$")


def normalize_email(value: str) -> str:
    """Lower-cased and shape-checked. This is not deliverability validation."""
    email = value.strip().lower()
    if len(email) > 320 or _EMAIL.fullmatch(email) is None:
        raise ApiError(
            ErrorCode.INVALID_REQUEST, "Invalid request. email: not a valid e-mail address"
        )
    return email
