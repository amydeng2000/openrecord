#!/usr/bin/env python3
"""Tests for scripts/validate_pull.py.

Runs the validator as a subprocess against a throwaway git repo so the git-based
regression check is exercised for real. Run with:

    python3 -m unittest discover -s scripts/tests -p 'test_*.py'
"""
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "validate_pull.py"


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def init_repo(repo):
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "tester")


def files_dir(repo):
    d = repo / "raw" / "mychart"
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_files(repo, meds, vitals_readings, labs):
    """Write the three files in the shapes the real scrapers and parsers produce."""
    d = files_dir(repo)
    # medications.json is an OBJECT { medications: [...], patientFirstName }, matching
    # what getMedications returns — NOT a bare array.
    (d / "medications.json").write_text(json.dumps({
        "medications": [{"name": f"med{i}", "sig": "take one"} for i in range(meds)],
        "patientFirstName": "Test",
    }))
    (d / "vitals.json").write_text(
        json.dumps([{"name": "flowsheet", "readings": [{"v": i} for i in range(vitals_readings)]}])
    )
    # lab_results.json is the CONCISE parsed form from parsers/lab_results.py.
    (d / "lab_results.json").write_text(json.dumps(
        [{"orderName": f"order{i}", "components": []} for i in range(labs)]
    ))


def run_validate(repo):
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(repo)], capture_output=True, text=True
    )


class ValidatePullTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = pathlib.Path(self._tmp.name)
        init_repo(self.repo)

    def tearDown(self):
        self._tmp.cleanup()

    def test_healthy_first_run_passes(self):
        write_files(self.repo, meds=5, vitals_readings=10, labs=8)
        r = run_validate(self.repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_medications_object_shape_not_flagged_empty(self):
        # Regression: medications.json is an object with a nested "medications"
        # array; the validator must count the array, not treat the object as empty.
        write_files(self.repo, meds=18, vitals_readings=10, labs=8)
        r = run_validate(self.repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("medications: ok", r.stdout)
        self.assertIn("records=18", r.stdout)

    def test_empty_medications_fails(self):
        write_files(self.repo, meds=0, vitals_readings=10, labs=8)
        r = run_validate(self.repo)
        self.assertEqual(r.returncode, 1)
        self.assertIn("medications", r.stdout)

    def test_empty_vitals_fails(self):
        write_files(self.repo, meds=5, vitals_readings=0, labs=8)
        r = run_validate(self.repo)
        self.assertEqual(r.returncode, 1)
        self.assertIn("vitals", r.stdout)

    def test_missing_file_fails(self):
        write_files(self.repo, meds=5, vitals_readings=10, labs=8)
        (self.repo / "raw" / "mychart" / "medications.json").unlink()
        r = run_validate(self.repo)
        self.assertEqual(r.returncode, 1)
        self.assertIn("medications", r.stdout)

    def test_invalid_json_fails(self):
        write_files(self.repo, meds=5, vitals_readings=10, labs=8)
        (self.repo / "raw" / "mychart" / "lab_results.json").write_text("{ not json")
        r = run_validate(self.repo)
        self.assertEqual(r.returncode, 1)

    def test_sharp_drop_fails(self):
        # Commit a healthy "previous" version, then overwrite with a big vitals drop.
        write_files(self.repo, meds=100, vitals_readings=100, labs=100)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "prev")
        write_files(self.repo, meds=100, vitals_readings=10, labs=100)  # 100 -> 10 readings
        r = run_validate(self.repo)
        self.assertEqual(r.returncode, 1)
        self.assertIn("vitals", r.stdout)

    def test_stable_counts_pass(self):
        write_files(self.repo, meds=100, vitals_readings=100, labs=100)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "prev")
        write_files(self.repo, meds=101, vitals_readings=100, labs=102)  # small growth
        r = run_validate(self.repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_raw_lab_dump_shape_fails(self):
        # A parse error leaves the raw listLabResults dump where the concise parsed
        # file belongs: same record count, non-empty, valid JSON. Only shape catches it.
        write_files(self.repo, meds=5, vitals_readings=10, labs=8)
        (files_dir(self.repo) / "lab_results.json").write_text(json.dumps(
            [{"orderName": f"order{i}", "results": [{"resultComponents": []}]} for i in range(8)]
        ))
        r = run_validate(self.repo)
        self.assertEqual(r.returncode, 1)
        self.assertIn("components", r.stdout)

    def test_medications_missing_required_key_fails(self):
        write_files(self.repo, meds=5, vitals_readings=10, labs=8)
        (files_dir(self.repo) / "medications.json").write_text(json.dumps(
            {"medications": [{"name": "med0"}], "patientFirstName": "Test"}  # no sig
        ))
        r = run_validate(self.repo)
        self.assertEqual(r.returncode, 1)
        self.assertIn("sig", r.stdout)

    def test_shape_failure_reports_key_names_only(self):
        # Output lands in CI logs, so it may name missing keys but never record values.
        write_files(self.repo, meds=5, vitals_readings=10, labs=8)
        (files_dir(self.repo) / "medications.json").write_text(json.dumps(
            {"medications": [{"name": "Lisinopril 10mg"}], "patientFirstName": "Test"}
        ))
        r = run_validate(self.repo)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Lisinopril", r.stdout + r.stderr)

    def write_dated_vitals(self, dates):
        write_files(self.repo, meds=5, vitals_readings=1, labs=5)
        (self.repo / "raw" / "mychart" / "vitals.json").write_text(json.dumps([
            {"name": "Blood Pressure", "flowsheetId": "row-bp",
             "readings": [{"date": d, "value": "120/80"} for d in dates]}
        ]))

    def test_history_truncated_from_the_old_end_fails(self):
        # The real 2026-07-25 regression: oldest readings dropped while newer ones
        # were appended, so the total count ROSE and the count check stayed silent.
        self.write_dated_vitals(["2026-04-13T08:00:00", "2026-04-13T09:04:00", "2026-04-13T14:00:00"])
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "prev")
        self.write_dated_vitals(["2026-04-13T14:00:00", "2026-07-24T16:24:00", "2026-07-25T10:00:00",
                                 "2026-07-26T10:00:00"])

        r = run_validate(self.repo)

        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("truncated", r.stdout)

    def test_growing_history_with_stable_earliest_passes(self):
        self.write_dated_vitals(["2026-04-13T08:00:00", "2026-04-13T14:00:00"])
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "prev")
        self.write_dated_vitals(["2026-04-13T08:00:00", "2026-04-13T14:00:00", "2026-07-24T16:24:00"])

        r = run_validate(self.repo)

        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
