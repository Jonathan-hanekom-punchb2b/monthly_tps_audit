"""Monthly TPS/CTPS audit.

Reads a HubSpot contact export, screens UK phone numbers against the Selectabase
EasyCheck Batch API, redacts registered numbers using the convention already
present in the data, and writes a HubSpot-ready import CSV of only the rows that
changed, plus a per-number audit CSV and a markdown report.
"""

import argparse
import csv
import json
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
RETRY_PASS_PAUSE_SECONDS = 10

PHONE_COLUMNS = ["Mobile Phone Number", "Phone Number", "DDI Phone Number"]
TPS_COLUMN = "TPS Registered"
DATE_COLUMN = "Last TPS Checked"
ID_COLUMN = "Record ID"
EXPORT_COLUMNS = [ID_COLUMN] + PHONE_COLUMNS + [TPS_COLUMN, DATE_COLUMN]

# Present in the export but not required, and never written to the import file.
# Used only to make the unmatched-value dump and the report readable by a human.
CONTEXT_COLUMNS = ["Name", "Email", "Client"]
CLIENT_COLUMN = "Client"

REDACTED_PLACEHOLDER = "TPS - REDACTED"

# Separators seen between two numbers in one cell: "/", ",", ";", "&", "or".
PHONE_SEPARATORS = re.compile(r"\s*(?:/|,|;|&|\bor\b)\s*", re.IGNORECASE)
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
        national = "0" + _drop_trunk_zero(digits[digits.index("44") + 2:])
    elif value.startswith("0") and not digits.startswith("00"):
        national = digits
    elif digits.startswith("44") and len(digits) >= 11 and not value.startswith("+"):
        national = "0" + _drop_trunk_zero(digits[2:])
    else:
        return None

    # A UK national number never starts 00; anything that does is malformed and
    # would otherwise be screened as the wrong number.
    if national.startswith("00"):
        return None

    national = national[:11]
    return national if len(national) in (10, 11) else None


def _drop_trunk_zero(rest):
    """Drop the trunk 0 written after a country code: +44 (0)20 / +44 020 -> 20."""
    rest = rest.lstrip()
    if rest.startswith("(0)"):
        return rest[3:].lstrip()
    if rest.startswith("0"):
        return rest[1:].lstrip()
    return rest


def redaction_token(raw):
    """Build the TPS Registered token from the original display value.

    Preserves the original spacing, swapping a leading +44 / 0044 / 44 for 0, so
    output matches what is already in the sheet (TPS0 151 670 9009).
    """
    value = (raw or "").strip()
    if value.startswith("+44"):
        value = "0" + _drop_trunk_zero(value[3:])
    elif value.startswith("0044"):
        value = "0" + _drop_trunk_zero(value[4:])
    elif value.startswith("44") and len(re.sub(r"\D", "", value)) >= 11:
        value = "0" + _drop_trunk_zero(value[2:])
    return "TPS" + value


def split_phone_cell(raw):
    """Split a cell holding several numbers ("020 7017 5000 / 020 7017 5432").

    Extensions ("+44 20 7946 0123 x45") are left whole; normalise_uk_number
    already truncates them away.
    """
    value = (raw or "").strip()
    parts = [p.strip() for p in PHONE_SEPARATORS.split(value) if p.strip()]
    return parts or [value]


def known_registered(row):
    """Numbers this row's TPS Registered column already records as registered."""
    known = set()
    for token in (row.get(TPS_COLUMN) or "").split(";"):
        token = token.strip()
        if token.upper().startswith("TPS"):
            number = normalise_uk_number(token[3:])
            if number:
                known.add(number)
    return known


def is_due(row, cutoff_date, today):
    """True when the row's last check will not still be valid on the next run.

    A check made on day D is valid until D + validity days, so the row is due
    when that falls before the next run: checked < next run - validity, which
    is cutoff_date. Blank, unparseable and future dates are always due.
    """
    value = (row.get(DATE_COLUMN) or "").strip()
    if not value:
        return True
    try:
        checked = datetime.strptime(value[:10], "%Y-%m-%d").date()
    except ValueError:
        # Unparseable date: treat as due rather than silently skipping the row.
        return True
    if checked > today:
        # Nobody can have checked a number in the future; don't trust the date.
        return True
    return checked < cutoff_date


