#!/usr/bin/env python3
"""Tests for pull_records.py's handling of partial scrape failures.

pull_records.py shells out to `bun run scrape-dump.ts`, so these tests put a stub
`bun` on PATH that writes a chosen _summary.json and exits. That exercises the
real code path — including the exit status the daily workflow depends on —
without touching MyChart. Run with:

    python3 -m unittest discover -s scripts/tests -p 'test_*.py'
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = REPO / "pull_records.py"

STUB = """#!/bin/sh
cat > "$OUT_DIR/_summary.json" <<'EOF'
%s
EOF
echo "  stub scraper finished"
"""


class PullRecordsPartialFailureTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.out = self.tmp / "out"
        self.out.mkdir()
        self.bindir = self.tmp / "bin"
        self.bindir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def stub_env(self):
        """Environment with the stub bun on PATH and dummy credentials.

        The credentials satisfy pull_records.py's pre-flight check without a .env
        file in the repo — a developer checkout has one and CI does not, and these
        tests must behave identically either way. Nothing ever reads them, since
        the bun that would consume them is stubbed out.
        """
        return dict(
            os.environ,
            PATH=f"{self.bindir}:{os.environ['PATH']}",
            host="stub-host",
            username="stub-user",
            pw="stub-pass",
        )

    def run_pull(self, summary):
        bun = self.bindir / "bun"
        bun.write_text(STUB % json.dumps(summary))
        bun.chmod(0o755)
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--only", "vitals,medications", "--out", str(self.out)],
            capture_output=True, text=True, env=self.stub_env(), cwd=str(REPO),
        )

    def test_failed_category_aborts_the_pull(self):
        # scrape-dump.ts writes no file for a failed category. When --out is the
        # data-backend checkout, the previously committed file is still there, so
        # continuing would pass a stale file downstream as a fresh snapshot.
        r = self.run_pull([
            {"category": "vitals", "status": "ok", "count": 7},
            {"category": "medications", "status": "error", "count": None},
        ])
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Scrape failed for: medications", r.stdout + r.stderr)

    def test_all_categories_ok_succeeds(self):
        r = self.run_pull([
            {"category": "vitals", "status": "ok", "count": 7},
            {"category": "medications", "status": "ok", "count": 13},
        ])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("2/2 categories succeeded", r.stdout)

    def test_missing_summary_aborts(self):
        bun = self.bindir / "bun"
        bun.write_text("#!/bin/sh\necho 'wrote nothing'\n")
        bun.chmod(0o755)
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "--only", "vitals", "--out", str(self.out)],
            capture_output=True, text=True, env=self.stub_env(), cwd=str(REPO),
        )
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("_summary.json", r.stdout + r.stderr)

    def test_parser_failure_aborts_the_pull(self):
        # A parse error leaves the verbose raw dump where the concise parsed file
        # belongs. It looks fine by count, so it must not reach the commit step.
        bun = self.bindir / "bun"
        bun.write_text(
            "#!/bin/sh\n"
            'cat > "$OUT_DIR/_summary.json" <<\'EOF\'\n'
            '[{"category": "lab_results", "status": "ok", "count": 3}]\n'
            "EOF\n"
            # Not the shape parse() expects, so the parser raises.
            'printf "[1,2,3]" > "$OUT_DIR/lab_results.json"\n'
        )
        bun.chmod(0o755)
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "--only", "lab_results", "--out", str(self.out)],
            capture_output=True, text=True, env=self.stub_env(), cwd=str(REPO),
        )
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Parse failed for: lab_results", r.stdout + r.stderr)

    def test_failure_output_carries_no_error_bodies(self):
        # Scraper error messages can contain PHI; only category names may be printed.
        r = self.run_pull([
            {"category": "medications", "status": "error", "shape": "Kent Syverud SSN 123", "count": None},
        ])
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("Kent Syverud", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
