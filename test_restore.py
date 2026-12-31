from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from restore import recover
from warehouse import apply, connect, generate, make_batch, verify


class Recovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "lab"
        self.output = self.root / "output"

    def run_case(self, scenario="fallback", **options):
        generate(self.root, scenario)
        return recover(self.root, self.output, **options)

    def test_newest_good_copy(self):
        result = self.run_case("clean")
        self.assertEqual((result["snapshot"], result["replayed"]), (48, 12))
        self.assertEqual(result["totals"]["orders"], 1188)

    def test_structurally_valid_copy_can_be_wrong(self):
        result = self.run_case()
        with closing(connect(self.root / "snapshot-48.db", "ro")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        self.assertIn("Stock balance", result["audit"][0]["reason"])
        self.assertEqual((result["snapshot"], result["replayed"]), (24, 36))

    def test_gap_is_not_skipped(self):
        result = self.run_case("gap")
        self.assertEqual((result["reached"], result["gap"], result["missing"]), (55, 5, 100))
        self.assertFalse(result["within_budget"])
        self.assertEqual(result["totals"]["orders"], 1088)

    def test_rpo_is_inclusive_but_does_not_change_completeness(self):
        result = self.run_case("gap", rpo=5, rto=600)
        self.assertTrue(result["within_budget"])
        self.assertFalse(result["complete"])

    def test_rto_can_fail_on_complete_restore(self):
        result = self.run_case(rto=1e-10)
        self.assertTrue(result["complete"])
        self.assertFalse(result["within_budget"])

    def test_explicit_point_before_latest_snapshot(self):
        result = self.run_case("clean", target=31)
        self.assertEqual((result["snapshot"], result["replayed"]), (24, 7))

    def test_zero_minute(self):
        result = self.run_case(target=0)
        self.assertEqual(result["totals"]["orders"], 0)

    def test_snapshot_at_target_needs_no_journal(self):
        generate(self.root, "clean")
        (self.root / "journal.jsonl").unlink()
        result = recover(self.root, self.output, target=48)
        self.assertEqual(result["replayed"], 0)

    def test_unreadable_snapshot(self):
        generate(self.root, "clean")
        (self.root / "snapshot-48.db").write_bytes(b"truncated")
        result = recover(self.root, self.output)
        self.assertEqual(result["snapshot"], 24)

    def test_missing_snapshots_fail_closed(self):
        generate(self.root, "clean")
        for path in self.root.glob("snapshot-*.db"):
            path.unlink()
        with self.assertRaisesRegex(ValueError, "No verifiable"):
            recover(self.root, self.output)
        self.assertFalse((self.output / "recovered.db").exists())

    def test_failed_transaction_restores_stock_and_cursor(self):
        generate(self.root, "clean")
        with closing(connect(self.root / "snapshot-0.db", "rw")) as db:
            event = make_batch(1)
            event["orders"][1][3] = 0
            with self.assertRaises(sqlite3.IntegrityError):
                apply(db, event)
            verify(db, [], 0)

    def test_refuse_to_overwrite(self):
        self.run_case()
        with self.assertRaises(FileExistsError):
            recover(self.root, self.output)
        with self.assertRaises(FileExistsError):
            generate(self.root, "gap")

    def test_altered_journal_never_promoted(self):
        generate(self.root, "clean")
        log = self.root / "journal.jsonl"
        entries = log.read_text().splitlines()
        event = json.loads(entries[50])
        event["orders"][0][3] += 1
        entries[50] = json.dumps(event)
        log.write_text("\n".join(entries))
        with self.assertRaisesRegex(ValueError, "Order rows"):
            recover(self.root, self.output)
        self.assertFalse(list(self.output.glob("*.db")))

    def test_sources_unchanged_and_bad_import_excluded(self):
        generate(self.root, "fallback")
        originals = {p: p.read_bytes() for p in self.root.iterdir()}
        recover(self.root, self.output)
        for path, content in originals.items():
            self.assertEqual(path.read_bytes(), content)
        with closing(connect(self.output / "recovered.db", "ro")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM orders WHERE cents=1").fetchone()[0], 0)
        with closing(connect(self.root / "warehouse.db", "ro")) as db:
            self.assertGreater(db.execute("SELECT COUNT(*) FROM orders WHERE cents=1").fetchone()[0], 0)

    def test_duplicate_batch_stops_replay(self):
        generate(self.root, "fallback")
        log = self.root / "journal.jsonl"
        lines = log.read_text().splitlines()
        lines.insert(30, lines[29])
        log.write_text("\n".join(lines))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            recover(self.root, self.output)

    def test_report_and_json_agree(self):
        result = self.run_case()
        report = (self.output / "report.html").read_text(encoding="utf-8")
        self.assertIn(json.dumps(result), report)
        self.assertEqual(json.loads((self.output / "result.json").read_text()), result)

    def test_gap_exit_code(self):
        proc = subprocess.run([sys.executable, "restore.py", str(self.root), "--scenario", "gap"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertIn("100 missing", proc.stdout)