def load_cache(path, screen, max_age_hours):
    """Return (verdicts, note) from a previous run of the same screen type.

    Returns an empty dict whenever the cache cannot be trusted, so a file left
    over from a previous month can never leak into a fresh audit.
    """
    if not path or not os.path.exists(path):
        return {}, "no cache file"
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception as exc:
        return {}, "unreadable ({}), ignored".format(type(exc).__name__)

    if data.get("screen") != screen:
        return {}, "screen was '{}', now '{}', ignored".format(data.get("screen"), screen)

    try:
        age_hours = (datetime.now() - datetime.fromisoformat(data.get("written", ""))).total_seconds() / 3600.0
    except (TypeError, ValueError):
        return {}, "unparseable timestamp, ignored"

    if age_hours > max_age_hours:
        return {}, "{:.1f}h old, past --cache-max-age-hours, ignored".format(age_hours)

    verdicts = {}
    for number, verdict in (data.get("verdicts") or {}).items():
        verdicts[str(number)] = {
            "tps": bool(verdict.get("tps")),
            "ctps": bool(verdict.get("ctps")),
            "checked": bool(verdict.get("checked", True)),
        }
    return verdicts, "{:,} numbers, {:.1f}h old".format(len(verdicts), age_hours)


def save_cache(path, screen, verdicts):
    """Write the verdict cache atomically so a kill mid-write cannot corrupt it."""
    payload = {
        "screen": screen,
        "written": datetime.now().isoformat(timespec="seconds"),
        "verdicts": verdicts,
    }
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.replace(tmp_path, path)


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


def process_batches(session, username, api_key, screen, indexed_batches, total_batches,
                    verdicts, cache_path):
    """Screen a list of (batch_number, numbers) pairs, folding results into verdicts.

    Returns (failures, credits_remaining). The cache is rewritten after every
    successful batch so an interrupted run can resume where it stopped.
    """
    failures = []
    credits_remaining = None

    for position, (number, batch) in enumerate(indexed_batches, start=1):
        results, credits, error = screen_batch(session, username, api_key, batch, screen)
        if error:
            failures.append({"batch": number, "size": len(batch), "error": error})
            print("  batch {}/{}: FAILED - {}".format(number, total_batches, error))
        else:
            for item in results:
                verdicts[str(item.get("number"))] = {
                    "tps": bool(item.get("tps")),
                    "ctps": bool(item.get("ctps")),
                    "checked": bool(item.get("checked", True)),
                }
            if credits is not None:
                credits_remaining = credits
            if cache_path:
                save_cache(cache_path, screen, verdicts)
            print("  batch {}/{}: {} results, credits remaining: {}".format(
                number, total_batches, len(results), credits))

        if position < len(indexed_batches):
            time.sleep(BATCH_PAUSE_SECONDS)

    return failures, credits_remaining


