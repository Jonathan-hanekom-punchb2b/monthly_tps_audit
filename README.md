# Monthly TPS/CTPS Audit

Screens the phone numbers on our HubSpot contact records against the UK **Telephone Preference Service (TPS)**
and **Corporate Telephone Preference Service (CTPS)** do-not-call registers, redacts any number that comes back
registered, and produces a CSV you import straight back into HubSpot.

This replaces the old Google Sheets + Apps Script process, where numbers were copied to a TPS tab, checked in batches, then find-and-replaced by hand across the sheet.
A full run over ~173,000 records now takes about 95 seconds.

## What it does

1. Reads the HubSpot contact export CSV. With `--mode due`, keeps only rows whose last check will have
   expired by the next run (see "Due mode").
2. Picks out UK numbers (leading `0`, `+44`, `0044` or `44`) from **Mobile Phone Number**, **Phone Number**,
   and **DDI Phone Number**. Anything that isn't UK (other country codes, US-style bracketed numbers) is
   skipped, as is anything already redacted. A cell holding two numbers (`020 7017 5000 / 020 7017 5432`) has
   each one screened, and the cell is redacted if either is registered.
3. A number already recorded in that contact's **TPS Registered** but written back into a phone field since is
   redacted again straight away, without spending credits on it.
4. Deduplicates numbers, so a number appearing on 40 records is only screened once.
5. Screens them against Selectabase EasyCheck in batches of 1,000, checking TPS and CTPS together.
6. For any number registered on **either** register:
   - the phone cell becomes the literal string `TPS - REDACTED`
   - the number is appended to **TPS Registered** as `TPS` + the original value with `+44` swapped for `0`,
     spacing preserved, multiples joined with `; `

   ```
    +447700900123      ->  TPS07700900123
    +44 20 7946 0123   ->  TPS020 7946 0123
   ```
7. Stamps **Last TPS Checked** on every row that was screened, or on every row holding a phone number if
   `--stamp-all-with-phone` is set.
8. Writes the HubSpot import CSV, a per-number audit CSV, a markdown report, and a CSV of any phone values it
   could not screen.

The source CSV is only ever read, never modified.

## Setup

Requires Python 3.9 or newer.

```bash
git clone <this-repo>
cd monthly_tps_audit
pip install -r requirements.txt
```

Create a `.env` file in the repo root with the Selectabase **API** credentials. These are not the same as the
Selectabase website login. Request them from Selectabase on 01304 383838 or sales@selectabase.co.uk.

```
SELECTABASE_API_USERNAME=your.name@punchb2b.com
SELECTABASE_API_KEY=your-api-key
```

Copy `.env.example` to `.env` as a starting point. `.env` is gitignored and must never be committed.
Environment variables of the same names override the file, if you'd rather not keep credentials on disk.

## Running it

### 1. Export from HubSpot

Export your contacts with these columns, in any order:

```
Name, Record ID, Email, Client, Mobile Phone Number, Phone Number, DDI Phone Number, TPS Registered, Last TPS Checked
```

Six of those are **required** and the script exits if any is missing: `Record ID`, the three phone
columns, `TPS Registered`, `Last TPS Checked`. `Name`, `Email` and `Client` are optional context. They
never reach the import file; they are used to make the unmatched-value dump readable and to break the
report down by client. Any other columns in the export are ignored.

Save it into the repo folder. The default filename the script looks for is
`workflow-status-all-clients.csv`.

### 2. Do a sample run first

Always sanity-check against a small slice before committing to a full run:

```bash
python tps_audit.py --limit-rows 1000
```

This screens roughly one batch and writes `*_sample` files into `output/`. Check that redacted rows look right
and the report totals reconcile.

### 3. Run the full audit

```bash
python tps_audit.py --input tps-audit-all-clients.csv --mode due
```

`--mode due` checks only rows whose last check expires before the next run. On a 28-day cycle that is nearly
everything; see "Due mode". The report shows how many rows were skipped as still valid.

Progress prints per batch. Roughly 52 batch calls and 95 seconds for a 173,000-row export.

Check the exit code before going further. A non-zero exit means batches are still failing and the run is
incomplete.

### 4. Review what wasn't screened

If `output/unmatched_<timestamp>.csv` was written, open it and sort by `reason` and `Client`. `already redacted`
rows are expected. A large or clustered set of `non-UK format` rows means real UK numbers may be getting dropped
by `normalise_uk_number()`. It needs a leading `0`, `+44`, `0044` or `44`, so a bare `7700900123` or a number
with an extension suffix falls through. Fix the pattern and re-run if it matters; the cache makes the second
pass cheap.

### 5. Import back into HubSpot

Import `output/hubspot_import_<timestamp>.csv`, mapping **Record ID** as the unique identifier. Only rows that
changed appear in the file, so nothing unchanged gets pushed.

