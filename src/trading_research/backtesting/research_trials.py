"""Pre-registered volatile-swing v2 variants and the append-only research-trial ledger (plan R0).

The registry is the fixed set of variants of docs/volatile-swing-v2-research-plan.md section 4: 8 candidate
variants and 4 negative-control variants. The ledger is one JSON object per line; lines are only ever
appended, so every run (including abandoned and failed ones) stays on record.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .models import BacktestError

DEFAULT_TRIALS_PATH = Path("data/research/volatile-swing-v2-trials.jsonl")

RUN_KINDS = ("in_sample", "diagnostic", "holdout")
TRIAL_STATUSES = ("complete", "abandoned", "failed")
TRIAL_KEYS = (
    "variant_id", "run_kind", "window", "config_sha256", "data_sha256", "result_sha256",
    "recorded_at", "status", "note",
)

_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class VariantSpec:
    strategy_id: str
    atr_screen: str  # 'top20' | 'none'
    entry_order: str  # 'limit_at_signal_close' | 'next_open'
    screening_profile: str  # 'v1' | 'v2'
    parameters: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "parameters", MappingProxyType(dict(self.parameters)))


def _build_registry() -> Mapping[str, VariantSpec]:
    entry_orders = (("limit", "limit_at_signal_close"), ("next_open", "next_open"))
    candidates = {
        "trend_pullback": {"rsi2_entry": "10", "trend_sma": "200", "fast_sma": "50", "exit_sma": "5"},
        "sector_reversal": {"lookback": "5", "min_peers": "10", "bottom_fraction": "0.10", "trend_sma": "200"},
    }
    registry: dict[str, VariantSpec] = {}
    for strategy_id, parameters in candidates.items():
        for atr_screen in ("top20", "none"):
            for suffix, entry_order in entry_orders:
                registry[f"{strategy_id}.atr_{atr_screen}.{suffix}"] = VariantSpec(
                    strategy_id, atr_screen, entry_order, "v2", parameters,
                )
    control = {"setup": "A", "rsi2_entry": "15", "exit_sma": "5"}
    for profile in ("v1", "v2"):
        for suffix, entry_order in entry_orders:
            registry[f"control.A_rsi15_sma5.{profile}profile.{suffix}"] = VariantSpec(
                "volatile_swing", "top20", entry_order, profile, control,
            )
    return MappingProxyType(registry)


REGISTERED_VARIANTS: Mapping[str, VariantSpec] = _build_registry()


def require_registered(variant_id: str) -> VariantSpec:
    spec = REGISTERED_VARIANTS.get(variant_id) if isinstance(variant_id, str) else None
    if spec is None:
        raise BacktestError(
            f"unregistered research variant {variant_id!r}; expected one of {tuple(REGISTERED_VARIANTS)}"
        )
    return spec


def _require_sha256(name: str, value: Any) -> None:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise BacktestError(f"trial {name} must be a lowercase hex SHA-256 digest")


def _validate_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    """The entry as a plain dict in canonical key order, or `BacktestError`."""
    missing = sorted(set(TRIAL_KEYS) - set(entry))
    unknown = sorted(set(entry) - set(TRIAL_KEYS), key=repr)
    if missing or unknown:
        raise BacktestError(f"trial entry keys are invalid: missing {missing}, unknown {unknown}")
    require_registered(entry["variant_id"])
    if entry["run_kind"] not in RUN_KINDS:
        raise BacktestError(f"trial run_kind must be one of {RUN_KINDS}")
    if entry["status"] not in TRIAL_STATUSES:
        raise BacktestError(f"trial status must be one of {TRIAL_STATUSES}")

    window = entry["window"]
    if not isinstance(window, (list, tuple)) or len(window) != 2:
        raise BacktestError("trial window must be [start, end]")
    try:
        start, end = (date.fromisoformat(value) for value in window)
    except (TypeError, ValueError) as exc:
        raise BacktestError("trial window must hold ISO dates") from exc
    if start > end:
        raise BacktestError("trial window start is after its end")

    try:
        recorded_at = datetime.fromisoformat(entry["recorded_at"])
    except (TypeError, ValueError) as exc:
        raise BacktestError("trial recorded_at must be an ISO timestamp") from exc
    if recorded_at.utcoffset() != timedelta(0):
        raise BacktestError("trial recorded_at must be in UTC")

    # A run that did not complete may have no result digest and may have stopped before loading data.
    complete = entry["status"] == "complete"
    _require_sha256("config_sha256", entry["config_sha256"])
    data = entry["data_sha256"]
    if not isinstance(data, Mapping) or not all(isinstance(name, str) for name in data):
        raise BacktestError("trial data_sha256 must be a mapping of name to digest")
    if complete and not data:
        raise BacktestError("a complete trial needs data_sha256")
    for name, digest in data.items():
        _require_sha256(f"data_sha256[{name}]", digest)
    if complete or entry["result_sha256"] is not None:
        _require_sha256("result_sha256", entry["result_sha256"])
    if not isinstance(entry["note"], str):
        raise BacktestError("trial note must be a string")

    record = {key: entry[key] for key in TRIAL_KEYS}
    record["window"] = list(window)
    record["data_sha256"] = {name: data[name] for name in sorted(data)}
    return record


def _parse_line(line: bytes, path: Path) -> dict[str, Any]:
    try:
        record = json.loads(line.decode("utf-8"))
    except ValueError as exc:
        raise BacktestError(f"trial ledger {path} holds a line that is not valid JSON") from exc
    if not isinstance(record, dict):
        raise BacktestError(f"trial ledger {path} holds a line that is not a JSON object")
    return record


def append_trial(path: str | os.PathLike[str], entry: Mapping[str, Any]) -> None:
    """Append `entry` as one JSON line. Existing bytes are never rewritten or truncated."""
    record = _validate_entry(entry)
    line = json.dumps(record, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a+b") as handle:
        # Held until close, so the tail check and the write cannot interleave with another writer.
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.seek(0)
        existing = handle.read()
        if existing:
            _parse_line(existing.removesuffix(b"\n").rsplit(b"\n", 1)[-1], target)
            if not existing.endswith(b"\n"):
                line = b"\n" + line
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def read_trials(path: str | os.PathLike[str]) -> tuple[dict[str, Any], ...]:
    """Every ledger entry in file order; empty when the ledger does not exist yet."""
    source = Path(path)
    try:
        raw = source.read_bytes()
    except FileNotFoundError:
        return ()
    if not raw:
        return ()
    return tuple(_parse_line(line, source) for line in raw.removesuffix(b"\n").split(b"\n"))
