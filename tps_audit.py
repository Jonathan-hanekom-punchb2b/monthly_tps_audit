"""Monthly TPS/CTPS audit.

Reads a HubSpot contact export, screens UK phone numbers against the Selectabase
EasyCheck Batch API, redacts registered numbers using the convention already
present in the data, and writes a HubSpot-ready import CSV of only the rows that
changed, plus a per-number audit CSV and a markdown report.
"""

import argparse
import csv
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta

import requests

BATCH_URL = "https://www.selectabase.co.uk/api/v1/batchtps"
BATCH_SIZE = 1000
BATCH_PAUSE_SECONDS = 1
MAX_ATTEMPTS = 3

PHONE_COLUMNS = ["Mobile Phone Number", "Phone Number", "DDI Phone Number"]
TPS_COLUMN = "TPS Registered"
DATE_COLUMN = "Last TPS Checked"
ID_COLUMN = "Record ID"
EXPORT_COLUMNS = [ID_COLUMN] + PHONE_COLUMNS + [TPS_COLUMN, DATE_COLUMN]

REDACTED_PLACEHOLDER = "TPS - REDACTED"
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M"

csv.field_size_limit(10 * 1024 * 1024)


def load_credentials(env_path):
    """Read SELECTABASE_API_USERNAME / SELECTABASE_API_KEY from a .env file.

    Environment variables take precedence so the script can run without the file.
    """
    values = {}
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8-sig") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")

    username = os.environ.get("SELECTABASE_API_USERNAME") or values.get("SELECTABASE_API_USERNAME")
    api_key = os.environ.get("SELECTABASE_API_KEY") or values.get("SELECTABASE_API_KEY")

    if not username or not api_key:
        sys.exit(
            "Missing credentials. Set SELECTABASE_API_USERNAME and SELECTABASE_API_KEY "
            "in .env or in the environment."
        )
    return username, api_key


def normalise_uk_number(raw):
    """Return the 10-11 digit UK national form of a phone cell, or None.

    None means "do not screen": blank, already redacted, or not a UK number.
    Mirrors the cleaning the API performs (non-numerics stripped, truncated to
    the first 11 digits).
    """
    value = (raw or "").strip()
    if not value or value.upper().startswith("TPS"):
        return None

    digits = re.sub(r"\D", "", value)
    if not digits:
        return None

    compact = value.replace(" ", "")
    if compact.startswith("+44") or digits.startswith("0044"):
        national = "0" + digits[digits.index("44") + 2:]
    elif value.startswith("0") and not digits.startswith("00"):
        national = digits
    elif digits.startswith("44") and len(digits) >= 11 and not value.startswith("+"):
        national = "0" + digits[2:]
    else:
        return None

    national = national[:11]
    return national if len(national) in (10, 11) else None


def redaction_token(raw):
    """Build the TPS Registered token from the original display value.

    Preserves the original spacing, swapping a leading +44 / 0044 / 44 for 0, so
    output matches what is already in the sheet (TPS0 151 670 9009).
    """
    value = (raw or "").strip()
    if value.startswith("+44"):
        value = "0" + value[3:].lstrip()
    elif value.startswith("0044"):
        value = "0" + value[4:].lstrip()
    elif value.startswith("44") and len(re.sub(r"\D", "", value)) >= 11:
        value = "0" + value[2:].lstrip()
    return "TPS" + value


def is_stale(row, cutoff_date):
    value = (row.get(DATE_COLUMN) or "").strip()
    if not value:
        return True
    try:
        checked = datetime.strptime(value[:10], "%Y-%m-%d").date()
    except ValueError:
        # Unparseable date: treat as stale rather than silently skipping the row.
        return True
    return checked < cutoff_date