## Options

```
python tps_audit.py [options]

  --input PATH             Source CSV (default: workflow-status-all-clients.csv)
  --mode all|due           all (default): screen every row.
                           due: only rows whose last check expires before the next run
  --validity-days N        How long a check stays valid, for --mode due (default: 28)
  --next-run-days N        Days until the next audit run, for --mode due (default: 28)
  --limit-rows N           Process only the first N rows, for validation runs
  --out-dir DIR            Where to write output (default: output)
  --screen b|t|c           b = TPS and CTPS (default), t = TPS only, c = CTPS only
  --stamp-all-with-phone   Stamp Last TPS Checked on every row holding a phone value,
                           including non-UK formats and cells already redacted
  --cache PATH             Verdict cache (default: <out-dir>/verdict_cache.json)
  --ignore-cache           Don't read the cache; still write it
  --no-cache               Don't read or write the cache at all
  --cache-max-age-hours N  Ignore a cache older than this (default: 24)
```

The script exits **non-zero** if any batch is still failing after the automatic retry pass. Check the
exit code before importing.

### `--stamp-all-with-phone`

By default only rows where the API returned a live verdict get a new `Last TPS Checked` date. That
leaves out rows whose only phone values are non-UK format, or already `TPS - REDACTED`, so those get
re-screened every month.

With the flag, every row holding a phone value is stamped and exported, screened or not. Rows with no
phone value at all are still left alone, and so are rows whose numbers sat in a **failed** batch: a
network blip must never write a check date. The report gives you the honest count under
"stamped without a live API verdict".

Use it when you deliberately want to reset the clock across the whole database. Don't use it for the
routine monthly run, because it puts a check date on numbers nobody checked.

### Cache and resuming

Verdicts are written to `output/verdict_cache.json` after every successful batch. Re-run after an
interruption and the numbers already screened are answered from the cache instead of the API, so only
the remaining batches cost credits. The cache is ignored if it was written for a different `--screen`
value or is older than `--cache-max-age-hours` (24 by default), so last month's file can never leak
into a fresh audit. The report records which of those applied.

## `recover_uk_numbers.py`

A companion script for UK numbers stored without their leading zero. Some contacts carry a phone value
as bare 10 digits in US display format, `(770) 090-0123`, which is what a UK number looks like once
something upstream has stripped the `0`. `normalise_uk_number()` skips those, so they never get
screened.

This script restores the leading `0`, screens the result, and applies the normal redaction. It is
narrow on purpose: only values that would be a valid UK national number with a `0` in front, and only
on contacts whose email is on a UK domain.

```bash
python recover_uk_numbers.py \
  --unmatched output/unmatched_<ts>.csv \
  --import-csv output/hubspot_import_<ts>.csv
```

It reads the previous run's own outputs, so the state it edits already includes that run's redactions.
`--dry-run` screens and reports without writing an import. `--all-domains` drops the email filter,
which widens the net a long way and is much riskier.

Three files come out: a **delta** import of only the affected contacts, a **merged** full import with
the redactions folded in, and a **rollback** CSV of pre-change values. Import the merged file *instead
of* the main one if you have not imported yet; import the delta *after* the main one if you have.

Runs chain. Point `--import-csv` at the previous run's merged file and the new merged file carries
both sets of changes, so you end up with one import rather than a stack of deltas. Verdicts are cached
in `verdict_cache_recovery.json`, so a second pass only pays for numbers the first one didn't screen.

**The caveat that matters.** A bare 10-digit value has no country code, so a US number and a UK number
missing its leading `0` are identical from the digits alone. `(212) 555-1234` becomes a valid-looking
London number if you prepend a `0`. The UK email-domain filter is a heuristic, not proof, and a wrong
call redacts a working number. That is what the rollback file is for. A useful corroboration: on the
August 2026 run, 75 of 1,528 recovered numbers came back TPS-registered, a 4.9% hit rate consistent
with genuine UK mobiles. Random US numbers would not match the UK register at that rate.

### Due mode

A check is valid for `--validity-days` (28). A row is **due** when its last check would expire before the next
run, `--next-run-days` from today (28). That works out as: last checked before
`today + next-run-days - validity-days`. Blank, unparseable and future-dated `Last TPS Checked` values are
always due.

**With both at 28, every row last checked before today is due.** A number checked 10 days ago expires in 18
days, before the next run in 28, so it has to be checked now. On a 28-day cycle the filter saves nothing on a
normal run. It only skips rows already checked today, which makes a same-day re-run cheap. Credits drop only
when the next run is sooner: with `--next-run-days 7`, rows checked in the last 21 days are skipped. Running
more often doesn't lower the monthly total, though, because each number still gets checked at least every
28 days.

