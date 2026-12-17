# Server Disk Capacity Monitor

A zero-dependency Python 3 CLI that evaluates daily server disk and inode snapshots against configurable capacity rules and prints fired alerts chronologically.

## How to Run

Requires Python 3.9+ (standard library only; no `pip install` needed).

```bash
# Run the alert engine
python alerts.py disk_usage.csv rules.json

# Run the automated test suite (28 unit + end-to-end CLI tests)
python -m unittest discover -s tests -v
```

## Key Design Decisions

- **Exact Arithmetic**: Uses `decimal.Decimal` cross-multiplication (`used_gb * 100 >= threshold_pct * total_gb`, etc.) to prevent IEEE-754 float drift at exact thresholds, hysteresis reset boundaries, and `days_to_full` ratios.
- **Resilient CSV Parsing**: Strips optional whitespace around headers/values (including spaced quoted fields via `skipinitialspace=True`), supports UTF-8 BOM, CRLF, and extra/reordered columns, skips invalid rows with `stderr` warnings, and keeps the latest row on duplicate `(host, date)` entries.
- **Date Gaps & Ordering**: Missing calendar days break consecutive `daily_growth_gb` streaks; `days_to_full` divides window growth by actual elapsed calendar days across `lookback_days` transitions; `inode_divergence` detects rising-edge crossings from the previous recorded snapshot. State is isolated per rule `id`, and output sorts by `(date, natural_rule_id)` (`"2"` before `"10"`).

## AI Assistant Usage

- **Prompts in Brief**: (1) Summarized the build brief to define CLI scope, state transitions, and exact output strings; (2) generated the initial `alerts.py`, sample files, and `unittest` suite; (3) audited the implementation line-by-line for CSV/JSON/precision edge cases; (4) cross-checked all files and output formatting directly against the PDF brief.

## What the AI Got Wrong & What I Changed

- **Invented Pipe Output & False CSV-Spacing Claim**: The earlier AI version printed ` | ` pipe delimiters (`2026-09-03 | 1 | ...`) instead of the brief's space-aligned columns, and falsely claimed the brief's CSV had spaces after commas. Updated `Alert.format_line()` / `format_alerts()` to match the PDF's space-aligned layout, aligned `disk_usage.csv`, and corrected this README.
- **Unhandled Corrupt-File & JSON-Type Edge Cases**: Initial parsing caught only `OSError` (crashing on invalid UTF-8 `UnicodeDecodeError` or NUL-byte `csv.Error`), coerced JSON `null`/`bool` values via `str()`, and used `.isdigit()` without `.isascii()` (which crashes `int()` on Unicode digits like `"²"`). Added strict type checks, ASCII digit checks, `skipinitialspace=True`, `reader.line_num` warning accuracy, and `ConfigError` wrapping.
- **Initial Plan Gaps (Float Division, Duplicates & Lookback)**: Replaced floating-point division with `Decimal` cross-multiplication, downgraded row-level CSV errors/duplicates to `stderr` warnings so valid hosts still evaluate, enforced `lookback_days` minimum transitions, and added numeric-aware rule ID sorting.
