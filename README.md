# Server Disk Capacity Monitor

A zero-dependency Python 3 CLI that evaluates daily server disk and inode snapshots against configurable capacity rules and prints fired alerts chronologically.

## How to Run

Requires Python 3.9+ (standard library only; no `pip install` needed).

```bash
# Run the alert engine
python alerts.py disk_usage.csv rules.json

# Run the automated test suite (38 unit + end-to-end CLI tests)
python -m unittest discover -s tests -v
```

On Windows Command Prompt (switching from another drive to your local clone):

```cmd
cd /d E:\CLI_based\server-disk-monitor
python alerts.py disk_usage.csv rules.json
python -m unittest discover -s tests -v
```

## Key Design Decisions

- **Exact Arithmetic**: Uses `decimal.Decimal` cross-multiplication (`used_gb * 100 >= threshold_pct * total_gb`, etc.) inside a 500-digit `localcontext` with strict magnitude/precision bounds to prevent IEEE-754 float drift, silent 28-digit Decimal rounding, overflow, and DoS.
- **Resilient & Strict Parsing**: `json.loads` uses `parse_float=Decimal` and rejects `NaN`/`Infinity`, duplicate keys, deeply nested/huge JSON, and control characters. CSV parsing strips optional whitespace (including spaced quoted fields via `skipinitialspace=True`), enforces `YYYY-MM-DD`, rejects duplicate required columns and malformed files (`ConfigError`), skips bad rows with `stderr` warnings, and keeps the latest row on duplicate `(host, date)`.
- **Date Gaps & Ordering**: Missing calendar days break `daily_growth_gb` streaks; `days_to_full` normalizes growth by elapsed calendar days across `lookback_days` transitions; `inode_divergence` detects rising-edge crossings from the previous recorded snapshot. State is isolated per rule `id`, and output sorts by `(date, numeric_rule_id)` (`"2"` before `"10"`, without `int()` digit-limit crashes).

## AI Assistant Usage

- **Tools Used**: ChatGPT (initial brainstorming & audit checklist), Gemini (plan review & initial code), and Google Antigravity (testing, end-to-end audit, hardening, and PDF verification).
- **Prompts in Brief** (cleaned up for clarity):
  1. *"Read this assessment brief and tell me what actually needs to be built, what the rules mean, and how to keep it simple."* (ChatGPT)
  2. *"Check whether ChatGPT's plan misses anything from the brief, and give me the folder structure and initial code."* (Gemini)
  3. *"Run and audit the project for edge cases like out-of-order dates, bad CSV rows, precision issues, and rule sorting, and add tests."* (Antigravity)
  4. *"Check if everything matches the PDF brief's exact output format and requirements, and fix any mismatches."* (Antigravity)
  5. *"Since AI-generated code often has hidden issues, give me a comprehensive checklist of bugs, security risks, and code quality problems to pass to my coding agent so it can fix them without breaking functionality."* (ChatGPT)
  6. *"Do a full end-to-end audit covering bugs, input validation, security, error handling, accuracy, quality, performance, testing, CLI, and docs; fix genuine issues without changing intended behavior."* (Antigravity)

## What the AI Got Wrong & What I Changed

- **Invented Pipe Output & False CSV-Spacing Claim**: The earlier AI version printed ` | ` pipe delimiters instead of the brief's space-aligned columns and falsely claimed the brief's CSV had spaces after commas. Updated `Alert.format_line()` / `format_alerts()`, aligned `disk_usage.csv`, and corrected this README.
- **Security, Parsing & Precision Gaps**: Earlier code missed `UnicodeDecodeError`/`csv.Error`/`RecursionError`/huge-int `ValueError`, accepted non-standard JSON `NaN`/`Infinity`, duplicate JSON keys, duplicate required CSV columns, underscores (`1_000`), and control characters (log/stdout injection). It also suffered 28-digit Decimal rounding in `format_number()` and comparisons, exponent DoS (`1e10000`/`1e-10000`), Python 3.9 vs 3.11+ `fromisoformat()` mismatch, and `int()` 4300-digit crashes in `rule_id_sort_key()`. Hardened all of these with minimal changes and regression tests.
- **Initial Plan Gaps**: Replaced float division with exact `Decimal` cross-multiplication, downgraded row-level CSV errors/duplicates to `stderr` warnings so valid hosts still evaluate, enforced `lookback_days` minimum transitions, and added numeric-aware rule ID sorting.