def write_report(path, ctx):
    lines = []
    add = lines.append

    add("# TPS/CTPS Audit Report")
    add("")
    add("**Run:** " + ctx["timestamp"])
    add("**Input:** `" + ctx["input_name"] + "`")
    mode_line = "**Mode:** `" + ctx["mode"] + "`"
    if ctx["mode"] == "due":
        mode_line += (" (checks valid {} days, next run in {} days: rows last checked before {} "
                      "or with a blank, unparseable or future date)").format(
            ctx["validity_days"], ctx["next_run_days"], ctx["cutoff"])
    add(mode_line)
    screen_label = {"b": "TPS and CTPS", "t": "TPS only", "c": "CTPS only"}[ctx["screen"]]
    add("**Screen:** `" + ctx["screen"] + "` (" + screen_label + ")")
    add("**Date stamping:** " + ("every row holding a phone value (`--stamp-all-with-phone`)"
                                 if ctx["stamp_all"] else "rows with a live API verdict only"))
    add("**Cache:** " + ctx["cache_note"])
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
    if ctx["mode"] == "due":
        add("| - rows skipped, last check still valid at the next run | {:,} |".format(
            ctx["rows_considered"] - ctx["selected"]))
    add("| Rows with at least one phone value | {:,} |".format(ctx["rows_with_phone"]))
    add("| - distinct Record IDs among them | {:,} |".format(ctx["phone_record_ids"]))
    add("| Unique UK phone numbers screened | {:,} |".format(ctx["unique_numbers"]))
    add("| - answered from cache | {:,} |".format(ctx["cache_hits"]))
    add("| - sent to the API | {:,} |".format(ctx["sent_to_api"]))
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
    add("| Cells holding a number already in TPS Registered, redacted without a check | {:,} |".format(
        ctx["known_redacted_cells"]))
    add("| Phone cells redacted | {:,} |".format(ctx["redacted_cells"]))
    add("| Rows with at least one redaction | {:,} |".format(ctx["redacted_rows"]))
    add("")
    add("## Date stamping")
    add("")
    add("| Metric | Count |")
    add("|---|---|")
    add("| Rows stamped with a new check date | {:,} |".format(ctx["rows_stamped"]))
    add("| - of those, stamped without a live API verdict | {:,} |".format(ctx["stamped_without_verdict"]))
    add("| Rows held back because their batch failed | {:,} |".format(ctx["rows_excluded_failed"]))
    add("| Duplicate Record ID rows collapsed in the import file | {:,} |".format(ctx["duplicates_collapsed"]))
    add("| **Rows exported for HubSpot import** | **{:,}** |".format(ctx["exported_rows"]))
    if ctx["stamp_all"]:
        add("")
        add("`--stamp-all-with-phone` records a check date on rows the API never screened "
            "(non-UK formats, cells already redacted). This is deliberate for this run. Rows whose "
            "numbers sat in a failed batch are still held back.")
    if ctx["duplicate_conflicts"]:
        add("")
        add("**Warning:** {} Record ID(s) appeared more than once with differing values in the "
            "exported columns. The last occurrence was kept. Check these before importing: {}".format(
                len(ctx["duplicate_conflicts"]), ", ".join(ctx["duplicate_conflicts"][:20])))
    add("")
    add("## Skipped")
    add("")
    add("| Metric | Count |")
    add("|---|---|")
    add("| Non-UK phone values skipped | {:,} |".format(ctx["skipped_non_uk"]))
    add("| Cells already redacted in a previous run | {:,} |".format(ctx["skipped_already_redacted"]))
    add("| Failed batches | {} |".format(len(ctx["failed_batches"])))

    if ctx["client_stats"]:
        add("")
        add("## By client")
        add("")
        add("| Client | Rows with a phone value | Rows stamped | Rows redacted | Values not screened |")
        add("|---|---|---|---|---|")
        for client in sorted(ctx["client_stats"]):
            stats = ctx["client_stats"][client]
            add("| {} | {:,} | {:,} | {:,} | {:,} |".format(
                client or "(blank)", stats["rows"], stats["stamped"],
                stats["redacted"], stats["unmatched"]))

    add("")
    add("## Output files")
    add("")
    add("- `" + ctx["import_name"] + "` - import to HubSpot keyed on `Record ID`")
    add("- `" + ctx["audit_name"] + "` - per-number screening results")
    if ctx["unmatched_name"]:
        add("- `" + ctx["unmatched_name"] + "` - phone values that were not screened, for review")
    add("- `" + ctx["report_name"] + "` - this report")
    add("")
    add("Run time: {:.1f}s".format(ctx["duration"]))

    if ctx["failed_batches"]:
        add("")
        add("## Failed batches")
        add("")
        add("These still failed after an automatic retry pass, and the script exited non-zero. "
            "Their rows were left out of the import rather than given a misleading check date.")
        add("")
        for failure in ctx["failed_batches"]:
            add("- Batch {} ({} numbers): {}".format(failure["batch"], failure["size"], failure["error"]))

    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(description="Monthly TPS/CTPS audit against the Selectabase API.")
    parser.add_argument("--input", default="workflow-status-all-clients.csv")
    parser.add_argument("--mode", choices=["all", "due"], default="all",
                        help="all (default): screen every row. due: only rows whose last check "
                             "will have expired by the next run.")
    parser.add_argument("--validity-days", type=int, default=28,
                        help="How long a check stays valid (default: 28).")
    parser.add_argument("--next-run-days", type=int, default=28,
                        help="Days until the next audit run (default: 28). With both at 28, "
                             "every row last checked before today is due.")
    parser.add_argument("--limit-rows", type=int, default=None,
                        help="Process only the first N data rows (validation run).")
    parser.add_argument("--out-dir", default="output")
    parser.add_argument("--screen", default="b", choices=["b", "t", "c"])
    parser.add_argument("--stamp-all-with-phone", action="store_true",
                        help="Stamp Last TPS Checked on every row holding a phone value, including "
                             "non-UK formats and cells already redacted. Rows whose numbers sat in "
                             "a failed batch are still held back.")
    parser.add_argument("--cache", default=None,
                        help="Verdict cache path (default: <out-dir>/verdict_cache.json). Lets an "
                             "interrupted run resume without re-spending credits.")
    parser.add_argument("--ignore-cache", action="store_true",
                        help="Do not read the cache. It is still written.")
    parser.add_argument("--no-cache", action="store_true",
                        help="Do not read or write the cache at all.")
    parser.add_argument("--cache-max-age-hours", type=float, default=24.0,
                        help="Ignore a cache older than this (default: 24).")
    args = parser.parse_args()

    input_path = os.path.abspath(args.input)
    env_path = os.path.join(os.path.dirname(input_path), ".env")
    username, api_key = load_credentials(env_path)

    run_started = datetime.now()
    timestamp = run_started.strftime(TIMESTAMP_FORMAT)
    file_stamp = run_started.strftime("%Y%m%d_%H%M")
    suffix = "_sample" if args.limit_rows else ""
    os.makedirs(args.out_dir, exist_ok=True)

    today = run_started.date()
    cutoff_date = today + timedelta(days=args.next_run_days - args.validity_days)
    cache_path = None if args.no_cache else (args.cache or os.path.join(args.out_dir, "verdict_cache.json"))

    # ---------------------------------------------------------------- read
    with open(input_path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        source_fields = reader.fieldnames or []
        missing = [c for c in EXPORT_COLUMNS if c not in source_fields]
        if missing:
            sys.exit("Input is missing required columns: " + ", ".join(missing))
        rows = list(reader)

    context_columns = [c for c in CONTEXT_COLUMNS if c in source_fields]
    total_source_rows = len(rows)
    if args.limit_rows:
        rows = rows[:args.limit_rows]

    # ------------------------------------------------------------- select
    selected = [i for i, row in enumerate(rows)
                if args.mode == "all" or is_due(row, cutoff_date, today)]

    # ---------------------------------------------------- collect numbers
    number_index = defaultdict(list)  # number -> [(row_index, column, raw part)]
    known_hits = []  # (row_index, column, raw part) already recorded in TPS Registered
    rows_with_phone = set()
    unmatched = []  # (row_index, column, raw value, reason)
    skipped_non_uk = 0
    skipped_already_redacted = 0

    for i in selected:
        row = rows[i]
        known = known_registered(row)
        for column in PHONE_COLUMNS:
            value = (row.get(column) or "").strip()
            if not value:
                continue
            rows_with_phone.add(i)
            if value.upper().startswith("TPS"):
                skipped_already_redacted += 1
                unmatched.append((i, column, value, "already redacted"))
                continue
            uk_parts = [(part, normalise_uk_number(part)) for part in split_phone_cell(value)]
            uk_parts = [(part, number) for part, number in uk_parts if number]
            if not uk_parts:
                skipped_non_uk += 1
                unmatched.append((i, column, value, "non-UK format"))
                continue
            for part, number in uk_parts:
                if number in known:
                    known_hits.append((i, column, part))
                else:
                    number_index[number].append((i, column, part))

    unique_numbers = sorted(number_index)

    # --------------------------------------------------------------- cache
    if cache_path and not args.ignore_cache:
        cached, cache_note = load_cache(cache_path, args.screen, args.cache_max_age_hours)
    elif cache_path:
        cached, cache_note = {}, "read disabled (--ignore-cache), still written"
    else:
        cached, cache_note = {}, "disabled (--no-cache)"

    verdicts = {n: cached[n] for n in unique_numbers if n in cached}
    to_screen = [n for n in unique_numbers if n not in verdicts]
    batches = [to_screen[i:i + BATCH_SIZE] for i in range(0, len(to_screen), BATCH_SIZE)]
    credits_per_number = 2 if args.screen == "b" else 1

    print("Source rows: {:,}".format(total_source_rows))
    if args.limit_rows:
        print("Limited to first {:,} rows".format(len(rows)))
    print("Mode: " + args.mode + (" (rows last checked before {})".format(cutoff_date)
                                  if args.mode == "due" else ""))
    print("Rows selected: {:,}".format(len(selected)))
    print("Rows with a phone value: {:,}".format(len(rows_with_phone)))
    print("Date stamping: " + ("every row with a phone value" if args.stamp_all_with_phone
                               else "rows with a live API verdict only"))
    print("Cache: " + cache_note)
    print("Unique UK numbers: {:,} ({:,} cached, {:,} to screen in {} batch(es))".format(
        len(unique_numbers), len(verdicts), len(to_screen), len(batches)))
    print("Estimated credits: {:,}".format(len(to_screen) * credits_per_number))

    # -------------------------------------------------------------- screen
    session = requests.Session()
    indexed_batches = list(enumerate(batches, start=1))
    failed_batches, credits_remaining = process_batches(
        session, username, api_key, args.screen, indexed_batches, len(batches), verdicts, cache_path)

    if failed_batches:
        print("Retrying {} failed batch(es) in {}s...".format(len(failed_batches), RETRY_PASS_PAUSE_SECONDS))
        time.sleep(RETRY_PASS_PAUSE_SECONDS)
        retry_batches = [(f["batch"], batches[f["batch"] - 1]) for f in failed_batches]
        failed_batches, retry_credits = process_batches(
            session, username, api_key, args.screen, retry_batches, len(batches), verdicts, cache_path)
        if retry_credits is not None:
            credits_remaining = retry_credits

    failed_numbers = set()
    for failure in failed_batches:
        failed_numbers.update(batches[failure["batch"] - 1])
    failed_rows = {i for n in failed_numbers for i, _, _ in number_index.get(n, [])}

    # --------------------------------------------------------------- apply
    screened_rows = set()
    redacted_rows = set()
    redacted_cells = 0
    numbers_redacted = set()
    tps_only = ctps_only = both = clean = unchecked = 0

    def redact(row_index, column, part):
        """Redact a cell and record the registered part in TPS Registered.

        Returns True if the cell was not already redacted, so a cell holding two
        registered numbers counts once.
        """
        row = rows[row_index]
        newly = row.get(column) != REDACTED_PLACEHOLDER
        row[column] = REDACTED_PLACEHOLDER

        # Compare by number, not text: "TPS07700900123" and "TPS07700 900123"
        # are the same registration.
        if normalise_uk_number(part) not in known_registered(row):
            token = redaction_token(part)
            existing = (row.get(TPS_COLUMN) or "").strip()
            parts = [p.strip() for p in existing.split(";") if p.strip()] if existing else []
            parts.append(token)
            row[TPS_COLUMN] = "; ".join(parts)

        redacted_rows.add(row_index)
        return newly

    # Numbers this contact was already redacted for, written back into a phone
    # field since. They are not re-screened; they are suppressed straight away.
    known_redacted_cells = 0
    for row_index, column, part in known_hits:
        if redact(row_index, column, part):
            known_redacted_cells += 1
            redacted_cells += 1

    for number in unique_numbers:
        verdict = verdicts.get(number)
        if not verdict or not verdict["checked"]:
            unchecked += 1
            continue

        hits = number_index[number]
        for row_index, _, _ in hits:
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
        for row_index, column, part in hits:
            if redact(row_index, column, part):
                redacted_cells += 1

    # ----------------------------------------------------------- date stamp
    # A failed batch must never produce a check date, whatever the stamping mode.
    if args.stamp_all_with_phone:
        stamp_rows = rows_with_phone - failed_rows
    else:
        stamp_rows = set(screened_rows)

    for row_index in stamp_rows:
        rows[row_index][DATE_COLUMN] = timestamp

    # Rows carrying a redaction are exported even if they were held back from
    # stamping, so the redaction still reaches HubSpot.
    changed_rows = stamp_rows | redacted_rows
    stamped_without_verdict = len(stamp_rows - screened_rows)
    rows_excluded_failed = len(rows_with_phone & failed_rows) if args.stamp_all_with_phone else 0

    # ------------------------------------------------- dedupe by Record ID
    by_record_id = {}
    duplicate_conflicts = []
    for row_index in sorted(changed_rows):
        record_id = (rows[row_index].get(ID_COLUMN) or "").strip()
        key = record_id if record_id else ("row", row_index)
        previous = by_record_id.get(key)
        if previous is not None:
            before = [rows[previous].get(c, "") for c in EXPORT_COLUMNS]
            after = [rows[row_index].get(c, "") for c in EXPORT_COLUMNS]
            if before != after and record_id not in duplicate_conflicts:
                duplicate_conflicts.append(record_id)
        by_record_id[key] = row_index  # keep the last occurrence

    duplicates_collapsed = len(changed_rows) - len(by_record_id)
    export_indexes = sorted(by_record_id.values())

    # -------------------------------------------------- per-client summary
    client_stats = {}
    if CLIENT_COLUMN in context_columns:
        tally = defaultdict(lambda: {"rows": 0, "stamped": 0, "redacted": 0, "unmatched": 0})
        for row_index in rows_with_phone:
            tally[(rows[row_index].get(CLIENT_COLUMN) or "").strip()]["rows"] += 1
        for row_index in stamp_rows:
            tally[(rows[row_index].get(CLIENT_COLUMN) or "").strip()]["stamped"] += 1
        for row_index in redacted_rows:
            tally[(rows[row_index].get(CLIENT_COLUMN) or "").strip()]["redacted"] += 1
        for row_index, _, _, _ in unmatched:
            tally[(rows[row_index].get(CLIENT_COLUMN) or "").strip()]["unmatched"] += 1
        client_stats = dict(tally)

    phone_record_ids = len({(rows[i].get(ID_COLUMN) or "").strip() for i in rows_with_phone})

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
            hits = len(set(r for r, _, _ in number_index[number]))
            if not verdict:
                writer.writerow([number, "", "", "", hits, "", "no result"])
            else:
                writer.writerow([
                    number, verdict["tps"], verdict["ctps"], verdict["checked"], hits,
                    number in numbers_redacted,
                    "ok" if verdict["checked"] else "not checked by API",
                ])

    unmatched_path = None
    if unmatched:
        unmatched_path = os.path.join(args.out_dir, "unmatched_{}{}.csv".format(file_stamp, suffix))
        with open(unmatched_path, "w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow([ID_COLUMN] + context_columns + ["column", "value", "reason"])
            for row_index, column, value, reason in unmatched:
                row = rows[row_index]
                writer.writerow([row.get(ID_COLUMN, "")] + [row.get(c, "") for c in context_columns]
                                + [column, value, reason])

    credits_used = len(to_screen) * credits_per_number
    duration = (datetime.now() - run_started).total_seconds()

    report_path = os.path.join(args.out_dir, "report_{}{}.md".format(file_stamp, suffix))
    write_report(report_path, {
        "timestamp": timestamp,
        "input_name": os.path.basename(input_path),
        "mode": args.mode,
        "cutoff": cutoff_date,
        "validity_days": args.validity_days,
        "next_run_days": args.next_run_days,
        "known_redacted_cells": known_redacted_cells,
        "screen": args.screen,
        "stamp_all": args.stamp_all_with_phone,
        "cache_note": cache_note,
        "is_sample": bool(args.limit_rows),
        "total_source_rows": total_source_rows,
        "rows_considered": len(rows),
        "selected": len(selected),
        "rows_with_phone": len(rows_with_phone),
        "phone_record_ids": phone_record_ids,
        "unique_numbers": len(unique_numbers),
        "cache_hits": len(unique_numbers) - len(to_screen),
        "sent_to_api": len(to_screen),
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
        "rows_stamped": len(stamp_rows),
        "stamped_without_verdict": stamped_without_verdict,
        "rows_excluded_failed": rows_excluded_failed,
        "duplicates_collapsed": duplicates_collapsed,
        "duplicate_conflicts": duplicate_conflicts,
        "exported_rows": len(export_indexes),
        "skipped_non_uk": skipped_non_uk,
        "skipped_already_redacted": skipped_already_redacted,
        "failed_batches": failed_batches,
        "client_stats": client_stats,
        "import_name": os.path.basename(import_path),
        "audit_name": os.path.basename(audit_path),
        "unmatched_name": os.path.basename(unmatched_path) if unmatched_path else None,
        "report_name": os.path.basename(report_path),
        "duration": duration,
    })

    print("")
    print("Numbers registered (redacted): {:,}".format(len(numbers_redacted)))
    print("Phone cells redacted:          {:,}".format(redacted_cells))
    print("Rows stamped:                  {:,} ({:,} without a live API verdict)".format(
        len(stamp_rows), stamped_without_verdict))
    if rows_excluded_failed:
        print("Rows held back (failed batch): {:,}".format(rows_excluded_failed))
    if duplicates_collapsed:
        print("Duplicate Record ID rows:      {:,} collapsed".format(duplicates_collapsed))
    if duplicate_conflicts:
        print("WARNING: {} duplicate Record ID(s) differed across exported columns; last kept".format(
            len(duplicate_conflicts)))
    print("Rows exported:                 {:,}".format(len(export_indexes)))
    print("Credits used:                  {:,}".format(credits_used))
    if failed_batches:
        print("FAILED BATCHES:                {} (after retry)".format(len(failed_batches)))

    print("")
    print("  " + import_path)
    print("  " + audit_path)
    if unmatched_path:
        print("  " + unmatched_path)
    print("  " + report_path)

    if failed_batches:
        print("")
        print("Batches are still failing after the retry pass. Do not treat this run as complete.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
