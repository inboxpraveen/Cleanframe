"""Optional, deterministic limits on a completed replay, before publishing files."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .drift import DriftReport
from .errors import CleanFrameError, ValidationFailure


class _ReplayResult(Protocol):
    """The batch information shared by table and streaming replay."""

    drift: DriftReport | None

    def replay_counts(self) -> dict: ...


class QualityGateFailure(ValidationFailure):
    """One or more limits failed. Counts and violations contain no cell samples."""

    def __init__(
        self, counts: dict, violations: list[dict], sheet: str | None, drift: DriftReport | None
    ) -> None:
        self.counts = counts
        self.violations = violations
        self.sheet = sheet
        self.drift = drift
        self.sheet_counts: dict[str, dict] = {}
        where = f" on sheet {sheet!r}" if sheet is not None else ""
        detail = ", ".join(
            f"{v['limit']}={v['threshold']} (observed {v['actual']})" for v in violations
        )
        super().__init__(f"Quality gate failed{where}: {detail}")


@dataclass(frozen=True)
class QualityGate:
    """Inclusive replay limits. Omitted limits are disabled.

    Quarantine rate is the number of distinct quarantined rows divided by
    input rows, or zero for empty input. Parse losses count affected source
    cells, including cells subsequently filled. ``max_null_increase`` is the
    largest rise allowed in any input column's share of blanks since the recipe
    was planned (0.1 lets a column go from 2% to 12% blank); it needs the drift
    check and a recipe that records ``null_share``. Workbook limits apply per
    processed sheet, streaming limits once across all chunks.
    """

    min_rows_out: int | None = None
    max_quarantined: int | None = None
    max_quarantine_rate: float | None = None
    max_parse_losses: int | None = None
    max_null_increase: float | None = None

    def __post_init__(self) -> None:
        for name in ("min_rows_out", "max_quarantined", "max_parse_losses"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise CleanFrameError(f"{name} must be a non-negative integer, got {value!r}.")
        for name in ("max_quarantine_rate", "max_null_increase"):
            rate = getattr(self, name)
            if rate is not None and (
                isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 <= rate <= 1
            ):
                raise CleanFrameError(f"{name} must be between 0 and 1, got {rate!r}.")

    def check(self, result: _ReplayResult, *, sheet: str | None = None) -> None:
        """Check a result, raising QualityGateFailure with every breached limit."""
        counts = result.replay_counts()
        observed = {
            "min_rows_out": counts["rows_out"],
            "max_quarantined": counts["rows_quarantined"],
            "max_quarantine_rate": counts["rows_quarantined"] / (counts["rows_in"] or 1),
            "max_parse_losses": sum(counts["parse_losses"].values()),
        }
        if self.max_null_increase is not None:
            increase = result.drift.null_increase if result.drift is not None else None
            if increase is None:
                # Passing a limit that cannot be checked would be a silent no-op.
                raise CleanFrameError(
                    "max_null_increase compares with the shares of blanks recorded in the recipe, "
                    "but this run has none: the drift check is off, or the recipe predates "
                    "CleanFrame 0.9. Record them with `cleanframe suggest FILE --recipe R "
                    "--update --accept null_rate_change`."
                )
            observed["max_null_increase"] = max(increase.values(), default=0.0)
        violations = []
        for name, actual in observed.items():
            threshold = getattr(self, name)
            if threshold is None:
                continue
            breached = actual < threshold if name == "min_rows_out" else actual > threshold
            if breached:
                violations.append({"limit": name, "threshold": threshold, "actual": actual})
        if violations:
            raise QualityGateFailure(counts, violations, sheet, result.drift)
