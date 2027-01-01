"""Snapshot capture and re-check utilities for validation results.

This module provides tamper-evident snapshots of validation runs that can be
stored immutably and replayed against newer policy versions for audit and
regression checks.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .validation import PolicyValidator, ValidationResult

if TYPE_CHECKING:
    from .models import TripPlan

logger = logging.getLogger(__name__)


def _hash_payload(payload: Mapping[str, object]) -> str:
    """Return a stable SHA-256 digest for the provided payload."""

    serialized = json.dumps(
        payload,
        default=str,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return sha256(serialized).hexdigest()


def policy_version_hash(source: PolicyValidator | Sequence[ValidationResult]) -> str:
    """Compute a deterministic hash for a policy configuration or result set."""

    if isinstance(source, PolicyValidator):
        rules_payload = [rule.model_dump(mode="json") for rule in source.rules]
        payload: dict[str, object] = {"rules": rules_payload}
    else:
        payload = {"results": [result.model_dump(mode="json") for result in source]}
    return _hash_payload(payload)


class ValidationSnapshot(BaseModel):
    """Immutable snapshot of a single validation run."""

    trip_id: str = Field(..., description="Unique trip identifier")
    timestamp: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When the snapshot was captured",
    )
    policy_version: str = Field(..., description="Version hash of the policy set")
    input_data: dict[str, object] = Field(
        ..., description="Serialized trip plan input used for validation"
    )
    results: list[ValidationResult] = Field(
        ..., description="Validation results produced by the policy engine"
    )
    previous_hash: str | None = Field(
        default=None,
        description="Chain hash of the previous snapshot for tamper evidence",
    )
    snapshot_hash: str | None = Field(default=None, description="Digest of this snapshot's content")
    chain_hash: str | None = Field(
        default=None,
        description=(
            "Hash derived from the previous link and the current snapshot hash to"
            " form an immutable chain"
        ),
    )

    model_config = ConfigDict(frozen=True)

    @model_validator(mode="after")
    def _set_hashes(self) -> ValidationSnapshot:
        payload = {
            "trip_id": self.trip_id,
            "timestamp": self.timestamp.isoformat(),
            "policy_version": self.policy_version,
            "input_data": self.input_data,
            "results": [result.model_dump(mode="json") for result in self.results],
            "previous_hash": self.previous_hash,
        }
        content_hash = _hash_payload(payload)
        chain_input = f"{self.previous_hash or ''}{content_hash}"
        chain_hash = sha256(chain_input.encode("utf-8")).hexdigest()

        for field, expected in (("snapshot_hash", content_hash), ("chain_hash", chain_hash)):
            stored = getattr(self, field)
            if stored is None:
                object.__setattr__(self, field, expected)
            elif stored != expected:
                raise ValueError(f"{field} mismatch: stored {stored!r}, expected {expected!r}")
        return self


class ValidationDelta(BaseModel):
    """Difference between two validation runs for a single rule."""

    rule_code: str
    original: ValidationResult | None
    rechecked: ValidationResult | None

    def changed(self) -> bool:
        """Return True when there is a substantive change in the rule outcome."""

        if self.original is None or self.rechecked is None:
            return True
        signature = (
            self.original.severity,
            self.original.message,
            self.original.blocking,
        )
        re_signature = (
            self.rechecked.severity,
            self.rechecked.message,
            self.rechecked.blocking,
        )
        return signature != re_signature


class ValidationComparison(BaseModel):
    """Structured comparison between original and re-checked results."""

    changed: list[ValidationDelta]
    unchanged: list[ValidationDelta]

    def has_differences(self) -> bool:
        """Return True when any rules changed outcome."""

        return any(delta.changed() for delta in self.changed)


SNAPSHOT_DIR_ENV_VAR = "SNAPSHOT_DIR"


def resolve_validation_snapshot_store() -> ValidationSnapshotStore | None:
    """Return a snapshot store when ``SNAPSHOT_DIR`` is configured, else ``None``."""

    raw = os.getenv(SNAPSHOT_DIR_ENV_VAR)
    if not raw:
        return None
    return ValidationSnapshotStore(base_path=Path(raw).expanduser())


class ValidationSnapshotStore:
    """Append-only storage for validation snapshots."""

    def __init__(self, base_path: str | Path | None = None):
        if base_path is None:
            raw = os.getenv(SNAPSHOT_DIR_ENV_VAR)
            if not raw:
                msg = (
                    f"{SNAPSHOT_DIR_ENV_VAR} is not configured; pass base_path "
                    "explicitly to construct a ValidationSnapshotStore"
                )
                raise ValueError(msg)
            resolved = Path(raw).expanduser()
        else:
            resolved = Path(base_path)
        self.base_path = resolved.resolve()
        self.base_path.mkdir(parents=True, exist_ok=True)

    def _confined_path(self, path: str | Path) -> Path:
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self.base_path / candidate
        resolved = candidate.resolve()
        if resolved == self.base_path or not resolved.is_relative_to(self.base_path):
            raise ValueError("Path must resolve within snapshot store")
        return resolved

    def _trip_path(self, trip_id: str) -> Path:
        return self._confined_path(self.base_path / trip_id)

    def last_chain_hash(self, trip_id: str) -> str | None:
        snapshots = self.load_trip_snapshots(trip_id)
        if not snapshots:
            return None
        return snapshots[-1].chain_hash

    def load_trip_snapshots(self, trip_id: str) -> list[ValidationSnapshot]:
        trip_path = self._trip_path(trip_id)
        if not trip_path.exists():
            return []
        snapshots: list[ValidationSnapshot] = []
        previous_path: Path | None = None
        for path in sorted(trip_path.glob("*.json")):
            try:
                snapshot = self.load_snapshot(path)
            except ValueError as exc:
                raise ValueError(
                    f"Snapshot chain integrity error between {previous_path!s} and {path}: {exc}"
                ) from exc
            expected = snapshots[-1].chain_hash if snapshots else None
            if snapshot.previous_hash != expected:
                raise ValueError(
                    f"Snapshot chain integrity error between {previous_path!s} and {path}: "
                    f"previous_hash is {snapshot.previous_hash!r}, expected {expected!r}"
                )
            snapshots.append(snapshot)
            previous_path = path
        return snapshots

    def load_snapshot(self, path: str | Path) -> ValidationSnapshot:
        resolved = self._confined_path(path)
        try:
            data = json.loads(resolved.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Expected a snapshot JSON object")
            for field in ("snapshot_hash", "chain_hash"):
                if data.get(field) is None:
                    raise ValueError(f"Missing persisted {field}")
            return ValidationSnapshot.model_validate(data)
        except ValueError as exc:
            raise ValueError(f"Snapshot integrity error for {resolved}: {exc}") from exc

    def _snapshot_target_path(self, snapshot: ValidationSnapshot) -> Path:
        trip_path = self._trip_path(snapshot.trip_id)
        filename = f"{snapshot.timestamp.isoformat().replace(':', '-')}.json"
        return self._confined_path(trip_path / filename)

    def append(self, snapshot: ValidationSnapshot) -> Path:
        trip_path = self._trip_path(snapshot.trip_id)
        trip_path.mkdir(parents=True, exist_ok=True)
        target = self._snapshot_target_path(snapshot)
        serialized = snapshot.model_dump(mode="json")
        payload = json.dumps(serialized, separators=(",", ":"), sort_keys=True)
        if len(payload.encode("utf-8")) > 10_240:
            msg = "Snapshot exceeds 10KB; reduce payload size or adjust snapshot fields"
            raise ValueError(msg)
        # Publish only after the write closes successfully, with exclusive creation.
        with TemporaryDirectory(dir=trip_path, prefix=".snapshot-") as staging_dir:
            staged = Path(staging_dir) / "snapshot.tmp"
            with staged.open("x", encoding="utf-8") as handle:
                handle.write(payload)
            target.hardlink_to(staged)
        return target

    def append_idempotent(self, snapshot: ValidationSnapshot) -> Path:
        """Persist a snapshot once; a matching on-disk entry is treated as success."""

        target = self._snapshot_target_path(snapshot)
        if target.exists():
            existing = self.load_snapshot(target)
            if existing.snapshot_hash != snapshot.snapshot_hash:
                msg = f"Snapshot file exists with different content: {target}"
                raise ValueError(msg)
            return target
        return self.append(snapshot)

    def recheck(
        self,
        snapshot: ValidationSnapshot,
        validator: PolicyValidator,
        *,
        reference_date: date | None = None,
    ) -> tuple[list[ValidationResult], ValidationComparison]:
        """Re-run validation using stored inputs and compare results."""

        from .exception_waivers import apply_exception_waivers
        from .models import TripPlan  # Local import to avoid circular dependency

        plan = TripPlan.model_validate(snapshot.input_data)
        rechecked_results = apply_exception_waivers(
            plan,
            validator,
            validator.validate_plan(plan, reference_date=reference_date),
        )
        comparison = compare_results(snapshot.results, rechecked_results)
        return rechecked_results, comparison


def compare_results(
    original: Iterable[ValidationResult],
    rechecked: Iterable[ValidationResult],
) -> ValidationComparison:
    """Compare validation outputs and return a structured diff."""

    original_map = {result.code: result for result in original}
    rechecked_map = {result.code: result for result in rechecked}

    changed: list[ValidationDelta] = []
    unchanged: list[ValidationDelta] = []

    for code, original_result in original_map.items():
        rechecked_result = rechecked_map.get(code)
        delta = ValidationDelta(
            rule_code=code, original=original_result, rechecked=rechecked_result
        )
        if delta.changed():
            changed.append(delta)
        else:
            unchanged.append(delta)

    for code, rechecked_result in rechecked_map.items():
        if code in original_map:
            continue
        changed.append(ValidationDelta(rule_code=code, original=None, rechecked=rechecked_result))

    return ValidationComparison(changed=changed, unchanged=unchanged)


def snapshot_from_plan(
    plan: TripPlan,
    *,
    results: list[ValidationResult],
    policy_version: str,
    previous_hash: str | None = None,
    timestamp: datetime | None = None,
) -> ValidationSnapshot:
    """Capture an immutable snapshot from the given plan and validation results."""

    return ValidationSnapshot(
        trip_id=plan.trip_id,
        timestamp=timestamp or datetime.now(UTC),
        policy_version=policy_version,
        input_data=plan.model_dump(mode="json"),
        results=results,
        previous_hash=previous_hash,
    )


def pending_snapshot_from_state(serialized: Mapping[str, object]) -> ValidationSnapshot:
    """Deserialize a committed-but-unpublished snapshot from portal state JSON."""

    return ValidationSnapshot.model_validate(serialized)


def pending_snapshot_to_state(snapshot: ValidationSnapshot) -> dict[str, object]:
    """Serialize a committed-but-unpublished snapshot for portal state JSON."""

    return snapshot.model_dump(mode="json")


def validation_snapshot_for_manager_review(
    review: object,
    snapshot_store: ValidationSnapshotStore,
    pending_snapshots: Sequence[ValidationSnapshot] = (),
) -> ValidationSnapshot:
    """Build the validation snapshot payload for a persisted manager review decision."""

    from .exception_waivers import apply_exception_waivers
    from .review_workflow import ReviewRequest
    from .validation import PolicyValidator

    if not isinstance(review, ReviewRequest):
        raise TypeError("review must be a ReviewRequest")
    validator = PolicyValidator.from_runtime_config()
    plan = review.trip_plan
    results = apply_exception_waivers(
        plan,
        validator,
        validator.validate_plan(plan),
    )
    plan.validation_results = results
    previous_pending = next(
        (snapshot for snapshot in reversed(pending_snapshots) if snapshot.trip_id == plan.trip_id),
        None,
    )
    return snapshot_from_plan(
        plan,
        results=results,
        policy_version=policy_version_hash(validator),
        previous_hash=(
            previous_pending.chain_hash
            if previous_pending is not None
            else snapshot_store.last_chain_hash(plan.trip_id)
        ),
        timestamp=review.updated_at,
    )


def flush_pending_validation_snapshots(
    pending: list[ValidationSnapshot],
    snapshot_store: ValidationSnapshotStore | None,
    persist_snapshot: Callable[[], None] | None = None,
) -> None:
    """Publish committed snapshots and retain failed file writes in ``pending``."""

    if snapshot_store is None or not pending:
        return
    remaining: list[ValidationSnapshot] = []
    blocked_trips: set[str] = set()
    for snapshot in pending:
        if snapshot.trip_id not in blocked_trips:
            try:
                snapshot_store.append_idempotent(snapshot)
                continue
            except Exception:
                blocked_trips.add(snapshot.trip_id)
        remaining.append(snapshot)
    if len(remaining) == len(pending):
        return
    original_pending = pending.copy()
    pending[:] = remaining
    if persist_snapshot is not None:
        try:
            persist_snapshot()
        except Exception:
            # Portal state still has the committed queue. Retrying a published entry is safe.
            pending[:] = original_pending
            logger.warning("Could not clear published validation snapshots from portal state")
