"""Index of documents waiting for David's decision. The LangGraph checkpoint holds the full state."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from christel import atomic, config, store
from christel.errors import IngestError, StoreError, invalid_fields


class PendingItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID  # also the LangGraph thread id
    created_at: datetime
    status: Literal["pending", "dismissed", "decision"] = "pending"  # decision: filed, but see `decision`
    source_path: str
    original_filename: str
    checksum_sha256: str
    reason: str
    attempts: list[dict[str, Any]] = Field(default_factory=list)
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    questions: list[dict[str, Any]] = Field(default_factory=list)  # fields David must answer explicitly
    proposed_fields: dict[str, Any] | None = None  # what is filed for every field he does not change
    correction: dict[str, Any] | None = None
    batch_defaults: dict[str, Any] | None = None
    duplicate_of: UUID | None = None
    decision: dict[str, Any] | None = None  # what an insurer's letter says, until David has confirmed it


def load() -> list[PendingItem]:
    path = config.pending_review_path()
    if not path.exists():
        return []
    try:
        return [PendingItem.model_validate(item) for item in json.loads(path.read_text(encoding="utf-8"))]
    except ValidationError as exc:
        raise StoreError(f"Cannot read {path}; nothing was changed. {invalid_fields(exc)}") from None
    except (OSError, ValueError, TypeError) as exc:
        raise StoreError(f"Cannot read {path}; nothing was changed. {exc}") from exc


def _save(items: list[PendingItem]) -> None:
    payload = [item.model_dump(mode="json") for item in items]
    path = config.pending_review_path()
    with store.writing(path):
        atomic.write_text(path, json.dumps(payload, indent=2, ensure_ascii=False))


def get(item_id: UUID) -> PendingItem:
    for item in load():
        if item.id == item_id:
            return item
    raise IngestError(f"There is no pending item {item_id}.")


def find_checksum(checksum: str) -> PendingItem | None:
    return next((item for item in load() if item.checksum_sha256 == checksum), None)


# Call these with store.locked() held.


def put(item: PendingItem) -> None:
    _save([other for other in load() if other.id != item.id] + [item])


def remove(item_id: UUID) -> None:
    items = load()
    remaining = [item for item in items if item.id != item_id]
    if len(remaining) != len(items):
        _save(remaining)
