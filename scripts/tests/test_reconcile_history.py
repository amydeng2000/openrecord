#!/usr/bin/env python3
"""Tests for scripts/reconcile_history.py.

The merge/reconcile functions are pure, so most tests call them directly. The
git-backed "previous state" lookup and the CLI are exercised end-to-end against
a throwaway git repo. Run with:

    python3 -m unittest discover -s scripts/tests -p 'test_*.py'
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = SCRIPTS_DIR / "reconcile_history.py"
sys.path.insert(0, str(SCRIPTS_DIR))

import reconcile_history as rh  # noqa: E402


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def flowsheet(name, row_id, readings):
    """Build a vitals flowsheet; readings are (date, value) pairs."""
    return {
        "name": name,
        "flowsheetId": row_id,
        "readings": [
            {"date": d, "value": v, "units": "mmHg", "isAbnormal": False, "entryType": "clinical"}
            for d, v in readings
        ],
    }


def med(name, start_date, **extra):
    base = {"name": name, "startDate": start_date, "sig": "take one", "isRefillable": False}
    base.update(extra)
    return base


class MergeVitalsTest(unittest.TestCase):
    def test_readings_dropped_by_a_scrape_are_retained(self):
        # The actual 2026-07-25 regression: a scrape silently returned a partial
        # history and the oldest readings vanished from the archive.
        prev = [flowsheet("Blood Pressure", "row-bp", [
            ("2026-04-13T08:00:00", "144/66"),
            ("2026-04-13T09:04:00", "149/70"),
            ("2026-04-13T14:00:00", "127/62"),
        ])]
        new = [flowsheet("Blood Pressure", "row-bp", [
            ("2026-04-13T14:00:00", "127/62"),
            ("2026-07-24T16:24:00", "99/51"),
        ])]

        merged = rh.merge_vitals(prev, new)

        dates = [r["date"] for r in merged[0]["readings"]]
        self.assertEqual(dates, [
            "2026-04-13T08:00:00",
            "2026-04-13T09:04:00",
            "2026-04-13T14:00:00",
            "2026-07-24T16:24:00",
        ])

    def test_new_pull_wins_on_conflicting_value(self):
        # MyChart corrections must propagate rather than being pinned to the old value.
        prev = [flowsheet("Pulse", "row-p", [("2026-04-13T08:00:00", "61")])]
        new = [flowsheet("Pulse", "row-p", [("2026-04-13T08:00:00", "62")])]

        merged = rh.merge_vitals(prev, new)

        self.assertEqual(len(merged[0]["readings"]), 1)
        self.assertEqual(merged[0]["readings"][0]["value"], "62")

    def test_flowsheet_missing_from_new_scrape_is_retained(self):
        prev = [
            flowsheet("Blood Pressure", "row-bp", [("2026-04-13T08:00:00", "144/66")]),
            flowsheet("Weight", "row-wt", [("2026-04-16T13:25:00", "2790.14")]),
        ]
        new = [flowsheet("Blood Pressure", "row-bp", [("2026-04-13T08:00:00", "144/66")])]

        merged = rh.merge_vitals(prev, new)

        names = sorted(f["name"] for f in merged)
        self.assertEqual(names, ["Blood Pressure", "Weight"])

    def test_new_flowsheet_is_added(self):
        prev = [flowsheet("Pulse", "row-p", [("2026-04-13T08:00:00", "61")])]
        new = [
            flowsheet("Pulse", "row-p", [("2026-04-13T08:00:00", "61")]),
            flowsheet("Temperature", "row-t", [("2026-07-24T16:24:00", "97.5")]),
        ]

        merged = rh.merge_vitals(prev, new)

        self.assertEqual(sorted(f["name"] for f in merged), ["Pulse", "Temperature"])

    def test_readings_sorted_ascending_by_date(self):
        prev = [flowsheet("Pulse", "row-p", [("2026-05-01T08:00:00", "61")])]
        new = [flowsheet("Pulse", "row-p", [
            ("2026-07-24T16:24:00", "68"),
            ("2026-04-13T08:00:00", "60"),
        ])]

        merged = rh.merge_vitals(prev, new)

        dates = [r["date"] for r in merged[0]["readings"]]
        self.assertEqual(dates, sorted(dates))

    def test_no_previous_state_returns_new_unchanged(self):
        new = [flowsheet("Pulse", "row-p", [("2026-04-13T08:00:00", "61")])]
        self.assertEqual(rh.merge_vitals(None, new), new)


class ReconcileMedicationsTest(unittest.TestCase):
    LAST_SEEN = "2026-07-23"

    def reconcile(self, prev, new):
        return rh.reconcile_medications(prev, new, self.LAST_SEEN)

    def test_disappeared_med_is_retained_with_end_date(self):
        prev = {"medications": [
            med("fluconazole 200 mg tablet", "July 20, 2026"),
            med("sodium chloride 0.9 % IV (HomeInf)", "July 13, 2026"),
        ], "patientFirstName": "Kent"}
        new = {"medications": [
            med("fluconazole 200 mg tablet", "July 20, 2026"),
        ], "patientFirstName": "Kent"}

        out = self.reconcile(prev, new)

        by_name = {m["name"]: m for m in out["medications"]}
        self.assertEqual(len(out["medications"]), 2)
        saline = by_name["sodium chloride 0.9 % IV (HomeInf)"]
        self.assertEqual(saline["endDate"], self.LAST_SEEN)
        self.assertEqual(saline["status"], "ended")

    def test_still_present_med_stays_active(self):
        prev = {"medications": [med("fluconazole 200 mg tablet", "July 20, 2026")], "patientFirstName": "Kent"}
        new = {"medications": [med("fluconazole 200 mg tablet", "July 20, 2026")], "patientFirstName": "Kent"}

        out = self.reconcile(prev, new)

        self.assertEqual(len(out["medications"]), 1)
        self.assertIsNone(out["medications"][0]["endDate"])
        self.assertEqual(out["medications"][0]["status"], "active")

    def test_same_name_different_start_dates_are_distinct_courses(self):
        # Both saline syringe orders existed simultaneously under one name.
        prev = {"medications": [
            med("sodium chloride 0.9 % syringe 5 mL (HomeInf)", "July 9, 2026"),
            med("sodium chloride 0.9 % syringe 5 mL (HomeInf)", "July 10, 2026"),
        ], "patientFirstName": "Kent"}
        new = {"medications": [
            med("sodium chloride 0.9 % syringe 5 mL (HomeInf)", "July 10, 2026"),
        ], "patientFirstName": "Kent"}

        out = self.reconcile(prev, new)

        self.assertEqual(len(out["medications"]), 2)
        by_start = {m["startDate"]: m for m in out["medications"]}
        self.assertEqual(by_start["July 9, 2026"]["status"], "ended")
        self.assertEqual(by_start["July 10, 2026"]["status"], "active")

    def test_already_ended_med_keeps_its_original_end_date(self):
        prev = {"medications": [
            med("old drug", "May 1, 2026", endDate="2026-06-01", status="ended"),
        ], "patientFirstName": "Kent"}
        new = {"medications": [], "patientFirstName": "Kent"}

        out = self.reconcile(prev, new)

        self.assertEqual(out["medications"][0]["endDate"], "2026-06-01")

    def test_reappearing_med_becomes_active_again(self):
        prev = {"medications": [
            med("fluconazole 200 mg tablet", "July 20, 2026", endDate="2026-07-01", status="ended"),
        ], "patientFirstName": "Kent"}
        new = {"medications": [med("fluconazole 200 mg tablet", "July 20, 2026")], "patientFirstName": "Kent"}

        out = self.reconcile(prev, new)

        self.assertEqual(len(out["medications"]), 1)
        self.assertIsNone(out["medications"][0]["endDate"])
        self.assertEqual(out["medications"][0]["status"], "active")

    def test_brand_new_med_is_active(self):
        prev = {"medications": [], "patientFirstName": "Kent"}
        new = {"medications": [med("new drug", "July 28, 2026")], "patientFirstName": "Kent"}

        out = self.reconcile(prev, new)

        self.assertEqual(out["medications"][0]["status"], "active")
        self.assertIsNone(out["medications"][0]["endDate"])

    def test_fields_are_refreshed_from_the_new_pull(self):
        prev = {"medications": [med("drug", "July 1, 2026", sig="old sig")], "patientFirstName": "Kent"}
        new = {"medications": [med("drug", "July 1, 2026", sig="new sig")], "patientFirstName": "Kent"}

        out = self.reconcile(prev, new)

        self.assertEqual(out["medications"][0]["sig"], "new sig")

    def test_no_previous_state_marks_everything_active(self):
        new = {"medications": [med("drug", "July 1, 2026")], "patientFirstName": "Kent"}

        out = rh.reconcile_medications(None, new, self.LAST_SEEN)

        self.assertEqual(out["medications"][0]["status"], "active")
        self.assertIsNone(out["medications"][0]["endDate"])

    def test_patient_first_name_preserved(self):
        prev = {"medications": [], "patientFirstName": "Kent"}
        new = {"medications": [], "patientFirstName": ""}

        out = self.reconcile(prev, new)

        self.assertEqual(out["patientFirstName"], "Kent")


class CliTest(unittest.TestCase):
    """End-to-end: previous state really does come from git HEAD."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = pathlib.Path(self._tmp.name)
        self.d = self.repo / "raw" / "mychart"
        self.d.mkdir(parents=True)
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "tester")

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, vitals, meds, labs=None):
        (self.d / "vitals.json").write_text(json.dumps(vitals))
        (self.d / "medications.json").write_text(json.dumps(meds))
        (self.d / "lab_results.json").write_text(json.dumps(labs if labs is not None else []))

    def commit(self, msg="prev", date="2026-07-23T12:00:00"):
        git(self.repo, "add", "-A")
        env = dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        subprocess.run(
            ["git", "-C", str(self.repo), "commit", "-q", "-m", msg],
            check=True, capture_output=True, text=True, env=env,
        )

    def run_cli(self):
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(self.repo)], capture_output=True, text=True
        )

    def test_merges_against_committed_state(self):
        self.write(
            vitals=[flowsheet("Blood Pressure", "row-bp", [("2026-04-13T08:00:00", "144/66")])],
            meds={"medications": [med("saline", "July 13, 2026")], "patientFirstName": "Kent"},
        )
        self.commit()

        # A partial scrape: loses the old reading, loses the med, adds a new reading.
        self.write(
            vitals=[flowsheet("Blood Pressure", "row-bp", [("2026-07-24T16:24:00", "99/51")])],
            meds={"medications": [], "patientFirstName": "Kent"},
        )

        r = self.run_cli()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        vitals = json.loads((self.d / "vitals.json").read_text())
        self.assertEqual(
            [x["date"] for x in vitals[0]["readings"]],
            ["2026-04-13T08:00:00", "2026-07-24T16:24:00"],
        )

        meds = json.loads((self.d / "medications.json").read_text())
        self.assertEqual(len(meds["medications"]), 1)
        self.assertEqual(meds["medications"][0]["status"], "ended")
        self.assertEqual(meds["medications"][0]["endDate"], "2026-07-23")

    def test_first_run_without_history_succeeds(self):
        self.write(
            vitals=[flowsheet("Pulse", "row-p", [("2026-07-24T16:24:00", "68")])],
            meds={"medications": [med("drug", "July 1, 2026")], "patientFirstName": "Kent"},
        )
        r = self.run_cli()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        meds = json.loads((self.d / "medications.json").read_text())
        self.assertEqual(meds["medications"][0]["status"], "active")

    def test_unreadable_history_fails_instead_of_overwriting(self):
        # The dangerous case: if prior state can't be read we must NOT fall back
        # to writing the snapshot, because the snapshot is missing history.
        # validate_pull.py's truncation check also skips when there's no prior
        # state, so this is the one place the loss can still be caught.
        self.write(
            vitals=[flowsheet("Blood Pressure", "row-bp", [("2026-04-13T08:00:00", "144/66")])],
            meds={"medications": [med("saline", "July 13, 2026")], "patientFirstName": "Kent"},
        )
        self.commit()
        # Corrupt the committed copy, then land a snapshot that lost the old reading.
        git(self.repo, "rm", "-q", "--cached", "raw/mychart/vitals.json")
        (self.d / "vitals.json").write_text("{ not json")
        git(self.repo, "add", "-A")
        self.commit(msg="corrupt", date="2026-07-24T12:00:00")
        partial = [flowsheet("Blood Pressure", "row-bp", [("2026-07-24T16:24:00", "99/51")])]
        (self.d / "vitals.json").write_text(json.dumps(partial))

        r = self.run_cli()

        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("RECONCILE FAILED", r.stdout)
        # The snapshot must still be on disk untouched, not merged into anything.
        self.assertEqual(json.loads((self.d / "vitals.json").read_text()), partial)

    def test_genuine_first_pull_of_a_category_still_succeeds(self):
        # vitals has history; medications is being pulled for the very first
        # time. The new category must not be mistaken for a lost one.
        (self.d / "vitals.json").write_text(json.dumps(
            [flowsheet("Blood Pressure", "row-bp", [("2026-04-13T08:00:00", "144/66")])]))
        git(self.repo, "add", "-A")
        self.commit()
        (self.d / "medications.json").write_text(json.dumps(
            {"medications": [med("drug", "July 1, 2026")], "patientFirstName": "Kent"}))

        r = self.run_cli()

        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        meds = json.loads((self.d / "medications.json").read_text())
        self.assertEqual(meds["medications"][0]["status"], "active")

    def test_not_a_git_repo_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp) / "raw" / "mychart"
            d.mkdir(parents=True)
            (d / "vitals.json").write_text(json.dumps([]))
            (d / "medications.json").write_text(json.dumps({"medications": [], "patientFirstName": ""}))
            r = subprocess.run([sys.executable, str(SCRIPT), tmp], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("not a git repository", r.stdout)

    def test_nothing_is_written_when_a_later_category_fails(self):
        # vitals merges fine but medications blows up; vitals must be left alone.
        self.write(
            vitals=[flowsheet("Blood Pressure", "row-bp", [("2026-04-13T08:00:00", "144/66")])],
            meds={"medications": [med("saline", "July 13, 2026")], "patientFirstName": "Kent"},
        )
        self.commit()
        git(self.repo, "rm", "-q", "--cached", "raw/mychart/medications.json")
        (self.d / "medications.json").write_text("{ not json")
        git(self.repo, "add", "-A")
        self.commit(msg="corrupt meds", date="2026-07-24T12:00:00")

        partial_vitals = [flowsheet("Blood Pressure", "row-bp", [("2026-07-24T16:24:00", "99/51")])]
        (self.d / "vitals.json").write_text(json.dumps(partial_vitals))
        (self.d / "medications.json").write_text(json.dumps({"medications": [], "patientFirstName": "Kent"}))

        r = self.run_cli()

        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(json.loads((self.d / "vitals.json").read_text()), partial_vitals)

    def test_output_is_phi_free(self):
        self.write(
            vitals=[flowsheet("Blood Pressure", "row-bp", [("2026-04-13T08:00:00", "144/66")])],
            meds={"medications": [med("fluconazole 200 mg tablet", "July 20, 2026")], "patientFirstName": "Kent"},
        )
        self.commit()
        self.write(
            vitals=[flowsheet("Blood Pressure", "row-bp", [("2026-07-24T16:24:00", "99/51")])],
            meds={"medications": [], "patientFirstName": "Kent"},
        )

        r = self.run_cli()

        for secret in ("144/66", "99/51", "fluconazole", "Kent"):
            self.assertNotIn(secret, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
