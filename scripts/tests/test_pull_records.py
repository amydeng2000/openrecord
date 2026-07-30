#!/usr/bin/env python3
"""Tests for the failure detection in pull_records.py.

A category that errors mid-scrape writes no file, so in the daily Action — where
the output folder is a checkout of the data repo — yesterday's file survives and
would be committed as if fresh. pull_records.py has to notice and fail, and this
covers the check that makes it do so. Run with:

    python3 -m unittest discover -s scripts/tests -p 'test_*.py'
"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from pull_records import failures  # noqa: E402


class FailuresTest(unittest.TestCase):
    def test_all_ok_returns_nothing(self):
        rows = [
            {"category": "medications", "status": "ok"},
            {"category": "vitals", "status": "ok"},
        ]
        self.assertEqual(failures(rows), [])

    def test_reports_only_failed_categories(self):
        rows = [
            {"category": "medications", "status": "ok"},
            {"category": "vitals", "status": "error"},
            {"category": "lab_results", "status": "error"},
        ]
        self.assertEqual(failures(rows), ["vitals", "lab_results"])

    def test_missing_status_counts_as_failure(self):
        self.assertEqual(failures([{"category": "vitals"}]), ["vitals"])

    def test_empty_and_none_are_safe(self):
        self.assertEqual(failures([]), [])
        self.assertEqual(failures(None), [])


if __name__ == "__main__":
    unittest.main()
