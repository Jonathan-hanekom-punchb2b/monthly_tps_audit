# Monthly TPS/CTPS audit

One script, `tps_audit.py`: screens HubSpot contact phone numbers against Selectabase (TPS + CTPS), redacts registered ones and writes a HubSpot import CSV. `README.md` is the full manual (options, outputs, history); read it before changing behaviour.

## Monthly run

1. User exports contacts from HubSpot to `tps-audit-all-clients.csv` in the repo root. Check its modified date is today; an old file means last month's data.
2. Sample run: `python tps_audit.py --input tps-audit-all-clients.csv --mode due --limit-rows 1000`. Spends ~1 batch of credits. Show the user `output/report_*_sample.md`.
3. Full run, only after the user approves the sample: `python tps_audit.py --input tps-audit-all-clients.csv --mode due`. ~50 batches, ~100k credits, ~90s.
4. Exit code non-zero = failed batches; re-run the same command (the verdict cache means only failed numbers are re-paid).
5. Compare the report with last month's (`output/report_*.md`): rows, unique numbers, registrations found, credits. Flag any big swing.
6. User imports `output/hubspot_import_<ts>.csv` into HubSpot keyed on Record ID. The script never writes to HubSpot.

## Credits cost money

Since 1 Sept 2026 every check is billed (2 credits per number for `--screen b`). Get the user's go-ahead before any full run, re-run with `--ignore-cache`/`--no-cache`, or `--mode all`. The API's "credits remaining" figure is stuck at 1,000,000; never reconcile billing from it.

## Rules

- Always pass `--input`: the default filename (`workflow-status-all-clients.csv`) is stale.
- Use `--mode due`. `--stamp-all-with-phone` was a one-off for August 2026; leave it off.
- Contact data stays local: `*.csv`, `output/` and `.env` are gitignored. Keep it that way.
- `Last TPS Checked` is unreliable: an outside HubSpot process stamps new contacts with a `12:00` date without screening them. Due mode only skips rows stamped today, so run on the day of the export.
- Every code change goes on a branch, gets committed and merged to `main` before the run. Record the change and the reason in `README.md`.
- No tests exist. After a parsing change, import the module and check `normalise_uk_number` / `split_phone_cell` on real values from the last `output/unmatched_*.csv`.
