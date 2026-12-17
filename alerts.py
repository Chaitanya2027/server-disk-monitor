#!/usr/bin/env python3
"""Server Disk Capacity Monitor CLI.

Reads daily disk and inode usage snapshots from a CSV file, evaluates capacity
rules defined in a JSON configuration file, and prints fired alerts to stdout.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any

REQUIRED_CSV_COLUMNS = frozenset({"date", "host", "used_gb", "total_gb", "inode_pct"})
SUPPORTED_RULE_TYPES = frozenset(
    {"utilization_pct", "daily_growth_gb", "days_to_full", "inode_divergence"}
)
ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
ASCII_INT_RE = re.compile(r"[+-]?[0-9]+")
MAX_DECIMAL_EXPONENT = 100
MAX_DECIMAL_SIG_DIGITS = 100
EXACT_DECIMAL_PRECISION = 500
MAX_RULE_INT = 10**9


class ConfigError(ValueError):
    """Raised when input files or rule definitions are structurally invalid."""


@dataclass(frozen=True)
class Snapshot:
    day: date
    host: str
    used_gb: Decimal
    total_gb: Decimal
    inode_pct: Decimal


@dataclass(frozen=True)
class Alert:
    day: date
    rule_id: str
    host: str
    message: str

    def format_line(self, *, rule_id_width: int = 0, host_width: int = 0) -> str:
        return (
            f"{self.day.isoformat()}  "
            f"{self.rule_id:<{rule_id_width}}  "
            f"{self.host:<{host_width}}  "
            f"{self.message}"
        )


def format_number(value: Decimal) -> str:
    """Format a Decimal without unnecessary trailing zeros, rounding, or scientific notation."""
    if value.is_zero():
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def rule_id_sort_key(rule_id: str) -> tuple[int, int, str, str]:
    """Sort purely ASCII numeric string IDs numerically (e.g. '2' before '10'), then lexicographically."""
    stripped = rule_id.strip()
    if stripped.isascii() and stripped.isdigit():
        normalized = stripped.lstrip("0") or "0"
        return (0, len(normalized), normalized, stripped)
    return (1, 0, "", stripped)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _reject_json_constant(token: str) -> Any:
    raise ConfigError(f"Non-standard JSON constant is not allowed: {token}")


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ConfigError(f"Duplicate JSON key detected: {key!r}")
        obj[key] = value
    return obj


def _normalize_bounded_decimal(value: Decimal, field_name: str) -> Decimal:
    if not value.is_finite():
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    if value.is_zero():
        return Decimal(0)

    sign, digits, exp = value.as_tuple()
    assert isinstance(exp, int)
    end = len(digits)
    while end > 1 and digits[end - 1] == 0:
        end -= 1
    if end != len(digits):
        exp += len(digits) - end
        digits = digits[:end]

    if len(digits) > MAX_DECIMAL_SIG_DIGITS:
        raise ValueError(f"{field_name} exceeds maximum precision of {MAX_DECIMAL_SIG_DIGITS} digits")
    adjusted = exp + len(digits) - 1
    if abs(adjusted) > MAX_DECIMAL_EXPONENT or abs(exp) > MAX_DECIMAL_EXPONENT:
        raise ValueError(f"{field_name} magnitude is out of supported range")
    return Decimal((sign, digits, exp))


def _parse_decimal(raw: Any, field_name: str) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float, Decimal)):
        raise ValueError(f"{field_name} must be a number, got {type(raw).__name__}")
    if isinstance(raw, Decimal):
        value = raw
    else:
        text = str(raw).strip()
        if not text:
            raise ValueError(f"{field_name} is empty")
        if "_" in text:
            raise ValueError(f"{field_name} is not a valid number: {raw!r}")
        try:
            value = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name} is not a valid number: {raw!r}") from exc
    return _normalize_bounded_decimal(value, field_name)


def _parse_int(raw: Any, field_name: str, *, min_value: int = 1) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must be an integer, got boolean")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, Decimal):
        normalized = _normalize_bounded_decimal(raw, field_name)
        exp = normalized.as_tuple().exponent
        if not isinstance(exp, int) or exp < 0:
            raise ValueError(f"{field_name} must be an integer, got {raw!r}")
        value = int(normalized)
    elif isinstance(raw, float) and raw.is_integer():
        value = int(raw)
    elif isinstance(raw, str) and ASCII_INT_RE.fullmatch(raw.strip()):
        value = int(raw.strip())
    else:
        raise ValueError(f"{field_name} must be an integer, got {raw!r}")
    if value < min_value:
        raise ValueError(f"{field_name} must be >= {min_value}, got {value}")
    if value > MAX_RULE_INT:
        raise ValueError(f"{field_name} must be <= {MAX_RULE_INT}, got {value}")
    return value


def load_rules(rules_path: Path) -> list[dict[str, Any]]:
    """Load and validate rule definitions from a JSON file."""
    try:
        raw_text = rules_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Could not read rules file {rules_path}: {exc}") from exc

    try:
        data = json.loads(
            raw_text,
            parse_float=Decimal,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except ConfigError:
        raise
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ConfigError(f"Invalid JSON in rules file {rules_path}: {exc}") from exc

    if not isinstance(data, list):
        raise ConfigError("Rules JSON must be a list of rule objects.")

    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            raise ConfigError(f"Rule at index {idx} must be a JSON object.")

        missing_common = [k for k in ("id", "host", "type") if k not in entry]
        if missing_common:
            raise ConfigError(f"Rule at index {idx} is missing keys: {', '.join(missing_common)}")

        raw_id = entry["id"]
        if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
            raise ConfigError(f"Rule at index {idx} has invalid 'id' type: {type(raw_id).__name__}")
        if not isinstance(entry["host"], str):
            raise ConfigError(
                f"Rule at index {idx} has invalid 'host' type: {type(entry['host']).__name__}"
            )
        if not isinstance(entry["type"], str):
            raise ConfigError(
                f"Rule at index {idx} has invalid 'type' type: {type(entry['type']).__name__}"
            )

        rule_id = str(raw_id).strip()
        host = entry["host"].strip()
        rule_type = entry["type"].strip()

        if not rule_id:
            raise ConfigError(f"Rule at index {idx} has an empty 'id'.")
        if _has_control_chars(rule_id):
            raise ConfigError(f"Rule at index {idx} has control characters in 'id'.")
        if rule_id in seen_ids:
            raise ConfigError(f"Duplicate rule id detected: {rule_id!r}")
        seen_ids.add(rule_id)

        if not host:
            raise ConfigError(f"Rule {rule_id!r} has an empty 'host'.")
        if _has_control_chars(host):
            raise ConfigError(f"Rule {rule_id!r} has control characters in 'host'.")
        if rule_type not in SUPPORTED_RULE_TYPES:
            raise ConfigError(f"Rule {rule_id!r} has unsupported type: {rule_type!r}")

        parsed: dict[str, Any] = {"id": rule_id, "host": host, "type": rule_type}

        try:
            if rule_type == "utilization_pct":
                threshold_pct = _parse_decimal(entry["threshold_pct"], "threshold_pct")
                hysteresis_pct = _parse_decimal(entry["hysteresis_pct"], "hysteresis_pct")
                if threshold_pct <= 0 or threshold_pct > 100:
                    raise ValueError("threshold_pct must be in (0, 100]")
                if hysteresis_pct < 0:
                    raise ValueError("hysteresis_pct must be >= 0")
                parsed["threshold_pct"] = threshold_pct
                parsed["hysteresis_pct"] = hysteresis_pct

            elif rule_type == "daily_growth_gb":
                min_delta_gb = _parse_decimal(entry["min_delta_gb"], "min_delta_gb")
                streak_days = _parse_int(entry["streak_days"], "streak_days", min_value=1)
                if min_delta_gb < 0:
                    raise ValueError("min_delta_gb must be >= 0")
                parsed["min_delta_gb"] = min_delta_gb
                parsed["streak_days"] = streak_days

            elif rule_type == "days_to_full":
                lookback_days = _parse_int(entry["lookback_days"], "lookback_days", min_value=1)
                max_days_left = _parse_decimal(entry["max_days_left"], "max_days_left")
                if max_days_left < 0:
                    raise ValueError("max_days_left must be >= 0")
                parsed["lookback_days"] = lookback_days
                parsed["max_days_left"] = max_days_left

            elif rule_type == "inode_divergence":
                min_gap_pct = _parse_decimal(entry["min_gap_pct"], "min_gap_pct")
                parsed["min_gap_pct"] = min_gap_pct
        except KeyError as exc:
            raise ConfigError(f"Rule {rule_id!r} is missing required field: {exc.args[0]}") from exc
        except ValueError as exc:
            raise ConfigError(f"Rule {rule_id!r} has invalid parameter: {exc}") from exc

        validated.append(parsed)

    return validated


def load_snapshots(
    csv_path: Path, *, warnings_out: Any = None
) -> dict[str, list[Snapshot]]:
    """Load, validate, deduplicate, and chronologically sort snapshots per host.

    Row-level data errors are logged to warnings_out (default: sys.stderr) and
    skipped so valid hosts and dates are still processed cleanly.
    """
    warn_stream = sys.stderr if warnings_out is None else warnings_out

    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as csv_file:
            reader = csv.reader(csv_file, skipinitialspace=True)
            header_row: list[str] | None = None
            for row in reader:
                if any(cell.strip() for cell in row):
                    header_row = [cell.strip() for cell in row]
                    break

            if header_row is None:
                raise ConfigError(f"CSV file {csv_path} is empty or missing header row.")

            missing_cols = REQUIRED_CSV_COLUMNS - set(header_row)
            if missing_cols:
                raise ConfigError(
                    f"CSV file {csv_path} is missing required columns: {', '.join(sorted(missing_cols))}"
                )

            duplicate_required = sorted(
                col for col in REQUIRED_CSV_COLUMNS if header_row.count(col) > 1
            )
            if duplicate_required:
                raise ConfigError(
                    f"CSV file {csv_path} has duplicate required columns: {', '.join(duplicate_required)}"
                )

            col_idx = {name: header_row.index(name) for name in REQUIRED_CSV_COLUMNS}
            deduped: dict[tuple[str, date], Snapshot] = {}

            for raw_row in reader:
                line_num = reader.line_num
                if not raw_row or not any(cell.strip() for cell in raw_row):
                    continue

                if len(raw_row) < len(header_row):
                    print(
                        f"Warning: skipping line {line_num} (expected {len(header_row)} columns, got {len(raw_row)})",
                        file=warn_stream,
                    )
                    continue

                try:
                    day_str = raw_row[col_idx["date"]].strip()
                    host = raw_row[col_idx["host"]].strip()
                    if not host:
                        raise ValueError("host is empty")
                    if _has_control_chars(host):
                        raise ValueError("host contains control characters")
                    if not ISO_DATE_RE.fullmatch(day_str):
                        raise ValueError(f"date must be YYYY-MM-DD, got {day_str!r}")
                    day = date.fromisoformat(day_str)
                    used_gb = _parse_decimal(raw_row[col_idx["used_gb"]], "used_gb")
                    total_gb = _parse_decimal(raw_row[col_idx["total_gb"]], "total_gb")
                    inode_pct = _parse_decimal(raw_row[col_idx["inode_pct"]], "inode_pct")

                    if total_gb <= 0:
                        raise ValueError(f"total_gb must be > 0, got {total_gb}")
                    if used_gb < 0:
                        raise ValueError(f"used_gb must be >= 0, got {used_gb}")
                    if inode_pct < 0 or inode_pct > 100:
                        raise ValueError(f"inode_pct must be within [0, 100], got {inode_pct}")
                except ValueError as exc:
                    print(f"Warning: skipping invalid CSV line {line_num}: {exc}", file=warn_stream)
                    continue

                key = (host, day)
                if key in deduped:
                    print(
                        f"Warning: duplicate snapshot for host={host!r} date={day.isoformat()} on line {line_num}; using latest row",
                        file=warn_stream,
                    )
                deduped[key] = Snapshot(
                    day=day,
                    host=host,
                    used_gb=used_gb,
                    total_gb=total_gb,
                    inode_pct=inode_pct,
                )
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise ConfigError(f"Could not read CSV file {csv_path}: {exc}") from exc

    by_host: dict[str, list[Snapshot]] = defaultdict(list)
    for snap in deduped.values():
        by_host[snap.host].append(snap)

    for host_snaps in by_host.values():
        host_snaps.sort(key=lambda s: s.day)

    return dict(by_host)


def _eval_utilization_pct(rule: dict[str, Any], snapshots: Sequence[Snapshot]) -> list[Alert]:
    threshold: Decimal = rule["threshold_pct"]
    hysteresis: Decimal = rule["hysteresis_pct"]
    message = f"utilization_pct >= {format_number(threshold)}%"

    alerts: list[Alert] = []
    active = False
    hundred = Decimal(100)

    with localcontext() as ctx:
        ctx.prec = EXACT_DECIMAL_PRECISION
        reset_threshold = threshold - hysteresis
        for snap in snapshots:
            # Cross-multiply by total_gb (> 0) for exact comparison with zero division rounding error.
            lhs = snap.used_gb * hundred
            if not active:
                if lhs >= threshold * snap.total_gb:
                    alerts.append(Alert(snap.day, rule["id"], rule["host"], message))
                    active = True
            else:
                if lhs < reset_threshold * snap.total_gb:
                    active = False

    return alerts


def _eval_daily_growth_gb(rule: dict[str, Any], snapshots: Sequence[Snapshot]) -> list[Alert]:
    min_delta: Decimal = rule["min_delta_gb"]
    streak_days: int = rule["streak_days"]
    message = f"daily_growth_gb >= {format_number(min_delta)}GB ({streak_days}d)"

    alerts: list[Alert] = []
    streak = 0
    streak_active = False

    with localcontext() as ctx:
        ctx.prec = EXACT_DECIMAL_PRECISION
        for idx in range(1, len(snapshots)):
            prev = snapshots[idx - 1]
            curr = snapshots[idx]
            day_gap = (curr.day - prev.day).days

            if day_gap != 1:
                # A missing calendar day breaks consecutive-day growth streaks.
                streak = 0
                streak_active = False
                continue

            delta = curr.used_gb - prev.used_gb
            if delta >= min_delta:
                streak += 1
                if streak >= streak_days and not streak_active:
                    alerts.append(Alert(curr.day, rule["id"], rule["host"], message))
                    streak_active = True
            else:
                streak = 0
                streak_active = False

    return alerts


def _eval_days_to_full(rule: dict[str, Any], snapshots: Sequence[Snapshot]) -> list[Alert]:
    lookback: int = rule["lookback_days"]
    max_days_left: Decimal = rule["max_days_left"]
    message = f"days_to_full <= {format_number(max_days_left)}d ({lookback}d)"

    alerts: list[Alert] = []
    active = False
    zero = Decimal(0)

    with localcontext() as ctx:
        ctx.prec = EXACT_DECIMAL_PRECISION
        for idx in range(lookback, len(snapshots)):
            start = snapshots[idx - lookback]
            curr = snapshots[idx]
            elapsed_days = Decimal((curr.day - start.day).days)
            total_growth = curr.used_gb - start.used_gb

            condition_met = False
            if total_growth > zero and elapsed_days > zero:
                remaining_gb = max(zero, curr.total_gb - curr.used_gb)
                # avg_daily_growth = total_growth / elapsed_days
                # remaining_gb / avg_daily_growth <= max_days_left
                # <=> remaining_gb * elapsed_days <= max_days_left * total_growth
                condition_met = (remaining_gb * elapsed_days) <= (max_days_left * total_growth)

            if condition_met and not active:
                alerts.append(Alert(curr.day, rule["id"], rule["host"], message))
                active = True
            elif not condition_met:
                active = False

    return alerts


def _eval_inode_divergence(rule: dict[str, Any], snapshots: Sequence[Snapshot]) -> list[Alert]:
    min_gap: Decimal = rule["min_gap_pct"]
    message = f"inode_divergence >= {format_number(min_gap)}%"

    alerts: list[Alert] = []
    prev_was_below: bool | None = None
    hundred = Decimal(100)

    with localcontext() as ctx:
        ctx.prec = EXACT_DECIMAL_PRECISION
        for snap in snapshots:
            # inode_pct - (used_gb / total_gb * 100) >= min_gap
            # <=> (inode_pct - min_gap) * total_gb >= used_gb * 100
            is_above_or_equal = (snap.inode_pct - min_gap) * snap.total_gb >= (
                snap.used_gb * hundred
            )

            if is_above_or_equal:
                if prev_was_below is True:
                    alerts.append(Alert(snap.day, rule["id"], rule["host"], message))
                prev_was_below = False
            else:
                prev_was_below = True

    return alerts


_EVALUATORS = {
    "utilization_pct": _eval_utilization_pct,
    "daily_growth_gb": _eval_daily_growth_gb,
    "days_to_full": _eval_days_to_full,
    "inode_divergence": _eval_inode_divergence,
}


def evaluate_all(
    snapshots_by_host: dict[str, list[Snapshot]], rules: Iterable[dict[str, Any]]
) -> list[Alert]:
    """Evaluate all configured rules across host timelines and return sorted alerts."""
    alerts: list[Alert] = []
    for rule in rules:
        host_snaps = snapshots_by_host.get(rule["host"])
        if not host_snaps:
            continue
        evaluator = _EVALUATORS[rule["type"]]
        alerts.extend(evaluator(rule, host_snaps))

    alerts.sort(key=lambda a: (a.day, rule_id_sort_key(a.rule_id)))
    return alerts


def format_alerts(alerts: Sequence[Alert]) -> list[str]:
    """Format alerts as space-aligned columns matching the CLI output specification."""
    if not alerts:
        return []
    rule_id_width = max(len(a.rule_id) for a in alerts)
    host_width = max(len(a.host) for a in alerts)
    return [
        a.format_line(rule_id_width=rule_id_width, host_width=host_width)
        for a in alerts
    ]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluate server disk and inode capacity alert rules."
    )
    parser.add_argument("disk_usage_csv", type=Path, help="Path to disk usage CSV file")
    parser.add_argument("rules_json", type=Path, help="Path to alert rules JSON file")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        rules = load_rules(args.rules_json)
        snapshots_by_host = load_snapshots(args.disk_usage_csv)
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    alerts = evaluate_all(snapshots_by_host, rules)
    for line in format_alerts(alerts):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
