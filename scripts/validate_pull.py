#!/usr/bin/env python3
"""
validate_pull.py — canary for the daily MyChart pull.

Sanity-checks the freshly pulled JSON files (in <repo-root>/raw/mychart/) so the
daily workflow fails loudly instead of committing empty or degraded data over
good records. It does NOT judge medical correctness — only shape and volume.

Per category (medications, vitals, lab_results) it verifies the file:
  1. exists,
  2. parses as valid JSON,
  3. is meaningfully non-empty
       - vitals: total readings across flowsheets > 0
       - medications / lab_results: non-empty record list
  4. holds records of the expected shape (see REQUIRED_KEYS).
And a regression check: compares the new record COUNT against the previously
committed version (git show HEAD:raw/mychart/<file>) and flags a drop below
DROP_THRESHOLD of the previous count. First run (file not yet in HEAD) skips it.

Output is PHI-free: counts, byte sizes, and required-key names — never record
values. Exits non-zero if any category is empty/invalid/missing/misshapen or a
sharp drop is seen.

Usage:
    python3 scripts/validate_pull.py <data-backend-repo-root>
"""
import json
import pathlib
import subprocess
import sys

SUBDIR = "raw/mychart"
CATEGORIES = ["medications", "vitals", "lab_results"]
# Flag a regression if a category's record count drops below this fraction of the
# previously committed count. Labs/meds/vitals are append-mostly, so a large drop
# almost always means a partial or broken scrape rather than a real change.
DROP_THRESHOLD = 0.5


# Keys every record of a category must have. Structurally guaranteed by the types
# that produce them — Medication (scrapers/myChart/medications.ts), Flowsheet
# (scrapers/myChart/vitals.ts), and the record dict built in parsers/lab_results.py.
REQUIRED_KEYS = {
    "medications": {"name", "sig"},
    "vitals": {"name", "readings"},
    "lab_results": {"orderName", "components"},
}


def records_of(category, data):
    """The record list for a category, unwrapping whatever the scraper wraps it in.

    - medications: an object { "medications": [...], "patientFirstName": ... }
      (getMedications returns this shape, NOT a bare array).
    - vitals: a list of flowsheets, each with a "readings" array.
    - lab_results (and anything else): a plain array of records.
    """
    if category == "medications" and isinstance(data, dict):
        records = data.get("medications")
    else:
        records = data
    return records if isinstance(records, list) else []


def count_records(category, data):
    """Record count for a category. vitals counts readings, not flowsheets."""
    records = records_of(category, data)
    if category == "vitals":
        return sum(len(f.get("readings", [])) for f in records if isinstance(f, dict))
    return len(records)


def missing_keys(category, records):
    """Required keys absent from any record, or an empty set if all conform.

    Counts alone cannot tell the concise parsed lab_results from the raw dump it
    replaces: a parser error leaves the raw file in place, and both are non-empty
    arrays of comparable length. Only the shape gives it away.
    """
    required = REQUIRED_KEYS[category]
    for record in records:
        if not isinstance(record, dict):
            return required
        absent = required - record.keys()
        if absent:
            return absent
    return set()


def earliest_reading_dates(data):
    """Earliest reading date per flowsheet, keyed by flowsheetId (vitals only).

    Used to catch history being truncated from the OLD end — a partial scrape
    that drops the earliest readings while adding new ones can leave the total
    count flat or rising, which the count check alone cannot see.
    """
    if not isinstance(data, list):
        return {}
    earliest = {}
    for fs in data:
        if not isinstance(fs, dict):
            continue
        dates = [r.get("date") for r in fs.get("readings") or [] if isinstance(r, dict) and r.get("date")]
        if dates:
            earliest[fs.get("flowsheetId")] = min(dates)
    return earliest


def previous_data(repo_root, category):
    """Previously committed version of a category, or None if unavailable."""
    rel = f"{SUBDIR}/{category}.json"
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"HEAD:{rel}"],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return None  # git not installed
    if out.returncode != 0 or not out.stdout.strip():
        return None  # file not in HEAD yet (first run) or empty
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError:
        return None


def previous_count(repo_root, category):
    """Record count from the previously committed version, or None if unavailable."""
    data = previous_data(repo_root, category)
    return None if data is None else count_records(category, data)


def main():
    if len(sys.argv) != 2:
        print("usage: validate_pull.py <data-backend-repo-root>", file=sys.stderr)
        return 2

    repo_root = pathlib.Path(sys.argv[1]).resolve()
    files_dir = repo_root / SUBDIR
    problems = []

    print(f"Validating {SUBDIR}/ in {repo_root}")
    for cat in CATEGORIES:
        path = files_dir / f"{cat}.json"
        if not path.exists():
            problems.append(f"{cat}: file missing")
            print(f"  {cat}: MISSING")
            continue

        raw = path.read_text()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            problems.append(f"{cat}: invalid JSON")
            print(f"  {cat}: INVALID JSON")
            continue

        count = count_records(cat, data)
        size = len(raw.encode("utf-8"))
        prev_data = previous_data(repo_root, cat)
        prev = None if prev_data is None else count_records(cat, prev_data)

        # History must never be truncated from the old end. Checked separately
        # from the count, because dropping the oldest readings while appending
        # new ones can keep the total flat or rising (688 -> 693 on 2026-07-25).
        truncated = []
        if cat == "vitals" and prev_data is not None:
            prev_earliest = earliest_reading_dates(prev_data)
            new_earliest = earliest_reading_dates(data)
            for fid, old_date in prev_earliest.items():
                if fid in new_earliest and new_earliest[fid] > old_date:
                    truncated.append(fid)

        absent = missing_keys(cat, records_of(cat, data))

        if count == 0:
            problems.append(f"{cat}: empty (0 records)")
            status = "EMPTY"
        elif absent:
            problems.append(
                f"{cat}: records missing required keys: {', '.join(sorted(absent))}"
            )
            status = "BAD SHAPE"
        elif prev is not None and prev > 0 and count < prev * DROP_THRESHOLD:
            problems.append(f"{cat}: count dropped {prev} -> {count}")
            status = "DROP"
        elif truncated:
            problems.append(
                f"{cat}: history truncated — earliest reading moved forward in "
                f"{len(truncated)} of {len(prev_earliest)} flowsheets"
            )
            status = "TRUNCATED"
        else:
            status = "ok"

        prev_str = "n/a" if prev is None else str(prev)
        print(f"  {cat}: {status} | records={count} (prev={prev_str}) | {size} bytes")

    if problems:
        print("\nVALIDATION FAILED:")
        for p in problems:
            print(f"  - {p}")
        return 1

    print("\nValidation passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
