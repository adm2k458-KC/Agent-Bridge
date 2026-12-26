"""Validate the single operator-reviewed receipt authorized for result pickup."""

import hashlib
import hmac
import json
import re
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PROJECT_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$"
TASK_ID_PATTERN = r"^task_[a-f0-9]{12}$"
SHA256_PATTERN = r"^[a-f0-9]{64}$"
MAX_RECEIPT_BYTES = 8192
Sha256 = Annotated[str, Field(pattern=SHA256_PATTERN)]


class EvidenceHashes(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    result_sha256: Sha256
    outcome_sha256: Sha256


class OrcaResultReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Annotated[int, Field(ge=1, le=1)]
    project: Annotated[str, Field(pattern=PROJECT_PATTERN)]
    task_id: Annotated[str, Field(pattern=TASK_ID_PATTERN)]
    dispatch_id: Annotated[str, Field(pattern=r"^ctx_[a-f0-9]{12}$")]
    run_id: Annotated[str, Field(pattern=r"^run_[a-f0-9]{12}$")]
    status: Literal["completed", "failed"]
    outcome: Literal["succeeded", "failed"]
    completion_source: Literal["orca_worker_done", "operator_verified"]
    result: Annotated[str, Field(min_length=1, max_length=500)]
    evidence: EvidenceHashes

    @field_validator("result")
    @classmethod
    def validate_result_summary(cls, value: str) -> str:
        if value != value.strip() or not value.isprintable() or "/" in value or "\\" in value:
            raise ValueError("Use an operator-reviewed, printable single-line summary without path separators.")
        return value

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if (self.status == "completed") != (self.outcome == "succeeded"):
            raise ValueError("Receipt status and outcome disagree.")
        return self


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate receipt field.")
    return obj


def load_result_receipt(path: Path, expected_sha256: str, project: str) -> OrcaResultReceipt:
    if not re.fullmatch(SHA256_PATTERN, expected_sha256):
        raise ValueError("The result receipt pin must be a lowercase SHA-256 digest.")
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        raise ValueError("The result receipt must use an absolute local file path.")
    try:
        if not path.is_file():
            raise OSError
        with path.open("rb") as handle:
            contents = handle.read(MAX_RECEIPT_BYTES + 1)
    except OSError:
        raise ValueError("The configured result receipt could not be read.") from None
    if not contents or len(contents) > MAX_RECEIPT_BYTES:
        raise ValueError("The configured result receipt is empty or exceeds the size limit.")
    if not hmac.compare_digest(hashlib.sha256(contents).hexdigest(), expected_sha256):
        raise ValueError("The configured result receipt does not match its SHA-256 pin.")
    try:
        decoded = json.loads(contents.decode("utf-8"), object_pairs_hook=unique_object)
        receipt = OrcaResultReceipt.model_validate(decoded)
    except (ValueError, RecursionError):
        raise ValueError("The configured result receipt has an invalid schema.") from None
    if receipt.project != project:
        raise ValueError("The result receipt project does not match the configured pilot project.")
    return receipt
