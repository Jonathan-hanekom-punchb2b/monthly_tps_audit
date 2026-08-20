# Monthly TPS/CTPS Audit

Screens the phone numbers on our HubSpot contact records against the UK **Telephone Preference Service (TPS)**
and **Corporate Telephone Preference Service (CTPS)** do-not-call registers, redacts any number that comes back
registered, and produces a CSV you import straight back into HubSpot.

This replaces the old Google Sheets + Apps Script process, where numbers were copied to a TPS tab, checked in batches, then find-and-replaced by hand across the sheet.
A full run over ~173,000 records now takes about 95 seconds.

## What it does

1. Reads the HubSpot contact export CSV.
2. Picks out UK numbers from **Mobile Phone Number**, **Phone Number**, and **DDI Phone Number**. Anything that
   isn't UK (other country codes, US-style bracketed numbers) is skipped, as is anything already redacted.
3. Deduplicates numbers, so a number appearing on 40 records is only screened once.
4. Screens them against Selectabase EasyCheck in batches of 1,000, checking TPS and CTPS together.
5. For any number registered on **either** register:
   - the phone cell becomes the literal string `TPS - REDACTED`
   - the number is appended to **TPS Registered** as `TPS` + the original value with `+44` swapped for `0`,
     spacing preserved, multiples joined with `; `

   ```
    +447700900123      ->  TPS07700900123
    +44 20 7946 0123   ->  TPS0 20 7946 0123
   ```
6. Stamps **Last TPS Checked** on every row that was screened.
7. Writes three files: the HubSpot import CSV, a per-number audit CSV, and a markdown report.

The source CSV is only ever read, never modified.

## Setup

Requires Python 3.9 or newer.

```bash
git clone <this-repo>
cd monthly_tps_audit
pip install -r requirements.txt
```

Create a `.env` file in the repo root with the Selectabase **API** credentials. These are not the same as the
Selectabase website login — request them from Selectabase on 01304 383838 or sales@selectabase.co.uk.

```
SELECTABASE_API_USERNAME=your.name@punchb2b.com
SELECTABASE_API_KEY=your-api-key
```

Copy `.env.example` to `.env` as a starting point. `.env` is gitignored and must never be committed.
Environment variables of the same names override the file, if you'd rather not keep credentials on disk.

## Running it

### 1. Export from HubSpot

Export your contacts with exactly these columns, in any order:

```
Record ID, First Name, Last Name, Mobile Phone Number, Phone Number, DDI Phone Number, TPS Registered, Last TPS Checked
```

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
python tps_audit.py
```

Progress prints per batch. Roughly 52 batch calls and 95 seconds for a 173,000-row export.

### 4. Import back into HubSpot

Import `output/hubspot_import_<timestamp>.csv`, mapping **Record ID** as the unique identifier. Only rows that
were actually screened appear in the file, so nothing unchanged gets pushed.

## Options

```
python tps_audit.py [options]

  --input PATH        Source CSV (default: workflow-status-all-clients.csv)
  --mode all|stale    all (default): screen every row.
                      stale: only rows last checked more than --days ago, or never.
  --days N            Staleness window for --mode stale (default: 28)
  --limit-rows N      Process only the first N rows, for validation runs
  --out-dir DIR       Where to write output (default: output)
  --screen b|t|c      b = TPS and CTPS (default), t = TPS only, c = CTPS only
```

### Why `all` is the default

`stale` mode exists for the original brief: skip anything checked in the last 28 days. In practice it misses
records. On the August 2026 run, rows HubSpot claimed were checked within the last 28 days still turned up
registered numbers at a **1.9%** rate, against **0.065%** for genuinely stale rows. It should run the other way
round, since stale numbers have had far longer to register, so something is writing a check date onto records
that were never screened. Until that's traced, screen everything. Credits are not the constraint under our
current agreement.

## Output

All three files are written to `output/` and stamped with the run time.

| File | Contents |
|---|---|
| `hubspot_import_<ts>.csv` | Record ID, the three phone columns, TPS Registered, Last TPS Checked. Screened rows only. This is the import file. |
| `audit_<ts>.csv` | Every unique number screened, with its tps / ctps / checked flags, how many rows it appeared on, and whether it was redacted. |
| `report_<ts>.md` | Run summary: records processed, unique numbers, credits used, registrations found broken down by register, rows exported, anything skipped or failed. |

## Notes and gotchas

- **Credits.** TPS and CTPS together cost 2 credits per number, so a full run is roughly 103,000 credits. We're
  on an unlimited-usage agreement subject to fair use, but the report records the figure every run so we can
  evidence consumption.
- **Idempotent.** Re-running over an already-processed file is safe. Cells starting with `TPS` are skipped and
  tokens are never duplicated in TPS Registered.
- **`Last TPS Checked` is a date-only HubSpot property.** The time component you see in exports (`00:00`,
  `01:00`, `13:00`) is midnight or noon UTC rendered in UK time, not a real check time. The time the script
  writes is discarded on import. If you're in a timezone ahead of the UK, a run shortly before local midnight
  will record the following UK date.
- **Legacy rows.** Some records carry a `TPS - REDACTED` value with a blank TPS Registered, from before the
  number was captured alongside the redaction. The script leaves these alone; it doesn't create new ones.
- **Failed batches** are retried three times with backoff. Anything still failing is listed in the report, and
  its numbers are treated as unscreened, so those rows stay out of the import rather than getting a misleading
  check date. Re-run to pick them up.
- **Never commit the export CSV.** It's contact data. `*.csv` and `output/` are gitignored.

## API reference

Selectabase EasyCheck Batch API, `POST https://www.selectabase.co.uk/api/v1/batchtps`, max 1,000 numbers per
call. Request the "EasyCheck TPS CTPS Check API" guide from Selectabase for the full specification.