This replaces the old `stale` mode, which was disabled because it skipped anything checked in the last 28 days
and trusted `Last TPS Checked` to do it:

- On the August 2026 run, rows HubSpot claimed were checked within the last 28 days still turned up registered
  numbers at a **1.9%** rate, against **0.065%** for genuinely stale rows.
- On the September 2026 run, 21,550 rows carried a `Last TPS Checked` date between 2 and 17 September, all at
  `13:00`, although this script did not run in that window. Those rows came back **8.3%** registered and
  held 676 of the month's 720 new registrations. Rows this script checked on 28 August came back 0.08%.
  A stale run the same day found 2 registrations; the full run found 720.
- In October 2026 the same pattern was still running: new contacts get a `Last TPS Checked` of `12:00 UTC`
  on the day they are created, with numbers left unredacted.

Due mode trusts the date much less, because a stamp only exempts a row if it is still valid on the next
run's date. A stamp from that outside process written on the day of the audit is still skipped, though.
Export and run early in the day, or use `--mode all`, until that process is found.

## Output

Everything is written to `output/`. All but the cache are stamped with the run time.

| File | Contents |
|---|---|
| `hubspot_import_<ts>.csv` | Record ID, the three phone columns, TPS Registered, Last TPS Checked. Changed rows only, deduplicated by Record ID. This is the import file. |
| `audit_<ts>.csv` | Every unique number screened, with its tps / ctps / checked flags, how many rows it appeared on, and whether it was redacted. |
| `unmatched_<ts>.csv` | Every phone value that was **not** screened, with Record ID, Name, Email, Client and a reason (`non-UK format` or `already redacted`). Only written when there is at least one. |
| `report_<ts>.md` | Run summary: records processed, unique numbers, credits used, registrations found broken down by register, date-stamping counts, a per-client breakdown, rows exported, anything skipped or failed. |
| `verdict_cache.json` | Not timestamped. Rolling cache of screened numbers, used to resume an interrupted run. |

## Notes and gotchas

- **Credits.** TPS and CTPS together cost 2 credits per number, so a full run is roughly 103,000 credits. The
  report records the figure every run. From 1 September 2026 Selectabase charges a royalty per check, so that
  number is now a cost, not just a statistic. Numbers answered from the cache don't count towards it. The
  "credits remaining" figure the API returns stayed at 1,000,000 across September's runs, so don't reconcile
  billing from it.
- **`+44 (0)` numbers.** Values written with a trunk zero after the country code, `+44 (0)20 7946 0123` or
  `+44 0121 321 3055`, have that zero dropped before screening. Before September 2026 they were mangled into
  `00…` strings and screened as the wrong number while their rows still got a check date; 301 cells in the
  September export were affected. Anything that still normalises to `00…` is treated as non-UK format.
- **Idempotent.** Re-running over an already-processed file is safe. Cells starting with `TPS` are skipped and
  a number is never recorded twice in TPS Registered, whatever its spacing.
- **`Last TPS Checked` is a datetime HubSpot property.** The script writes your local time, and HubSpot reads
  it as UK time on import, so a run from a timezone ahead of the UK lands an hour or two late. Due mode
  compares dates only, so this matters only for a run shortly before local midnight, which can record the
  following UK date.
- **Legacy rows.** Some records carry a `TPS - REDACTED` value with a blank TPS Registered, from before the
  number was captured alongside the redaction. The script leaves these alone; it doesn't create new ones.
- **Failed batches** are retried three times with backoff, then the whole failed set gets one more pass ten
  seconds later. Anything still failing is listed in the report and the script exits non-zero. Its numbers are
  treated as unscreened, so those rows stay out of the import rather than getting a misleading check date, and
  that holds even under `--stamp-all-with-phone`. Re-run to pick them up; the cache means you only pay for the
  batches that failed.
- **Duplicate Record IDs.** A per-client export can list the same contact more than once. The import file keeps
  the last occurrence of each Record ID and the report says how many rows collapsed. If two rows share a Record
  ID but disagree on the exported columns, the report names them, and you should look before importing.
- **August 2026 was a deliberate exception.** Selectabase began charging a per-check royalty from 1 September
  2026, so the final run under the unlimited agreement was done with `--stamp-all-with-phone` to reset
  `Last TPS Checked` across every contact holding a phone number. That means some records carry an August 2026
  check date for a number the API never saw. It is a known, one-off cause. See "Due mode" for why the dates
  are trusted as little as possible.
- **Never commit the export CSV.** It's contact data. `*.csv` and `output/` are gitignored.

## API reference

Selectabase EasyCheck Batch API, `POST https://www.selectabase.co.uk/api/v1/batchtps`, max 1,000 numbers per
call. Request the "EasyCheck TPS CTPS Check API" guide from Selectabase for the full specification.