def screen_batch(session, username, api_key, numbers, screen):
    """POST one batch. Returns (results, credits, error) - error None on success."""
    payload = {
        "username": username,
        "api_key": api_key,
        "phonenumbers": ",".join(numbers),
        "screen": screen,
    }

    last_error = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = session.post(BATCH_URL, data=payload, timeout=180)
            if response.status_code == 200:
                data = response.json()
                if data.get("error"):
                    last_error = "API error: " + str(data["error"])
                else:
                    return data.get("result", []), data.get("credits"), None
            else:
                last_error = "HTTP {}: {}".format(response.status_code, response.text[:200])
        except Exception as exc:  # network, timeout, bad JSON
            last_error = "{}: {}".format(type(exc).__name__, exc)

        if attempt < MAX_ATTEMPTS:
            time.sleep(2 ** attempt)

    return [], None, last_error


def write_report(path, ctx):
    lines = []
    add = lines.append

    add("# TPS/CTPS Audit Report")
    add("")
    add("**Run:** " + ctx["timestamp"])
    add("**Input:** `" + ctx["input_name"] + "`")
    mode_line = "**Mode:** `" + ctx["mode"] + "`"
    if ctx["mode"] == "stale":
        mode_line += " (cutoff {}, {} days)".format(ctx["cutoff"], ctx["days"])
    add(mode_line)
    screen_label = {"b": "TPS and CTPS", "t": "TPS only", "c": "CTPS only"}[ctx["screen"]]
    add("**Screen:** `" + ctx["screen"] + "` (" + screen_label + ")")
    if ctx["is_sample"]:
        add("**Sample run:** first {:,} rows only".format(ctx["rows_considered"]))
    add("")
    add("## Volume")
    add("")
    add("| Metric | Count |")
    add("|---|---|")
    add("| Records exported from HubSpot (rows in source CSV) | {:,} |".format(ctx["total_source_rows"]))
    add("| Rows considered this run | {:,} |".format(ctx["rows_considered"]))
    add("| Rows selected by mode | {:,} |".format(ctx["selected"]))
    add("| Unique UK phone numbers screened | {:,} |".format(ctx["unique_numbers"]))
    add("| API batch calls | {} |".format(ctx["batch_count"]))
    add("| **Credits used** | **{:,}** |".format(ctx["credits_used"]))
    add("| Credits remaining (per API) | {} |".format(
        "{:,}".format(ctx["credits_remaining"]) if isinstance(ctx["credits_remaining"], int) else "n/a"))
    add("")
    add("## Results")
    add("")
    add("| Metric | Count |")
    add("|---|---|")
    add("| New TPS/CTPS numbers found and redacted | {:,} |".format(ctx["numbers_redacted"]))
    add("| - registered on TPS only | {:,} |".format(ctx["tps_only"]))
    add("| - registered on CTPS only | {:,} |".format(ctx["ctps_only"]))
    add("| - registered on both | {:,} |".format(ctx["both"]))
    add("| Numbers clean (not registered) | {:,} |".format(ctx["clean"]))
    add("| Numbers not checked by the API | {:,} |".format(ctx["unchecked"]))
    add("| Phone cells redacted | {:,} |".format(ctx["redacted_cells"]))
    add("| Rows with at least one redaction | {:,} |".format(ctx["redacted_rows"]))
    add("| **Rows exported for HubSpot import** | **{:,}** |".format(ctx["exported_rows"]))
    add("")
    add("## Skipped")
    add("")
    add("| Metric | Count |")
    add("|---|---|")
    add("| Non-UK phone values skipped | {:,} |".format(ctx["skipped_non_uk"]))
    add("| Cells already redacted in a previous run | {:,} |".format(ctx["skipped_already_redacted"]))
    add("| Failed batches | {} |".format(len(ctx["failed_batches"])))
    add("")
    add("## Output files")
    add("")
    add("- `" + ctx["import_name"] + "` - import to HubSpot keyed on `Record ID`")
    add("- `" + ctx["audit_name"] + "` - per-number screening results")
    add("- `" + ctx["report_name"] + "` - this report")
    add("")
    add("Run time: {:.1f}s".format(ctx["duration"]))

    if ctx["failed_batches"]:
        add("")
        add("## Failed batches")
        add("")
        for failure in ctx["failed_batches"]:
            add("- Batch {} ({} numbers): {}".format(failure["batch"], failure["size"], failure["error"]))

    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(description="Monthly TPS/CTPS audit against the Selectabase API.")
    parser.add_argument("--input", default="workflow-status-all-clients.csv")
    parser.add_argument("--mode", choices=["all", "stale"], default="all",
                        help="all (default): screen every row. stale: only rows last checked more "
                             "than --days ago, or never.")
    parser.add_argument("--days", type=int, default=28)
    parser.add_argument("--limit-rows", type=int, default=None,
                        help="Process only the first N data rows (validation run).")
    parser.add_argument("--out-dir", default="output")
    parser.add_argument("--screen", default="b", choices=["b", "t", "c"])
    args = parser.parse_args()

    input_path = os.path.abspath(args.input)
    env_path = os.path.join(os.path.dirname(input_path), ".env")
    username, api_key = load_credentials(env_path)

    run_started = datetime.now()
    timestamp = run_started.strftime(TIMESTAMP_FORMAT)
    file_stamp = run_started.strftime("%Y%m%d_%H%M")
    suffix = "_sample" if args.limit_rows else ""
    os.makedirs(args.out_dir, exist_ok=True)

    cutoff_date = (run_started - timedelta(days=args.days)).date()

    # ---------------------------------------------------------------- read
    with open(input_path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        source_fields = reader.fieldnames or []
        missing = [c for c in EXPORT_COLUMNS if c not in source_fields]
        if missing:
            sys.exit("Input is missing required columns: " + ", ".join(missing))
        rows = list(reader)

    total_source_rows = len(rows)
    if args.limit_rows:
        rows = rows[:args.limit_rows]

    # ------------------------------------------------------------- select
    selected = [i for i, row in enumerate(rows)
                if args.mode == "all" or is_stale(row, cutoff_date)]

    # ---------------------------------------------------- collect numbers
    number_index = defaultdict(list)  # number -> [(row_index, column)]
    skipped_non_uk = 0
    skipped_already_redacted = 0

    for i in selected:
        row = rows[i]
        for column in PHONE_COLUMNS:
            value = (row.get(column) or "").strip()
            if not value:
                continue
            if value.upper().startswith("TPS"):
                skipped_already_redacted += 1
                continue
            number = normalise_uk_number(value)
            if number is None:
                skipped_non_uk += 1
                continue
            number_index[number].append((i, column))

    unique_numbers = sorted(number_index)
    batches = [unique_numbers[i:i + BATCH_SIZE] for i in range(0, len(unique_numbers), BATCH_SIZE)]
    credits_per_number = 2 if args.screen == "b" else 1

    print("Source rows: {:,}".format(total_source_rows))
    if args.limit_rows:
        print("Limited to first {:,} rows".format(len(rows)))
    print("Mode: " + args.mode + (" (cutoff {})".format(cutoff_date) if args.mode == "stale" else ""))
    print("Rows selected: {:,}".format(len(selected)))
    print("Unique UK numbers: {:,} in {} batch(es)".format(len(unique_numbers), len(batches)))
    print("Estimated credits: {:,}".format(len(unique_numbers) * credits_per_number))

    # -------------------------------------------------------------- screen
    verdicts = {}
    failed_batches = []
    credits_remaining = None
    session = requests.Session()

    for n, batch in enumerate(batches, start=1):
        results, credits, error = screen_batch(session, username, api_key, batch, args.screen)
        if error:
            failed_batches.append({"batch": n, "size": len(batch), "error": error})
            print("  batch {}/{}: FAILED - {}".format(n, len(batches), error))
        else:
            for item in results:
                verdicts[str(item.get("number"))] = {
                    "tps": bool(item.get("tps")),
                    "ctps": bool(item.get("ctps")),
                    "checked": bool(item.get("checked", True)),
                }
            if credits is not None:
                credits_remaining = credits
            print("  batch {}/{}: {} results, credits remaining: {}".format(
                n, len(batches), len(results), credits))

        if n < len(batches):
            time.sleep(BATCH_PAUSE_SECONDS)

    # --------------------------------------------------------------- apply
    screened_rows = set()
    redacted_rows = set()
    redacted_cells = 0
    numbers_redacted = set()
    tps_only = ctps_only = both = clean = unchecked = 0

    for number in unique_numbers:
        verdict = verdicts.get(number)
        if not verdict or not verdict["checked"]:
            unchecked += 1
            continue

        hits = number_index[number]
        for row_index, _ in hits:
            screened_rows.add(row_index)

        if verdict["tps"] and verdict["ctps"]:
            both += 1
        elif verdict["tps"]:
            tps_only += 1
        elif verdict["ctps"]:
            ctps_only += 1
        else:
            clean += 1
            continue

        numbers_redacted.add(number)
        for row_index, column in hits:
            row = rows[row_index]
            token = redaction_token(row.get(column))
            row[column] = REDACTED_PLACEHOLDER

            existing = (row.get(TPS_COLUMN) or "").strip()
            parts = [p.strip() for p in existing.split(";") if p.strip()] if existing else []
            if token not in parts:
                parts.append(token)
            row[TPS_COLUMN] = "; ".join(parts)

            redacted_cells += 1
            redacted_rows.add(row_index)

    for row_index in screened_rows:
        rows[row_index][DATE_COLUMN] = timestamp

    export_indexes = sorted(screened_rows)

    # ------------------------------------------------------------- outputs
    import_path = os.path.join(args.out_dir, "hubspot_import_{}{}.csv".format(file_stamp, suffix))
    with open(import_path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=EXPORT_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row_index in export_indexes:
            writer.writerow({c: rows[row_index].get(c, "") for c in EXPORT_COLUMNS})

    audit_path = os.path.join(args.out_dir, "audit_{}{}.csv".format(file_stamp, suffix))
    with open(audit_path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(["number", "tps", "ctps", "checked", "row_hits", "redacted", "status"])
        for number in unique_numbers:
            verdict = verdicts.get(number)
            hits = len(set(r for r, _ in number_index[number]))
            if not verdict:
                writer.writerow([number, "", "", "", hits, "", "no result"])
            else:
                writer.writerow([
                    number, verdict["tps"], verdict["ctps"], verdict["checked"], hits,
                    number in numbers_redacted,
                    "ok" if verdict["checked"] else "not checked by API",
                ])

    credits_used = len(unique_numbers) * credits_per_number
    duration = (datetime.now() - run_started).total_seconds()

    report_path = os.path.join(args.out_dir, "report_{}{}.md".format(file_stamp, suffix))
    write_report(report_path, {
        "timestamp": timestamp,
        "input_name": os.path.basename(input_path),
        "mode": args.mode,
        "cutoff": cutoff_date,
        "days": args.days,
        "screen": args.screen,
        "is_sample": bool(args.limit_rows),
        "total_source_rows": total_source_rows,
        "rows_considered": len(rows),
        "selected": len(selected),
        "unique_numbers": len(unique_numbers),
        "batch_count": len(batches),
        "credits_used": credits_used,
        "credits_remaining": credits_remaining,
        "numbers_redacted": len(numbers_redacted),
        "tps_only": tps_only,
        "ctps_only": ctps_only,
        "both": both,
        "clean": clean,
        "unchecked": unchecked,
        "redacted_cells": redacted_cells,
        "redacted_rows": len(redacted_rows),
        "exported_rows": len(export_indexes),
        "skipped_non_uk": skipped_non_uk,
        "skipped_already_redacted": skipped_already_redacted,
        "failed_batches": failed_batches,
        "import_name": os.path.basename(import_path),
        "audit_name": os.path.basename(audit_path),
        "report_name": os.path.basename(report_path),
        "duration": duration,
    })

    print("")
    print("Numbers registered (redacted): {:,}".format(len(numbers_redacted)))
    print("Phone cells redacted:          {:,}".format(redacted_cells))
    print("Rows exported:                 {:,}".format(len(export_indexes)))
    print("Credits used:                  {:,}".format(credits_used))
    if failed_batches:
        print("FAILED BATCHES:                {}".format(len(failed_batches)))
    print("")
    print("  " + import_path)
    print("  " + audit_path)
    print("  " + report_path)


if __name__ == "__main__":
    main()
