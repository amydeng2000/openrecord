#!/usr/bin/env python3
"""
reconcile_history.py — turn each daily pull into an accumulating archive.

A MyChart scrape is a SNAPSHOT: it reports what the portal shows right now. The
daily workflow writes that snapshot straight over the committed files, so
anything the portal stops showing — or that a partial scrape happens to miss —
is silently deleted from the archive. Two real cases motivated this script:

  * vitals   — the 2026-07-25 pull returned a partial history and 10 readings
               from 2026-04-13 disappeared. Total count went UP (688 -> 693),
               so the count-based canary in validate_pull.py never fired.
  * meds     — /api/medications/LoadMedicationsPage is the *Current* Medications
               view. When a course ends, the entry simply vanishes; the archive
               loses the fact that the patient was ever on it.

This script runs after the pull and before validation. It reads the previously
committed version of each file from git HEAD, folds the fresh snapshot into it,
and writes the merged result back. After this, history can only grow.

Previous state comes from `git show HEAD:<path>` rather than the working tree
because scrape-dump.ts has already overwritten the working tree by this point.

Behavior:
  vitals       Union of old and new readings, keyed by (flowsheetId, date).
               The new pull wins on a value conflict so MyChart corrections
               propagate. Flowsheets absent from the new scrape are retained.
  medications  Keyed by (name, startDate), so a drug re-prescribed later is a
               separate course rather than a resurrection of the old one.
               A medication that disappears is KEPT with:
                   endDate = date of the last pull that saw it (HEAD's commit
                             date, which stays correct when a day is skipped)
                   status  = "ended"
               Reappearing medications become active again and lose endDate.
               Every medication carries `status` and `endDate` so consumers can
               filter; the file now means "medication history", not "current".

lab_results is deliberately untouched — it is append-only in practice and no
loss has been observed. Add it here if that ever changes.

Output is PHI-free: counts only, never names or values. It lands in CI logs.

Usage:
    python3 scripts/reconcile_history.py <data-backend-repo-root>
"""
import json
import pathlib
import subprocess
import sys

SUBDIR = "raw/mychart"


# ── previous state ──

def _git(repo_root, *args):
    """Run a git command, returning stdout or None if it failed."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), *args], capture_output=True, text=True
        )
    except FileNotFoundError:
        return None  # git not installed
    return out.stdout if out.returncode == 0 else None


def previous_json(repo_root, category):
    """The previously committed version of a category, or None on the first run."""
    raw = _git(repo_root, "show", f"HEAD:{SUBDIR}/{category}.json")
    if not raw or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def head_commit_date(repo_root):
    """Date of the last committed pull (YYYY-MM-DD), or None if there is none.

    This is the "last date seen" stamped onto medications that have just
    disappeared. Using the commit date rather than today keeps the value honest
    when a scheduled pull is skipped — 2026-07-27 produced no run, for example.
    """
    out = _git(repo_root, "log", "-1", "--format=%cd", "--date=short")
    return out.strip() if out and out.strip() else None


# ── vitals ──

def merge_vitals(prev, new):
    """Union previous and new vitals, keyed by (flowsheetId, date).

    Readings are never dropped. On a conflicting value for the same instant the
    new pull wins, so corrections made in MyChart propagate into the archive.
    """
    if not prev:
        return new
    if not isinstance(prev, list) or not isinstance(new, list):
        return new

    by_id = {}
    order = []
    for source in (prev, new):
        for fs in source:
            if not isinstance(fs, dict):
                continue
            key = fs.get("flowsheetId")
            if key not in by_id:
                by_id[key] = {"name": fs.get("name", ""), "flowsheetId": key, "readings": {}}
                order.append(key)
            # A later source (the new pull) refreshes the display name.
            if fs.get("name"):
                by_id[key]["name"] = fs["name"]
            for reading in fs.get("readings") or []:
                if isinstance(reading, dict):
                    by_id[key]["readings"][reading.get("date")] = reading

    merged = []
    for key in order:
        entry = by_id[key]
        readings = sorted(entry["readings"].values(), key=lambda r: r.get("date") or "")
        merged.append({"name": entry["name"], "flowsheetId": entry["flowsheetId"], "readings": readings})
    return merged


# ── medications ──

def _med_key(m):
    return (m.get("name"), m.get("startDate"))


def _active(m):
    out = dict(m)
    out["endDate"] = None
    out["status"] = "active"
    return out


def _ended(m, last_seen_date):
    out = dict(m)
    # Preserve the date from when it first went missing; don't re-stamp it every pull.
    out["endDate"] = m.get("endDate") or last_seen_date
    out["status"] = "ended"
    return out


def reconcile_medications(prev, new, last_seen_date):
    """Fold a Current-Medications snapshot into the medication history.

    Anything in the snapshot is active. Anything the archive knew about but the
    snapshot no longer lists is retained and marked ended as of the last pull
    that saw it.
    """
    new_meds = (new or {}).get("medications") or []
    prev_meds = (prev or {}).get("medications") or [] if prev else []

    medications = []
    seen = set()

    for m in new_meds:
        key = _med_key(m)
        if key in seen:
            continue
        seen.add(key)
        medications.append(_active(m))

    for m in prev_meds:
        key = _med_key(m)
        if key in seen:
            continue
        seen.add(key)
        medications.append(_ended(m, last_seen_date))

    return {
        "medications": medications,
        "patientFirstName": (new or {}).get("patientFirstName") or (prev or {}).get("patientFirstName", ""),
    }


# ── driver ──

def _count_readings(vitals):
    if not isinstance(vitals, list):
        return 0
    return sum(len(f.get("readings", [])) for f in vitals if isinstance(f, dict))


def main():
    if len(sys.argv) != 2:
        print("usage: reconcile_history.py <data-backend-repo-root>", file=sys.stderr)
        return 2

    repo_root = pathlib.Path(sys.argv[1]).resolve()
    files_dir = repo_root / SUBDIR
    last_seen = head_commit_date(repo_root)

    print(f"Reconciling {SUBDIR}/ in {repo_root}")

    # vitals
    path = files_dir / "vitals.json"
    if path.exists():
        new = json.loads(path.read_text())
        prev = previous_json(repo_root, "vitals")
        merged = merge_vitals(prev, new)
        path.write_text(json.dumps(merged, indent=2, ensure_ascii=False))
        recovered = _count_readings(merged) - _count_readings(new)
        print(f"  vitals: readings {_count_readings(new)} scraped -> {_count_readings(merged)} archived"
              f" ({recovered} retained from history)")
    else:
        print("  vitals: no file, skipped")

    # medications
    path = files_dir / "medications.json"
    if path.exists():
        new = json.loads(path.read_text())
        prev = previous_json(repo_root, "medications")
        if prev is not None and last_seen is None:
            print("  medications: cannot determine last-seen date, skipped")
        else:
            merged = reconcile_medications(prev, new, last_seen)
            path.write_text(json.dumps(merged, indent=2, ensure_ascii=False))
            active = sum(1 for m in merged["medications"] if m["status"] == "active")
            ended = len(merged["medications"]) - active
            print(f"  medications: {active} active, {ended} ended (endDate stamped as of {last_seen})")
    else:
        print("  medications: no file, skipped")

    print("Reconcile complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
