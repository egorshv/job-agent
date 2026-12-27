"""Offline baseline checks for the G0 inventory, independent of runtime policy."""

import csv
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANUAL = {"P01", "P04", "P05", "P07", "P08", "P09", "P10", "P11"}


class InventoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        matrix = ROOT / "docs/job-search-engine/capabilities.csv"
        with matrix.open(encoding="utf-8-sig", newline="") as stream:
            cls.rows = list(csv.DictReader(stream))

    def test_inventory_matches_review(self):
        self.assertEqual(len(self.rows), 18)
        names = {row["Provider ID"]: row["Provider Name"] for row in self.rows}
        self.assertEqual(set(names), {f"P{i:02}" for i in range(1, 19)})
        self.assertEqual(
            [names[k] for k in ("P16", "P17", "P18")], ["Greenhouse", "Lever", "Ashby"]
        )
        review = (ROOT / "config/providers/README.md").read_text(encoding="utf-8")
        reviewed = {}
        for line in review.splitlines():
            if re.match(r"^\|\s*P\d{2}\s*\|", line):
                key, name, reason, check = map(str.strip, line.strip("|").split("|"))
                self.assertNotIn(key, reviewed)
                self.assertTrue(reason and check, key)
                reviewed[key] = name
        self.assertEqual(reviewed, names)

    def test_no_enabled_or_unaccounted_route(self):
        for row in self.rows:
            key = row["Provider ID"]
            with self.subTest(provider=key):
                self.assertEqual(row["Production Enabled"], "false")
                self.assertTrue(row["Evidence"].strip() and row["Dependencies"].strip())
                manual = key in MANUAL
                self.assertEqual(row["Readiness Status"] == "MANUAL_ONLY", manual)
                self.assertEqual(row["Integration Type"] == "Telegram", manual)
                self.assertEqual(row["Compliance Status"], "RESTRICTED" if manual else "PENDING")
                if manual:
                    self.assertEqual(row["Recommended Polling"], "OFF")
