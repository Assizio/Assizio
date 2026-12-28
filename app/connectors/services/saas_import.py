"""Versioned metadata import for cloud services and measured software activity."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Opaque source references only. Register ids, company, operator and approval are never import fields.
Reference = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:@/-]{0,199}$")]
Purpose = Literal["internal", "customer", "partner", "vendor", "unknown"]
Ownership = Literal["organisation", "customer", "partner", "vendor", "unknown"]
UNITS = {"launches": "launches", "active_users": "users", "active_time": "minutes", "sessions": "sessions"}


Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
Count = Annotated[int, Field(ge=0, le=2**63 - 1)]
PROVIDER_FIELDS = frozenset({
    "provider", "stream_id", "transactions", "upload_bytes", "download_bytes", "source_risk", "edition",
    "module", "publisher_ref", "subscribed_seats", "assigned_accounts", "channel", "feature_ref", "model_developer_ref",
})


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    provider: Identifier | None = None
    stream_id: Identifier | None = None
    transactions: Count | None = None
    upload_bytes: Count | None = None
    download_bytes: Count | None = None
    source_risk: Count | None = None
    edition: Identifier | None = None
    module: Identifier | None = None
    publisher_ref: Identifier | None = None
    subscribed_seats: Count | None = None
    assigned_accounts: Count | None = None
    channel: Identifier | None = None
    feature_ref: Identifier | None = None
    model_developer_ref: Identifier | None = None
    record_id: Reference
    product_ref: Reference
    delivery: Literal["saas", "installed"] = "saas"
    tenant_id: Reference | None = None
    workspace_id: Reference | None = None
    ownership: Ownership = "unknown"
    purpose: Purpose = "unknown"
    ai: Literal["service", "feature", "none", "unknown"] = "unknown"
    risk: Literal["low", "medium", "high"] | None = None
    sanction: Literal["sanctioned", "unsanctioned", "monitored"] | None = None
    device_ref: Reference | None = None
    account_ref: Reference | None = None
    kind: Literal["configuration", "assignment", "installation", "network", "activity"]
    confidence: Literal["low", "medium", "high", "unknown"] = "unknown"
    observed_at: datetime
    window_start: datetime | None = None
    window_end: datetime | None = None
    last_activity: datetime | None = None
    metric: Literal["launches", "active_users", "active_time", "sessions"] | None = None
    unit: Literal["launches", "users", "minutes", "sessions"] | None = None
    value: Annotated[int, Field(ge=0, le=2**63 - 1)] | None = None

    @field_validator("observed_at", "window_start", "window_end", "last_activity", mode="before")
    @classmethod
    def utc(cls, value):
        if value is None:
            return None
        if not isinstance(value, str) or "T" not in value:
            raise ValueError("Use an ISO date and time with an offset.")
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            raise ValueError("Include a time zone.")
        return instant.astimezone(timezone.utc).replace(tzinfo=None)

    @model_validator(mode="after")
    def check(self):
        if self.delivery == "installed":
            if self.tenant_id or self.workspace_id or self.ownership != "unknown":
                raise ValueError("Installed products have no workspace.")
        elif self.kind == "installation":
            raise ValueError("Record installation against the installed product.")
        if self.window_start is not None or self.window_end is not None:
            if not (self.window_start and self.window_end and
                    self.window_start < self.window_end <= self.observed_at):
                raise ValueError("Provide a completed reporting period.")
        if self.kind != "activity":
            if any(v is not None for v in (self.metric, self.unit, self.value, self.last_activity)):
                raise ValueError("Only measured activity can carry usage.")
        elif not self.window_start or not self.metric or self.unit != UNITS[self.metric] or self.value is None:
            raise ValueError("Measured activity needs a window, metric, matching unit and count.")
        elif self.last_activity and (not self.value or not self.window_start <= self.last_activity < self.window_end):
            raise ValueError("Last activity must fall within a positive measurement.")
        return self


def _unique(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("Repeated field.")
    return row


def parse_batch(data: bytes, *, provider=None) -> tuple[Observation, ...]:
    """Validate a whole page before staging. Error messages must never repeat source content."""
    if len(data) > 4_194_304:
        raise ValueError("The page exceeds 4 MiB.")
    try:
        page = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
        if (type(page) is not dict or page.keys() != {"version", "records"} or
                type(page["version"]) is not int or page["version"] != 1 or
                type(page["records"]) is not list or not 1 <= len(page["records"]) <= 5000):
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError("Expected a version 1 page with 1 to 5,000 records.") from None
    records = {}
    for index, raw in enumerate(page["records"], start=1):
        try:
            if type(raw) is not dict or (not provider and PROVIDER_FIELDS.intersection(raw)):
                raise ValueError
            row = Observation.model_validate(raw)
            if row.provider != provider:
                raise ValueError
        except (ValueError, OverflowError):
            raise ValueError(f"Invalid evidence metadata in record {index}.") from None
        if records.setdefault(row.record_id, row) != row:
            raise ValueError(f"Conflicting evidence identifier in record {index}.")
    return tuple(records.values())
